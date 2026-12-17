import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import Mock, patch

from pavdesk_config import ConfigError, Configurator, defaults, preview
from pavdesk_conversations.security import Security
from pavdesk_modules import load_modules
from pavdesk_modules import dexter, gui
from pavdesk_modules._dexter_client import rows_for
from pavdesk_modules.sandbox import Workspace


def profile():
    return dict(defaults(), loop="task", modules={"dexter": {}, "gui": {}, "finish": {}},
                allow=["gui_start", "gui_act", "gui_close", "finish"])


class DexterTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_preview_launch_and_security(self):
        with patch("subprocess.Popen", side_effect=AssertionError):
            tools = preview(profile())["tools"]
            self.assertIn("gui_act", {t["name"] for t in tools if t["allowed"]})
            config = Configurator(defaults(), workdir=self.root, dexter_port=8765)
            config.validate(profile())
            other = Configurator(defaults(), workdir=self.root, dexter_port=8764)
            self.assertNotEqual(config.workspace_id(profile()), other.workspace_id(profile()))
            with self.assertRaises(ConfigError):
                Configurator(defaults(), workdir=self.root).validate(profile())
            with self.assertRaises(ConfigError):
                config.validate(dict(profile(), modules={"dexter": {}}))
            policy = Security(None, config.workspace)
            for network, programs, workspace in [(False, True, True), (True, True, True),
                                                  (True, False, True), (True, True, False)]:
                old = policy.settings
                rules = dict(old["sandbox"], shell_network=network, programs=programs)
                policy.save(dict(old, sandbox=rules, workspace=workspace), old)
                self.assertEqual(policy.ordinary("gui_act"), network and programs and workspace)

    def test_private_gui_required_and_manifest_isolated(self):
        path = Path(__file__).parents[1] / "examples/dexter.modules.json"
        build = load_modules(path, workdir=self.root, dexter_port=8765)
        first, second = build(), build()
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        self.assertIsNot(first._modules["gui"], second._modules["gui"])
        tool = first._modules["dexter"].contribution.tools[0]
        with patch("subprocess.Popen", side_effect=AssertionError):
            self.assertIn("error", tool.invoke({"instruction": "Click OK"}, None).result)
        self.assertNotIn("port", tool.arguments["properties"])

    def test_malformed_predictions(self):
        for bad in [[], [[0]*4], [[0]*5]*17, [[2, 0, 0, 0, 0]], [[0, 0, 1, 0, float("nan")]],
                    [[0, 0, True, 0, 0]], [[0, 0, 1, 0, 2]]]:
            with self.assertRaises(ValueError):
                rows_for({"rows": bad})

    @unittest.skipUnless(os.getenv("PAVDESK_TEST_DEXTER"), "requires dexter extra, Xvfb and xev")
    def test_cold_warmup_has_separate_timeout_before_any_input(self):
        import msgpack
        from pavdesk_modules._dexter_client import drive, RECT

        ws, pointer = Mock(), Mock()
        pointer.capture.return_value = b"frame"
        ws.recv.side_effect = [
            msgpack.packb(dict(type="server_config", control_hz=30, protocol_version=106,
                               combine={"name": "play_steps"}, image_schedule={"request_stride": 4})),
            msgpack.packb(dict(type="view_set", capture=RECT)),
            TimeoutError(),
        ]
        with self.assertRaises(TimeoutError):
            drive(ws, pointer, "Click Apply")
        self.assertEqual(ws.recv.call_args.kwargs["timeout"], 90)
        self.assertEqual([msgpack.unpackb(call.args[0])["type"] for call in ws.send.call_args_list],
                         ["config", "view", "warmup"])
        pointer.play.assert_not_called()

    @unittest.skipUnless(os.getenv("PAVDESK_TEST_DEXTER"), "requires dexter extra, Xvfb and xev")
    def test_private_display_over_websocket(self):
        import io
        import msgpack
        from PIL import Image
        from websockets.sync.server import serve
        errors = []
        pressed = Event()

        def handler(ws):
            def recv(kind):
                msg = msgpack.unpackb(ws.recv(timeout=5))
                self.assertEqual(msg["type"], kind)
                return msg

            def send(kind, **fields):
                ws.send(msgpack.packb(dict(type=kind, **fields)))

            try:
                self.assertEqual(ws.request.path, "/ws")
                self.assertEqual(ws.request.headers["Authorization"], "Bearer sample")
                self.assertEqual(recv("config")["protocol_version"], 106)
                send("server_config", control_hz=30, protocol_version=106, combine={"name": "play_steps"},
                     image_schedule={"request_stride": 4})
                send("view_set", capture=recv("view")["wanted"])
                self.assertEqual(Image.open(io.BytesIO(recv("warmup")["frame"])).size, (1024, 768))
                send("warmup_done")
                sid = recv("session_begin")["session_id"]
                send("session_ready", session_id=sid)
                task = recv("instruction")["text"]
                for frame in range(8):
                    obs = recv("obs")
                    self.assertEqual(obs["session_id"], sid)
                    self.assertEqual(obs["request"], frame % 4 == 0)
                    send("obs_ack", session_id=sid, frame_id=frame)
                    if frame == 1 and task == "Hold":
                        pressed.set()
                        for _ in ws:
                            pass
                        return
                    if frame % 4 == 0:
                        rows = [[.15, .20, 1, 0, 0], [.25, .30, 1, 0, 0], [.25, .30, 0, 0, 0], [.25, .30, 0, 0, -1]]
                        if frame:
                            rows = [[.25, .30, 0, 0, 0]] * 4
                        send("actions", session_id=sid, read_frame_id=frame, rows=rows,
                             step_status="complete" if frame else "none")
                self.assertEqual(recv("session_end")["session_id"], sid)
                send("session_ended", session_id=sid)
            except Exception as exc:
                if not pressed.is_set():
                    errors.append(exc)

        with serve(handler, "127.0.0.1", 0) as server, patch.dict(os.environ, DEXTER_SERVER_KEY="sample"):
            Thread(target=server.serve_forever, daemon=True).start()
            context = {"workspace": Workspace(self.root, dexter_port=server.socket.getsockname()[1])}
            screen = gui.create_extension(settings={}, context=context)
            self.addCleanup(screen.close)
            tool = dexter.create_extension(settings={}, context=context).contribution.tools[0]
            screen.call("gui_start", {"command": "exec sleep 60"})
            result = tool.invoke({"instruction": "Click OK"}, Mock(should_cancel=None)).result
            self.assertIn("No application window", result["error"])
            screen.call("gui_close", {})
            cmd = "exec stdbuf -oL xev -geometry 600x400+0+0 > events"
            self.assertEqual(screen.call("gui_start", {"command": cmd}).result.get("state"), "alive")
            result = tool.invoke({"instruction": "Drag"}, Mock(should_cancel=None)).result
            self.assertFalse(errors, errors)
            self.assertEqual(result.get("status"), "complete", result)
            self.assertEqual(result["steps"], 2)
            self.assertIn("after view_gui", screen.pending.text)
            result = tool.invoke({"instruction": "Hold"}, Mock(should_cancel=pressed.is_set)).result
            self.assertTrue(pressed.is_set(), result)
            self.assertIn("interrupted", result["error"])
            events = (self.root / "events").read_text()
            self.assertIn("root:(120,120)", events)
            self.assertIn("root:(200,180)", events)
            self.assertIn("button 5", events)
            self.assertGreaterEqual(events.count("ButtonPress"), 3)
            self.assertEqual(events.count("ButtonPress"), events.count("ButtonRelease"))

    @unittest.skipUnless(os.getenv("PAVDESK_TEST_DEXTER_PORT"), "requires a live local Dexter server and GTK 3")
    def test_live_model_selects_named_buttons(self):
        """Script the planner only. Dexter must locate and click the three GTK buttons."""
        port = int(os.environ["PAVDESK_TEST_DEXTER_PORT"])
        (self.root / "sample.py").write_text("""
import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk

window = Gtk.Window()
window.set_default_size(800, 600)
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=36)
box.set_border_width(85)
window.add(box)
label = Gtk.Label()
label.set_markup('<span size="24000" weight="bold">Project preferences</span>')
box.pack_start(label, False, False, 0)

def click(button):
    name = button.get_label()
    with open("clicked", "a") as log:
        print(name, file=log)
    label.set_text(name + " clicked")

for name in ("Apply", "Cancel", "Reset"):
    button = Gtk.Button(label=name)
    button.set_size_request(200, 62)
    button.connect("clicked", click)
    box.pack_start(button, False, False, 0)
window.show_all()
Gtk.main()
""", encoding="utf-8")
        context = {"workspace": Workspace(self.root, dexter_port=port)}
        screen = gui.create_extension(settings={}, context=context)
        self.addCleanup(screen.close)
        tool = dexter.create_extension(settings={}, context=context).contribution.tools[0]
        state = screen.call("gui_start", {"command": "exec /usr/bin/python3 sample.py", "delay": 1}).result
        self.assertEqual(state.get("state"), "alive", state)
        log = self.root / "clicked"
        for name in ("Apply", "Reset", "Cancel"):
            with self.subTest(button=name):
                before = log.read_text().splitlines() if log.exists() else []
                result = tool.invoke({"instruction": f'Click the "{name}" button.'}, Mock(should_cancel=None)).result
                actual = log.read_text().splitlines() if log.exists() else []
                print(f"Dexter {name} {result} events={actual}", flush=True)
                self.assertEqual(actual, before + [name], result)
                self.assertEqual(result.get("status"), "complete", result)
