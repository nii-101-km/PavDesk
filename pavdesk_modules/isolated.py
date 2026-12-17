"""Run a task loop and its context builder in a fresh Bubblewrap process per chat call."""
from contextvars import ContextVar
from dataclasses import asdict
import json
from pathlib import Path
import socket
import subprocess

from pavlusha_core import Agent, Generate, Invoke, Reply, context, loops
from pavlusha_core.types import AgentError
from .sandbox import bubblewrap

_channel = ContextVar("sandbox_channel")


class SandboxError(AgentError):
    pass


def worker_command():
    argv = bubblewrap()
    for module in (context, loops):
        source = Path(module.__file__)
        argv.extend(("--ro-bind", str(source), "/agent/" + source.name))
    return [*argv, "--ro-bind", str(Path(__file__).with_name("_sandbox_worker.py")), "/agent/run.py",
            "--chdir", "/agent", "/usr/bin/python3", "-ISBu", "/agent/run.py"]


def _exchange(**request):
    channel, reader = _channel.get()
    try:
        channel.sendall(json.dumps(request, ensure_ascii=False, allow_nan=False).encode() + b"\n")
        line = reader.readline(32 * 1024 * 1024)
        if not line.endswith(b"\n"):
            raise SandboxError("Sandbox stopped or response exceeded the size limit.")
        return json.loads(line)
    except (OSError, ValueError, RecursionError) as exc:
        raise SandboxError("Sandbox communication failed.") from exc


class _Context:
    def build(self, instructions, user, read, request_start):
        # Exclude hidden reasoning, provider metadata and all archived epochs.
        history = [dict(messages=record["messages"]) for record in read(0)]
        messages = _exchange(operation="prompt", instructions=instructions, user=user, history=history)
        if not isinstance(messages, list) or any(
                not isinstance(m, dict) or set(m) != {"role", "content"}
                or m["role"] not in ("system", "user", "assistant")
                or not isinstance(m["content"], str) for m in messages):
            raise SandboxError("Invalid sandbox prompt.")
        return messages


class _Loop:
    def __init__(self, sleep):
        self.sleep = sleep

    def step(self, event):
        decision = _exchange(operation="step", sleep=self.sleep, event=type(event).__name__, data=asdict(event))
        # Validate the worker envelope here. The agent still checks tool schemas and permissions.
        match decision:
            case ["Generate", {"structured": True, "instruction": str(instruction), **extra}] if not extra:
                return Generate(structured=True, instruction=instruction)
            case ["Invoke", {"action": {"action": str(name)} as action, **extra}] if name and not extra:
                return Invoke(action)
            case ["Reply", {"text": str(text), **extra}] if not extra:
                return Reply(text)
        raise SandboxError("Invalid sandbox decision.")


class IsolatedAgent(Agent):
    """The host owns the model, tool authorization, cancellation and commit boundaries."""
    def __init__(self, model, *, sleep=False, **kwargs):
        super().__init__(model, loop=_Loop(sleep), context=_Context, **kwargs)

    def chat(self, text, **kwargs):
        parent, child = socket.socketpair()
        with parent, child:
            parent.settimeout(10)
            try:
                process = subprocess.Popen(worker_command(), stdin=child, stdout=child,
                                           stderr=subprocess.DEVNULL, env={}, start_new_session=True)
            except OSError as exc:
                raise SandboxError("Cannot start Bubblewrap.") from exc
            child.close()
            with process, parent.makefile("rb") as reader:
                token = _channel.set((parent, reader))
                try:
                    return super().chat(text, **kwargs)
                finally:
                    _channel.reset(token)
                    parent.close()
                    if process.poll() is None:
                        process.kill()
