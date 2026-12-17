import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from pavdesk_config import Configurator, defaults
from pavdesk_conversations import Conversations
from pavdesk_conversations.security import GROUPS, META_GROUPS, NETWORK_TOOLS, Security
from pavdesk_adapters import ChatProvider
from pavlusha_core.types import ProviderTurn


def backend():
    return Mock(base_url="http://127.0.0.1:8080/v1", model="test", backend_name="test")


def ask(app, key):
    app.command(key, "chat", {"text": "test"})
    with app._condition:
        assert app._condition.wait_for(lambda: not app.snapshot(key)["busy"], 4)
    return app.snapshot(key)["turns"][-1]


def reply(**action):
    return ProviderTurn(json.dumps(action), "", "stop", 20, 10)


def schema_tools(mock):
    schema = mock.call_args.kwargs["response_format"]["json_schema"]["schema"]
    return {item["properties"]["action"]["const"] for item in schema.get("anyOf", [schema])}


class SecurityTests(unittest.TestCase):
    def test_meta_network_filter_without_workspace(self):
        security = Security(None)
        original = security.settings
        security.save(dict(original, network=True), original)
        for tool in NETWORK_TOOLS:
            with self.subTest(tool=tool):
                self.assertFalse(security.meta(tool))
        current = security.settings
        security.save(dict(current, meta_network=True), current)
        self.assertTrue(security.meta("web_get"))
        self.assertFalse(security.meta("shell"))

    def test_existing_new_and_restored_profiles(self):
        profile = dict(defaults(), loop="task", modules={"finish": {}, "memory": {}},
                       allow=["memory_list", "finish"])
        with TemporaryDirectory() as root:
            config = Configurator(defaults(), storage=root)
            with Conversations(backend(), storage=root, configurator=config) as app:
                key = app.create(profile=profile)
                original = app.security_view()["settings"]
                restricted = dict(original, memory=False, workspace=False, browser=False)
                app.configure_security(restricted, original)
                self.assertTrue(all(not app.security.ordinary(t) for group in GROUPS.values() for t in group))
                for chat in [key, app.create(profile=profile)]:
                    with patch.object(ChatProvider, "worker_completion",
                                      return_value=reply(action="finish", summary="Done")) as generate:
                        self.assertEqual(ask(app, chat)["answer"], "Done")
                        self.assertEqual(schema_tools(generate), {"finish"})
            with Conversations(backend(), storage=root, configurator=config) as app:
                self.assertEqual(app.security_view()["settings"], restricted)
                self.assertEqual(app.profile(key), profile)
                with patch.object(ChatProvider, "worker_completion",
                                  return_value=reply(action="finish", summary="Done")) as generate:
                    ask(app, key)
                    self.assertEqual(schema_tools(generate), {"finish"})
                    app.configure_security(original, restricted)
                    ask(app, key)
                    self.assertIn("memory_list", schema_tools(generate))
                self.assertNotIn("memory_search", app.profile(key)["allow"])

    def test_meta_restrictions_reject_forged_action(self):
        meta = backend()
        with Conversations(backend(), meta_backend=meta) as app:
            initial = app.security_view()["settings"]
            app.configure_security(dict(initial, history=False, notes=False, publish=False), initial)
            meta.worker_completion.return_value = reply(action="memory_create", scope="global",
                                                        title="Denied", content="Test")
            self.assertEqual(ask(app, "meta")["status"], "error")
            self.assertFalse(app.memory.scope("global").browse())
            names = schema_tools(meta.worker_completion)
            self.assertTrue({"finish", "context_read", "memory_read"} <= names)
            self.assertTrue(names.isdisjoint(set.union(*META_GROUPS.values())))

    def test_validation_stale_write_and_storage_error(self):
        with TemporaryDirectory() as root, Conversations(backend(), storage=root) as app:
            original = app.security_view()["settings"]
            for invalid in [None, {}, dict(original, notes=1), dict(original, extra=True)]:
                with self.assertRaises(ValueError):
                    app.configure_security(invalid, original)
            updated = dict(original, notes=False)
            app.configure_security(updated, original)
            with self.assertRaises(RuntimeError):
                app.configure_security(original, original)
            with patch("pavdesk_conversations.security.os.replace", side_effect=OSError):
                with self.assertRaises(OSError):
                    app.configure_security(original, updated)
            self.assertEqual(app.security_view()["settings"], updated)
            self.assertEqual(json.loads((Path(root) / "security.json").read_text()), updated)

    def test_network_and_tool_grants_are_independent_without_workspace(self):
        meta = backend()
        profile = dict(defaults(), loop="task", modules={"finish": {}, "web_get": {}},
                       allow=["web_get", "finish"])
        with Conversations(backend(), meta_backend=meta, configurator=Configurator(defaults())) as app:
            key = app.create(profile=profile)
            original = app.security_view()["settings"]
            enabled = dict(original, meta_network=True)
            app.configure_security(enabled, original)
            meta.worker_completion.return_value = reply(action="finish", summary="Done")
            ask(app, "meta")
            self.assertNotIn("web_get", schema_tools(meta.worker_completion))
            settings = app.snapshot("meta")["meta_settings"]
            settings["tools"]["web_get"] = True
            app.configure_meta(settings)
            ask(app, "meta")
            self.assertIn("web_get", schema_tools(meta.worker_completion))
            with patch.object(ChatProvider, "worker_completion", return_value=meta.worker_completion.return_value) as gen:
                ask(app, key)
                self.assertNotIn("web_get", schema_tools(gen))
                app.configure_security(dict(original, network=True), enabled)
                ask(app, key)
                self.assertIn("web_get", schema_tools(gen))
            ask(app, "meta")
            self.assertNotIn("web_get", schema_tools(meta.worker_completion))

    def test_legacy_policy_and_device_validation(self):
        from pavdesk_modules.sandbox import Workspace
        from pavdesk_meta import settings
        with TemporaryDirectory() as root, TemporaryDirectory() as store:
            work = Workspace(root)
            path = Path(store)
            old = settings.defaults()
            del old["tools"]
            (path / "settings.json").write_text(json.dumps(old))
            self.assertFalse(any(settings.load(path, None)["tools"].values()))
            legacy = dict(mode="read", read_only=[], read_write=[], shell_network=True, gpu=False)
            data = dict.fromkeys(GROUPS.keys() | META_GROUPS.keys(), True)
            data["sandboxes"] = {work.identity: legacy}
            (path / "security.json").write_text(json.dumps(data))
            policy = Security(path, work)
            self.assertTrue(policy.ordinary("web_get"))
            self.assertFalse(policy.meta("web_get"))
            self.assertFalse(policy.meta("shell"))
            self.assertEqual(policy.meta_workspace.sandbox.mode, "selected")
            current = policy.settings
            with self.assertRaises(ValueError):
                policy.save(dict(current, meta_sandbox=dict(current["meta_sandbox"], devices=["/dev/kvm"])), current)
            updated = dict(current, sandbox=dict(current["sandbox"], programs=False),
                           meta_sandbox=dict(current["meta_sandbox"], programs=True))
            policy.save(updated, current)
            self.assertFalse(policy.ordinary("shell"))
            self.assertFalse(policy.ordinary("execute_program"))
            self.assertTrue(policy.meta("shell"))
            self.assertEqual(Security(path, Workspace(root)).settings, updated)
