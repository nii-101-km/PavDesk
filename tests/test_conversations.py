import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, patch

from pavdesk_conversations import Conversations
from pavdesk_storage.session import Session
from pavlusha_core.types import AgentError, ProviderTurn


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

    def test_loop_limit_is_distinct_from_provider_failure(self):
        with Conversations(self.model) as app:
            key = app.snapshot()["id"]
            app._entries[key].chat.agent.max_steps = 1
            app.command(key, "chat", {"text": "Test"})
            with app._condition:
                self.assertTrue(app._condition.wait_for(lambda: not app.snapshot(key)["busy"], 4))
            turn = app.snapshot(key)["turns"][-1]
            self.assertEqual(turn["status"], "incomplete")
            self.assertIn("step limit", turn["error"])
            self.model.worker_completion.assert_called_once()

    def test_legacy_messages_restore_across_reset(self):
        with Conversations(self.model, storage=self.root) as app:
            key = app.snapshot()["id"]
        legacy = Session(self.root / key / "pavdesk-v1", "pavdesk-conversation")
        legacy.complete(dict(turn_id=1, stop=False), [dict(role="user", content="archived")])
        legacy.reset("explicit")
        legacy.complete(dict(turn_id=2, stop=False), [dict(role="user", content="old"),
                                                     dict(role="assistant", content="answer")])
        with Conversations(self.model, storage=self.root) as app:
            turns = app.snapshot(key)["turns"]
            self.assertEqual([(t["epoch"], t["user"], t["answer"]) for t in turns],
                             [(0, "archived", ""), (1, "old", "answer")])
            self.send(app, key, "new")
            self.assertEqual([m["content"] for m in app.prompt(key)], ["old", "answer", "new"])
        with Conversations(self.model, storage=self.root) as app:
            self.assertEqual([t["user"] for t in app.snapshot(key)["turns"]], ["archived", "old", "new"])

    def test_missing_journal_only_allowed_before_first_turn(self):
        session = Session(self.root, "test")
        self.assertEqual(session.completed_turns(), [])
        session.complete(dict(turn_id=1, stop=False), [])
        (self.root / "events.jsonl").unlink()
        with self.assertRaises(AgentError):
            session.completed_turns()

    def test_bad_snapshot_isolated_until_repaired(self):
        with Conversations(self.model, storage=self.root) as app:
            broken = app.snapshot()["id"]
            self.send(app, broken, "preserved")
            good = app.create()
        path = self.root / broken / "pavdesk-v1" / "session.json"
        saved = path.read_bytes()
        for data in (b"[]", b"null", b"{", b"{}", b"123", b'"text"'):
            with self.subTest(data=data):
                path.write_bytes(data)
                with self.assertRaises(AgentError):
                    Session(path.parent, "pavdesk-conversation")
                with Conversations(self.model, storage=self.root) as app:
                    self.assertEqual(app.snapshot()["id"], good)
                    self.assertEqual(app.snapshot()["unavailable"], [broken])
                    self.send(app, good, "still works")
                self.assertEqual(path.read_bytes(), data)
        path.write_bytes(saved)
        with Conversations(self.model, storage=self.root) as app:
            self.assertEqual(app.snapshot()["unavailable"], [])
            self.assertEqual(app.snapshot(broken)["turns"][0]["user"], "preserved")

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
