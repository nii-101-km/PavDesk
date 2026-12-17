import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import Mock, patch

from pavdesk_config import Configurator, build_agent, defaults, preview
from pavdesk_conversations import Conversations
from pavdesk_modules.collaboration import Collaboration, TOOLS
from pavdesk_adapters import ChatProvider
from pavlusha_core.model_backend import WorkerStreamInterrupted
from pavlusha_core.types import ProviderTurn


def profile():
    return dict(defaults(), loop="task", modules={"finish": {}, "collaboration": {}, "interactive": {}},
                allow=["finish", "ask_user", *TOOLS])


def answer(action, **args):
    return ProviderTurn(json.dumps(dict(action=action, **args)), "", "stop")


DONE = answer("finish", summary="Ready")
ASK = answer("ask_user", question="Continue?")


def wait(chats, key):
    state = chats.snapshot(key)
    while state["busy"]:
        state = chats.snapshot(key, after=state["version"], revision=state["revision"])
    if state["turns"][-1].get("error"):
        raise AssertionError(state["turns"][-1])
    return state


class CollaborationTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.database = self.root / "shared.sqlite3"

    def agent(self, who, *responses, settings=None):
        mailbox = Collaboration(self.database, who, "B" if who == "A" else "A")
        backend = Mock()
        backend.worker_completion.side_effect = responses
        agent = build_agent(settings or profile(), backend=backend, collaboration=mailbox)
        self.addCleanup(agent.close)
        return agent, mailbox

    def test_ninfer_integer_bounds(self):
        agent, mailbox = self.agent("A", ASK)
        agent.chat("start")
        for tool in mailbox._contribution().tools:
            for field in tool.arguments["properties"].values():
                if field["type"] == "integer":
                    with self.subTest(tool=tool.name):
                        self.assertLessEqual(field["maximum"], 2**53 - 1)

    def test_cursor_pages_and_wait_do_not_skip_replies(self):
        a, one = self.agent("A", ASK)
        b, two = self.agent("B", ASK)
        a.chat("start")
        b.chat("join")
        one._send("message", "first")
        two._send("message", "reply")
        for i in range(30):
            one._send("message", str(i))
        latest = one._read()
        self.assertTrue(latest["has_earlier"])
        self.assertEqual(latest["messages"][0]["id"], 3)
        page = one._wait(1, 1, None)
        self.assertNotIn("timed_out", page)
        self.assertEqual(page["messages"][0]["text"], "reply")
        self.assertTrue(page["has_more"])
        tail = one._read(page["next_after"])
        self.assertFalse(tail["has_more"])
        self.assertEqual([m["id"] for m in page["messages"] + tail["messages"]], list(range(2, 33)))
        self.assertEqual(one._read(0)["messages"][0]["id"], 1)
        # A page of our own messages must not hide an incoming reply on the next page.
        two._send("message", "last")
        page = one._wait(2, 1, None)
        self.assertNotIn("timed_out", page)
        self.assertTrue(page["has_more"])
        self.assertEqual(one._wait(page["next_after"], 1, None)["messages"][0]["text"], "last")

    def test_plan_and_finish(self):
        propose = answer("partner_plan_propose", plan="A writes, B tests", base_revision=0, replace_proposal=0)
        accept = answer("partner_plan_accept", proposal_id=1)
        a, one = self.agent("A", propose, accept, DONE, ASK)
        b, two = self.agent("B", accept, propose, DONE, ASK)
        a.chat("start")
        self.assertIn("error", a.read_history()[1]["result"]["value"])
        self.assertEqual(one.overview()["votes"], 1)
        b.chat("join")
        self.assertEqual(two.overview()["revision"], 1)
        self.assertEqual(two.overview()["votes"], 1)
        self.assertIn("error", b.read_history()[1]["result"]["value"])
        one._send("message", "another change")
        self.assertEqual(two.overview()["votes"], 0)
        self.assertIsNotNone(one.authorize_finish())
        info = two._wait(999, 30, None)
        self.assertFalse(info["your_vote"])
        self.assertEqual(info["finish_votes"], ["A"])
        self.assertIsNone(two.authorize_finish())
        self.assertTrue(one._wait(999, 30, None)["finish_agreed"])
        self.assertEqual(one._send("message", "late")["error"], "collaboration_finished")
        a.model.worker_completion.side_effect = [DONE]
        self.assertEqual(a.chat("complete"), "Ready")

    def test_database_reserves_partner_before_first_contact(self):
        a, one = self.agent("A", ASK)
        a.chat("start")
        stranger = Collaboration(self.database, "C", "A")
        self.addCleanup(stranger.close)
        with self.assertRaises(ValueError):
            stranger._open()
        self.assertNotIn("C", one._status())

    def test_project_gate_before_voting(self):
        p = profile()
        del p["modules"]["finish"]
        p["modules"]["project_state"] = {"review_every": 0}
        p["allow"].extend(["project_init", "project_update"])
        init = answer("project_init", work=[dict(objective="One", status="ACTIVE"), dict(objective="Two")])
        a, one = self.agent("A", init, DONE, ASK, settings=p)
        a.chat("start")
        self.assertEqual(one.overview()["votes"], 0)

    def test_nudge_rebuilds_generation(self):
        b, two = self.agent("B", ASK)
        b.chat("ready")
        a, one = self.agent("A")
        def stream(messages, on_delta, **kwargs):
            if "revise chapter 3" not in str(messages):
                two._send("nudge", "revise chapter 3")
                self.assertIs(on_delta("reasoning", "old"), False)
                raise WorkerStreamInterrupted(None)
            return ASK
        a.model.worker_completion.side_effect = stream
        self.assertEqual(a.chat("work"), "Continue?")
        self.assertEqual(a.model.worker_completion.call_count, 2)
        self.assertEqual(len(a.read_history()), 2)
        self.assertIn("revise chapter 3", str(a.model.worker_completion.call_args.args[0]))
        self.assertTrue(one._wait(1, 30, lambda: True)["cancelled"])

    def test_pair_restore_delete_and_isolation(self):
        def manager():
            return Conversations(Mock(), storage=self.root, configurator=Configurator(defaults(), storage=self.root))
        preview(profile())
        self.assertFalse(list(self.root.iterdir()))
        with manager() as chats:
            a = chats.create(profile=profile())
            b = chats.snapshot(a)["peer"]
            c = chats.create(profile=profile())
            with patch.object(ChatProvider, "worker_completion", side_effect=[
                    answer("partner_send", message="share this"), ASK]):
                chats.command(a, "chat", {"text": "private instructions"})
                wait(chats, a)
            self.assertEqual(chats.snapshot(b)["shared"]["messages"][0][-1], "share this")
            self.assertIsNone(chats.snapshot(c)["shared"])
            chats.command(a, "reset")
        with manager() as chats:
            self.assertEqual(chats.snapshot(b)["peer"], a)
            with patch.object(ChatProvider, "worker_completion", side_effect=[ASK]) as model:
                chats.command(b, "chat", {"text": "go"})
                wait(chats, b)
                self.assertIn("share this", str(model.call_args))
                self.assertNotIn("private instructions", str(model.call_args))
            chats.delete(a)
            self.assertIsNone(chats.snapshot(b)["peer"])
            with patch.object(ChatProvider, "worker_completion", side_effect=[DONE]):
                chats.command(b, "chat", {"text": "complete alone"})
                self.assertEqual(wait(chats, b)["turns"][-1]["answer"], "Ready")
        with manager() as chats:
            self.assertIsNone(chats.snapshot(b)["peer"])
            self.assertFalse(list(self.root.glob(".pair-*")))

    def test_concurrent_pair_in_memory(self):
        barrier = Barrier(2, timeout=3)
        def model(messages, **kwargs):
            if "Hello" in str(messages):
                return ASK
            barrier.wait()
            return answer("partner_send", message="Hello")
        with Conversations(Mock(), configurator=Configurator(defaults())) as chats:
            a = chats.create(profile=profile())
            b = chats.snapshot(a)["peer"]
            with patch.object(ChatProvider, "worker_completion", side_effect=model):
                chats.command(a, "chat", {"text": "work", "both": True})
                wait(chats, a)
                wait(chats, b)
            self.assertEqual(len(chats.snapshot(a)["shared"]["messages"]), 2)
            barrier.reset()
            def finish(messages, **kwargs):
                if "partner_finish_pending" not in str(messages):
                    barrier.wait()
                return DONE
            with patch.object(ChatProvider, "worker_completion", side_effect=finish):
                chats.command(a, "chat", {"text": "finish", "both": True})
                for key in (a, b):
                    self.assertEqual(wait(chats, key)["turns"][-1]["answer"], "Ready")
            self.assertEqual(chats.snapshot(b)["shared"]["votes"], 2)
