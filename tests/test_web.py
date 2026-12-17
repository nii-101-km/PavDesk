import os
from pathlib import Path
import subprocess
import unittest
from threading import Event, Thread
from unittest.mock import Mock

from pavlusha_core import Agent
from pavlusha_core.model_backend import WorkerStreamInterrupted
from pavlusha_core.types import ProviderTurn
from pavdesk_conversations import Conversation


class WebTests(unittest.TestCase):
    @unittest.skipUnless(os.getenv("PAVDESK_TEST_WEBKIT"), "requires Xvfb, GTK 3 and WebKit2 4.1")
    def test_chat_drafts_in_webkit(self):
        from pavdesk_conversations import Conversations
        from pavdesk_web.server import create_server

        model = Mock(backend_name="test", model="model")
        model.worker_completion.return_value = ProviderTurn("reply", "", "stop")
        with Conversations(model) as app, create_server(app, 0) as server:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                subprocess.run(["xvfb-run", "-a", "/usr/bin/python3", "-I",
                                str(Path(__file__).with_name("webkit_chat.py")), server.launch_url],
                               timeout=45, check=True)
            finally:
                server.shutdown()
                thread.join()
        self.assertEqual([call.args[0][-1]["content"] for call in model.worker_completion.call_args_list],
                         ["draft A", "следующее"])

    def test_continuation_keeps_native_reasoning_in_full_mode(self):
        model = Mock(backend_name="test", model="model", supports_reasoning_continuation=True)
        model.worker_completion.side_effect = [ProviderTurn("first ", "draft", "length"),
                                               ProviderTurn("second", "checked", "stop"),
                                               ProviderTurn("next", "", "stop")]
        app = Conversation(model, mode="full")
        app.command("chat", {"text": "question"})
        self.wait_done(app)
        turn = app.snapshot()["turns"][0]
        self.assertTrue(turn["continued"])
        self.assertEqual(turn["answer"], "first second")
        self.assertEqual(app.messages[-2], {"role": "assistant", "content": "first ", "reasoning_content": "draft"})
        self.assertEqual(len(app.agent.read_history()), 1)
        app.command("chat", {"text": "later"})
        self.wait_done(app)
        self.assertEqual(app.messages[1]["reasoning_content"], "draft\nchecked")
        self.assertEqual(len(app.messages), 3)

    def test_continuation_is_bounded_and_stoppable(self):
        model = Mock(backend_name="test", model="model", supports_reasoning_continuation=True)
        model.worker_completion.return_value = ProviderTurn("", "draft", "length")
        app = Conversation(model)
        app.command("chat", {"text": "question"})
        self.wait_done(app)
        self.assertEqual(model.worker_completion.call_count, 2)
        self.assertIn("Output token limit", app.snapshot()["turns"][0]["error"])
        self.assertEqual(app.agent.read_history(), [])
        stop = Event()
        with self.assertRaises(WorkerStreamInterrupted):
            app.agent.chat("again", should_cancel=stop.is_set,
                           on_event=lambda kind, data: stop.set() if kind == "continuation" else None)
        self.assertEqual(model.worker_completion.call_count, 3)
        self.assertEqual(app.agent.read_history(), [])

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
