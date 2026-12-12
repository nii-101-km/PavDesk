import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from pavdesk_config import ConfigError, Configurator, build_agent, defaults
from pavdesk_conversations import Conversations
from pavdesk_modules import load_modules
from pavdesk_modules._browser import BrowserConfig, EventBuffer, load_browser_adapter, read_browser_diagnostics
from pavdesk_modules._cdp import CdpDiagnosticsAdapter, safe_url
from pavdesk_web.server import create_server
from pavlusha_core import Agent, AllowTools, TaskLoop
from pavlusha_core.types import AgentError, ProviderTurn


def profile(*allow):
    return dict(defaults(), loop="task", modules={"browser": {}, "finish": {}}, allow=[*allow, "finish"])


def answer(action, **args):
    return ProviderTurn(json.dumps(dict(action=action, **args)), "", "stop")


class BrowserTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.file = self.root / "browser.json"

    def config(self, **changes):
        settings = dict(adapter="cdp", target_id="selected")
        settings.update(changes)
        self.file.write_text(json.dumps(settings))
        return BrowserConfig(self.file)

    def test_explicit_launch_and_preview(self):
        p = profile("browser_diagnostics")
        with self.assertRaises(ConfigError):
            Configurator(defaults()).validate(p)
        with patch("pavdesk_modules.browser.load_browser_adapter", side_effect=AssertionError):
            for flag in (False, True):
                self.config(allow_evaluate=flag)
                cfg = Configurator(defaults(), browser_config=self.file)
                names = [t["name"] for t in cfg.preview(p)["tools"]]
                self.assertEqual("browser_evaluate" in names, flag)
                if not flag:
                    with self.assertRaises(ConfigError):
                        cfg.validate(profile("browser_evaluate"))
                with self.assertRaises(ConfigError):
                    cfg.validate(dict(p, modules={"browser": {"config": "bad"}, "finish": {}}))

    def test_invalid_target_or_adapter(self):
        for changes in (dict(endpoint="http://example.org"), dict(endpoint="http://localhost:9222/path"),
                        dict(target_url="https://example.org"), dict(target_id=""), dict(allow_evaluate=1)):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.config(**changes)
        self.config()
        with self.assertRaises(ValueError):
            Configurator(defaults(), workdir=self.root, browser_config=self.file)

    def test_denial_precedes_connection(self):
        model = Mock()
        model.worker_completion.return_value = answer("browser_evaluate", expression="document.title")
        agent = build_agent(profile("browser_diagnostics"), backend=model, browser=self.config(allow_evaluate=True))
        self.addCleanup(agent.close)
        with patch("pavdesk_modules.browser.load_browser_adapter") as connect:
            with self.assertRaisesRegex(AgentError, "not permitted"):
                agent.chat("test")
            connect.assert_not_called()

    def test_manifest_and_cleanup(self):
        factory = load_modules(Path(__file__).parents[1] / "examples/browser.modules.json")
        model = Mock()
        model.worker_completion.side_effect = [answer("browser_diagnostics"), answer("browser_diagnostics", operation="clear"),
                                             answer("finish", summary="done")]
        session = Mock()
        session.read.return_value = {"events": []}
        session.clear.return_value = {"cleared": 1}
        with patch("pavdesk_modules.browser.load_browser_adapter", return_value=session) as connect:
            agent = Agent(model, loop=TaskLoop(), assembly=factory(), policy=AllowTools("browser_diagnostics", "finish"))
            self.assertEqual(agent.chat("test"), "done")
            history = agent.read_history()
            agent.close()
            connect.assert_called_once()
            session.close.assert_called_once()
            session.clear.assert_called_once()
            self.assertEqual(history[1]["result"]["value"], {"cleared": 1})

    def test_external_adapter(self):
        module = self.root / "adapter.py"
        module.write_text("""class Adapter:
    def describe(self): return {'capabilities': ['console', 'evaluate']}
    def read(self, **kw): return {'events': []}
    def clear(self): return {}
    def evaluate(self, **kw): return {'value': 42}
    def close(self): pass
def create_adapter(settings): return Adapter()
""")
        self.file.write_text(json.dumps(dict(adapter="module", path="adapter.py")))
        config = BrowserConfig(self.file)
        session = load_browser_adapter(config)
        self.assertNotIn("evaluate", session.describe()["capabilities"])
        self.assertFalse(session.evaluate(expression="test")["execution_may_have_occurred"])
        session.close()
        module.write_text("raise AssertionError()")
        with self.assertRaises(AgentError):
            load_browser_adapter(config)

    def test_storage_binding(self):
        self.config()
        store = self.root / "chats"
        def manager(path):
            return Conversations(Mock(), storage=store, configurator=Configurator(defaults(), browser_config=path))
        with manager(self.file) as chats:
            key = chats.create(profile=profile("browser_diagnostics"))
        self.config(target_id="different")
        for path in (None, self.file):
            with manager(path) as chats:
                self.assertFalse(chats.snapshot(key)["busy"])
                with self.assertRaisesRegex(RuntimeError, "browser settings"):
                    chats.command(key, "chat", {"text": "test"})

    def test_event_limits_and_redaction(self):
        buffer = EventBuffer(2)
        for value in ("first", "second", "third"):
            buffer.add("console", text=value * 100)
        data = read_browser_diagnostics(buffer, dict(operation="read", since=0, limit=10, kinds=None), 850)
        self.assertEqual((data["cursor"], data["dropped"], data["has_more"]), (2, 1, True))
        self.assertEqual(buffer.read(since=2)["events"][0]["seq"], 3)
        self.assertEqual(buffer.clear(), {"cleared": 2, "cursor": 3})
        self.assertEqual(safe_url("https://user:pass@example.org/item?secret=q#private"), "https://example.org/item")
        self.assertNotIn("secret", safe_url("data:text/html,secret"))

    def test_no_fallback_to_another_target(self):
        for targets in ([], [{"id": "other", "type": "page"}],
                        [{"id": "selected", "type": "page"}] * 2,
                        [{"id": "selected", "type": "page", "webSocketDebuggerUrl": "ws://localhost:8888/tab"}]):
            opener = Mock()
            from io import BytesIO
            opener.open.return_value = BytesIO(json.dumps(targets).encode())
            with patch("urllib.request.build_opener", return_value=opener), self.assertRaises(ValueError):
                CdpDiagnosticsAdapter({"target_id": "selected"})

    @unittest.skipUnless(os.getenv("PAVDESK_TEST_CDP"), "requires loopback, websocket-client and Node ws")
    def test_local_protocol(self):
        with Conversations(Mock(), configurator=Configurator(defaults(), browser_config=self._fixture())) as chats:
            with create_server(chats, 0) as web:
                self.assertIn("#", web.launch_url)
            session = load_browser_adapter(chats.configurator.browser)
            try:
                events = session.read()["events"]
                self.assertEqual([e["kind"] for e in events], ["console", "exception", "request_failed", "http_error"])
                self.assertNotIn("secret", str(events))
                self.assertEqual(session.evaluate(expression="document.title")["value"], "Fixture")
                self.assertEqual(session.evaluate(expression="timeout", timeout_ms=10)["error"], "evaluation_timeout")
                self.assertEqual(session.clear()["cleared"], 4)
                self.assertEqual(session.read()["events"], [])
            finally:
                session.close()

    def _fixture(self):
        proc = subprocess.Popen(["node", str(Path(__file__).with_name("browser_fixture.js"))],
                                stdout=subprocess.PIPE, text=True)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.wait, timeout=5)
        self.addCleanup(proc.terminate)
        port = int(proc.stdout.readline())
        self.config(allow_evaluate=True, endpoint=f"http://127.0.0.1:{port}")
        return self.file
