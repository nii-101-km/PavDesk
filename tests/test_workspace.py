import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from jsonschema import ValidationError

from pavdesk_config import CATALOG, ConfigError, Configurator, build_agent, defaults, preview
from pavdesk_conversations import Conversations
from pavdesk_modules import load_modules
from pavdesk_modules.sandbox import Workspace
from pavlusha_core import Agent, AllowTools, TaskLoop
from pavlusha_core.types import AgentError, ProviderTurn


def scripted(*steps):
    model = Mock()
    model.worker_completion.side_effect = [
        ProviderTurn(json.dumps(step), "", "stop") if isinstance(step, dict) else step for step in steps]
    return model


def profile(*names, allow=()):
    return dict(defaults(), loop="task", modules={n: {} for n in (*names, "finish")}, allow=[*allow, "finish"])


DONE = dict(action="finish", summary="done")
MANIFEST = Path(__file__).resolve().parents[1] / "examples/developer.modules.json"


class WorkspaceTests(unittest.TestCase):
    def test_initial_cells_require_edit_permission(self):
        create = dict(action="ods_create", output_path="stock.ods",
                      edits=[dict(sheet="Sheet1", cell="A1", value=7)])
        with TemporaryDirectory() as root, patch.object(Workspace, "call") as call:
            agent = build_agent(profile("office", allow=["ods_create"]), backend=scripted(create), workdir=root)
            self.addCleanup(agent.close)
            with self.assertRaises(ValidationError):
                agent.chat("create")
            model = scripted(create, DONE)
            agent = build_agent(profile("office", allow=["ods_create", "ods_edit"]), backend=model, workdir=root,
                                tool_filter=lambda name: name != "ods_edit")
            self.addCleanup(agent.close)
            agent.chat("create")
            self.assertIn("require ods_edit permission", str(model.worker_completion.call_args.args))
            call.assert_not_called()

    def test_preview_offline_and_catalog_matches(self):
        names = [name for name, spec in CATALOG.items() if spec["workspace"]]
        with patch("subprocess.Popen", side_effect=AssertionError):
            result = preview(profile(*names))
        actual = {t["name"] for t in result["tools"] if not t["allowed"]}
        self.assertEqual(actual, {tool for n in names for tool in CATALOG[n]["tools"]})
        with self.assertRaises(ConfigError):
            Configurator(defaults()).build(profile("shell"))

    def test_directory_is_explicit_and_separate_from_storage(self):
        with TemporaryDirectory() as root:
            with self.assertRaises(ValueError):
                Workspace(root, Path(root) / "sessions")
            with self.assertRaises(ValueError):
                load_modules(MANIFEST)()
            with self.assertRaises(ConfigError):
                Configurator(defaults(), workdir=root).build(dict(profile("shell"), workdir="/"))

    def test_wrong_directory_never_rebinds_saved_chat(self):
        with TemporaryDirectory() as root, TemporaryDirectory() as other, TemporaryDirectory() as sessions:
            config = Configurator(defaults(), workdir=root, storage=sessions)
            with Conversations(Mock(), storage=sessions, configurator=config) as chats:
                key = chats.create(profile=profile("filesystem"))
            for folder in (other, None):
                config = Configurator(defaults(), workdir=folder, storage=sessions)
                with Conversations(Mock(), storage=sessions, configurator=config) as chats:
                    self.assertEqual(chats.snapshot(key)["turns"], [])
                    with self.assertRaisesRegex(RuntimeError, "original workspace"):
                        chats.command(key, "chat", {"text":"go"})

    def test_denial_and_shell_launch_failure(self):
        with TemporaryDirectory() as root, patch("subprocess.Popen", side_effect=FileNotFoundError) as launch:
            model = scripted(dict(action="shell", command="echo DENIED"))
            with self.assertRaisesRegex(AgentError, "not permitted"):
                build_agent(profile("shell"), backend=model, workdir=root).chat("go")
            launch.assert_not_called()
            self.assertIn("error", Workspace(root).shell(dict(command="echo"), None).result)
            self.assertEqual(launch.call_count, 1)
            self.assertEqual(launch.call_args.args[0][0], "/usr/bin/bwrap")

    def test_repeated_operations_notice(self):
        model = scripted(*([dict(action="count", text="abc")] * 3), DONE, DONE)
        agent = build_agent(profile("loop_detection", "count", allow=["count"]), backend=model)
        agent.chat("work")
        self.assertIn("repeated three times", model.worker_completion.call_args_list[3].args[0][-1]["content"])
        agent.chat("next")
        self.assertNotIn("repeated three times", str(model.worker_completion.call_args.args))


@unittest.skipUnless(os.getenv("PAVDESK_TEST_BWRAP") == "1", "requires Linux Bubblewrap")
class LiveWorkspaceTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.workspace = Workspace(self.root)

    def test_developer_manifest(self):
        (self.root / "source.py").write_text("def hello(): pass")
        (self.root / "_runtime").mkdir()
        (self.root / "_runtime/hidden.py").write_text("pass")
        model = scripted(dict(action="list_directory"), dict(action="write_file", path="test.txt", text="Привет\r\n"),
                         dict(action="replace_text", path="test.txt", old="Привет", new="Hello"),
                         dict(action="find_text", path="test.txt", pattern="^Hello"),
                         dict(action="read_file", path="test.txt"), dict(action="shell",command="cat test.txt"), DONE)
        assembly = load_modules(MANIFEST, workdir=self.root)()
        agent = Agent(model, loop=TaskLoop(), assembly=assembly, policy=AllowTools(
            "list_directory", "read_file", "find_text", "write_file", "replace_text", "shell", "finish"))
        self.assertEqual(agent.chat("work"), "done")
        first = str(model.worker_completion.call_args_list[0].args[0])
        self.assertIn("hello:1-1", first)
        self.assertNotIn("hidden.py", first)
        results = [r["result"]["value"] for r in agent.read_history() if r["result"]]
        self.assertIn("source.py", results[0]["entries"])
        self.assertEqual(self.root.joinpath("test.txt").read_bytes(), b"Hello\r\n")
        for i in [3, 4]:
            self.assertEqual(results[i]["lines"], ["1: Hello"])
        self.assertEqual(results[5]["stdout"], "Hello\r\n")

    def test_file_boundaries(self):
        with TemporaryDirectory() as outside:
            target = Path(outside) / "private"
            target.write_text("unchanged")
            (self.root / "link").symlink_to(target)
            (self.root / "nested").symlink_to(outside, target_is_directory=True)
            for name in ("../private", "/etc/passwd", "link", "nested/private"):
                self.assertIn("error", self.workspace.call("read_file", {"path":name}))
                self.assertIn("error", self.workspace.call("write_file", dict(path=name, text="x"), writable=True))
            self.assertEqual(target.read_text(), "unchanged")
        source = self.root / "text"
        source.write_text("xx")
        for op, args in [("replace_text", dict(old="x", new="z")), ("write_file", dict(text="bad"))]:
            self.assertIn("error", self.workspace.call(op, dict(path="text", **args), writable=True))
        self.assertEqual(source.read_text(), "xx")

    def test_shell_timeout_and_limits(self):
        with patch.dict(os.environ, {"PAVDESK_API_KEY": "private-value"}):
            result = self.workspace.shell(dict(command='pwd; test -z "$PAVDESK_API_KEY" && test ! -e /home'), None).result
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(result["stdout"], "/work\n")
        self.assertTrue(self.workspace.shell(dict(command="sleep 10", timeout=1), None).result["timed_out"])
        result = self.workspace.shell(dict(command="head -c 100000 /dev/zero"), None).result
        self.assertTrue(result["output_withheld"])
        self.assertEqual(result["stdout"], "")

    def test_reasoning_and_drawio(self):
        save = dict(action="write_code_from_reasoning", destination="test.py", mode="create")
        xml = '<mxfile><diagram><mxGraphModel><root/></mxGraphModel></diagram></mxfile>'
        model = scripted(ProviderTurn(json.dumps(save), "```python\nprint(7)\n```", "stop"),
                         dict(action="drawio_save", output_path="graph.drawio", xml=xml), DONE)
        agent = build_agent(profile("reasoning_code", "drawio", allow=["write_code_from_reasoning", "drawio_save"]),
                            backend=model, workdir=self.root)
        agent.chat("write")
        self.assertEqual((self.root / "test.py").read_text(), "print(7)\n")
        self.assertEqual((self.root / "graph.drawio").read_text(), xml)
        self.assertIn("Saved block references", str(model.worker_completion.call_args.args))

    @unittest.skipUnless(os.getenv("PAVDESK_TEST_OFFICE") == "1", "requires LibreOffice and pyuno")
    def test_writer_and_calc(self):
        def run(op, **args):
            result = self.workspace.call(op, args, writable="output_path" in args, timeout=55)
            self.assertNotIn("error", result)
            if op.startswith("ods_"):
                self.assertEqual(result["engine"], "LibreOffice Calc (headless UNO)")
            return result
        run("odt_create", output_path="test.odt", paragraphs=[{"text": "Test Writer"}])
        with ZipFile(self.root/"test.odt") as doc:
            self.assertIn(b"Test Writer", doc.read("content.xml"))
        run("ods_create", output_path="start.ods")
        revision = run("ods_inspect", path="start.ods")["revision"]
        run("ods_edit", path="start.ods", output_path="saved.ods", revision=revision,
            edits=[dict(sheet="Sheet1", cell="A1", value=7), dict(sheet="Sheet1", cell="B1", formula="=A1*2")])
        cells = run("ods_read", path="saved.ods", sheet="Sheet1", range="A1:B1")["cells"]
        self.assertEqual([cell["value"] for cell in cells], [7,14])
        edits = [dict(sheet="Stock", cell="A1", value=17), dict(sheet="Stock", cell="A2", value=25),
                 dict(sheet="Stock", cell="A3", formula="=A1+A2")]
        run("ods_create", output_path="stock.ods", sheet="Stock", edits=edits)
        refused = self.workspace.call("ods_create", dict(output_path="stock.ods"), writable=True)
        self.assertIn("error", refused)
        cells = run("ods_read", path="stock.ods", sheet="Stock", range="A1:A3")["cells"]
        self.assertEqual([cell["value"] for cell in cells], [17, 25, 42])
        self.assertEqual(cells[-1]["formula"], "=A1+A2")
        for formula in ("MAX(0,A1)", "=MAX(0,A1)"):
            bad = self.workspace.call("ods_create", dict(output_path="retry.ods",
                edits=[dict(sheet="Sheet1", cell="B1", formula=formula)]), writable=True, timeout=55)
            self.assertIn("B1", bad["error"])
            self.assertFalse((self.root / "retry.ods").exists())
        run("ods_create", output_path="retry.ods", edits=[
            dict(sheet="Sheet1", cell="B1", formula="=ROUNDUP(MAX(0;A1)/10;0)"),
            dict(sheet="Sheet1", cell="A1", value=21)])
        cells = run("ods_read", path="retry.ods", sheet="Sheet1", range="B1")["cells"]
        self.assertEqual((cells[0]["type"], cells[0]["value"]), ("FORMULA", 3))
        missing = self.workspace.call("ods_read", dict(path="retry.ods", sheet="Missing", range="A1"), timeout=55)
        self.assertIn("ods_inspect", missing["error"])

    def test_image_preview_reaches_only_next_call(self):
        import base64
        png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
        (self.root / "pixel.png").write_bytes(base64.b64decode(png))
        model = scripted(dict(action="view_image", path="pixel.png"), DONE, DONE)
        agent = build_agent(profile("images", allow=["view_image"]), backend=model, workdir=self.root)
        agent.chat("look")
        agent.chat("more")
        calls = model.worker_completion.call_args_list
        self.assertIn("data:image/jpeg;base64,", str(calls[1].args))
        self.assertNotIn("base64", str(calls[2].args))
        self.assertNotIn("base64", str(agent.read_history()))

    def test_private_web_entry_and_real_workspace_request(self):
        from threading import Thread
        from importlib.resources import files
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen
        from pavdesk_web.server import create_server
        from pavdesk_adapters import ChatProvider
        config = Configurator(defaults(), workdir=self.root)
        with Conversations(Mock(backend_name="test", model="test"), configurator=config) as chats, create_server(chats, 0) as server:
            Thread(target=server.serve_forever, daemon=True).start()
            url, token = server.launch_url.split("#")

            def send(endpoint, auth=token, **data):
                req = Request(url+"api/"+endpoint, json.dumps(data).encode(), {
                    "Content-Type":"application/json", "X-PavDesk-Token":auth})
                with urlopen(req, timeout=4) as response:
                    return json.load(response)
            try:
                with urlopen(url, timeout=4) as response:
                    self.assertNotIn(token, response.read().decode())
                for asset, mime in (("club.webp", "image/webp"), ("pavlusha.webp", "image/webp"),
                                    ("favicon.svg", "image/svg+xml")):
                    with urlopen(url + asset, timeout=4) as response:
                        self.assertEqual(response.headers.get_content_type(), mime)
                        self.assertEqual(response.read(), files("pavdesk_web").joinpath(asset).read_bytes())
                with self.assertRaises(HTTPError) as error:
                    send("state", auth="")
                self.assertEqual(error.exception.code, 403)
                key = send("state")["id"]
                info = send("config", id=key)
                self.assertIn("read_file", info["modules"]["filesystem"]["tools"])
                p = profile("filesystem", allow=["write_file"])
                self.assertIn("write_file", send("preview", profile=p)["system"])
                selected = send("create", profile=p)["id"]
                output = dict(action="write_file", path="hello.txt", text="demo")
                model = scripted(output, DONE)
                with patch.object(ChatProvider, "worker_completion", model.worker_completion):
                    send("chat", id=selected, text="go")
                    state = send("state", id=selected)
                    while state["busy"]:
                        state = send("state", id=selected, after=state["version"], revision=state["revision"])
                self.assertEqual(state["turns"][0]["answer"], "done")
                self.assertEqual((self.root / "hello.txt").read_text(), "demo")
            finally:
                server.shutdown()


class ExpertTests(unittest.TestCase):
    def test_only_explicit_text_sent_without_credentials(self):
        from io import BytesIO
        p = profile("expert", allow=["ask_expert"])
        p["modules"]["expert"] = dict(base_url="http://127.0.0.1:8081/v1", model="advisor")
        model = scripted(dict(action="ask_expert", question="Question", context="Excerpt"), DONE)
        response = {"choices": [{"message": {"content": "Advice"}}]}
        with patch.dict(os.environ, {"EXPERT_API_KEY":"private-value"}), patch(
                "urllib.request.urlopen", return_value=BytesIO(json.dumps(response).encode())) as send:
            agent = build_agent(p, backend=model)
            agent.chat("private conversation")
        req = send.call_args.args[0]
        self.assertNotIn("Authorization", req.headers)
        self.assertNotIn("private conversation", req.data.decode())
        self.assertEqual(json.loads(req.data)["model"], "advisor")
        self.assertEqual(agent.read_history()[0]["result"]["value"]["answer"], "Advice")
        p["modules"]["expert"]["base_url"] = "https://other.invalid/v1"
        with self.assertRaises(ConfigError):
            preview(p)
