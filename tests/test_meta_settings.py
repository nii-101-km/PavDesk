import json
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pavdesk_conversations import Conversations
from pavdesk_meta.settings import defaults, provider, SettingsError
from pavlusha_core.adapters import ChatProvider
from pavlusha_core.types import AgentError


def model():
    return ChatProvider("http://127.0.0.1:8080/v1", "test", "", 60, 0.3, 500, backend="ninfer")


class MetaSettingsTests(unittest.TestCase):
    def test_restore_and_override(self):
        ordinary = model()
        with TemporaryDirectory() as path:
            with Conversations(ordinary, storage=path, meta_backend=ordinary) as app:
                self.assertNotIn("meta_settings", app.snapshot())
                settings = app.snapshot("meta")["meta_settings"]
                settings["chat"].update(effort="high", timeout=30, max_tokens=1234)
                settings["sleep"].update(effort="none", steps=2, characters=300)
                settings["budget"].update(turn_limit=5, token_limit=4000)
                app.configure_meta(settings)
                self.assertEqual(app.snapshot("meta")["budget"]["turn_limit"], 5)
                self.assertEqual(ordinary.max_tokens, 500)
                self.assertIsNone(ordinary.reasoning_effort)
            with Conversations(ordinary, storage=path, meta_backend=ordinary, meta_budget={"turn_limit": 0}) as app:
                settings["budget"]["turn_limit"] = 0
                self.assertEqual(app.snapshot("meta")["meta_settings"], settings)
                chat = app._entries["meta"].chat.agent.model
                self.assertEqual((chat.reasoning_effort, chat.timeout, chat.max_tokens), ("high", 30, 1234))

    def test_bad_values_do_not_apply(self):
        with Conversations(model(), meta_backend=model()) as app:
            for field, value in (("steps", True), ("characters", 0), ("timeout", -1),
                                 ("max_tokens", 0), ("effort", "other"), ("url", "remote")):
                settings = defaults()
                settings["sleep"][field] = value
                with self.assertRaises(SettingsError):
                    app.configure_meta(settings)
                self.assertEqual(app.snapshot("meta")["meta_settings"], defaults())

    @patch("urllib.request.urlopen")
    def test_wire_and_timeout(self, send):
        send.return_value.__enter__.return_value = [b'data: [DONE]']
        for effort in ("none", "low", "medium", "high", "default"):
            chat = provider(model(), dict(defaults()["chat"], effort=effort))
            chat.worker_completion([], on_delta=lambda *args: None)
            payload = json.loads(send.call_args.args[0].data)
            if effort == "default":
                self.assertNotIn("reasoning_effort", payload)
            else:
                self.assertEqual(payload["reasoning_effort"], effort)
            self.assertEqual(payload["max_tokens"], 2048)
        with patch("pavlusha_core.adapters._chat.monotonic", side_effect=[0, 121]):
            with self.assertRaisesRegex(AgentError, "timed out"):
                chat.worker_completion([], on_delta=lambda *args: None)
