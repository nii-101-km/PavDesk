"""Run bounded Python with an explicit, per-invocation tool channel."""
import json
import os
from pathlib import Path
import selectors
import socket
import subprocess
import tempfile
from threading import Timer
from time import monotonic

from pavlusha_core.tools import Outcome, TEXT, declare
from pavlusha_core.types import AgentError
from .assembly import Contribution
from .workspace import _workspace

CLIENT = '''import json, socket

def call(name, **arguments):
    if not isinstance(name, str) or not name.isidentifier():
        raise ValueError("invalid tool name")
    data = json.dumps({"name": name, "arguments": arguments}, ensure_ascii=False, allow_nan=False).encode() + b"\\n"
    if len(data) > 65536:
        raise ValueError("tool request too large")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.connect("/opt/program/rpc.sock")
        sock.sendall(data)
        response = b""
        while b"\\n" not in response:
            chunk = sock.recv(65536)
            if not chunk: raise RuntimeError("tool connection closed")
            response += chunk
            if len(response) > 131072: raise RuntimeError("tool response too large")
    result = json.loads(response.split(b"\\n", 1)[0])
    if "error" in result: raise RuntimeError(result["error"])
    return result["result"]
'''


LIMITS = {"timeout_seconds": (60, 300), "max_calls": (20, 100), "output_limit": (8000, 16000)}


def normalize(settings):
    if set(settings) - {"allowed_tools", *LIMITS}:
        raise ValueError("Unknown Programmatic setting.")
    names = settings.get("allowed_tools", [])
    if (type(names) is not list or any(type(n) is not str or not n.isidentifier() for n in names)
            or len(set(names)) != len(names)):
        raise ValueError("Choose distinct tool names for Programmatic.")
    result = {"allowed_tools": list(names)}
    for key, (default, maximum) in LIMITS.items():
        value = settings.get(key, default)
        if type(value) is not int or not 1 <= value <= maximum:
            raise ValueError(f"{key} must be an integer from 1 to {maximum}.")
        result[key] = value
    return result


def request(conn):
    end = monotonic() + conn.gettimeout()
    raw = bytearray()
    while b"\n" not in raw:
        remaining = end - monotonic()
        if remaining <= 0:
            raise TimeoutError("Request timed out")
        conn.settimeout(remaining)
        part = conn.recv(65536)
        if not part or len(raw) + len(part) > 65536:
            raise ValueError("Invalid request")
        raw.extend(part)
    msg = json.loads(raw.split(b"\n", 1)[0])
    if (type(msg) is not dict or set(msg) != {"name", "arguments"} or type(msg["name"]) is not str
            or type(msg["arguments"]) is not dict or "action" in msg["arguments"]):
        raise ValueError("Invalid tool request")
    return msg["name"], msg["arguments"]


class Programmatic:
    name = "programmatic"

    def __init__(self, workspace, *, allowed_tools, timeout_seconds, max_calls, output_limit):
        self.workspace = workspace
        self.allowed = frozenset(allowed_tools)
        self.timeout = timeout_seconds
        self.max_calls = max_calls
        self.output_limit = output_limit

    def on_event(self, event):
        if event.kind != "session_started":
            return
        names = ", ".join(sorted(self.allowed)) or "(none)"
        tool = declare("execute_program", "Run Python in /work with optional tool calls.",
                       {"code": dict(TEXT, maxLength=32000)}, ("code",), self.execute, accepts_tool_calls=True)
        return Contribution(tools=(tool,), system_instructions=(
            "execute_program runs Python 3 with workspace write access and no network. "
            'Use from pavlusha_tools import call, then call("tool_name", argument=value). '
            f"Programmatic tools: {names}. Limit {self.max_calls} calls, {self.timeout} seconds, "
            f"{self.output_limit} output bytes. Print concise results. Changes persist even on failure."))

    def execute(self, args, context):
        if context.call_tool is None:
            raise AgentError("Missing nested tool dispatcher")
        try:
            with tempfile.TemporaryDirectory(prefix="pavdesk-program-") as tmp, socket.socket(socket.AF_UNIX) as server:
                root = Path(tmp)
                if root.is_relative_to(self.workspace.root):
                    return Outcome({"error": "Program directory must be outside the workspace"})
                (root / "pavlusha_tools.py").write_text(CLIENT, encoding="utf-8")
                (root / "program.py").write_text(args["code"], encoding="utf-8")
                server.bind(str(root / "rpc.sock"))
                server.listen(1)
                server.setblocking(False)
                argv = self.workspace._command(True, ["/usr/bin/python3", "-Bu", "/opt/program/program.py"],
                                               mounts=["--ro-bind", tmp, "/opt/program"])
                with subprocess.Popen(argv, env={}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, start_new_session=True) as proc:
                    # The dispatcher may be busy waiting for a synchronous tool.
                    # Bound the Python process independently of that tool's timeout.
                    timer = Timer(self.timeout, proc.kill)
                    deadline = monotonic() + self.timeout
                    try:
                        timer.start()
                        return self._run(proc, server, context, deadline)
                    finally:
                        timer.cancel()
                        if proc.poll() is None:
                            proc.kill()
                            proc.wait()
        except (OSError, ValueError):
            return Outcome({"error": "Program sandbox failed. Inspect workspace before retrying."})

    def _run(self, proc, server, context, deadline):
        calls = []
        output = bytearray()
        status = None
        with selectors.DefaultSelector() as selector:
            selector.register(server, selectors.EVENT_READ)
            selector.register(proc.stdout, selectors.EVENT_READ)
            while status is None:
                if context.should_cancel and context.should_cancel():
                    status = "cancelled"
                    break
                remaining = deadline - monotonic()
                if remaining <= 0:
                    status = "timeout"
                    break
                if proc.poll() is not None and proc.stdout not in selector.get_map():
                    status = "completed" if proc.returncode == 0 else "failed"
                    break
                for key, _ in selector.select(min(.1, remaining)):
                    if key.fileobj is proc.stdout:
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            selector.unregister(proc.stdout)
                        output.extend(chunk)
                        if len(output) > self.output_limit:
                            status = "output_limit"
                            break
                    else:
                        try:
                            conn, _ = server.accept()
                        except BlockingIOError:
                            continue
                        with conn:
                            if len(calls) >= self.max_calls:
                                status = "call_limit"
                                break
                            self._dispatch(conn, calls, context, deadline)
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        return Outcome(dict(status=status, exit_code=proc.returncode, tool_calls=len(calls), calls=calls,
                            output=output[:self.output_limit].decode("utf-8", "replace"),
                            effects_may_have_occurred=True))

    def _dispatch(self, conn, calls, context, deadline):
        conn.settimeout(min(1, max(.01, deadline - monotonic())))
        record = {"status": "rejected"}
        calls.append(record)
        try:
            name, args = request(conn)
            if name not in self.allowed or monotonic() >= deadline:
                raise ValueError("Tool unavailable")
            if name == "ods_create" and "edits" in args and "ods_edit" not in self.allowed:
                raise ValueError("Initial cells require ods_edit permission")
            record.update(name=name, status="failed")
            value = context.call_tool({"action": name, **args})
            record["status"] = "returned"
            payload = json.dumps({"result": value}, ensure_ascii=False, allow_nan=False).encode() + b"\n"
            if len(payload) > 131072:
                payload = b'{"error":"Response too large. Check for effects before retrying."}\n'
        except Exception as exc:
            # Never include arbitrary host exceptions or provider details in the sandbox.
            error = f"Tool unavailable or failed ({type(exc).__name__}). Check for effects."
            payload = json.dumps({"error": error}).encode() + b"\n"
        try:
            conn.sendall(payload)
        except OSError:
            pass


def create_extension(*, settings, context):
    return Programmatic(_workspace(context), **normalize(settings))
