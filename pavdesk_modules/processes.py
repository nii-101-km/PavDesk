"""Session-owned bounded background commands inside the normal work sandbox."""
from __future__ import annotations

from concurrent.futures import Future
import os
import signal
import subprocess
import threading
import time
import uuid

from pavlusha_core.types import AgentError
from pavlusha_core.tools import Outcome, TEXT, declare
from .assembly import Contribution
from .workspace import _workspace, POSITIVE


class ProcessCleanupError(AgentError):
    pass


class ProcessManager:
    """No arbitrary PID controls or adoption of commands from previous sessions."""
    network = 'isolated'

    def _command(self, data):
        return self.workspace.bash(data['command'])

    def __init__(self, workspace):
        self.workspace = workspace
        self.entries = {}
        self.closed = False
        self.cleanup_error = None
        self.lock = threading.RLock()
        self.wake = threading.Event()
        self.monitor = threading.Thread(target=self._watch, daemon=True)
        self.monitor.start()

    def _serve(self, command, entry, ready):
        # Linux parent-death signals follow the spawning thread. Keep it alive
        # even if the request ends or the service closes stdout early.
        try:
            process = subprocess.Popen(command, env={}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, start_new_session=True)
        except Exception as exc:
            ready.set_exception(exc)
            return
        entry['process'] = process
        ready.set_result(process)
        try:
            self._drain(entry)
        finally:
            while process.poll() is None:
                time.sleep(.1)

    def _drain(self, entry):
        try:
            while True:
                chunk = os.read(entry['process'].stdout.fileno(), 4096)
                if not chunk:
                    break
                with self.lock:
                    entry['bytes_seen'] += len(chunk)
                    entry['tail'] = (entry['tail'] + chunk)[-65536:]
        finally:
            entry['process'].stdout.close()

    def _stop(self, entry, reason):
        process = entry['process']
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=.5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired as exc:
                    raise ProcessCleanupError('background process cleanup unconfirmed') from exc
        entry['reason'] = reason

    def _watch(self):
        while not self.wake.wait(.2):
            with self.lock:
                for entry in self.entries.values():
                    if entry['process'].poll() is None and time.monotonic() >= entry['deadline']:
                        try:
                            self._stop(entry, 'lifetime_expired')
                        except Exception as exc:
                            self.cleanup_error = exc
                            self.wake.set()

    def call(self, kind, data, *, output_limit=24000):
        with self.lock:
            if self.closed:
                return {'error': 'process_manager_closed'}
            if self.cleanup_error is not None:
                raise ProcessCleanupError('background cleanup failed: ' + str(self.cleanup_error))
            if kind == 'process_start':
                if sum(e['process'].poll() is None for e in self.entries.values()) >= 4:
                    return {'error': 'process_limit', 'limit': 4}
                if len(self.entries) >= 64:
                    return {'error': 'process_session_limit', 'limit': 64}
                try:
                    command = self._command(data)
                    entry = {'tail': b'', 'bytes_seen': 0, 'reason': None,
                             'deadline': time.monotonic() + data.get('lifetime_seconds', 3600)}
                    ready = Future()
                    entry['reader'] = threading.Thread(target=self._serve, args=(command, entry, ready), daemon=True)
                    entry['reader'].start()
                    ready.result()
                except (OSError, ValueError, RuntimeError):
                    return {'error': 'process_spawn_failed'}
                identity = 'P' + uuid.uuid4().hex[:12]
                self.entries[identity] = entry
                # A returned ID means spawned, not ready. Status/logs and a real
                # HTTP readiness check determine whether the service is usable.
            else:
                identity = data['process_id']
                entry = self.entries.get(identity)
                if entry is None:
                    return {'error': 'unknown_process', 'process_id': identity,
                            'hint': 'IDs are valid only in the current controller session.'}
                if kind == 'process_stop':
                    self._stop(entry, 'stopped')
            process = entry['process']
            payload = {'process_id': identity, 'state': 'running' if process.poll() is None else 'exited',
                       'exit_code': process.returncode, 'network': self.network,
                       'reason': entry['reason']}
            if kind == 'process_logs':
                limit = min(data.get('limit', 4000), max(1, (output_limit - 1000) // 6))
                tail = entry['tail'].decode('utf-8', errors='replace')
                payload.update(output=tail[-limit:], truncated=entry['bytes_seen'] > len(entry['tail']) or len(tail) > limit)
            return payload

    def close(self):
        self.wake.set()
        with self.lock:
            if self.closed and not self.entries:
                return
            self.closed = True
            entries = list(self.entries.values())
            errors = []
            for entry in entries:
                try:
                    self._stop(entry, 'session_closed')
                except Exception as exc:
                    errors.append(exc)
        self.monitor.join(timeout=2)
        if self.monitor.is_alive():
            errors.append(ProcessCleanupError('process monitor cleanup unconfirmed'))
        for entry in entries:
            entry['reader'].join(timeout=2)
            if entry['reader'].is_alive():
                errors.append(ProcessCleanupError('process log reader cleanup unconfirmed'))
        if errors:
            raise errors[0]
        with self.lock:
            self.entries.clear()


class Processes:
    name = "processes"

    def __init__(self, workspace):
        self.workspace = workspace
        self.manager = None

    def close(self):
        if self.manager:
            self.manager.close()
            self.manager = None

    def invoke(self, name, args):
        if self.manager is None:
            self.manager = ProcessManager(self.workspace)
        return Outcome(self.manager.call(name, args))

    def on_event(self, event):
        if event.kind != "session_started":
            return
        identity = {"process_id": TEXT}
        specs = (
            ("process_start", "Start a foreground command in /work. Default lifetime 3600 seconds.",
             {"command": dict(TEXT, maxLength=16000), "lifetime_seconds": dict(POSITIVE, maximum=86400)},
             ("command",)),
            ("process_status", "Check an owned process.", identity, ("process_id",)),
            ("process_logs", "Read the tail of combined stdout and stderr.",
             dict(identity, limit=dict(POSITIVE, maximum=16000)), ("process_id",)),
            ("process_stop", "Stop a process and its sandbox.", identity, ("process_id",)),
        )
        tools = tuple(declare(name, description, fields, required,
                              lambda args, ctx, kind=name: self.invoke(kind, args))
                      for name, description, fields, required in specs)
        return Contribution(tools=tools, system_instructions=(
            "Use process_start for foreground commands spanning turns. Each has a separate isolated network. "
            "Use returned process_id for status, logs and stop. Check readiness separately. "
            "IDs expire on server restart. At most four concurrent processes. Stop unused processes."))


def create_extension(*, settings, context):
    if settings:
        raise ValueError("Processes takes no settings")
    return Processes(_workspace(context))
