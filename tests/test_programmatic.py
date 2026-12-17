import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from time import sleep
from unittest.mock import Mock, patch

from jsonschema import ValidationError

from pavdesk_config import ConfigError, build_agent, defaults, preview, validate
from pavdesk_modules import load_modules
from pavdesk_modules.programmatic import Programmatic
from pavdesk_modules.sandbox import Workspace
from pavlusha_core import Agent, AllowTools, TaskLoop
from pavlusha_core.tools import Control, InvocationContext, Outcome, TEXT, declare, finish_tool
from pavlusha_core.types import AgentError, ProviderTurn


def response(name, **args):
    return ProviderTurn(json.dumps(dict(action=name, **args)), "", "stop")


DONE = response("finish", summary="done")
IMPORT = "from pavlusha_tools import call\n"


def profile(**settings):
    return dict(defaults(), loop="task", modules={"programmatic": settings, "count": {}, "finish": {}},
                allow=["execute_program", "count", "finish"])


class ProgrammaticTests(unittest.TestCase):
    def test_initial_cells_need_nested_edit_permission(self):
        program = Programmatic(None, allowed_tools=["ods_create"], timeout_seconds=1, max_calls=1, output_limit=100)
        conn, context = Mock(), Mock()
        conn.gettimeout.return_value = 1
        conn.recv.return_value = b'{"name":"ods_create","arguments":{"edits":[{}]}}\n'
        with patch("pavdesk_modules.programmatic.monotonic", return_value=0):
            program._dispatch(conn, [], context, 1)
        context.call_tool.assert_not_called()
        self.assertIn("error", json.loads(conn.sendall.call_args.args[0]))

    def test_preview_and_validation(self):
        with patch("subprocess.Popen", side_effect=AssertionError):
            prompt = preview(profile(allowed_tools=["count"]))
        self.assertIn("Programmatic tools: count", prompt["system"])
        self.assertIn("execute_program", [tool["name"] for tool in prompt["tools"]])
        for settings in (dict(allowed_tools=["finish"]), dict(allowed_tools=["execute_program"]),
                         dict(allowed_tools=["count", "count"]), dict(allowed_tools=["shell"]),
                         dict(timeout_seconds=0), dict(max_calls=True), dict(output_limit=16001)):
            with self.subTest(settings=settings), self.assertRaises(ConfigError):
                validate(profile(**settings))

    def test_dispatch_permissions_schema_and_lifetime(self):
        saved = []
        invoked = []

        def target(args, ctx):
            self.assertIsNone(ctx.call_tool)
            invoked.append(args)
            return Outcome({"ok": True})

        def outer(args, ctx):
            saved.append(ctx.call_tool)
            for name in ("denied", "finish", "outer", "unknown", "control"):
                with self.assertRaises(AgentError):
                    ctx.call_tool(dict(action=name, summary="premature") if name == "finish" else dict(action=name))
            with self.assertRaises(ValidationError):
                ctx.call_tool(dict(action="allowed", value=42))
            return Outcome(ctx.call_tool(dict(action="allowed", value="yes")))

        tools = [declare("outer", "Run", {}, (), outer, accepts_tool_calls=True),
                 declare("allowed", "Allowed", {"value": TEXT}, ("value",), target, programmatic=True),
                 declare("denied", "Denied", {}, (), target, programmatic=True),
                 declare("control", "Control", {}, (), lambda a, c: Outcome({}, (Control("pause", "wait"),)),
                         programmatic=True), finish_tool()]
        model = Mock()
        model.worker_completion.side_effect = [response("outer"), DONE]
        agent = Agent(model, loop=TaskLoop(), tools=tools, policy=AllowTools("outer", "allowed", "control", "finish"))
        self.assertEqual(agent.chat("work"), "done")
        self.assertEqual(invoked, [{"value": "yes"}])
        with self.assertRaises(AgentError):
            saved[0](dict(action="allowed", value="late"))


@unittest.skipUnless(os.getenv("PAVDESK_TEST_BWRAP"), "requires Linux Bubblewrap")
class ProgramSandboxTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def run_program(self, code, **settings):
        model = Mock()
        model.worker_completion.side_effect = [response("execute_program", code=IMPORT + code), DONE]
        agent = build_agent(profile(**settings), backend=model, workdir=self.root)
        self.addCleanup(agent.close)
        self.assertEqual(agent.chat("work"), "done")
        return agent.read_history()[0]["result"]["value"]

    def test_example_manifest(self):
        (self.root / "source").write_text("abc")
        model = Mock()
        code = IMPORT + """line = call('read_file', path='source')['lines'][0]
print(line)
print(call('count', text=line.split(': ', 1)[1])['count'])
"""
        model.worker_completion.side_effect = [response("execute_program", code=code), DONE]
        assembly = load_modules(Path(__file__).parents[1] / "examples/programmatic.modules.json", workdir=self.root)()
        agent = Agent(model, loop=TaskLoop(), assembly=assembly, policy=AllowTools("execute_program", "read_file", "count", "finish"))
        self.addCleanup(agent.close)
        agent.chat("work")
        result = agent.read_history()[0]["result"]["value"]
        self.assertEqual(result["status"], "completed", result)
        self.assertEqual([item["name"] for item in result["calls"]], ["read_file", "count"])
        self.assertIn("abc", result["output"])
        self.assertTrue(result["output"].endswith("3\n"))

    def test_limits_and_denial(self):
        code = "print(call('count', text='abc'))"
        denied = self.run_program(code)
        self.assertEqual(denied["status"], "failed")
        self.assertEqual(denied["calls"], [{"status": "rejected"}])
        limit = self.run_program(code + "\n" + code, allowed_tools=["count"], max_calls=1)
        self.assertEqual((limit["status"], limit["tool_calls"]), ("call_limit", 1))
        output = self.run_program("print('x'*50000)", output_limit=80)
        self.assertEqual((output["status"], len(output["output"])), ("output_limit", 80))
        timeout = self.run_program("import time; time.sleep(20)", timeout_seconds=1)
        self.assertEqual(timeout["status"], "timeout")

    def test_timeout_during_nested_call(self):
        def slow(action):
            sleep(1.6)
            return {}

        tool = Programmatic(Workspace(self.root), allowed_tools=["slow"], timeout_seconds=1,
                            max_calls=1, output_limit=100)
        ctx = InvocationContext("test", 1, 0, {}, slow)
        code = IMPORT + """import threading, pathlib
threading.Timer(1.3, lambda: pathlib.Path('late').touch()).start()
call('slow')
"""
        result = tool.execute({"code": code}, ctx).result
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(result["tool_calls"], 1)
        self.assertFalse((self.root / "late").exists())

    def test_cancellation(self):
        tool = Programmatic(Workspace(self.root), allowed_tools=[], timeout_seconds=10, max_calls=1, output_limit=100)
        ctx = InvocationContext("test", 1, 0, {}, Mock(), lambda: True)
        result = tool.execute({"code": "import time; time.sleep(20)"}, ctx).result
        self.assertEqual(result["status"], "cancelled")
        ctx.call_tool.assert_not_called()
