from io import BytesIO
import json
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from jsonschema import ValidationError
from pavdesk_storage import JsonStorage
from pavlusha_core.types import AgentError, ProviderTurn
from pavlusha_core.tools import Control, Outcome, finish_tool, declare, TEXT
from pavlusha_core import Agent, TaskLoop, Reply


class Script:
    def __init__(self, *answers):
        self.answers = iter(answers)
        self.calls = []

    def worker_completion(self, messages, **options):
        self.calls.append((messages, options))
        return ProviderTurn(next(self.answers), "", "stop")


ACTION = '{"action":"echo","text":"abc"}'
FINISH = '{"action":"finish","summary":"ok"}'


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.effects = []

        def echo(args, ctx):
            self.effects.append(args["text"])
            return Outcome({"echo": args["text"]})

        self.echo = declare("echo", "Echo", {"text": TEXT}, ("text",), echo)
        self.finish = finish_tool()

    def test_token_limit_discards_action(self):
        agent = Agent(Script(), loop=TaskLoop(), tools=[self.echo, self.finish], allow=lambda a: True)
        with patch.object(agent.model, "worker_completion", return_value=ProviderTurn(ACTION, "", "length")):
            with self.assertRaisesRegex(AgentError, "token limit"):
                agent.chat("work")
        self.assertEqual(self.effects, [])
        self.assertEqual(agent.read_history(), [])

    def test_continuation_never_executes_or_replays_truncated_actions(self):
        model = Script()
        model.supports_reasoning_continuation = True
        agent = Agent(model, loop=TaskLoop(), tools=[self.echo, self.finish], allow=lambda a: True)
        steps = [ProviderTurn(ACTION, "", "stop"), ProviderTurn(ACTION, "draft", "length"),
                 ProviderTurn(FINISH, "revised", "stop")]
        with patch.object(model, "worker_completion", side_effect=steps) as generate:
            self.assertEqual(agent.chat("work"), "ok")
        self.assertEqual(generate.call_args.args[0][-2]["reasoning_content"], "draft")
        self.assertEqual(self.effects, ["abc"])
        self.assertEqual([r["action"]["action"] for r in agent.read_history() if r["action"]], ["echo", "finish"])

    def test_text_without_tools_or_task(self):
        model = Script("hi", "again")
        agent = Agent(model)
        self.assertEqual(agent.chat("hello"), "hi")
        agent.chat("more")
        self.assertEqual(model.calls[1], ([
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": "hi"},
            {"role": "user", "content": "more"}], {}))

    def test_task_finish_keeps_history_and_loop(self):
        model = Script(ACTION, FINISH, FINISH)
        agent = Agent(model, loop=TaskLoop(), tools=[self.echo, self.finish], allow=lambda a: True)
        self.assertFalse(hasattr(agent, "set_loop"))
        self.assertEqual(agent.chat("work"), "ok")
        self.assertEqual(agent.chat("again"), "ok")
        self.assertEqual(self.effects, ["abc"])
        messages, options = model.calls[2]
        self.assertIn("response_format", options)
        self.assertIn('RESULT:\n{"echo": "abc"}', [m["content"] for m in messages])

    def test_custom_loop_without_model(self):
        class Local:
            def step(self, event):
                return Reply(event.text.upper())
        self.assertEqual(Agent(None, loop=Local()).chat("hi"), "HI")

    def test_generation_requires_backend(self):
        agent = Agent(None)
        with self.assertRaisesRegex(AgentError, "model backend"):
            agent.chat("hello")
        self.assertEqual(agent.state["history"], [])

    def test_denial_and_bad_action_never_execute(self):
        for text, error in [(ACTION, AgentError), ('{"action":"echo"}', ValidationError),
                            ('{"action":"missing"}', AgentError)]:
            agent = Agent(Script(text), loop=TaskLoop(), tools=[self.echo])
            with self.assertRaises(error):
                agent.chat("go")
            self.assertIsNone(agent.state["pending"])
        self.assertFalse(self.effects)

    def test_plain_text_cannot_trigger_action(self):
        agent = Agent(Script(ACTION), tools=[self.echo], allow=lambda a: True)
        self.assertEqual(agent.chat("go"), ACTION)
        self.assertFalse(self.effects)

    def test_reset_and_restore(self):
        with TemporaryDirectory() as root:
            agent = Agent(Script("yes"), storage=JsonStorage(root))
            agent.chat("secret")
            model = Script("next")
            restored = Agent(model, storage=JsonStorage(root))
            self.assertEqual(agent.state, restored.state)
            restored.reset_context()
            fresh = Agent(model, storage=JsonStorage(root))
            self.assertEqual(fresh.state["session_id"], agent.state["session_id"])
            self.assertEqual(fresh.state["context_epoch"], 1)
            fresh.chat("new")
            self.assertEqual(model.calls[0][0], [{"role": "user", "content": "new"}])

    def test_uncertain_action_blocks_replay(self):
        def fail(args, ctx):
            self.effects.append(1)
            raise RuntimeError("interrupted")

        with TemporaryDirectory() as root:
            agent = Agent(Script(ACTION), tools=[declare("echo", "test", {"text": TEXT}, ("text",), fail)],
                          storage=JsonStorage(root), loop=TaskLoop(), allow=lambda a: True)
            with self.assertRaises(RuntimeError):
                agent.chat("go")
            with self.assertRaises(AgentError):
                agent.chat("retry")
            with self.assertRaises(AgentError):
                Agent(None, storage=JsonStorage(root))
            self.assertEqual(self.effects, [1])

    def test_invalid_tool_result_never_replays_effect(self):
        for invalid in (Outcome({}, controls=(Control("reset", "restart"),)),
                        Outcome({"value": float("nan")}), Outcome({"value": object()})):
            with self.subTest(outcome=invalid), TemporaryDirectory() as root:
                effects = []

                def invoke(args, ctx):
                    effects.append(args["text"])
                    return invalid

                agent = Agent(Script(ACTION), loop=TaskLoop(), storage=JsonStorage(root),
                              tools=[declare("echo", "test", {"text": TEXT}, ("text",), invoke)],
                              allow=lambda a: True)
                with self.assertRaises(AgentError):
                    agent.chat("work")
                self.assertEqual(agent.state["pending"], json.loads(ACTION))
                with self.assertRaises(AgentError):
                    agent.chat("retry")
                with self.assertRaises(AgentError):
                    JsonStorage(root)
                self.assertEqual(effects, ["abc"])

    def test_manual_snapshot_is_detached(self):
        agent = Agent(Script("answer"))
        agent.chat("original")
        snapshot = agent.export_state()
        restored = Agent(Script("again"))
        restored.import_state(snapshot)
        snapshot["history"].clear()
        self.assertEqual(restored.state, agent.state)
        self.assertTrue(restored.state["history"])
        with self.assertRaises(AgentError):
            restored.import_state(snapshot)
        with self.assertRaises(AgentError):
            Agent(None).import_state(dict(snapshot, pending={"action": "echo"}))

    def test_alternative_storage(self):
        class Store:
            snapshot = None

            def load(self):
                return self.snapshot

            def save(self, state, boundary, turn):
                events.append((boundary, state["pending"], len(effects)))
                self.snapshot = state

        events, effects = [], self.effects
        store = Store()
        agent = Agent(Script(ACTION, FINISH), loop=TaskLoop(), storage=store,
                      tools=[self.echo, self.finish], allow=lambda a: True)
        agent.chat("task")
        self.assertEqual(events[0], ("before_action", json.loads(ACTION), 0))
        self.assertEqual(events[1], ("turn_completed", None, 1))
        restored = Agent(None, storage=store)
        self.assertEqual(restored.state, agent.state)
        restored.reset_context()
        self.assertEqual(events[-1], ("context_reset", None, 1))
        self.assertEqual(Agent(None, storage=store).read_history(), agent.read_history())

    def test_write_failure_before_action_blocks_dispatch(self):
        from unittest.mock import Mock
        store = Mock()
        store.load.return_value = None
        store.save.side_effect = OSError("disk full")
        agent = Agent(Script(ACTION), loop=TaskLoop(), storage=store,
                      tools=[self.echo], allow=lambda a: True)
        with self.assertRaises(OSError):
            agent.chat("task")
        with self.assertRaises(AgentError):
            agent.chat("retry")
        self.assertFalse(self.effects)

    def test_json_compatibility_both_directions(self):
        from pathlib import Path
        from pavdesk_storage.session import Session
        with TemporaryDirectory() as root:
            directory = Path(root) / "pavdesk-v1"
            legacy = Session(directory, "pavdesk-conversation")
            legacy.complete(dict(turn_id=1, context_epoch=0, stop=False),
                            [dict(role="user", content="old")])
            model = Script("answer")
            agent = Agent(model, storage=JsonStorage(root))
            agent.chat("new")
            self.assertEqual(model.calls[0][0][0]["content"], "old")
            reopened = Session(directory, "pavdesk-conversation")
            self.assertEqual(reopened.completed_turns()[1]["response"]["content"], "answer")
            agent.reset_context()
            journal = (directory / "events.jsonl").read_text().splitlines()
            self.assertEqual(json.loads(journal[-1])["history"], reopened.state["history"])

    def test_non_object_event_rejected_without_rewriting_journal(self):
        from pavdesk_storage.session import Session
        with TemporaryDirectory() as root:
            session = Session(root, "test")
            session.journal("history_archived")
            path = session.directory / "events.jsonl"
            prefix = path.read_bytes()
            for value in (123, None, [], "text", False):
                for ending in (b"\n", b""):
                    with self.subTest(value=value, ending=ending):
                        data = prefix + json.dumps(value).encode() + ending
                        path.write_bytes(data)
                        with self.assertRaisesRegex(AgentError, "cannot read event journal"):
                            session.completed_turns()
                        with self.assertRaisesRegex(AgentError, "cannot recover event journal"):
                            Session(root, "test")
                        self.assertEqual(path.read_bytes(), data)

    def test_torn_final_event_still_recoverable(self):
        from pavdesk_storage.session import Session
        with TemporaryDirectory() as root:
            session = Session(root, "test")
            session.complete(dict(turn_id=1, stop=False), [])
            path = session.directory / "events.jsonl"
            prefix = path.read_bytes()
            path.write_bytes(prefix + b'{"kind":')
            self.assertEqual(Session(root, "test").completed_turns()[0]["turn_id"], 1)
            self.assertEqual(path.read_bytes(), prefix)

    def test_unlimited_steps_can_finish_after_the_default_budget(self):
        agent = Agent(Script(*([ACTION] * 20), FINISH), tools=[self.echo, self.finish],
                      allow=lambda a: True, loop=TaskLoop(), max_steps=None)
        self.assertEqual(agent.chat("go"), "ok")
        self.assertEqual(self.effects, ["abc"] * 20)

    def test_step_budget(self):
        agent = Agent(Script(ACTION), tools=[self.echo], allow=lambda a: True,
                      loop=TaskLoop(), max_steps=2)
        with self.assertRaisesRegex(AgentError, "step limit"):
            agent.chat("go")
        self.assertEqual(self.effects, ["abc"])

    def test_ninfer_adapter_without_network(self):
        from pavdesk_adapters import ChatProvider
        provider = ChatProvider("http://localhost/v1", "demo", "", 10, 0.1, 200, backend="ninfer")
        body = {"choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}]}
        with patch("urllib.request.urlopen", return_value=BytesIO(json.dumps(body).encode())) as send:
            self.assertEqual(Agent(provider).chat("hi"), "hello")
        payload = json.loads(send.call_args.args[0].data)
        self.assertNotIn("response_format", payload)
        self.assertEqual(payload["messages"], [{"role": "user", "content": "hi"}])
