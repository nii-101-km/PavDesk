import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from pavdesk_conversations import Conversations
from pavdesk_modules import Assembly, Contribution, load_modules
from pavdesk_modules.builtin import StaticModule
from pavlusha_core import Agent, AllowTools, TaskLoop, allow_all
from pavlusha_core.model_backend import WorkerStreamInterrupted
from pavlusha_core.tools import Control, Observation, Outcome, declare, finish_tool
from pavlusha_core.types import AgentError, ProviderTurn


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
FINISH = '{"action":"finish","summary":"ok"}'
COUNT = '{"action":"count","text":"abc"}'


def scripted(*answers):
    model = Mock(backend_name="test", model="test")
    model.worker_completion.side_effect = [ProviderTurn(answer, "", "stop") for answer in answers]
    return model


class ModuleTests(unittest.TestCase):
    def test_close_only_once_even_after_cleanup_error(self):
        first, second = Mock(), Mock()
        first.name, second.name = "first", "second"
        second.close.side_effect = RuntimeError("cleanup failed")
        assembly = Assembly([first, second])
        agent = Agent(None, assembly=assembly)
        with self.assertRaisesRegex(RuntimeError, "cleanup failed"):
            agent.close()
        agent.close()
        assembly.close()
        first.close.assert_called_once_with()
        second.close.assert_called_once_with()
        with self.assertRaisesRegex(AgentError, "closed"):
            assembly.add(Mock())
        with self.assertRaisesRegex(AgentError, "closed"):
            agent.chat("retry")

    def test_failed_build_closes_yielded_modules_in_reverse_order(self):
        closed = []
        first, second = Mock(), Mock()
        first.name, second.name = "first", "second"
        first.close.side_effect = lambda: closed.append("first")
        second.close.side_effect = lambda: closed.append("second")

        def modules():
            yield first
            yield second
            raise RuntimeError("factory failed")

        with self.assertRaisesRegex(RuntimeError, "factory failed"):
            Assembly(modules())
        self.assertEqual(closed, ["second", "first"])

    def test_failed_build_closes_duplicate_instances_once_each(self):
        for same in (True, False):
            with self.subTest(same=same):
                first = Mock()
                second = first if same else Mock()
                first.name = second.name = "same"
                with self.assertRaisesRegex(AgentError, "Duplicate"):
                    Assembly([first, second])
                first.close.assert_called_once_with()
                second.close.assert_called_once_with()

    def test_agent_closes_custom_assembly_once(self):
        assembly = Mock()
        agent = Agent(None, assembly=assembly)
        agent.close()
        agent.close()
        assembly.close.assert_called_once_with()

    def test_bad_output_does_not_vote_to_finish(self):
        module = StaticModule("votes", Contribution())
        module.authorize_finish = Mock(return_value=None)
        tool = declare("count", "Count", {"text": {"type": "string"}}, ("text",),
                       lambda args, ctx: Outcome({"bad": float("nan")},
                                                 controls=(Control("stop", "done", finished=True),)))
        agent = Agent(scripted(COUNT), assembly=Assembly([module]), tools=[tool],
                      loop=TaskLoop(), policy=allow_all)
        with self.assertRaisesRegex(AgentError, "valid JSON"):
            agent.chat("work")
        module.authorize_finish.assert_not_called()

    def test_refresh_limit_and_cancellation(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                module = StaticModule("refresh", Contribution())
                module.refresh_requested = lambda: True
                model = scripted()
                agent = Agent(model, assembly=Assembly([module]), max_steps=3)
                stopped = False

                def stream(messages, on_delta, **kwargs):
                    nonlocal stopped
                    self.assertIs(on_delta("reasoning", "draft"), False)
                    stopped = cancel
                    raise WorkerStreamInterrupted(None)

                model.worker_completion.side_effect = stream
                if cancel:
                    with self.assertRaises(WorkerStreamInterrupted):
                        agent.chat("go", should_cancel=lambda: stopped)
                else:
                    with self.assertRaisesRegex(AgentError, "step limit reached during prompt refresh"):
                        agent.chat("go")
                self.assertEqual(model.worker_completion.call_count, 1 if cancel else 3)
                self.assertEqual(agent.read_history(), [])

    def test_chat_order_lifetime_and_reset(self):
        class Notes:
            name = "notes"

            def on_event(self, event):
                events.append(event.kind)
                if event.kind == "session_started":
                    return Contribution(system_instructions="Be brief", prefix={"topic": "books"},
                                        message="tail", reset_ready=False, tools=(finish_tool(),),
                                        observations=(Observation("once"), Observation("keep", lifetime="until_replaced")))
                if event.kind == "prepare_reset" and event.turn_id >= 2:
                    return Contribution()

        events = []
        model = scripted("a", "b", "c")
        agent = Agent(model, system="base", assembly=Assembly([Notes()]))
        agent.chat("first")
        with self.assertRaisesRegex(AgentError, "not ready"):
            agent.reset_context()
        self.assertEqual(agent.state["context_epoch"], 0)
        agent.chat("second")
        calls = model.worker_completion.call_args_list
        self.assertEqual(calls[0].kwargs, {})
        self.assertEqual([m["content"] for m in calls[0].args[0]], [
            "base\n\nMODULE notes:\nBe brief", "MODULE notes/topic:\nbooks", "first",
            "MODULE notes:\ntail", "MODULE notes/observation:\nonce", "MODULE notes/observation:\nkeep"])
        self.assertEqual([m["content"] for m in calls[1].args[0]][2:], [
            "first", "a", "second", "MODULE notes:\ntail", "MODULE notes/observation:\nkeep"])
        agent.reset_context()
        agent.chat("third")
        self.assertEqual([m["content"] for m in calls[2].args[0]], ["base", "third"])
        self.assertEqual(events.count("session_started"), 1)
        self.assertEqual(events.count("context_reset"), 1)
        self.assertEqual(events.count("turn_completed"), 3)

    def test_dynamic_allowed_tools_and_stable_dispatch(self):
        calls = []
        tool = declare("count", "Count", {"text": {"type": "string"}}, ("text",),
                       lambda args, ctx: calls.append(args) or Outcome({"count": 3}))

        class Steps:
            name = "steps"

            def on_event(self, event):
                if event.kind == "session_started":
                    return Contribution(tools=(tool, finish_tool()), allowed_tools=("count",))
                if event.kind == "turn_completed" and event.turn_id == 1:
                    self.result = event.data["turn"].result["value"].pop("count")
                    return Contribution(tools=(finish_tool(),), message="checked")

        steps = Steps()
        model = scripted(COUNT, FINISH)
        def policy(action):
            tool.arguments["properties"].clear()
            return True
        agent = Agent(model, assembly=Assembly([steps]), loop=TaskLoop(), policy=policy)
        self.assertEqual(agent.chat("work"), "ok")
        self.assertEqual(calls, [{"text": "abc"}])
        self.assertEqual(steps.result, 3)
        self.assertEqual(agent.read_history()[0]["result"]["value"], {"count": 3})
        first, second = model.worker_completion.call_args_list
        self.assertNotIn("finish", first.args[0][0]["content"])
        self.assertNotIn("count:", second.args[0][0]["content"])
        self.assertEqual(second.args[0][-1]["content"], "MODULE steps:\nchecked")
        for call, name in [(first, "count"), (second, "finish")]:
            schema = call.kwargs["response_format"]["json_schema"]["schema"]
            self.assertEqual(schema["properties"]["action"]["const"], name)

    def test_exclusive_blocks_static_tools_and_other_modules(self):
        owner = StaticModule("owner", Contribution(exclusive=True, tools=(finish_tool(),)))
        effect = Mock()
        tool = declare("count", "Count", {}, (), effect)
        for tools, modules in [([tool], [owner]), ([], [owner, StaticModule("other", Contribution(tools=(tool,)))])]:
            model = scripted('{"action":"count"}')
            agent = Agent(model, tools=tools, assembly=Assembly(modules), loop=TaskLoop(), policy=allow_all)
            with self.assertRaisesRegex(AgentError, "unavailable"):
                agent.chat("go")
            effect.assert_not_called()
            self.assertIsNone(agent.state["pending"])

    def test_manifest_and_permissions(self):
        build = load_modules(EXAMPLES / "task.modules.json")
        with self.assertRaisesRegex(AgentError, "not permitted"):
            Agent(scripted(COUNT), assembly=build(), loop=TaskLoop()).chat("count")
        agent = Agent(scripted(COUNT, FINISH), assembly=build(), loop=TaskLoop(),
                      policy=AllowTools("count", "finish"))
        self.assertEqual(agent.chat("count"), "ok")
        self.assertEqual(agent.read_history()[0]["result"]["value"], {"count": 3})

    def test_config_and_conflicts_fail_before_generation(self):
        with TemporaryDirectory() as root:
            path = Path(root) / "manifest.json"
            for data in ({}, {"modules": [{"factory": "os.path"}]}, {"modules": [], "runtime": {}}):
                path.write_text(json.dumps(data))
                with self.assertRaises(AgentError):
                    load_modules(path)
        with self.assertRaisesRegex(AgentError, "Duplicate module"):
            Assembly([StaticModule("same", Contribution())] * 2)
        for parts in [
            [Contribution(exclusive=True)] * 2,
            [Contribution(tools=(finish_tool(),))] * 2,
            [Contribution(allowed_tools=("missing",))],
            [Contribution(observations=(Observation(image="file:///private"),))],
            [Contribution(tools=(finish_tool(),), allowed_tools=())],
        ]:
            model = scripted(FINISH)
            assembly = Assembly(StaticModule(f"m{i}", part) for i, part in enumerate(parts))
            with self.assertRaises(AgentError):
                Agent(model, assembly=assembly, loop=TaskLoop()).chat("go")
            model.worker_completion.assert_not_called()

    def test_web_conversations_get_independent_modules(self):
        class Counter:
            name = "counter"
            value = 0

            def on_event(self, event):
                if event.kind == "session_started":
                    return Contribution()
                if event.kind == "prepare_turn":
                    self.value += 1
                    return Contribution(message=str(self.value))

        with Conversations(scripted("a", "b", "c"), assembly_factory=lambda: Assembly([Counter()])) as chats:
            first, second = chats.snapshot()["id"], chats.create()
            for key, number in [(first, 1), (second, 1), (first, 2)]:
                chats.command(key, "chat", {"text": "hello"})
                state = chats.snapshot(key)
                while state["busy"]:
                    state = chats.snapshot(key, after=state["version"], revision=state["revision"])
                self.assertEqual(chats.prompt(key)[-1]["content"], f"MODULE counter:\n{number}")

    def test_cli_manifest(self):
        from pavdesk_cli import main
        model = scripted(COUNT, FINISH)
        args = ["pavdesk", "--url", "http://localhost/v1", "--model", "demo", "--task",
                "--modules", str(EXAMPLES / "task.modules.json"), "--allow-tool", "count", "--allow-tool", "finish"]
        with (patch("sys.argv", args), patch("pavdesk_adapters.ChatProvider", return_value=model),
              patch("builtins.input", side_effect=["count", "/exit"]), patch("builtins.print") as output):
            main()
        output.assert_called_with("ok")

    def test_cli_storage_directory_survives_restart(self):
        from pavdesk_cli import main
        with TemporaryDirectory() as root:
            args = ["pavdesk", "--url", "http://localhost/v1", "--model", "demo", "--storage", root]
            for question, answer in [("first", "one"), ("second", "two")]:
                model = scripted(answer)
                with (patch("sys.argv", args), patch("pavdesk_adapters.ChatProvider", return_value=model),
                      patch("builtins.input", side_effect=[question, "/exit"]), patch("builtins.print")):
                    main()
            messages = model.worker_completion.call_args.args[0]
            self.assertEqual([m["content"] for m in messages if m["role"] != "system"], ["first", "one", "second"])

    def test_post_commit_failure_preserves_visible_reply_and_reset(self):
        class Broken:
            name = "broken"

            def on_event(self, event):
                if event.kind == "session_started":
                    return Contribution()
                if event.kind in ("turn_completed", "context_reset"):
                    raise RuntimeError("private details")

        model = scripted("recorded")
        with Conversations(model, assembly_factory=lambda: Assembly([Broken()])) as chats:
            key = chats.snapshot()["id"]
            chats.command(key, "chat", {"text": "first"})
            state = chats.snapshot(key)
            while state["busy"]:
                state = chats.snapshot(key, after=state["version"], revision=state["revision"])
            self.assertEqual(state["turns"][0]["answer"], "recorded")
            self.assertEqual(state["turns"][0]["status"], "complete")
            self.assertNotIn("private details", state["turns"][0]["error"])
            other = chats.create()
            with self.assertRaisesRegex(RuntimeError, "reset completed"):
                chats.command(other, "reset")
            self.assertEqual(chats.snapshot(other)["epoch"], 1)

    def test_failed_generation_does_not_consume_observation(self):
        module = StaticModule("notes", Contribution(observations=(Observation("one shot"),)))
        model = scripted("", "answer", "next")
        agent = Agent(model, assembly=Assembly([module]))
        with self.assertRaises(AgentError):
            agent.chat("first")
        agent.chat("retry")
        agent.chat("again")
        self.assertEqual(["one shot" in str(call.args) for call in model.worker_completion.call_args_list],
                         [True, True, False])
