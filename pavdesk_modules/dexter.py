"""One bounded mouse instruction on the GUI module's private display."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from pavlusha_core.tools import Outcome, declare
from ._dexter_client import ACTION_SECONDS, WARMUP_SECONDS
from .assembly import Contribution
from .builtin import StaticModule


def _run(display, port, instruction, cancelled):
    if not display.server or display.server.poll() is not None or not display.number:
        return {"error": "Private display unavailable."}
    # Use the same isolated Xauthority environment as gui_helper. Keep credentials
    # out of argv, the model's arguments, the workspace and saved profiles.
    payload = json.dumps(dict(port=port, instruction=instruction,
                              key=os.getenv("DEXTER_SERVER_KEY"))).encode()
    command = [sys.executable, "-IB", str(Path(__file__).with_name("_dexter_client.py"))]
    deadline = time.monotonic() + WARMUP_SECONDS + ACTION_SECONDS + 10
    with subprocess.Popen(command, env=display.environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, start_new_session=True) as child:
        try:
            while True:
                if (cancelled and cancelled()) or display.server.poll() is not None or time.monotonic() >= deadline:
                    child.terminate()
                    try:
                        child.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        child.kill()
                    return {"error": "Dexter interrupted. Check the display before retrying."}
                try:
                    output, _ = child.communicate(input=payload, timeout=.08)
                    break
                except subprocess.TimeoutExpired:
                    payload = None
        finally:
            if child.poll() is None:
                child.kill()
        if child.returncode:
            return {"error": "Dexter helper failed."}
        return json.loads(output)


def create_extension(*, settings, context):
    gui = context.get("services", {}).get("gui")
    if settings or gui is None:
        raise ValueError("Enable GUI before Dexter. Dexter takes no settings.")
    port = getattr(gui.workspace, "dexter_port", None)
    if not port and not context.get("preview"):
        raise ValueError("Dexter requires --dexter-port.")

    def invoke(args, ctx):
        instruction = args["instruction"].strip()
        if not instruction:
            return Outcome({"error": "Provide a short mouse instruction."})
        display = gui.active_display
        if display is None:
            return Outcome({"error": "Start a private application with gui_start first."})
        try:
            result = gui.worker.submit(_run, display, port, instruction, ctx.should_cancel).result()
        except (OSError, ValueError):
            result = {"error": "Dexter helper unavailable."}
        # Always show the actual result, including after a partially applied gesture.
        view = gui.call("view_gui", {"delay": .1}).result
        return Outcome(dict(result, action="gui_act", display=view.get("state", "unavailable")))

    tool = declare("gui_act", "Ask local Dexter to perform one mouse gesture on the private GUI. "
                   "Use a short English instruction describing a visible target. Verify the resulting screenshot. "
                   "Use type_text or press_key separately for keyboard input.",
                   {"instruction": {"type": "string", "minLength": 1, "maxLength": 300}}, ("instruction",), invoke)
    return StaticModule("dexter", Contribution(tools=(tool,)))
