"""Bubblewrap launchers for isolated decisions and workspace commands."""
import hashlib
import json
import os
from pathlib import Path
import selectors
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from time import monotonic

from pavlusha_core.tools import Outcome

_LIMIT = 24000
_SYSTEM = ("/usr", "/bin", "/lib", "/lib64", "/etc")


def bubblewrap(*, workspace=False):
    argv = ["/usr/bin/bwrap", "--die-with-parent", "--new-session", "--unshare-all", "--clearenv"]
    paths = _SYSTEM if workspace else (
        "/usr/bin/python3", "/usr/lib", "/lib", "/lib64")
    for path in paths:
        if Path(path).exists():
            argv.extend(("--ro-bind", path, path))
    return [*argv, "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]


@dataclass(frozen=True)
class Sandbox:
    mode: str = "all"
    read_only: tuple[str, ...] = ()
    read_write: tuple[str, ...] = ()
    shell_network: bool = False
    gpu: bool = True
    programs: bool = True
    devices: tuple[str, ...] = ()

    def settings(self):
        return dict(asdict(self), read_only=list(self.read_only), read_write=list(self.read_write), devices=list(self.devices))

    @classmethod
    def parse(cls, values, root=None):
        if (type(values) is not dict or values.keys() != cls().settings().keys()
                or values["mode"] not in ("all", "read", "selected")
                or any(type(values[k]) is not bool for k in ("gpu", "shell_network", "programs"))
                or any(type(values[k]) is not list for k in ("read_only", "read_write", "devices"))
                or any(not isinstance(node, str) for node in values["devices"])
                or len(set(values["devices"])) != len(values["devices"])):
            raise ValueError("Invalid sandbox settings.")
        policy = cls(values["mode"], tuple(values["read_only"]), tuple(values["read_write"]),
                     values["shell_network"], values["gpu"], values["programs"], tuple(values["devices"]))
        folders = policy.read_only + policy.read_write
        if len(folders) > 64:
            raise ValueError("Select up to 64 folders.")
        seen = []
        for name in folders:
            if (not isinstance(name, str) or not name or len(name.encode()) > 1024
                    or any(not part or part in (".", "..") for part in name.split("/"))
                    or not name.isprintable() or name.strip() != name):
                raise ValueError("Use relative folder names without dot segments.")
            path = Path(name)
            if any(path.is_relative_to(other) or other.is_relative_to(path) for other in seen):
                raise ValueError("Folder rules must not overlap.")
            seen.append(path)
            if root and policy.mode == "selected":
                current = root
                for part in path.parts:
                    current /= part
                    if current.is_symlink() or not current.is_dir():
                        raise ValueError("Choose existing directories without symbolic links.")
        return policy


class Workspace:
    def __init__(self, path, storage=None, *, gpu_uuid=None, devices=(), dexter_port=None):
        from .resources import check_device
        self.devices = tuple(dict.fromkeys(check_device(name) for name in devices))
        if dexter_port is not None and (type(dexter_port) is not int or not 1 <= dexter_port <= 65535):
            raise ValueError("Invalid Dexter port")
        self.dexter_port = dexter_port
        self.gpu_uuid = gpu_uuid
        root = Path(path).expanduser().resolve(strict=True)
        if (not root.is_dir() or root in (Path("/"), Path.home())
                or any(root.is_relative_to(Path(p).resolve()) for p in _SYSTEM)):
            raise ValueError("Choose a dedicated working directory.")
        if Path(__file__).resolve().is_relative_to(root):
            raise ValueError("Keep the running PavDesk code outside the workspace.")
        if storage:
            store = Path(storage).expanduser().resolve()
            if store.is_relative_to(root) or root.is_relative_to(store):
                raise ValueError("Workspace and conversation storage must be separate.")
        self.root = root
        info = root.stat()
        self._directory = (str(root), info.st_dev, info.st_ino)
        self.identity = self._identity(info)
        self.sandbox = Sandbox()

    def _identity(self, info):
        return hashlib.sha256(os.fsencode(self.root) + f":{info.st_dev}:{info.st_ino}".encode()).hexdigest()

    def _command(self, writable, command, *, mounts=()):
        if self._identity(self.root.stat()) != self.identity or self.root.resolve(strict=True) != self.root:
            raise OSError("Working directory changed")
        argv = bubblewrap(workspace=True)
        for filename in ("_workspace.py", "_writer.py", "_calc.py"):
            argv.extend(("--ro-bind", str(Path(__file__).with_name(filename)), "/opt/" + filename))
        policy = self.sandbox
        if policy.mode == "selected":
            folders = [(name, False) for name in policy.read_only]
            folders.extend((name, writable) for name in policy.read_write)
            helper = Path(__file__).with_name("_sandbox_mounts.py")
            argv = ["/usr/bin/python3", "-ISB", str(helper), json.dumps((*self._directory, folders), ensure_ascii=False),
                    *argv, "--tmpfs", "/work", "@folders", "--remount-ro", "/work"]
        else:
            argv.extend(("--bind" if writable and policy.mode == "all" else "--ro-bind", str(self.root), "/work"))
        return [*argv,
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

    def bash(self, command, *, mounts=(), network=False):
        if network and self.sandbox.shell_network:
            mounts = (*mounts, "--share-net")
            # /etc is mounted read-only, but systemd-resolved keeps its target under /run.
            resolver = Path("/etc/resolv.conf").resolve()
            if resolver.is_relative_to("/run") and resolver.is_file():
                mounts = (*mounts, "--ro-bind", str(resolver), str(resolver))
        return self._command(True, ["/bin/bash", "--noprofile", "--norc", "-o", "pipefail", "-c", command],
                             mounts=mounts)

    def shell(self, args, ctx):
        try:
            if not self.sandbox.programs:
                return Outcome({"error": "Program execution blocked by Security."})
            argv = self.bash(args["command"], network=True)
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
