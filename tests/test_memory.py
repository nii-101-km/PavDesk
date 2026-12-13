import json
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from pavdesk_config import ConfigError, Configurator, build_agent, defaults, preview, validate
from pavdesk_conversations import Conversations
from pavdesk_memory import MemoryStore, Conflict
from pavdesk_memory.budget import Budget, BudgetReached
from pavlusha_core.adapters import ChatProvider
from pavlusha_core.types import ProviderTurn


def response(content):
    return ProviderTurn(content, "", "stop", 100, 12)


def wait(chats, key):
    state = chats.snapshot(key)
    while state["busy"]:
        state = chats.snapshot(key, after=state["version"], revision=state["revision"])
    return state


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.addCleanup(self.store.close)
        self.scope = self.store.scope("global")

    def test_archive_inheritance_and_literal_search(self):
        s = self.scope
        parent = s.create("Раздел")["id"]
        child = s.create("Память", "Сведения 100%_!", parent_id=parent, links=[parent], sources=["turn:4"])["id"]
        other = s.create("Старое", parent_id=child)["id"]
        s.update(other, 1, archived=True)
        s.update(parent, 1, archived=True)
        self.assertEqual(s.browse(), [])
        self.assertEqual(s.browse(query="пАмЯтЬ"), [])
        self.assertEqual(s.browse(query="сведЕНИЯ 100%_", area="archive")[0]["id"], child)
        self.assertEqual(s.browse(query="%", area="all")[0]["id"], child)
        s.update(parent, 2, archived=False)
        self.assertEqual(s.browse(parent_id=parent)[0]["id"], child)
        self.assertFalse(s.browse(parent_id=child))
        self.assertEqual(s.read(child)["sources"], ["turn:4"])
        self.assertEqual(s.read(child)["links"], [parent])

    def test_cycles_and_cross_scope_references(self):
        s = self.scope
        a = s.create("a")["id"]
        b = s.create("b", parent_id=a)["id"]
        with self.assertRaises(ValueError):
            s.update(a, 1, parent_id=b)
        with self.assertRaises(ValueError):
            s.delete(a, 1)
        other = self.store.scope("meta")
        with self.assertRaises(KeyError):
            other.create("child", parent_id=a)
        with self.assertRaises(ValueError):
            other.create("linked", links=[a])
        self.assertEqual(other.browse(), [])
        self.assertEqual(s.read(a)["version"], 1)

    def test_version_conflicts_and_recovery(self):
        s = self.scope
        key = s.create("initial")["id"]
        s.update(key, 1, title="new")
        with self.assertRaises(Conflict):
            s.update(key, 1, title="lost")
        s.delete(key, 2)
        with self.assertRaises(KeyError):
            s.read(key)
        self.assertEqual(s.revert(key, 3, 1)["title"], "initial")
        self.assertEqual(s.read(key, 2)["title"], "new")
        self.assertEqual([v["version"] for v in s.versions(key)], [4, 3, 2, 1])

    def test_progress_and_memory_are_atomic_across_scopes(self):
        s = self.scope
        chat = self.store.scope("chat:test")
        with self.assertRaises(Conflict):
            with self.store.transaction():
                s.create("discard")
                chat.publish("discard", 0)
                chat.advance(0, 7)
                chat.advance(0, 9)
        self.assertEqual(chat.cursor(), 0)
        self.assertEqual(chat.core()["version"], 0)
        self.assertFalse(s.browse())
        with self.store.transaction():
            chat.publish("first", 0)
            chat.advance(0, 7)
        chat.publish("second", 1)
        self.assertEqual(chat.core(1)["content"], "first")
        self.assertEqual(chat.cursor(), 7)

    def test_memory_module_access(self):
        p = dict(defaults(), loop="task", modules={"memory": {}, "finish": {}},
                 allow=["memory_read", "memory_search", "finish"])
        self.assertEqual(len(preview(p)["tools"]), 4)
        private = self.store.scope("chat:private").create("private", "secret material")
        self.scope.create("Global fact")
        model = Mock()
        model.worker_completion.side_effect = [
            response(json.dumps(dict(action="memory_read", scope="conversation", id=private["id"]))),
            response('{"action":"memory_search","scope":"global","query":"fact"}'),
            response('{"action":"finish","summary":"ok"}')]
        agent = build_agent(p, backend=model, memory={"global": self.scope, "conversation": self.store.scope("chat:x")})
        self.addCleanup(agent.close)
        self.assertEqual(agent.chat("test"), "ok")
        calls = str(model.worker_completion.call_args_list)
        self.assertIn("entry unavailable", calls)
        self.assertIn("Global fact", calls)
        self.assertNotIn("secret material", calls)


class BudgetTests(unittest.TestCase):
    def test_profile_upgrade_and_invalid_settings(self):
        old = defaults()
        old.pop("budget")
        self.assertEqual(validate(old), defaults())
        for bad in (dict(turn_limit=True), dict(token_threshold=-1), dict(turn_threshold=3, turn_limit=3)):
            with self.assertRaises(ConfigError):
                validate(dict(defaults(), budget=dict(defaults()["budget"], **bad)))

    def test_independent_thresholds_and_missing_usage(self):
        a = Budget(turn_threshold=2, token_threshold=100, token_limit=110)
        b = Budget(turn_limit=5)
        a.record(0, dict(prompt_tokens=98, completion_tokens=2))
        self.assertTrue(a.status()["due"])
        self.assertFalse(a.status()["blocked"])
        a.record(0, {})
        self.assertTrue(a.status()["due"])
        self.assertIsNone(a.status()["tokens"])
        a.record(0, dict(prompt_tokens=98, completion_tokens=12))
        with self.assertRaises(BudgetReached):
            a.check(0)
        self.assertFalse(b.status()["due"])
        a.check(1)
        self.assertFalse(a.status()["due"])

    def test_tool_loop_pauses_before_next_generation(self):
        p = dict(defaults(), loop="task", modules={"count": {}, "finish": {}},
                 allow=["count", "finish"], budget=Budget(turn_limit=1).limits)
        model = Mock()
        model.worker_completion.side_effect = [response('{"action":"count","text":"hello"}'),
                                               response('{"action":"finish","summary":"done"}')]
        agent = build_agent(p, backend=model)
        self.addCleanup(agent.close)
        with self.assertRaises(BudgetReached):
            agent.chat("test")
        self.assertEqual(model.worker_completion.call_count, 1)
        self.assertEqual(len(agent.read_history()), 1)
        agent.reset_context()
        self.assertEqual(agent.chat("test"), "done")

    def test_restart_reset_and_deletion(self):
        p = dict(defaults(), budget=Budget(turn_limit=2, turn_threshold=1).limits)
        with TemporaryDirectory() as root:
            def open_chats():
                return Conversations(Mock(), storage=root, configurator=Configurator(defaults(), storage=root))
            with open_chats() as chats, patch.object(ChatProvider, "worker_completion", return_value=response("ok")):
                key = chats.create(profile=p)
                chats.memory.scope("chat:" + key).create("note")
                chats.memory.scope("global").create("keep")
                chats.command(key, "chat", {"text": "first"})
                self.assertTrue(wait(chats, key)["budget"]["due"])
                chats.command(key, "chat", {"text": "second"})
                self.assertTrue(wait(chats, key)["budget"]["blocked"])
            with open_chats() as chats:
                self.assertTrue(chats.snapshot(key)["budget"]["blocked"])
                with self.assertRaises(BudgetReached):
                    chats.command(key, "chat", {"text": "blocked"})
                chats.command(key, "reset")
                self.assertEqual(chats.snapshot(key)["budget"]["turns"], 0)
            with open_chats() as chats:
                self.assertEqual(len(chats.snapshot(key)["turns"]), 2)
                self.assertEqual(chats.snapshot(key)["budget"]["turns"], 0)
                scope = chats.memory.scope("chat:" + key)
                self.assertEqual(scope.browse()[0]["title"], "note")
                chats.delete(key)
                self.assertEqual(scope.browse(), [])
                self.assertEqual(chats.memory.scope("global").browse()[0]["title"], "keep")
