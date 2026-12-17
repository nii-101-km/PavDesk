import json
import os
from pathlib import Path
import subprocess
import time
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from pavdesk_config import Configurator, defaults
from pavdesk_conversations import Conversations
from pavdesk_modules.isolated import IsolatedAgent, SandboxError, _Loop, worker_command
from pavlusha_core.loops import Generate, Generated, Invoke, Message, Reply, Result
from pavdesk_modules.sandbox import Sandbox, Workspace
from pavlusha_core.types import ProviderTurn


def backend():
    return Mock(base_url="http://127.0.0.1:8080/v1", model="test", backend_name="test")


def answer(**action):
    return ProviderTurn(json.dumps(action), "private reasoning", "stop", 45, 10)


def ask(app, key):
    app.command(key, "chat", {"text": "Remember the test"})
    with app._condition:
        if not app._condition.wait_for(lambda: not app.snapshot(key)["busy"], 8):
            raise AssertionError("Chat did not finish")
    return app.snapshot(key)["turns"][-1]


class SandboxTests(unittest.TestCase):
    def test_worker_decision_contract(self):
        loop = _Loop(False)
        for event, wire, expected in (
            (Message("go"), ["Generate", {"structured": True, "instruction": "go"}], Generate(True, "go")),
            (Generated("{}"), ["Invoke", {"action": {"action": "finish"}}], Invoke({"action": "finish"})),
            (Result({}, True, "ok"), ["Reply", {"text": "ok"}], Reply("ok")),
        ):
            with self.subTest(wire=wire), patch("pavdesk_modules.isolated._exchange", return_value=wire):
                self.assertEqual(loop.step(event), expected)

    def test_malformed_worker_decisions_fail_cleanly(self):
        loop = _Loop(False)
        for wire in (None, {}, [], ["Generate"], ["unknown", {}], [[], {}], ["Invoke", None],
                     ["Reply", {"text": 1}], ["Reply", {"text": "ok", "extra": 1}],
                     ["Invoke", {"action": []}], ["Invoke", {"action": {}}],
                     ["Generate", {}], ["Generate", {"structured": 1, "instruction": "go"}],
                     ["Generate", {"structured": True, "instruction": None}]):
            with self.subTest(wire=wire), patch("pavdesk_modules.isolated._exchange", return_value=wire):
                with self.assertRaises(SandboxError):
                    loop.step(Message("go"))

    def test_scoped_persistence_and_migration(self):
        with TemporaryDirectory() as root, TemporaryDirectory() as other, TemporaryDirectory() as store:
            Path(root, "docs").mkdir()
            def start(work):
                return Conversations(backend(), storage=store, configurator=Configurator(defaults(), workdir=work))
            with start(None) as app:
                old = app.security_view()["settings"]
                app.configure_security(dict(old, notes=False), old)
            with start(root) as app:
                current = app.security_view()["settings"]
                new = dict(current, sandbox=dict(current["sandbox"], mode="selected", read_only=["docs"], gpu=False))
                app.configure_security(new, current)
                self.assertFalse(app.security.ordinary("shell_gpu"))
                self.assertFalse(app.security.ordinary("android_check"))
                self.assertFalse(app.security.meta("memory_create"))
                self.assertTrue(app.security.ordinary("read_file"))
            with start(other) as app:
                saved = app.security_view()["settings"]
                self.assertEqual(saved["sandbox"], Sandbox().settings())
                app.configure_security(dict(saved, browser=False), saved)
            with start(root) as app:
                self.assertEqual(app.security_view()["settings"], dict(new, browser=False))

    def test_invalid_folders_and_flags(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a").mkdir()
            (root / "alias").symlink_to(root / "a")
            values = dict(Sandbox().settings(), mode="selected")
            for folders in [["/"], ["../work"], ["."], ["missing"], ["alias"], ["a", "a"], ["a", "a/b"]]:
                with self.assertRaises(ValueError):
                    Sandbox.parse(dict(values, read_only=folders), root)
            for updates in [dict(mode="host"), dict(gpu=1), dict(shell_network="true"), dict(extra=True)]:
                with self.assertRaises(ValueError):
                    Sandbox.parse(dict(values, **updates), root)

    def test_network_opt_in_only_for_shell(self):
        with TemporaryDirectory() as root:
            work = Workspace(root)
            with patch.object(work, "_run", return_value={}) as run:
                work.shell({"command": "true"}, None)
                self.assertNotIn("--share-net", run.call_args.args[0])
                work.sandbox = Sandbox(shell_network=True)
                work.shell({"command": "true"}, None)
                self.assertIn("--share-net", run.call_args.args[0])
                self.assertNotIn("--share-net", work.bash("true"))


@unittest.skipUnless(os.getenv("PAVDESK_TEST_BWRAP") == "1", "requires Linux Bubblewrap")
class LiveSandboxTests(unittest.TestCase):
    def test_timeout_stops_nested_process(self):
        with TemporaryDirectory() as tmp:
            work = Workspace(tmp)
            command = "(touch ready && sleep 2 && touch late) & wait"
            result = work.shell(dict(command=command, timeout=1), None).result
            self.assertTrue(Path(tmp, "ready").exists(), result)
            self.assertTrue(result["timed_out"], result)
            time.sleep(1.5)
            self.assertFalse(Path(tmp, "late").exists())

    def test_missing_selected_folder_after_restart(self):
        from pavdesk_conversations.security import Security
        with TemporaryDirectory() as root, TemporaryDirectory() as store:
            folder = Path(root, "docs")
            folder.mkdir()
            policy = Security(Path(store), Workspace(root))
            old = policy.settings
            selected = dict(old["sandbox"], mode="selected", read_only=["docs"])
            policy.save(dict(old, sandbox=selected, meta_sandbox=selected), old)
            folder.rename(Path(root, "moved"))
            restored = Security(Path(store), Workspace(root))
            for workspace in (restored.workspace, restored.meta_workspace):
                self.assertEqual(workspace.sandbox.mode, "selected")
                self.assertIn("error", workspace.call("list_directory", {"path": "."}))
            folder.mkdir()
            for workspace in (restored.workspace, restored.meta_workspace):
                self.assertEqual(workspace.call("list_directory", {"path": "."})["entries"], ["docs/"])

    def test_shell_network_namespaces(self):
        with TemporaryDirectory() as root:
            work = Workspace(root)
            host = os.readlink("/proc/self/ns/net")
            for enabled in (False, True, False):
                work.sandbox = Sandbox(shell_network=enabled)
                result = work.shell({"command": "readlink /proc/self/ns/net"}, None).result
                self.assertEqual(result["exit_code"], 0, result)
                self.assertEqual(result["stdout"].strip() == host, enabled)

    def test_folder_boundaries(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = Workspace(root)
            for name in ("input/docs", "output", "private"):
                (root / name).mkdir(parents=True)
                (root / name / "test").write_text(name)
            work.sandbox = Sandbox("selected", ("input/docs",), ("output",))
            command = ("set -e; test ! -e private; test ! -e /work/input/test; cat input/docs/test; "
                       "if touch input/docs/bad || touch bad; then exit 1; fi; touch output/ok")
            result = work.shell({"command": command}, None).result
            self.assertEqual(result["exit_code"], 0, result)
            self.assertEqual(result["stdout"], "input/docs")
            self.assertTrue((root / "output/ok").exists())
            self.assertFalse((root / "input/docs/bad").exists())
            self.assertEqual(work.call("list_directory", {"path": "."})["entries"], ["input/", "output/"])
            (root / "output").rename(root / "old")
            (root / "output").symlink_to(root / "private")
            self.assertNotEqual(work.shell({"command": "touch output/bad"}, None).result["exit_code"], 0)
            self.assertFalse((root / "private/bad").exists())
            work.sandbox = Sandbox("read")
            self.assertNotEqual(work.shell({"command": "touch bad"}, None).result["exit_code"], 0)
            self.assertFalse((root / "bad").exists())

    def test_meta_namespace(self):
        script = """import os
assert not any(os.path.exists(p) for p in ['/work','/home','/etc','/root','/dev/nvidia0'])
assert 'PAVDESK_API_KEY' not in os.environ
print(os.readlink('/proc/self/ns/net'))
"""
        result = subprocess.run([*worker_command()[:-1], "-c", script], capture_output=True, text=True,
                                env={"PAVDESK_API_KEY": "test"}, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(result.stdout.strip(), os.readlink("/proc/self/ns/net"))

    def test_meta_sleep_and_restart(self):
        meta = backend()
        with TemporaryDirectory() as root:
            with Conversations(backend(), storage=root, meta_backend=meta, isolate_meta=True, sleep_idle=300) as app:
                self.assertIsInstance(app._entries["meta"].chat.agent, IsolatedAgent)
                meta.worker_completion.side_effect = [
                    answer(action="memory_create", scope="global", title="Sample", content="Saved"),
                    answer(action="finish", summary="Готово"),
                    answer(action="maintenance_complete", summary="Reviewed", core="Test handoff")]
                self.assertEqual(ask(app, "meta")["answer"], "Готово")
                self.assertEqual(app.memory.scope("global").browse()[0]["title"], "Sample")
                self.assertNotIn("private reasoning", str(app.prompt("meta")))
                app.command("meta", "sleep_now")
                with app._condition:
                    self.assertTrue(app._condition.wait_for(lambda: not app.snapshot("meta")["sleep"]["pending"], 8))
                self.assertEqual(app.memory.scope("meta").core()["content"], "Test handoff")
                app.command("meta", "reset")
            with Conversations(backend(), storage=root, meta_backend=meta, isolate_meta=True) as app:
                meta.worker_completion.side_effect = [answer(action="finish", summary="Done")]
                self.assertEqual(ask(app, "meta")["answer"], "Done")
                self.assertIn("Test handoff", str(app.prompt("meta")))
                self.assertEqual(len(app.meta_view({"view": "archive"})["items"]), 1)

    def test_no_host_fallback_or_disabled_actions(self):
        meta = backend()
        with Conversations(backend(), meta_backend=meta, isolate_meta=True) as app:
            with patch("pavdesk_modules.isolated.subprocess.Popen", side_effect=OSError):
                self.assertEqual(ask(app, "meta")["status"], "error")
                meta.worker_completion.assert_not_called()
            old = app.security_view()["settings"]
            app.configure_security(dict(old, notes=False), old)
            meta.worker_completion.return_value = answer(action="memory_create", scope="global",
                                                        title="Denied", content="Denied")
            self.assertEqual(ask(app, "meta")["status"], "error")
            self.assertFalse(app.memory.scope("global").browse())

    def test_isolated_meta_web_get_and_revocation(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from threading import Thread
        from pavdesk_modules.resources import web_get
        requests = []

        class Page(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/next")
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"sample" * 3000)

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Page) as server:
            Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.shutdown)
            url = f"http://localhost:{server.server_port}"
            tool = web_get(settings={}, context={}).contribution.tools[0]
            def get(address):
                return tool.invoke({"url": address}, None).result
            self.assertIn("error", get("file:///etc/hosts"))
            self.assertEqual(get(url + "/redirect")["redirect"], "/next")
            result = get(url + "/body")
            self.assertTrue(result["truncated"])
            self.assertEqual(len(result["text"]), 16000)
            meta = backend()
            with Conversations(backend(), meta_backend=meta, isolate_meta=True) as app:
                config = app.snapshot("meta")["meta_settings"]
                config["tools"]["web_get"] = True
                app.configure_meta(config)
                original = app.security_view()["settings"]
                updated = dict(original, meta_network=True)
                app.configure_security(updated, original)
                action = answer(action="web_get", url=url + "/meta")
                meta.worker_completion.side_effect = [action, answer(action="finish", summary="Done"), action]
                self.assertEqual(ask(app, "meta")["answer"], "Done")
                app.configure_security(original, updated)
                self.assertEqual(ask(app, "meta")["status"], "error")
            self.assertEqual(requests, ["/redirect", "/body", "/meta"])

    def test_meta_folder_and_network_policy(self):
        with TemporaryDirectory() as root:
            Path(root, "docs").mkdir()
            Path(root, "docs", "visible").touch()
            Path(root, "private").touch()
            config = Configurator(defaults(), workdir=root)
            with Conversations(backend(), configurator=config, meta_backend=backend(), isolate_meta=True) as app:
                work = app.security.meta_workspace
                command = {"command": "test -f docs/visible && test ! -e private && readlink /proc/self/ns/net"}
                self.assertIn("error", work.shell(command, None).result)
                for enabled in (False, True):
                    old = app.security_view()["settings"]
                    rules = dict(old["meta_sandbox"], read_only=["docs"], programs=True, shell_network=enabled)
                    app.configure_security(dict(old, meta_sandbox=rules), old)
                    result = work.shell(command, None).result
                    self.assertEqual(result["exit_code"], 0, result)
                    self.assertEqual(result["stdout"].strip() == os.readlink("/proc/self/ns/net"), enabled)
                    self.assertFalse(config.workspace.sandbox.shell_network)

    @unittest.skipUnless(Path("/dev/kvm").is_char_device(), "requires KVM device")
    def test_device_requires_both_launch_and_policy(self):
        from pavdesk_modules.resources import device_shell
        with TemporaryDirectory() as root:
            work = Workspace(root, devices=("/dev/kvm",))
            tool = device_shell(settings={}, context={"workspace": work}).contribution.tools[0]
            args = dict(device="/dev/kvm", command="test -c /dev/kvm")
            self.assertIn("error", tool.invoke(args, None).result)
            work.sandbox = Sandbox(devices=("/dev/kvm",))
            self.assertEqual(tool.invoke(args, None).result["exit_code"], 0)
            self.assertIn("error", tool.invoke(dict(args, device="/dev/video0"), None).result)
