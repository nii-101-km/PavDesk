import unittest
from threading import Event
from unittest.mock import Mock

from pavlusha_core import Agent
from pavlusha_core.model_backend import WorkerStreamInterrupted
from pavlusha_core.types import ProviderTurn
from pavdesk_conversations import Conversation


class WebTests(unittest.TestCase):
    def wait_done(self, app):
        with app.condition:
            self.assertTrue(app.condition.wait_for(lambda: app.cancel is None, 3))

    def test_worker_outlives_client_and_reset(self):
        backend = Mock(backend_name="test", model="model")
        def stream(messages, on_delta, should_cancel):
            on_delta("reasoning", "note")
            on_delta("content", "answer")
            return ProviderTurn("answer", "note", "stop", 10, 4, 2)
        backend.worker_completion.side_effect = stream
        app = Conversation(backend, mode="full")
        app.command("chat", {"text": "first"})
        self.wait_done(app)
        self.assertEqual(app.snapshot()["turns"][0]["reasoning"], "note")
        app.command("chat", {"text": "second"})
        self.wait_done(app)
        self.assertEqual(app.messages[1]["reasoning_content"], "note")
        self.assertEqual(app.snapshot()["turns"][1]["completion_tokens"], 4)
        original = app.agent
        before = original.export_state()
        app.command("mode", {"mode": "none"})
        self.assertIs(original, app.agent)
        self.assertEqual(before, app.agent.export_state())
        self.assertEqual(len(app.snapshot()["turns"]), 2)
        self.assertEqual(app.snapshot()["epoch"], 0)
        app.command("chat", {"text": "third"})
        self.wait_done(app)
        self.assertEqual(app.messages, [{"role": "user", "content": "third"}])
        app.command("mode", {"mode": "chat"})
        app.command("chat", {"text": "fourth"})
        self.wait_done(app)
        self.assertEqual(len(app.messages), 7)
        self.assertNotIn("reasoning_content", app.messages[1])
        previous = app.snapshot()["turns"]
        app.command("reset", {})
        self.assertEqual(app.snapshot()["turns"], previous)
        self.assertEqual(app.messages, [])
        self.assertEqual(app.mode, "chat")
        self.assertEqual(len(app.agent.read_history()), 4)
        app.command("mode", {"mode": "full"})
        app.command("chat", {"text": "fresh"})
        self.wait_done(app)
        self.assertEqual(app.messages, [{"role": "user", "content": "fresh"}])
        self.assertEqual(app.snapshot()["turns"][-1]["epoch"], 1)

    def test_stop_cannot_commit_late_reply(self):
        started, release = Event(), Event()
        backend = Mock(backend_name="test", model="model")
        def slow(messages, on_delta, should_cancel):
            on_delta("content", "partial")
            started.set()
            release.wait(3)
            return ProviderTurn("too late", "", "stop")
        backend.worker_completion.side_effect = slow
        app = Conversation(backend)
        app.command("chat", {"text": "first"})
        self.assertTrue(started.wait(3))
        self.assertEqual(app.snapshot()["turns"][0]["answer"], "partial")
        for cmd in ("reset", "chat", "mode"):
            with self.assertRaises(RuntimeError):
                app.command(cmd, {"text":"other"})
        app.command("stop", {})
        release.set()
        self.wait_done(app)
        self.assertEqual(app.snapshot()["turns"][0]["status"], "stopped")
        self.assertEqual(app.agent.state["history"], [])

    def test_cancel_before_request(self):
        backend = Mock()
        with self.assertRaises(WorkerStreamInterrupted):
            Agent(backend).chat("stop", should_cancel=lambda: True)
        backend.worker_completion.assert_not_called()

    def test_server_errors_are_redacted(self):
        backend = Mock(backend_name="test", model="model")
        backend.worker_completion.side_effect = RuntimeError("sensitive provider details")
        app = Conversation(backend)
        app.command("chat", {"text": "hello"})
        self.wait_done(app)
        self.assertNotIn("sensitive", app.snapshot()["turns"][0]["error"])
        self.assertEqual(app.agent.state["history"], [])
