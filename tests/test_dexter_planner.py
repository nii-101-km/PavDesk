"""Optional end-to-end check with both local models and a disposable GTK app."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from pavdesk_config import Configurator, defaults
from pavdesk_conversations.security import Security


APP = """
import gi
import secrets
gi.require_version("Gtk", "3.0")
from pathlib import Path
from gi.repository import Gtk, GLib

window = Gtk.Window()
window.set_default_size(800, 600)
box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=30)
box.set_border_width(85)
window.add(box)

def page(title, choices):
    for child in box.get_children():
        child.destroy()
    label = Gtk.Label()
    label.set_markup('<span size="21000" weight="bold">' + title + '</span>')
    box.pack_start(label, False, False, 0)
    for name in choices:
        button = Gtk.Button(label=name)
        button.set_size_request(200, 66)
        button.connect("clicked", click)
        box.pack_start(button, False, False, 0)
    window.show_all()

def click(button):
    name = button.get_label()
    with open("events", "a") as log:
        print(name, file=log)
    if name == "Save changes":
        code = str(secrets.randbelow(900000) + 100000)
        with open("receipt", "w") as receipt:
            receipt.write(code)
        page("Schedule saved. Code: " + code, [])
    elif name == "Back":
        start()
    else:
        page("Backup schedule: " + name, ["Back", "Save changes"])

def start():
    page("Backup schedule", ["Hourly", "Weekly", "Daily"])

def refresh():
    if not Path("refresh").exists():
        return True
    page("Schedule updated. Code: " + Path("refresh").read_text(), [])
    Path("updated").touch()
    return False

start()
GLib.timeout_add(100, refresh)
Gtk.main()
"""


@unittest.skipUnless(os.getenv("PAVDESK_TEST_QWEN_DEXTER"), "requires Qwen vision, Dexter, Xvfb and GTK 3")
class PlannerTests(unittest.TestCase):
    def test_schedule(self):
        with TemporaryDirectory() as root:
            work = Path(root)
            (work / "schedule.py").write_text(APP)
            config = Configurator(defaults(), workdir=work, dexter_port=int(os.environ["PAVDESK_TEST_QWEN_DEXTER"]))
            security = Security(None, config.workspace)
            old = security.settings
            security.save(dict(old, sandbox=dict(old["sandbox"], shell_network=True)), old)
            grants = ["view_gui", "gui_act", "finish"]
            profile = dict(defaults(), loop="task", modules={"gui": {}, "dexter": {}, "finish": {}},
                           allow=grants, temperature=0.1)
            agent = config.build(profile, tool_filter=lambda name: name in grants and security.ordinary(name))
            agent.model.reasoning_effort = "low"
            agent.max_steps = 24
            try:
                # The fixture alone can launch the application. Neither model receives a shell.
                gui = agent._assembly._modules["gui"]
                state = gui.call("gui_start", {"command": "exec /usr/bin/python3 schedule.py", "delay": 1}).result
                self.assertEqual(state.get("state"), "alive", state)
                started = time.monotonic()
                frames = []

                def observe(kind, data):
                    if kind == "request":
                        frames.append(sum(part["type"] == "image_url" for m in data["messages"]
                                          if isinstance(m["content"], list) for part in m["content"]))
                    if kind == "action_completed":
                        print(round(time.monotonic() - started, 2), data["call"], data["result"]["value"], flush=True)

                answer = agent.chat("Приложение уже открыто. Посмотри на экран, настрой ежедневное резервное "
                                    "копирование и сохрани изменения. Назови код подтверждения с экрана.",
                                    on_event=observe)
                events = work / "events"
                clicks = events.read_text().splitlines() if events.exists() else []
                print("Answer:", answer, "Clicks:", clicks, flush=True)
                self.assertEqual(clicks, ["Daily", "Save changes"])
                code = (work / "receipt").read_text()
                self.assertIn(code, answer)
                self.assertEqual(set(frames), {1})
                frames.clear()
                updated = str(100000 + (int(code) % 900000))
                (work / "next").write_text(updated)
                (work / "next").rename(work / "refresh")
                deadline = time.monotonic() + 3
                while not (work / "updated").exists() and time.monotonic() < deadline:
                    time.sleep(.05)
                self.assertTrue((work / "updated").exists())
                answer = agent.chat("Какой код сейчас виден на экране? Только цифры.", on_event=observe)
                self.assertEqual(set(frames), {1})
                self.assertIn(updated, answer)
            finally:
                agent.close()
