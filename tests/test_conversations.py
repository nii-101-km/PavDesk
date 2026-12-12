import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from pavdesk_conversations import Conversations
from pavlusha_core.types import ProviderTurn


class ConversationTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.model = Mock(backend_name="test", model="model")
        self.model.worker_completion.return_value = ProviderTurn("ok", "thought", "stop", 12, 4, 2)

    def send(self, app, key, text):
        app.command(key, "chat", {"text": text})
        state = app.snapshot(key)
        while state["busy"]:
            state = app.snapshot(key, after=state["version"], revision=state["revision"])
        self.assertEqual(state["turns"][-1]["status"], "complete")

    def test_isolation_and_restart(self):
        with Conversations(self.model, storage=self.root) as app:
            first = app.list()[0]["id"]
            self.send(app, first, "old")
            app.command(first, "reset")
            app.command(first, "mode", {"mode": "full"})
            self.send(app, first, "recent")
            second = app.create()
            app.rename(second, "Переписка")
            app.command(second, "mode", {"mode": "none"})
            self.send(app, second, "separate")
        with Conversations(self.model, storage=self.root) as app:
            self.assertEqual(app.list()[0]["title"], "Переписка")
            self.assertEqual(app.snapshot(second)["mode"], "none")
            self.assertEqual(app.snapshot(first)["mode"], "full")
            turns = app.snapshot(first)["turns"]
            self.assertEqual([t["epoch"] for t in turns], [0, 1])
            self.assertEqual(turns[-1]["completion_tokens"], 4)
            self.send(app, first, "follow up")
            self.assertEqual([m["content"] for m in app.prompt(first)], ["recent", "ok", "follow up"])
            self.assertEqual(app.prompt(first)[1]["reasoning_content"], "thought")
            self.send(app, second, "again")
            self.assertEqual(app.prompt(second), [{"role": "user", "content": "again"}])

    def test_delete_stale_selection_and_last_chat(self):
        with Conversations(self.model, storage=self.root) as app:
            first = app.snapshot()["id"]
            second = app.create("../title")
            self.send(app, second, "private")
            app.delete(second)
            self.assertFalse((self.root / second).exists())
            self.assertEqual(app.snapshot(second, known=1, epoch=0)["id"], first)
            with self.assertRaises(RuntimeError):
                app.command(second, "chat", {"text": "wrong"})
            self.assertEqual(app.snapshot(first)["turns"], [])
            app.delete(first)
            new = app.snapshot()["id"]
            self.assertNotIn(new, (first, second))
        with Conversations(self.model, storage=self.root) as app:
            self.assertEqual([e["id"] for e in app.list()], [new])

    def test_active_chat_does_not_block_another(self):
        started, release = Event(), Event()

        def respond(messages, **kwargs):
            if messages[-1]["content"] == "slow":
                started.set()
                release.wait(3)
            return ProviderTurn("ok", "", "stop")

        self.model.worker_completion.side_effect = respond
        with Conversations(self.model, storage=self.root) as app:
            key = app.snapshot()["id"]
            app.command(key, "chat", {"text": "slow"})
            self.assertTrue(started.wait(3))
            with self.assertRaises(RuntimeError):
                app.delete(key)
            self.send(app, app.create(), "other")
            app.command(key, "stop")
            release.set()
        with Conversations(self.model, storage=self.root) as app:
            self.assertEqual(app.snapshot(key)["turns"], [])

    def test_directory_lock_and_metadata_failure(self):
        with Conversations(self.model, storage=self.root) as app:
            with self.assertRaises(RuntimeError):
                Conversations(self.model, storage=self.root)
            key = app.snapshot()["id"]
            for title in ("  ", "x" * 101, 42):
                with self.assertRaises(ValueError):
                    app.rename(key, title)
            with patch.object(Path, "replace", side_effect=OSError):
                with self.assertRaises(OSError):
                    app.command(key, "mode", {"mode": "none"})
            self.assertEqual(app.snapshot(key)["mode"], "chat")
            meta = json.loads((self.root / key / "conversation.json").read_text())
            self.assertEqual(meta["mode"], "chat")
