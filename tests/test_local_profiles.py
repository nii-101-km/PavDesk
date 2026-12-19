from pathlib import Path
from unittest import TestCase

from pavdesk_config import Configurator, defaults, preview


class LocalProfileTests(TestCase):
    def test_examples_select_adapters_and_tools(self):
        directory = Path(__file__).resolve().parents[1] / "examples" / "local-models"
        templates = Configurator(defaults(), storage=directory).templates.list()
        expected = {"glimmer": "chat-completions", "nano": "ninfer", "qwen4-35b-a3b": "ninfer"}
        self.assertEqual(len(templates), 6)
        self.assertEqual({(p["model"], p["loop"]) for p in templates.values()},
                         {(model, loop) for model in expected for loop in ("chat", "task")})
        for name, profile in templates.items():
            with self.subTest(template=name):
                self.assertEqual(profile["backend"], expected[profile["model"]])
                self.assertTrue(profile["url"].startswith("http://127.0.0.1:"))
                tools = {t["name"] for t in preview(profile)["tools"] if t["allowed"]}
                self.assertEqual(tools, set(profile["allow"]))
                if profile["loop"] == "task":
                    self.assertTrue({"read_file", "shell", "ods_create", "finish"} <= tools)
                else:
                    self.assertFalse(tools)
