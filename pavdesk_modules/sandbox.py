"""Private, network-isolated Linux workspace for explicitly enabled tools."""
import hashlib
import json
import os
from pathlib import Path
import selectors
import subprocess
import tempfile
from time import monotonic

from pavlusha_core.tools import Outcome

_LIMIT = 24000


class Workspace:
    def __init__(self, path, storage=None, *, gpu_uuid=None):
        self.gpu_uuid = gpu_uuid
        root = Path(path).expanduser().resolve(strict=True)
        if not root.is_dir() or root in (Path("/"), Path.home()):
            raise ValueError("Choose a dedicated working directory.")
        if Path(__file__).resolve().is_relative_to(root):
            raise ValueError("Keep the running PavDesk code outside the workspace.")
        if storage:
            store = Path(storage).expanduser().resolve()
            if store.is_relative_to(root) or root.is_relative_to(store):
                raise ValueError("Workspace and conversation storage must be separate.")
        self.root = root
        self.identity = self._identity()

    def _identity(self):
        info = self.root.stat()
        return hashlib.sha256(os.fsencode(self.root) + f":{info.st_dev}:{info.st_ino}".encode()).hexdigest()

    def _command(self, writable, command, *, mounts=()):
        if self._identity() != self.identity or self.root.resolve(strict=True) != self.root:
            raise OSError("Working directory changed")
        argv = ["/usr/bin/bwrap", "--die-with-parent", "--new-session", "--unshare-all", "--clearenv"]
        for path in ("/usr", "/bin", "/lib", "/lib64", "/etc"):
            if Path(path).exists():
                argv.extend(("--ro-bind", path, path))
        for filename in ("_workspace.py", "_writer.py", "_calc.py"):
            argv.extend(("--ro-bind", str(Path(__file__).with_name(filename)), "/opt/" + filename))
        return [*argv, "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
                "--bind" if writable else "--ro-bind", str(self.root), "/work",
                "--chdir", "/work", "--setenv", "HOME", "/tmp", "--setenv", "LANG", "C.UTF-8",
                "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin", *mounts, *command]

    def _run(self, argv, payload, timeout, limit):
        # Drain both pipes even after withholding output. A verbose command
        # must neither deadlock nor allocate unbounded memory in the controller.
        started = monotonic()
        with tempfile.TemporaryFile() as data, selectors.DefaultSelector() as selector:
            data.write(payload)
            data.seek(0)
            with subprocess.Popen(argv, stdin=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  env={}, start_new_session=True) as proc:
                streams = [bytearray(), bytearray()]
                for stream, output in zip((proc.stdout, proc.stderr), streams):
                    selector.register(stream, selectors.EVENT_READ, output)
                size = 0
                timed_out = False
                try:
                    while selector.get_map():
                        remaining = timeout - (monotonic() - started)
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(argv, timeout)
                        for key, _ in selector.select(remaining):
                            chunk = os.read(key.fd, 65536)
                            if not chunk:
                                selector.unregister(key.fileobj)
                            size += len(chunk)
                            if size <= limit:
                                key.data.extend(chunk)
                    proc.wait(timeout=max(0, timeout - (monotonic() - started)))
                except subprocess.TimeoutExpired:
                    timed_out = True
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
        stdout, stderr = (s.decode("utf-8", "replace") if size <= limit else "" for s in streams)
        return dict(stdout=stdout, stderr=stderr, exit_code=proc.returncode, timed_out=timed_out,
                    output_withheld=size > limit, output_bytes=size, duration_seconds=round(monotonic()-started, 3))

    def bash(self, command, *, mounts=()):
        return self._command(True, ["/bin/bash", "--noprofile", "--norc", "-o", "pipefail", "-c", command],
                             mounts=mounts)

    def shell(self, args, ctx):
        try:
            argv = self.bash(args["command"])
            return Outcome(self._run(argv, b"", args.get("timeout", 60), _LIMIT))
        except (OSError, ValueError):
            return Outcome({"error": "Sandbox unavailable or invalid command. No host fallback."})

    def call(self, operation, args, *, writable=False, timeout=15):
        try:
            flags = ["-I"] if operation == "view_image" else ["-I", "-S"]
            argv = self._command(writable, ["/usr/bin/python3", *flags, "/opt/_workspace.py", operation])
            payload = json.dumps(args, ensure_ascii=False, allow_nan=False).encode()
            result = self._run(argv, payload, timeout, 4_100_000 if operation == "view_image" else 128000)
            if result["timed_out"]:
                return {"error": "Workspace operation timed out. Check files before retrying."}
            if result["output_withheld"]:
                return {"error": "Result too large. Request a smaller range."}
            if result["exit_code"]:
                return {"error": "Sandbox failed. Check Bubblewrap and system Python."}
            return json.loads(result["stdout"])
        except (OSError, ValueError):
            return {"error": "Workspace unavailable or invalid input. No host fallback."}
