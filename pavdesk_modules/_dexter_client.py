"""Linux XTEST client for Steelman Labs Dexter-1, binary protocol 106."""
import io
import json
import math
import os
import signal
import sys
import time
from uuid import uuid4

# The private 800x600 display is scaled to a supported grid of the same aspect ratio.
RECT = dict(x=0, y=0, w=1024, h=768)
PROTOCOL = 106
MAX_STEPS = 64
WARMUP_SECONDS = 90
ACTION_SECONDS = 20


def rows_for(message):
    rows = message["rows"]
    if not isinstance(rows, list) or not 1 <= len(rows) <= 16:
        raise ValueError
    for row in rows:
        if (not isinstance(row, list) or len(row) != 5
                or any(type(v) not in (int, float) or not math.isfinite(v) for v in row)
                or any(not 0 <= v <= 1 for v in row[:4]) or not -1 <= row[4] <= 1):
            raise ValueError
    return rows


class Pointer:
    def __init__(self, display):
        self.display = display
        self.root = display.screen().root
        geometry = self.root.get_geometry()
        self.w, self.h = geometry.width, geometry.height
        self.buttons = set()
        self.scroll = 0

    def capture(self):
        from PIL import Image
        from Xlib import X
        data = self.root.get_image(0, 0, self.w, self.h, X.ZPixmap, 0xffffffff)
        image = Image.frombytes("RGB", (self.w, self.h), data.data, "raw", "BGRX")
        buf = io.BytesIO()
        image.resize((RECT["w"], RECT["h"]), Image.Resampling.BILINEAR).save(buf, "JPEG", quality=90)
        return buf.getvalue()

    def state(self):
        pointer = self.root.query_pointer()
        scroll, self.scroll = self.scroll, 0
        return [pointer.root_x / self.w, pointer.root_y / self.h,
                float(1 in self.buttons), float(3 in self.buttons), float(scroll)]

    def release(self):
        from Xlib import X
        from Xlib.ext import xtest
        for button in self.buttons:
            xtest.fake_input(self.display, X.ButtonRelease, button)
        self.buttons.clear()
        self.display.sync()

    def play(self, row):
        from Xlib import X
        from Xlib.ext import xtest
        x, y, left, right, scroll = row
        target = {button for button, value in ((1, left), (3, right)) if value > .5}
        # Release at the last commanded position, avoiding an unintended drag.
        if self.buttons - target:
            self.release()
        else:
            xtest.fake_input(self.display, X.MotionNotify,
                             x=min(round(x * self.w), self.w - 1), y=min(round(y * self.h), self.h - 1))
        for button in target - self.buttons:
            self.buttons.add(button)
            xtest.fake_input(self.display, X.ButtonPress, button)
        if abs(scroll) >= .5:
            button = 4 if scroll > 0 else 5
            xtest.fake_input(self.display, X.ButtonPress, button)
            xtest.fake_input(self.display, X.ButtonRelease, button)
            self.scroll = scroll
        self.display.sync()


def drive(ws, pointer, instruction):
    import msgpack
    session = uuid4().hex

    def send(kind, **data):
        ws.send(msgpack.packb(dict(type=kind, **data), use_bin_type=True))

    def receive(kind, timeout=3):
        data = msgpack.unpackb(ws.recv(timeout=timeout), raw=False)
        if data["type"] != kind:
            raise ValueError
        if kind in ("session_ready", "obs_ack", "actions", "session_ended") and data["session_id"] != session:
            raise ValueError
        return data

    send("config", protocol_version=PROTOCOL, package_version="0.1.0", platform="linux", features=[])
    config = receive("server_config")
    hz = config["control_hz"]
    stride = config["image_schedule"]["request_stride"]
    if (config["protocol_version"] != PROTOCOL or config["combine"]["name"] != "play_steps"
            or type(hz) is not int or not 1 <= hz <= 60 or type(stride) is not int or not 1 <= stride <= 16):
        raise ValueError
    send("view", wanted=RECT, display=RECT)
    if receive("view_set")["capture"] != RECT:
        raise ValueError
    send("warmup", frame=pointer.capture())
    # Cold CUDA compilation can take longer than the entire mouse action.
    receive("warmup_done", WARMUP_SECONDS)
    send("session_begin", session_id=session)
    receive("session_ready")
    send("instruction", session_id=session, text=instruction, frame_id=0)
    started = time.monotonic()
    frame = steps = 0
    status = "limit"
    while frame < MAX_STEPS * stride and time.monotonic() - started < ACTION_SECONDS:
        # Keep exactly one prediction in flight. All intervening captures carry
        # mouse history, without requesting additional predictions.
        tick = time.monotonic()
        send("obs", session_id=session, frame=pointer.capture(), state=pointer.state(),
             frame_id=frame, t=tick - started, request=frame % stride == 0)
        if receive("obs_ack")["frame_id"] != frame:
            raise ValueError
        if frame % stride == 0:
            action = receive("actions", 5)
            if action["read_frame_id"] != frame:
                raise ValueError
            rows = rows_for(action)
            if len(rows) != stride or action["step_status"] not in ("none", "complete", "impossible"):
                raise ValueError
            steps += 1
            if action["step_status"] == "impossible":
                status = "impossible"
                break
        if time.monotonic() - started >= ACTION_SECONDS:
            break
        pointer.play(rows[frame % stride])
        frame += 1
        if frame % stride == 0 and action["step_status"] == "complete":
            status = "complete"
            break
        time.sleep(max(0, tick + 1 / hz - time.monotonic()))
    pointer.release()
    send("session_end", session_id=session)
    receive("session_ended")
    return dict(status=status, steps=steps, seconds=round(time.monotonic() - started, 2))


def main():
    try:
        import msgpack
        from websockets.exceptions import ConnectionClosed
        from websockets.sync.client import connect
        from Xlib.display import Display
    except ImportError:
        return {"error": "Install the PavDesk dexter extra."}
    args = json.load(sys.stdin)
    if not os.environ.get("XAUTHORITY") or not os.environ.get("DISPLAY", "").startswith(":"):
        raise ValueError
    headers = {"Authorization": "Bearer " + args["key"]} if args["key"] else {}
    endpoint = f"ws://127.0.0.1:{args['port']}/ws"
    try:
        display = Display()
        try:
            pointer = Pointer(display)
            if not pointer.root.query_tree().children:
                return {"error": "No application window on the private display. No input sent."}
            with connect(endpoint, additional_headers=headers, proxy=None, compression=None,
                         open_timeout=3, close_timeout=.5, max_size=65536) as ws:
                try:
                    return drive(ws, pointer, args["instruction"])
                finally:
                    pointer.release()
        finally:
            display.close()
    except ConnectionRefusedError:
        return {"error": "Local Dexter server is not listening on the configured port."}
    except ConnectionClosed as exc:
        # Never pass arbitrary server text or credentials into the conversation.
        errors = {1008: "Dexter is busy with another session.",
                  4401: "Dexter rejected the server key.",
                  1011: "Dexter inference failed. Check the server log."}
        code = exc.rcvd.code if exc.rcvd else None
        return {"error": errors.get(code, "Dexter disconnected. Check the display before retrying.")}


def stop(signum, frame):
    raise SystemExit(1)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop)
    try:
        print(json.dumps(main()))
    except TimeoutError:
        print(json.dumps({"error": "Dexter timed out. Check the display before retrying."}))
    except Exception:
        print(json.dumps({"error": "Check the local Dexter server, key and protocol 106."}))
