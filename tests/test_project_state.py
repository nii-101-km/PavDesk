import json
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from pavdesk_config import ConfigError, Configurator, build_agent, defaults, validate
from pavdesk_conversations import Conversations
from pavlusha_core.adapters import ChatProvider
from pavlusha_core.types import AgentError, ProviderTurn


def profile():
    return dict(defaults(), loop="task", modules={"project_state": {"review_every": 1},
                                                 "interactive": {}, "count": {}},
                allow=["project_init", "project_update", "project_review_complete", "finish", "count", "ask_user"])


def response(action, **kw):
    return ProviderTurn(json.dumps(dict(action=action, **kw)), "", "stop")


INIT = response("project_init", work=[dict(objective="Write", status="ACTIVE"), dict(objective="Verify")])
COUNT = response("count", text="abc")
CHANGE = [dict(op="update_work", id="W001", status="DONE", evidence=["ok"]),
          dict(op="update_work", id="W002", status="ACTIVE")]
REVIEW = response("project_review_complete", handoff="Verify the draft", changes=CHANGE)
ASK = response("ask_user", question="Publish?")
UPDATE = response("project_update", changes=[dict(op="update_work", id="W002", status="DONE")])
FINISH = response("finish", summary="Published")


def send(chats, key, text, responses):
    with patch.object(ChatProvider, "worker_completion", side_effect=responses) as model:
        chats.command(key, "chat", {"text": text})
        state = chats.snapshot(key)
        while state["busy"]:
            state = chats.snapshot(key, after=state["version"], revision=state["revision"])
        if state["turns"][-1].get("error"):
            raise AssertionError(state["turns"][-1])
        return state, model.call_args_list


class ProjectTests(unittest.TestCase):
    def test_validation(self):
        p = profile()
        for change in (dict(context="none"), dict(modules=dict(p["modules"], finish={})),
                       dict(allow=p["allow"][:2] + p["allow"][3:])):
            with self.assertRaises(ConfigError):
                validate(dict(p, **change))
        p["modules"]["project_state"]["review_every"] = 0
        p["allow"].remove("project_review_complete")
        validate(p)

    def test_gates_and_atomic_update(self):
        backend = Mock()
        invalid = response("project_update", changes=CHANGE + [dict(op="update_work", id="W999", status="DONE")])
        backend.worker_completion.side_effect = [INIT, invalid, FINISH, COUNT, REVIEW, ASK]
        agent = build_agent(profile(), backend=backend)
        self.assertEqual(agent.chat("start"), "Publish?")
        rows = agent.export_state()["history"]
        self.assertEqual(rows[1]["result"]["value"]["error"], "project_state_rejected")
        self.assertEqual(rows[2]["result"]["value"]["work_ids"], ["W001", "W002"])
        calls = backend.worker_completion.call_args_list
        for index, name in [(0, "project_init"), (4, "project_review_complete")]:
            schema = json.dumps(calls[index].kwargs["response_format"])
            self.assertIn(name, schema)
            self.assertNotIn('"finish"', schema)
            self.assertNotIn('"count"', schema)

    def test_interrupted_review_is_still_required(self):
        backend = Mock()
        backend.worker_completion.side_effect = [INIT, COUNT, TimeoutError()]
        agent = build_agent(profile(), backend=backend)
        with self.assertRaises(TimeoutError):
            agent.chat("start")
        snapshot = agent.export_state()
        restored = build_agent(profile(), backend=backend)
        restored.import_state(snapshot)
        backend.worker_completion.side_effect = [REVIEW, ASK]
        self.assertEqual(restored.chat("continue"), "Publish?")
        schema = json.dumps(backend.worker_completion.call_args_list[-2].kwargs["response_format"])
        self.assertIn("project_review_complete", schema)
        self.assertNotIn('"count"', schema)
        snapshot["history"][0]["result"]["value"]["project_state"]["last_review_operation"] = 10
        with self.assertRaises(AgentError):
            build_agent(profile(), backend=backend).import_state(snapshot)

    def test_resume_and_reset(self):
        with TemporaryDirectory() as root:
            def manager():
                return Conversations(Mock(), storage=root, configurator=Configurator(defaults(), storage=root))
            with manager() as chats:
                key = chats.create(profile=profile())
                state, _ = send(chats, key, "original prompt", [INIT, COUNT, REVIEW, ASK])
                self.assertTrue(state["waiting"])
                self.assertEqual(state["project"]["work"][1]["status"], "ACTIVE")
                with self.assertRaises(RuntimeError):
                    chats.command(key, "mode", {"mode": "none"})
                other = chats.create(profile=profile())
                self.assertIsNone(chats.snapshot(other)["project"])
            with manager() as chats:
                saved = chats.snapshot(key)
                self.assertTrue(saved["waiting"])
                self.assertEqual(saved["turns"][-1]["answer"], "Publish?")
                self.assertEqual(saved["project"], state["project"])
                result, calls = send(chats, key, "yes", [UPDATE, FINISH])
                self.assertEqual(len(calls), 2)
                self.assertIn("Publish?", str(calls[0].args[0]))
                self.assertFalse(result["waiting"])
                self.assertEqual(result["turns"][-1]["answer"], "Published")
                chats.command(key, "reset")
            with manager() as chats:
                state, calls = send(chats, key, "report", [FINISH])
                prompt = str(calls[0].args[0])
                self.assertIn("Verify the draft", prompt)
                self.assertIn("W002", prompt)
                self.assertNotIn("original prompt", prompt)
                self.assertEqual(state["project"], result["project"])
