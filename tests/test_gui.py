import base64
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import Mock, patch

from pavdesk_config import build_agent, defaults, preview
from pavdesk_conversations import Conversation
from pavdesk_modules import load_modules
from pavdesk_modules.gui import Gui, SPECS, validate_gui_action, GuiError
from pavdesk_modules.sandbox import Workspace
from pavlusha_core.types import AgentError, ProviderTurn


def response(name, **args):
    return ProviderTurn(json.dumps(dict(action=name, **args)), "", "stop")


def profile(*allow):
    return dict(defaults(), loop="task", modules={"gui": {}, "finish": {}}, allow=[*allow, "finish"])


class GuiTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_preview_and_denial_do_not_launch(self):
        with patch("subprocess.Popen", side_effect=AssertionError):
            tools = preview(profile())["tools"]
            self.assertEqual({tool["name"] for tool in tools if not tool["allowed"]}, set(SPECS))
            model = Mock()
            model.worker_completion.return_value = response("gui_start", command="true")
            agent = build_agent(profile(), workdir=self.root, backend=model)
            self.addCleanup(agent.close)
            with self.assertRaisesRegex(AgentError, "not permitted"):
                agent.chat("try")
            assembly = load_modules(Path(__file__).parents[1] / "examples/gui.modules.json", workdir=self.root)()
            self.assertIn("gui", assembly.names)
            assembly.close()

    def test_input_bounds(self):
        for action in (dict(action="click", x=800, y=0), dict(action="type_text", text="a\nb"),
                       dict(action="press_key", key="enter", modifiers=["alt", "alt"]),
                       dict(action="hold_key", key="space", duration=3), dict(action="view_gui", delay=11)):
            with self.assertRaises(GuiError):
                validate_gui_action(action)

    def test_missing_display_recovers(self):
        with patch("pavdesk_modules._gui.ensure_gui_dependencies", side_effect=GuiError("missing")):
            gui = Gui(Workspace(self.root))
            self.assertIn("error", gui.call("gui_start", {"command": "true"}).result)
            self.assertIsNone(gui.private)
            self.assertIsNone(gui.worker)

    @unittest.skipUnless(os.getenv("PAVDESK_TEST_GUI"), "requires private Xvfb and xev")
    def test_real_input_across_threads(self):
        gui = Gui(Workspace(self.root))
        self.addCleanup(gui.close)
        command = "exec stdbuf -oL xev -geometry 600x400+0+0 > events"
        result = {}
        worker = Thread(target=lambda: result.update(gui.call("gui_start", {"command": command}).result))
        worker.start()
        worker.join()
        self.assertEqual(result.get("state"), "alive", result)
        display = gui.runtime.display.server
        app = gui.runtime.process
        self.assertFalse(gui.call("view_gui", {}).result.get("error"))
        for name in ("click", "double_click", "right_click"):
            self.assertEqual(gui.call(name, dict(x=90, y=80, delay=.05)).result.get("state"), "alive")
        for name, args in (("drag", dict(x1=90, y1=80, x2=120, y2=90)), ("type_text", dict(text="Hi")),
                           ("press_key", dict(key="a", modifiers=["ctrl"])), ("hold_key", dict(key="left", duration=.1))):
            self.assertNotIn("error", gui.call(name, dict(args, delay=.05)).result)
        self.assertEqual(gui.call("gui_close", {}).result["state"], "closed")
        self.assertIsNotNone(display.poll())
        self.assertIsNotNone(app.poll())
        events = (self.root / "events").read_text()
        self.assertGreaterEqual(events.count("ButtonPress"), 5)
        self.assertEqual(events.count("ButtonPress"), events.count("ButtonRelease"))
        self.assertGreaterEqual(events.count("KeyPress"), 5)
        self.assertEqual(events.count("KeyPress"), events.count("KeyRelease"))

    @unittest.skipUnless(os.getenv("PAVDESK_TEST_GUI"), "requires private Xvfb and Epiphany")
    def test_private_site_and_transient_frame(self):
        from PIL import Image
        (self.root / "index.html").write_text('<body style="background:#18487b">PavDesk GUI</body>')
        command = ("python3 -m http.server 8000 --bind 127.0.0.1 >/tmp/server.log 2>&1 & "
                   "exec pavlusha-browser http://127.0.0.1:8000/")
        model = Mock(backend_name="mock", model="test")
        model.worker_completion.side_effect = [response("gui_start", command=command, delay=5),
                                              response("gui_close"), response("finish", summary="done")]
        agent = build_agent(profile("gui_start", "gui_close"), workdir=self.root, backend=model)
        self.addCleanup(agent.close)
        chat = Conversation(model, agent=agent, task=True)
        chat.command("chat", {"text": "test"})
        with chat.condition:
            self.assertTrue(chat.condition.wait_for(lambda: chat.cancel is None, 25))
        self.assertEqual(chat.snapshot()["turns"][0]["answer"], "done")
        self.assertGreater(chat.snapshot()["image_version"], 0)
        self.assertIn("image_url", str(model.worker_completion.call_args_list[1].args))
        self.assertNotIn("image_url", str(model.worker_completion.call_args_list[2].args))
        self.assertNotIn("base64", json.dumps(agent.export_state()))
        with Image.open(io.BytesIO(base64.b64decode(chat.last_image.split(",")[1]))) as frame:
            self.assertEqual(frame.size, (800, 600))
            self.assertEqual(frame.convert("RGB").getpixel((400, 400)), (24, 72, 123))
        chat.command("reset", {})
        self.assertIsNone(chat.last_image)

    @unittest.skipUnless(os.getenv("PAVDESK_TEST_GUI"), "requires private Xvfb")
    def test_isolation_and_shutdown(self):
        first, second = Gui(Workspace(self.root)), Gui(Workspace(self.root))
        for gui in (first, second):
            self.addCleanup(gui.close)
            result = gui.call("gui_start", {"command": "test ! -e /dev/nvidiactl && exec sleep 60"}).result
            self.assertEqual(result.get("state"), "alive", result)
        self.assertNotEqual(first.runtime.display.number, second.runtime.display.number)
        process = first.runtime.process
        display = first.runtime.display.server
        folder = Path(first.private.name)
        first.close()
        self.assertIsNotNone(display.poll())
        self.assertIsNotNone(process.poll())
        self.assertFalse(folder.exists())
        self.assertEqual(second.call("view_gui", {}).result["state"], "alive")
