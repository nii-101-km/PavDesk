import json
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from pavdesk_config import CATALOG, ConfigError, Configurator, defaults, preview, validate
from pavdesk_conversations import Conversations
from pavdesk_memory import MemoryStore
from pavdesk_meta import MaintenanceTools
from pavlusha_core.adapters import ChatProvider
from pavlusha_core.tools import InvocationContext, TurnView
from pavlusha_core.types import ProviderTurn


def backend():
    return Mock(base_url="http://127.0.0.1:8080/v1", model="test", backend_name="test")


def answer(content):
    return ProviderTurn(content, "", "stop", 20, 10)


def action(name, **args):
    return answer(json.dumps(dict(action=name, **args)))


def ask(app, key, text="test"):
    app.command(key, "chat", {"text": text})
    state = app.snapshot(key)
    while state["busy"]:
        state = app.snapshot(key, after=state["version"], revision=state["revision"])
    return state["turns"][-1]


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.addCleanup(self.store.close)
        self.admin = MaintenanceTools(self.store, core_limit=8)
        self.view = TurnView(self.admin.tools)

    def call(self, kind, scope="global", **kwargs):
        return self.view.invoke(dict(action=kind, scope=scope, **kwargs), InvocationContext("s", 1, 0, {})).result

    def test_edit_lifecycle(self):
        parent = self.call("memory_create", title="Parent")["id"]
        key = self.call("memory_create", title="A", sources=["turn:1"])["id"]
        self.call("memory_update", id=key, expected=1, title="B", content="changed")
        self.assertIn("error", self.call("memory_archive", id=key, expected=1))
        self.call("memory_move", id=key, expected=2, parent_id=parent)
        self.call("memory_link", id=key, expected=3, links=[parent])
        self.assertIn("error", self.call("memory_move", id=parent, expected=1, parent_id=key))
        self.call("memory_archive", id=key, expected=4)
        self.assertTrue(self.call("memory_read", id=key)["archived"])
        self.call("memory_restore", id=key, expected=5)
        self.assertEqual(self.call("memory_read", id=key)["links"], [parent])
        self.call("memory_delete", id=key, expected=6)
        self.assertIn("error", self.call("memory_read", id=key))
        self.assertEqual(len(self.call("memory_versions", id=key)["versions"]), 7)
        self.call("memory_revert", id=key, expected=7, version=1)
        self.assertEqual(self.call("memory_read", id=key)["title"], "A")
        self.assertEqual(self.call("memory_read", id=key, version=2)["title"], "B")
        self.assertIn("error", self.call("memory_read", scope="meta", id=key))

    def test_drafts_checks_and_conflict(self):
        large = self.call("context_prepare", expected=0, content="Память")
        self.assertFalse(large["valid"])
        self.assertFalse(self.call("context_commit", draft=large["draft"])["valid"])
        draft = self.call("context_prepare", expected=0, content="Notes")["draft"]
        self.assertIn("error", self.call("context_commit", scope="meta", draft=draft))
        self.assertTrue(self.call("context_validate", draft=draft)["valid"])
        self.store.scope("global").publish("Other", 0)
        self.assertFalse(self.call("context_commit", draft=draft)["valid"])
        self.assertEqual(self.call("context_read")["content"], "Other")
        self.assertEqual(self.call("context_read", version=0)["content"], "")

    def test_no_web_profile_write_grant(self):
        self.assertNotIn("maintenance", CATALOG)
        p = dict(defaults(), loop="task", modules={"memory": {}, "finish": {}}, allow=["finish"])
        self.assertEqual({t["name"] for t in preview(p)["tools"]},
                         {"memory_read", "memory_search", "memory_list", "finish"})
        with self.assertRaises(ConfigError):
            validate(dict(p, allow=["finish", "memory_create"]))


class MetaConversationTests(unittest.TestCase):
    def test_persistent_core_versions_and_trace(self):
        ordinary, meta = backend(), backend()
        ordinary.worker_completion.return_value = answer("ok")
        def generate(messages, **kwargs):
            last = messages[-1]["content"]
            if last == "publish":
                return action("context_prepare", scope="global", content="New shared note", expected=0)
            result = json.loads(last.removeprefix("RESULT:\n"))
            if "draft" in result:
                return action("context_commit", scope="global", draft=result["draft"])
            return action("finish", summary="Published")

        meta.worker_completion.side_effect = generate
        with TemporaryDirectory() as root:
            with Conversations(ordinary, storage=root, meta_backend=meta) as app:
                old = app.snapshot()["id"]
                self.assertEqual(app.list()[0]["id"], "meta")
                turn = ask(app, "meta", "publish")
                self.assertEqual(turn["answer"], "Published", turn)
                self.assertEqual(turn["operations"][1]["result"]["published"], 1)
                self.assertNotIn("New shared note", str(app.prompt(old)))
                new = app.create()
                ask(app, new)
                first = app.prompt(new)[0]
                self.assertEqual(first["role"], "user")
                self.assertEqual(first["content"].splitlines()[-1], "New shared note")
                ask(app, old)
                self.assertNotIn("New shared note", str(app.prompt(old)))
                app.memory.scope("chat:" + old).publish("Only old chat", 0)
                app.memory.scope("meta").publish("Meta private", 0)
                app.command("meta", "reset")
                for call in (lambda: app.delete("meta"), lambda: app.rename("meta", "Other"),
                             lambda: app.command("meta", "mode", {"mode": "none"})):
                    with self.assertRaises(RuntimeError):
                        call()
            with Conversations(ordinary, storage=root, meta_backend=meta) as app:
                self.assertEqual(app.snapshot("meta")["turns"][0]["operations"], turn["operations"])
                ask(app, old)
                self.assertNotIn("New shared note", str(app.prompt(old)))
                app.command(old, "reset")
                ask(app, old)
                self.assertIn("Only old chat", str(app.prompt(old)))
                self.assertIn("New shared note", str(app.prompt(old)))
                self.assertNotIn("Meta private", str(app.prompt(old)))
                meta.worker_completion.side_effect = [action("finish", summary="OK")]
                ask(app, "meta")
                self.assertIn("Meta private", str(app.prompt("meta")))
                self.assertNotIn("Only old chat", str(app.prompt("meta")))
                self.assertEqual(len(app.snapshot(old)["turns"]), 3)

    def test_private_history_and_deleted_target(self):
        ordinary, meta = backend(), backend()
        ordinary.worker_completion.return_value = answer("Archive me")
        with Conversations(ordinary, meta_backend=meta) as app:
            key = app.create("Project")
            target = "chat:" + key
            ask(app, key)
            meta.worker_completion.side_effect = [
                action("history_list"), action("history_search", scope=target, query="ARCHIVE"),
                action("memory_create", scope=target, title="New note"), action("finish", summary="done"),
                action("memory_create", scope=target, title="Invalid"), action("finish", summary="gone")]
            operations = ask(app, "meta")["operations"]
            self.assertIn(target, str(operations[0]))
            self.assertIn("Archive me", operations[1]["result"]["text"])
            self.assertEqual(len(app.memory.scope(target).browse()), 1)
            app.delete(key)
            self.assertIn("error", ask(app, "meta")["operations"][0]["result"])
            self.assertEqual(app.memory.scope(target).browse(), [])

    def test_profile_and_remote_boundaries(self):
        remote = backend()
        remote.base_url = "https://example.invalid/v1"
        with self.assertRaises(ValueError):
            Conversations(backend(), meta_backend=remote)
        p = defaults(url=remote.base_url)
        with Conversations(remote, configurator=Configurator(p)) as app:
            app.memory.scope("global").publish("Private info", 0)
            with patch.object(ChatProvider, "worker_completion", return_value=answer("ok")):
                for profile in (p, defaults()):
                    key = app.create(profile=profile)
                    ask(app, key)
                    self.assertEqual("Private info" in str(app.prompt(key)), profile != p)

    def test_independent_system_budget(self):
        ordinary, meta = backend(), backend()
        ordinary.worker_completion.return_value = answer("ok")
        meta.worker_completion.return_value = action("finish", summary="done")
        with Conversations(ordinary, meta_backend=meta, meta_budget={"turn_limit": 1}) as app:
            self.assertEqual(ask(app, "meta")["answer"], "done")
            current = app.snapshot("meta", current_only=True)
            self.assertEqual(current["epoch"], 1)
            self.assertEqual(current["turns"], [])
            self.assertEqual(app.meta_view(dict(view="archive"))["items"][0]["answer"], "done")
            self.assertEqual(app.snapshot()["epoch"], 0)
            self.assertEqual(ask(app, app.snapshot()["id"])["answer"], "ok")
            app.command("meta", "reset")
            self.assertFalse(app.snapshot("meta")["budget"]["blocked"])

    def test_activity_archive_restart_and_model_access(self):
        ordinary, meta = backend(), backend()
        meta.worker_completion.side_effect = [
            action("memory_create", scope="global", title="Trip"), action("finish", summary="Saved"),
            action("activity_read"), action("finish", summary="Read the log")]
        with TemporaryDirectory() as path:
            with Conversations(ordinary, storage=path, meta_backend=meta) as app:
                ask(app, "meta", "Create the trip note")
                self.assertEqual(app.meta_view(dict(view="archive"))["items"], [])
                app.command("meta", "reset")
            with Conversations(ordinary, storage=path, meta_backend=meta) as app:
                self.assertFalse(app.snapshot("meta", current_only=True)["turns"])
                self.assertEqual(app.meta_view(dict(view="archive"))["items"][0]["answer"], "Saved")
                turn = ask(app, "meta", "What did you do?")
                rows = turn["operations"][0]["result"]["items"]
                self.assertEqual([r["kind"] for r in rows], ["context_reset", "memory_create"])
                self.assertEqual(rows[1]["details"]["title"], "Trip")
                self.assertNotIn("Create the trip note", str(app.prompt("meta")))
                self.assertEqual(len(app.snapshot("meta", current_only=True)["turns"]), 1)

    def test_scope_and_log_pages(self):
        with Conversations(backend(), meta_backend=backend()) as app:
            key = app.snapshot()["id"]
            scope = "chat:" + key
            target = app.memory.scope(scope)
            root = target.create("Parent")
            target.update(root["id"], 1, archived=True)
            for i in range(18):
                target.create(str(i), "Nested", parent_id=root["id"])
                app.activity.record("memory_create", scope, title=str(i))
            data = app.meta_view(dict(view="memory", scope=scope, parent=root["id"]))
            self.assertTrue(data["more"])
            self.assertTrue(all(r["archived"] for r in data["items"]))
            found = app.meta_view(dict(view="memory", scope=scope, query="nested", offset=data["size"]))
            self.assertEqual(len(found["items"]), 3)
            self.assertFalse(app.meta_view(dict(view="memory", scope="meta"))["items"])
            page = app.meta_view(dict(view="log"))
            app.activity.record("sleep_error", scope, error="Test")
            older = app.meta_view(dict(view="log", before=page["before"]))
            self.assertEqual(len(page["items"] + older["items"]), 18)
            app.delete(key)
            self.assertFalse(app.meta_view(dict(view="log"))["items"])
            with self.assertRaises(ValueError):
                app.meta_view(dict(view="memory", scope=scope))

    def test_actual_overflow_only_resets_meta(self):
        from pavlusha_core.model_backend import ProviderContextOverflow
        meta = backend()
        meta.worker_completion.side_effect = [action("finish", summary="Hi"), ProviderContextOverflow("full")]
        with Conversations(backend(), meta_backend=meta) as app:
            ask(app, "meta")
            ask(app, "meta")
            self.assertEqual(app.snapshot("meta", current_only=True)["turns"], [])
            self.assertEqual(app.snapshot()["epoch"], 0)
            self.assertEqual(app.meta_view(dict(view="log"))["items"][1]["kind"], "chat_error")
