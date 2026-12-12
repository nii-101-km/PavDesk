from io import BytesIO
import json
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from pavlusha_core.adapters import ChatProvider
from pavlusha_core.types import AgentError, ProviderTurn
from pavlusha_core.tools import Outcome, finish_tool, declare
from pavlusha_core import Agent, ChatContext, CompletedTurn, FullContext, Reply, TaskLoop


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
            Agent(provider, context=FullContext, storage=root).chat("q")
            restored = Agent(provider, context=FullContext, storage=root)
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
                if policy is None:
                    self.assertEqual(agent.state["history"], [])
                else:
                    turn = agent.state["history"][0]
                    self.assertEqual(turn["action"], {"action": "lookup"})
                    self.assertEqual(turn["result"]["value"], {"n": 7})
                agent.chat("again")
                self.assertEqual("work" in [m["content"] for m in request(backend)], policy is not None)

    def test_none_does_not_overwrite_existing_history(self):
        with TemporaryDirectory() as root:
            Agent(model("a"), storage=root).chat("q")
            with self.assertRaises(AgentError):
                Agent(None, context=None, storage=root)
            self.assertEqual(Agent(None, storage=root).state["turn_id"], 1)

    def test_custom_loop_and_context_are_independent(self):
        events = []
        class Observe(ChatContext):
            def record(self, turn):
                events.append(turn)
                super().record(turn)

        class Local:
            def step(self, event):
                return Reply("local")

        agent = Agent(None, loop=Local(), context=Observe)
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
