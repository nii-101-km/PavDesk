from io import BytesIO
import json
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from pavdesk_adapters import ChatProvider
from pavdesk_storage import JsonStorage
from pavlusha_core.types import AgentError, ProviderTurn
from pavlusha_core.tools import Outcome, finish_tool, declare
from pavlusha_core import Agent, ChatContext, CompletedTurn, FullContext, MemoryHistory, Reply, TaskLoop


def model(*answers):
    backend = Mock()
    backend.worker_completion.side_effect = [
        ProviderTurn(answer, "trace", "stop", prompt_tokens=21, completion_tokens=8,
                     reasoning_tokens=5) for answer in answers
    ]
    return backend


def request(backend, index=-1):
    return backend.worker_completion.call_args_list[index].args[0]


class ContextTests(unittest.TestCase):
    def test_chat_keeps_full_record_but_projects_only_public_text(self):
        backend = model("a", "b")
        agent = Agent(backend, system="system")
        self.assertEqual(agent.chat("q"), "a")
        record = agent.state["history"][0]
        self.assertEqual(record["response"]["reasoning_content"], "trace")
        self.assertEqual(record["response"]["reasoning_tokens"], 5)
        record["messages"].clear()
        agent.chat("q2")
        self.assertEqual(request(backend), [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "a"},
            {"role": "user", "content": "q2"},
        ])

    def test_full_replay_through_ninfer_after_restart_and_reset(self):
        provider = ChatProvider("http://localhost/v1", "demo", "", 10, 0.1, 200, backend="ninfer")
        def stream():
            body = {"choices": [{"message": {"content": "a", "reasoning_content": "trace"},
                                 "finish_reason": "stop"}]}
            return BytesIO(json.dumps(body).encode())
        with TemporaryDirectory() as root, patch("urllib.request.urlopen",
                side_effect=[stream(), stream(), stream()]) as send:
            Agent(provider, context=FullContext, storage=JsonStorage(root)).chat("q")
            restored = Agent(provider, context=FullContext, storage=JsonStorage(root))
            restored.chat("q2")
            self.assertEqual(json.loads(send.call_args.args[0].data)["messages"], [
                {"role": "user", "content": "q"},
                {"role": "assistant", "content": "a", "reasoning_content": "trace"},
                {"role": "user", "content": "q2"},
            ])
            restored.reset_context()
            restored.chat("fresh")
            self.assertEqual(json.loads(send.call_args.args[0].data)["messages"],
                             [{"role": "user", "content": "fresh"}])

    def test_all_policies_keep_tool_results_inside_a_request(self):
        action = '{"action":"lookup"}'
        finish = '{"action":"finish","summary":"ok"}'
        tools = [declare("lookup", "Lookup", {}, (), lambda args, ctx: Outcome({"n": 7})),
                 finish_tool()]
        for policy in (ChatContext, FullContext, None):
            with self.subTest(policy=policy):
                backend = model(action, finish, finish)
                agent = Agent(backend, context=policy, loop=TaskLoop(), tools=tools, allow=lambda a: True)
                self.assertEqual(agent.chat("work"), "ok")
                messages = request(backend)
                self.assertEqual(messages[-1]["content"], 'RESULT:\n{"n": 7}')
                self.assertEqual("reasoning_content" in messages[-2], policy is FullContext)
                turn = agent.read_history()[0]
                self.assertEqual(turn["action"], {"action": "lookup"})
                self.assertEqual(turn["result"]["value"], {"n": 7})
                agent.chat("again")
                self.assertEqual("work" in [m["content"] for m in request(backend)], policy is not None)

    def test_switch_modes_without_rewriting_history(self):
        backend = model("a", "b", "c", "d")
        agent = Agent(backend)
        agent.chat("first")
        original = agent.export_state()
        agent.set_context(None)
        self.assertEqual(original, agent.export_state())
        agent.chat("second")
        self.assertEqual(request(backend), [{"role": "user", "content": "second"}])
        agent.set_context(FullContext)
        agent.chat("third")
        self.assertEqual([msg["content"] for msg in request(backend)],
                         ["first", "a", "second", "b", "third"])
        self.assertEqual(request(backend)[3]["reasoning_content"], "trace")
        agent.set_context(ChatContext)
        agent.chat("fourth")
        self.assertFalse(any("reasoning_content" in m for m in request(backend)))
        self.assertEqual(agent.state["session_id"], original["session_id"])
        self.assertEqual(agent.read_history(after=2), agent.state["history"][2:])
        before = agent.read_history()
        agent.reset_context()
        self.assertEqual(agent.read_history(), before)

    def test_reset_boundary_survives_storage_import_and_mode_switch(self):
        with TemporaryDirectory() as root:
            agent = Agent(model("a", "b", "c"), storage=JsonStorage(root))
            agent.chat("first")
            agent.reset_context()
            agent.chat("second")
            agent.reset_context()
            agent.reset_context()
            agent.chat("third")
            restored = Agent(None, storage=JsonStorage(root))
            self.assertEqual(restored.export_state(), agent.export_state())
            backend = model("d")
            fresh = Agent(backend)
            fresh.import_state(restored.export_state())
            fresh.set_context(FullContext)
            fresh.chat("fourth")
            self.assertEqual([m["content"] for m in request(backend)], ["third", "c", "fourth"])
            self.assertEqual([t["user"] for t in fresh.read_history()],
                             ["first", "second", "third", "fourth"])

    def test_storage_and_mode_are_independent(self):
        with TemporaryDirectory() as root:
            Agent(model("a"), storage=JsonStorage(root)).chat("first")
            single = model("b")
            Agent(single, context=None, storage=JsonStorage(root)).chat("second")
            self.assertEqual(len(request(single)), 1)
            restored = Agent(None, storage=JsonStorage(root))
            self.assertEqual([t["reply"] for t in restored.read_history()], ["a", "b"])

    def test_context_cannot_mutate_history_through_reader(self):
        class Edit(ChatContext):
            def build(self, instructions, user, read, request_start):
                snapshot = read(0)
                if snapshot:
                    snapshot[0]["messages"].clear()
                return super().build(instructions, user, read, request_start)

        agent = Agent(model("a", "b"), context=Edit)
        agent.chat("first")
        agent.chat("second")
        records = agent.read_history()
        records[0]["messages"].clear()
        self.assertEqual(len(agent.read_history()[0]["messages"]), 2)

    def test_custom_loop_and_context_are_independent(self):
        events = []
        class Observe(MemoryHistory):
            def record(self, turn):
                events.append(turn)
                super().record(turn)

        class Local:
            def step(self, event):
                return Reply("local")

        agent = Agent(None, loop=Local(), history=Observe)
        agent.chat("hello")
        self.assertEqual(events, [CompletedTurn(1, 0, "hello", None, None, None, "local")])

    def test_full_accepts_legacy_records_and_skips_failed_generation(self):
        backend = model("a")
        agent = Agent(backend, context=FullContext)
        snap = agent.export_state()
        snap.update(turn_id=1, history=[{"turn_id": 1, "messages": [
            {"role": "assistant", "content": "old"}]}])
        agent.import_state(snap)
        agent.chat("next")
        self.assertEqual(request(backend)[0], {"role": "assistant", "content": "old"})
        before = agent.state
        backend.worker_completion.side_effect = [ProviderTurn("partial", "draft", "length")]
        with self.assertRaises(AgentError):
            agent.chat("incomplete")
        self.assertEqual(agent.state, before)
