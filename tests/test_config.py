from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from pavdesk_config import ConfigError, Configurator, build_agent, defaults, preview, validate
from pavdesk_conversations import Conversations
from pavdesk_adapters import ChatProvider
from pavlusha_core.types import AgentError, ProviderTurn


def task():
    return dict(defaults(model="counter"), loop="task", context="full", system="Be precise.",
                modules={"guidance": {"instructions": "Explain."}, "count": {}, "finish": {}},
                allow=["count", "finish"], temperature=0.1, max_tokens=1024)


def answer(text):
    return ProviderTurn(text, "reason", "stop", 12, 4, 2)


COUNT = answer('{"action":"count","text":"abc"}')
DONE = answer('{"action":"finish","summary":"Three"}')


class ProfileTests(unittest.TestCase):
    def test_preview_uses_real_prompt_without_touching_server(self):
        with patch("urllib.request.urlopen", side_effect=AssertionError):
            result = preview(task())
            self.assertEqual(preview(defaults())["tools"], [])
        backend = Mock()
        backend.worker_completion.side_effect = [COUNT, DONE]
        self.assertEqual(build_agent(task(), backend=backend).chat("count"), "Three")
        actual = backend.worker_completion.call_args_list[0]
        self.assertEqual(actual.args[0][0]["content"], result["system"])
        self.assertEqual(result["characters"], len(result["system"]))
        self.assertIn("Explain.", result["system"])
        self.assertEqual(actual.kwargs["response_format"]["json_schema"]["schema"], result["schema"])
        self.assertEqual([t["name"] for t in result["tools"]], ["count", "finish"])

    def test_policy_is_enforced(self):
        profile = dict(task(), allow=["finish"])
        backend = Mock()
        backend.worker_completion.return_value = COUNT
        self.assertFalse(preview(profile)["tools"][0]["allowed"])
        with self.assertRaisesRegex(AgentError, "not permitted"):
            build_agent(profile, backend=backend).chat("test")

    def test_validation(self):
        for changes in ({"backend": "other"}, {"url": "http://secret@localhost/v1"},
                        {"url": "http://localhost/v1?key=test"}, {"url": "file:///v1"},
                        {"max_tokens": True}, {"temperature": float("nan")}, {"temperature": 3},
                        {"api_key": "test"}, {"loop": "task"}, {"modules": {"finish": {}}},
                        {"modules": {"os:system": {}}}, {"modules": {"guidance": {"instructions": ""}}},
                        {"allow": ["count"]}, {"modules": {"guidance": {"factory": "os:system"}}}):
            with self.subTest(changes=changes), self.assertRaises(ConfigError):
                validate(dict(defaults(), **changes))

    def test_templates_private_and_detached(self):
        with TemporaryDirectory() as root:
            config = Configurator(defaults(), api_key="private-value", storage=root)
            config.templates.save("alpha", task())
            with self.assertRaises(ConfigError):
                config.templates.save("alpha", defaults())
            items = config.templates.list()
            items["alpha"]["allow"].clear()
            self.assertEqual(config.templates.list()["alpha"], task())
            loaded = Configurator(defaults(), storage=root)
            self.assertEqual(loaded.templates.list()["alpha"], task())
            loaded.templates.save("alpha", defaults(), replace=True)
            self.assertNotIn("private-value", (Path(root) / "templates.json").read_text())
            self.assertEqual(Configurator(defaults(), storage=root).templates.list()["alpha"], defaults())
            loaded.templates.delete("alpha")
            self.assertFalse(Configurator(defaults(), storage=root).templates.list())

    def test_credentials_bound_to_launch_url(self):
        config = Configurator(defaults(), api_key="private-value")
        self.assertEqual(config.build(task()).model.api_key, "private-value")
        other = dict(task(), url="http://localhost:9000/v1", backend="chat-completions")
        model = config.build(other).model
        self.assertEqual((model.api_key, model.backend_name, model.temperature, model.max_tokens),
                         ("", "chat-completions", 0.1, 1024))
        with self.assertRaises(ConfigError):
            config.build(dict(task(), url="https://other.invalid/v1"))

    def test_unlimited_steps_follow_server_settings_on_restart(self):
        with TemporaryDirectory() as root:
            config = Configurator(defaults(), storage=root)
            with Conversations(Mock(), storage=root, configurator=config, unlimited_steps=True) as chats:
                key = chats.create(profile=task())
                self.assertIsNone(chats._entry(key).chat.agent.max_steps)
            with Conversations(Mock(), storage=root, configurator=config) as chats:
                self.assertEqual(chats._entry(key).chat.agent.max_steps, 32)
            with Conversations(Mock(), storage=root, configurator=config, unlimited_steps=True) as chats:
                self.assertIsNone(chats._entry(key).chat.agent.max_steps)

    def test_task_and_profile_survive_template_update_and_restart(self):
        with TemporaryDirectory() as root:
            config = Configurator(defaults(), storage=root)
            config.templates.save("test", task())
            with Conversations(Mock(), storage=root, configurator=config) as chats:
                key = chats.create(profile=config.templates.list()["test"])
                config.templates.save("test", defaults(), replace=True)
                with patch.object(ChatProvider, "worker_completion", side_effect=[COUNT, DONE]):
                    chats.command(key, "chat", {"text": "count"})
                    state = chats.snapshot(key)
                    while state["busy"]:
                        state = chats.snapshot(key, after=state["version"], revision=state["revision"])
                self.assertEqual(state["turns"][0]["answer"], "Three")
                chats.command(key, "mode", {"mode": "none"})
                chats.command(key, "reset")
            with Conversations(Mock(), storage=root, configurator=Configurator(defaults(), storage=root)) as chats:
                self.assertEqual(chats.profile(key), dict(task(), context="none"))
                state = chats.snapshot(key)
                self.assertEqual((state["loop"], state["model"], state["epoch"]), ("task", "counter", 1))
                self.assertEqual(len(state["turns"]), 1)
                self.assertEqual(state["turns"][0]["answer"], "Three")
                self.assertEqual(state["turns"][0]["user"], "count")
                self.assertEqual(state["turns"][0]["completion_tokens"], 4)
                self.assertEqual(state["turns"][0]["reasoning"], "reasonreason")

    def test_changed_remote_launch_preserves_history_without_contacting_old_server(self):
        with TemporaryDirectory() as root:
            initial = defaults(url="https://first.invalid/v1")
            config = Configurator(initial, storage=root)
            config.templates.save("old", initial)
            with Conversations(Mock(), storage=root, configurator=config) as chats:
                key = chats.create(profile=initial)
            other = Configurator(defaults(), storage=root)
            with Conversations(Mock(), storage=root, configurator=other) as chats:
                self.assertEqual(chats.profile(key), initial)
                self.assertEqual(other.templates.list()["old"], initial)
                with self.assertRaisesRegex(RuntimeError, "original server"):
                    chats.command(key, "chat", {"text": "test"})
