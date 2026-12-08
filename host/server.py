"""Remote desktop host agent.

Captures each monitor, streams it as JPEG frames over a WebSocket, and injects
mouse/keyboard input sent by the phone/tablet web client.

Run:  python server.py [--port 8443] [--pin 123456] [--headless] [--no-tls] [--cert cert.pem --key key.pem]
"""
import argparse
import asyncio
import collections
import hashlib
import hmac
import io
import ipaddress
import json
import math
import os
import secrets
import socket
import ssl
import sys
import threading
import time
from pathlib import Path

# Must happen before any capture/input library touches the display, otherwise
# Windows reports scaled (wrong) coordinates on monitors with 125%/150% scaling.
if sys.platform == "win32":
    import ctypes

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per-monitor DPI aware
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

import mss
from concurrent.futures import ThreadPoolExecutor

from aiohttp import WSMsgType, web
import numpy as np
from PIL import Image
from pynput import keyboard, mouse

import audio
import capture_dxgi
import changes
import clipboard
import files
import local_mouse

if getattr(sys, "frozen", False):  # PyInstaller bundle
    CLIENT_DIR = Path(sys._MEIPASS) / "client"
else:
    CLIENT_DIR = Path(__file__).resolve().parent.parent / "client"

APP_NAME = "RemoteDesktopHost"
MAX_LOGIN_FAILURES = 5
LOCKOUT_SECONDS = 60

# mss 10 renamed the factory; keep older releases working too.
new_mss = getattr(mss, "MSS", None) or mss.mss

_tls = threading.local()


def _close_sct():
    sct = getattr(_tls, "sct", None)
    if sct is not None:
        sct.close()
        _tls.sct = None


mouse_ctl = mouse.Controller()
kbd_ctl = keyboard.Controller()

BUTTONS = {"left": mouse.Button.left, "right": mouse.Button.right, "middle": mouse.Button.middle}

KEYS = {
    "enter": keyboard.Key.enter, "backspace": keyboard.Key.backspace, "tab": keyboard.Key.tab,
    "esc": keyboard.Key.esc, "space": keyboard.Key.space, "delete": keyboard.Key.delete,
    "up": keyboard.Key.up, "down": keyboard.Key.down, "left": keyboard.Key.left, "right": keyboard.Key.right,
    "home": keyboard.Key.home, "end": keyboard.Key.end,
    "pageup": keyboard.Key.page_up, "pagedown": keyboard.Key.page_down,
    "ctrl": keyboard.Key.ctrl, "alt": keyboard.Key.alt, "shift": keyboard.Key.shift,
    "win": keyboard.Key.cmd, "capslock": keyboard.Key.caps_lock,
    **{f"f{i}": getattr(keyboard.Key, f"f{i}") for i in range(1, 13)},
}
for _name in ("insert", "print_screen", "menu"):
    if hasattr(keyboard.Key, _name):
        KEYS[_name.replace("_", "")] = getattr(keyboard.Key, _name)


def data_dir():
    base = Path(os.environ.get("APPDATA") or Path.home() / ".config") / APP_NAME
    base.mkdir(parents=True, exist_ok=True)
    return base


def resolve_key(name):
    if name in KEYS:
        return KEYS[name]
    if len(name) == 1:
        return keyboard.KeyCode.from_char(name)
    raise ValueError(f"unknown key {name!r}")


def shrink(img, max_width):
    """Make a picture fit max_width cheaply.

    A smooth resize to an arbitrary width costs ~4x more CPU than the JPEG
    encode itself (2560 -> 1920: ~37 ms vs ~10 ms). Halving/thirding with
    Image.reduce averages whole pixel blocks and takes ~5 ms, and pinch-zoom
    fetches full-resolution detail anyway, so prefer whole-number steps.
    """
    k = shrink_factor(img.width, max_width)
    return img if k == 1 else img.reduce(k)


def shrink_factor(width, max_width):
    ratio = width / max_width
    if ratio < 1.5:
        return 1  # e.g. 2560 for a 1920 screen: send it sharp rather than pay for a resize
    return max(2, math.floor(ratio + 0.5))


class CpuMeter:
    """This process's CPU use, as % of the whole PC (like Task Manager)."""

    def __init__(self):
        self.last = (time.monotonic(), time.process_time())
        self.value = 0

    def percent(self):
        now = (time.monotonic(), time.process_time())
        wall, cpu = now[0] - self.last[0], now[1] - self.last[1]
        if wall >= 0.5:
            self.value = round(100 * cpu / wall / (os.cpu_count() or 1))
            self.last = now
        return self.value


cpu_meter = CpuMeter()


def list_monitors():
    with new_mss() as sct:
        mons = sct.monitors
    out = []
    for i, m in enumerate(mons):
        out.append({
            "index": i,
            "name": "All monitors" if i == 0 else f"Monitor {i}",
            "left": m["left"], "top": m["top"], "width": m["width"], "height": m["height"],
        })
    return out


class Auth:
    """Every connection needs the PIN unless the phone chose "remember this device".
    Remembered devices are stored as SHA-256 hashes of their tokens; other tokens
    live only in memory and die when the host restarts."""

    def __init__(self, pin, store_path=None):
        self.pin = pin
        self.store_path = store_path
        self.devices = {}
        self.sessions = set()
        self.failures = 0
        self.locked_until = 0.0
        self.lock = threading.Lock()
        if store_path and Path(store_path).exists():
            try:
                self.devices = json.loads(Path(store_path).read_text())
            except Exception as e:
                print(f"could not read paired devices: {e}")

    @staticmethod
    def _hash(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def _save(self):
        if self.store_path:
            Path(self.store_path).write_text(json.dumps(self.devices, indent=1))

    def login(self, pin, device_name="", remember=False):
        now = time.monotonic()
        with self.lock:
            if now < self.locked_until:
                return None, int(self.locked_until - now) + 1
            if hmac.compare_digest(str(pin).encode(), self.pin.encode()):
                self.failures = 0
                token = secrets.token_urlsafe(32)
                h = self._hash(token)
                if remember:
                    self.devices[h] = {"name": str(device_name)[:80], "paired": int(time.time())}
                    self._save()
                else:
                    self.sessions.add(h)
                return token, 0
            self.failures += 1
            if self.failures >= MAX_LOGIN_FAILURES:
                self.failures = 0
                self.locked_until = now + LOCKOUT_SECONDS
            return None, 0

    def check(self, token):
        if not token:
            return False
        h = self._hash(token)
        return h in self.sessions or h in self.devices

    def set_pin(self, pin):
        with self.lock:
            self.pin = pin

    def forget_all(self):
        with self.lock:
            self.devices = {}
            self.sessions = set()
            self._save()


class Status:
    """Connected clients, read by the GUI."""

    def __init__(self):
        self.clients = []


def valid_crop(c):
    """A crop rectangle inside the monitor, at least 2% wide and tall, or None for the whole monitor."""
    try:
        x0, y0, x1, y1 = (min(max(float(v), 0.0), 1.0) for v in c)
    except (TypeError, ValueError):
        return None
    if x1 - x0 < 0.02 or y1 - y0 < 0.02 or (x0 <= 0 and y0 <= 0 and x1 >= 1 and y1 >= 1):
        return None
    return (x0, y0, x1, y1)


MAX_INFLIGHT = 2  # frames sent but not yet acknowledged by the phone
MAX_PATCHES = 40  # then a whole picture again, so nothing drifts
EDGE_PUSH = 250      # extra pixels of push needed to cross onto the next monitor
EDGE_RESET = 0.7     # seconds without pushing before the push starts over
IDLE_AFTER = 1.5     # seconds without input or screen changes before resting
IDLE_INTERVAL = 0.2  # while resting, look at the screen 5 times a second instead of every frame
MIN_QUALITY = 25


class Session:
    """One connected client: its view settings, the frame loop and the cursor loop.

    Frames are flow-controlled: the phone acknowledges each frame, and a new one is
    captured only while fewer than MAX_INFLIGHT are unacknowledged. Without this, a slow
    link (mobile data, Tailscale relay) queues seconds of old frames in the network."""

    def __init__(self, ws):
        self.ws = ws
        self.monitor = 1
        self.fps = 20
        self.quality = 60          # ceiling chosen by the user
        self.cur_quality = 60      # what adaptive mode is using now
        self.adaptive = True
        self.max_width = 1920
        # When the phone is zoomed in, it asks for just the visible part of the monitor
        # (normalized x0, y0, x1, y1) and gets it at up to full resolution: sharp text.
        self.crop = None
        self.follow = False  # switch monitor automatically when the cursor leaves it
        self.force = True
        self.mons = list_monitors()
        self.inflight = collections.deque()  # send times of unacknowledged frames
        self.can_send = asyncio.Event()
        self.can_send.set()
        self.cursor_kick = asyncio.Event()
        self.wake = asyncio.Event()  # input arrived: stop resting and look at the screen now
        self.busy_until = 0.0        # until then, check the screen at the full frame rate
        self.last_seq = 0  # last relative-move sequence number applied
        self.rtt = None    # smoothed frame round trip, seconds
        self.sent_frames = 0
        self.sent_bytes = 0
        self.backend = None    # "DXGI" (fast) or "GDI" (fallback), for the stats line
        self.gdi = changes.Tracker()  # change tracking when DXGI isn't available
        self.patches = 0       # partial updates sent since the last whole picture
        self.patching = False  # the device understands partial updates
        self.priority = True   # ignore the PC's own mouse while this device is in use
        self.edge_push = 0     # how far the cursor was pushed against a monitor edge
        self.edge_time = 0.0
        self.edge_threshold = EDGE_PUSH
        self.clip_text = None  # last clipboard text the phone and PC agreed on
        self.audio = None      # audio.Listener while sound is on
        self.audio_error_sent = False

    def mon(self):
        idx = self.monitor if self.monitor < len(self.mons) else 0
        return self.mons[idx]

    def to_abs(self, nx, ny):
        m = self.mon()
        x = m["left"] + min(max(nx, 0.0), 1.0) * (m["width"] - 1)
        y = m["top"] + min(max(ny, 0.0), 1.0) * (m["height"] - 1)
        return int(round(x)), int(round(y))

    def cursor_norm(self):
        x, y = mouse_ctl.position
        m = self.mon()
        return (x - m["left"]) / max(m["width"] - 1, 1), (y - m["top"]) / max(m["height"] - 1, 1), x, y

    def monitor_at(self, x, y):
        for m in self.mons[1:]:
            if m["left"] <= x < m["left"] + m["width"] and m["top"] <= y < m["top"] + m["height"]:
                return m["index"]
        return None

    async def send_json(self, obj):
        await self.ws.send_str(json.dumps(obj))

    async def hello(self):
        await self.send_json({"t": "monitors", "monitors": self.mons, "current": self.monitor})

    def grab(self, last_sum):
        # mss keeps OS handles that are bound to the thread that created them, so each
        # session gets one dedicated capture thread that owns its mss instance.
        sct = getattr(_tls, "sct", None)
        if sct is None:
            sct = _tls.sct = new_mss()
        m = self.mon()
        crop = self.crop
        if crop:
            x0, y0 = round(crop[0] * m["width"]), round(crop[1] * m["height"])
            x1, y1 = round(crop[2] * m["width"]), round(crop[3] * m["height"])
            # report the rectangle actually captured, after rounding to whole pixels
            crop = [x0 / m["width"], y0 / m["height"], x1 / m["width"], y1 / m["height"]]
        quality = self.cur_quality if self.adaptive else self.quality
        got = capture_dxgi.grab(m) if sys.platform == "win32" and self.monitor != 0 else None
        if got is not None:
            arr, frame_id, tracker = got
            self.backend = "DXGI"
        else:
            shot = sct.grab({"left": m["left"], "top": m["top"], "width": m["width"], "height": m["height"]})
            # copy: mss may reuse its buffer, and the tracker keeps this picture to compare with
            arr = np.frombuffer(shot.bgra, np.uint8).reshape(shot.height, shot.width, 4).copy()
            tracker = self.gdi
            frame_id = tracker.update(arr)
            self.backend = "GDI"
        # frame_id only moves when pixels changed; id(tracker) tells sources apart
        checksum = (frame_id, tuple(crop or ()), id(tracker))
        if checksum == last_sum and not self.force:
            return None, checksum, None, None
        patch = None
        if crop:
            arr = arr[y0:y1, x0:x1]
        else:
            patch = self.patch_box(m, last_sum, tracker)
        if patch:
            px0, py0, px1, py1 = patch
            arr = arr[py0:py1, px0:px1]
            self.patches += 1
        else:
            self.patches = 0
        arr = np.ascontiguousarray(arr)
        img = Image.frombuffer("RGB", (arr.shape[1], arr.shape[0]), arr, "raw", "BGRX", 0, 1)
        if patch:
            # a piece must shrink by the same step as the whole picture it lands on
            k = shrink_factor(m["width"], self.max_width)
            img = img if k == 1 else img.reduce(k)
            patch = [px0 / m["width"], py0 / m["height"], px1 / m["width"], py1 / m["height"]]
        else:
            img = shrink(img, self.max_width)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=quality, optimize=False)
        return buf.getvalue(), checksum, crop, patch

    def patch_box(self, m, last_sum, tracker):
        """Pixel box to re-send when only part of the screen changed (typing, a clock,
        a progress bar), or None to send the whole picture."""
        if (self.force or self.patches >= MAX_PATCHES or not isinstance(last_sum, tuple)
                or last_sum[1] != () or last_sum[2] != id(tracker) or not self.patching):
            return None
        box = tracker.since(last_sum[0])
        if box is None:
            return None
        # Line up with JPEG's 16-pixel blocks (in the sent picture's scale) so edges blend in.
        step = 16 * shrink_factor(m["width"], self.max_width)
        x0, y0 = box[0] // step * step, box[1] // step * step
        x1 = min(m["width"], -(-box[2] // step) * step)
        y1 = min(m["height"], -(-box[3] // step) * step)
        if (x1 - x0) * (y1 - y0) > 0.4 * m["width"] * m["height"]:
            return None  # most of the screen changed: a whole picture is just as cheap
        return (x0, y0, x1, y1)

    def on_ack(self):
        if not self.inflight:
            return
        sample = time.monotonic() - self.inflight.popleft()
        self.rtt = sample if self.rtt is None else self.rtt * 0.8 + sample * 0.2
        self.can_send.set()
        if self.adaptive:
            # Back off quickly when frames take long to arrive, recover slowly.
            if self.rtt > 0.25 and self.cur_quality > MIN_QUALITY:
                self.cur_quality = max(MIN_QUALITY, self.cur_quality - 10)
                self.rtt *= 0.7  # give the change time to show before backing off again
            elif self.rtt < 0.12 and self.cur_quality < self.quality:
                self.cur_quality = min(self.quality, self.cur_quality + 2)

    async def frame_loop(self):
        loop = asyncio.get_running_loop()
        last_sum = None
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="capture")
        try:
            while not self.ws.closed:
                await self.can_send.wait()
                start = time.monotonic()
                try:
                    data, last_sum, crop, patch = await loop.run_in_executor(pool, self.grab, last_sum)
                except Exception as e:  # e.g. secure desktop / UAC prompt is up
                    print(f"capture failed: {e}")
                    data = None
                    await asyncio.sleep(0.5)
                if data is not None:
                    self.force = False
                    self.inflight.append(time.monotonic())
                    if len(self.inflight) >= MAX_INFLIGHT:
                        self.can_send.clear()
                    # Tells the phone where the next picture belongs (None = whole monitor).
                    msg = {"t": "frame", "crop": crop}
                    if patch:
                        msg["patch"] = patch  # lay this piece over the current whole picture
                    await self.send_json(msg)
                    await self.ws.send_bytes(data)
                    self.sent_frames += 1
                    self.sent_bytes += len(data)
                now = time.monotonic()
                if data is not None:
                    self.busy_until = now + IDLE_AFTER
                # Nothing changed and nobody touched anything for a while: look less often.
                # Any input (or a change spotted on the slower checks) brings full speed back.
                interval = 1.0 / self.fps if now < self.busy_until else max(1.0 / self.fps, IDLE_INTERVAL)
                self.wake.clear()
                try:
                    await asyncio.wait_for(self.wake.wait(), max(0.0, interval - (now - start)))
                except asyncio.TimeoutError:
                    pass
        finally:
            pool.submit(_close_sct)
            pool.shutdown(wait=False)

    async def cursor_loop(self):
        """Report the pointer position up to 60 times a second, independent of frames,
        and right away after each relative move so the phone can confirm its prediction."""
        last, moved = None, 0.0
        while not self.ws.closed:
            # 60 checks a second while the pointer moves; 10 once it has been still a moment.
            rest = 1 / 60 if time.monotonic() - moved < IDLE_AFTER else 0.1
            try:
                await asyncio.wait_for(self.cursor_kick.wait(), timeout=rest)
            except asyncio.TimeoutError:
                pass
            self.cursor_kick.clear()
            nx, ny, ax, ay = self.cursor_norm()
            if self.follow and self.monitor != 0 and not (0 <= nx <= 1 and 0 <= ny <= 1):
                idx = self.monitor_at(ax, ay)
                if idx:
                    self.monitor = idx
                    self.crop = None  # the phone resets its zoom on a switch
                    self.force = True
                    await self.send_json({"t": "switched", "current": idx})
                    nx, ny, ax, ay = self.cursor_norm()
                    last = None
            cur = (round(nx, 5), round(ny, 5), self.last_seq)
            if cur != last:
                last, moved = cur, time.monotonic()
                await self.send_json({"t": "cursor", "x": cur[0], "y": cur[1], "s": cur[2]})

    async def stats_loop(self):
        while not self.ws.closed:
            await asyncio.sleep(1)
            await self.send_json({
                "t": "stats",
                "rtt": round(self.rtt * 1000) if self.rtt is not None else None,
                "fps": self.sent_frames,
                "kbps": round(self.sent_bytes * 8 / 1000),
                "quality": self.cur_quality if self.adaptive else self.quality,
                "capture": self.backend,
                "cpu": cpu_meter.percent(),
            })
            self.sent_frames = self.sent_bytes = 0

    async def clip_loop(self):
        """Tell the phone whenever text is copied on the PC."""
        loop = asyncio.get_running_loop()
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="clipboard")
        last_seq = object()
        try:
            while not self.ws.closed:
                seq = clipboard.sequence()
                if seq is None or seq != last_seq:
                    last_seq = seq
                    try:
                        text = await loop.run_in_executor(pool, clipboard.get_text)
                    except Exception as e:
                        print(f"clipboard read failed: {e}")
                        text = None
                    if text and text != self.clip_text:
                        self.clip_text = text
                        await self.send_json({"t": "clip", "text": text})
                await asyncio.sleep(0.5)
        finally:
            pool.shutdown(wait=False)

    def set_audio(self, on):
        if on and self.audio is None:
            self.audio = audio.subscribe(asyncio.get_running_loop())
            self.audio_error_sent = False
        elif not on and self.audio is not None:
            audio.unsubscribe(self.audio)
            self.audio = None

    async def audio_loop(self):
        """Forward PC sound packets to this device while sound is on."""
        try:
            while not self.ws.closed:
                listener = self.audio
                if listener is None:
                    await asyncio.sleep(0.2)
                    continue
                try:
                    packet = await asyncio.wait_for(listener.queue.get(), timeout=2)
                except asyncio.TimeoutError:
                    if audio.last_error and not self.audio_error_sent:
                        self.audio_error_sent = True
                        await self.send_json({"t": "audio", "error": audio.last_error})
                    continue
                if listener is self.audio:
                    await self.ws.send_bytes(packet)
        finally:
            self.set_audio(False)

    def set_clipboard(self, text, paste=False):
        text = str(text)[:clipboard.MAX_CHARS]
        self.clip_text = text  # don't echo it straight back to the phone
        ok = clipboard.set_text(text)
        if ok and paste:
            time.sleep(0.05)
            kbd_ctl.press(keyboard.Key.ctrl)
            kbd_ctl.press("v")
            kbd_ctl.release("v")
            kbd_ctl.release(keyboard.Key.ctrl)
        return ok

    def sticky_edge(self, dx, dy):
        """With "switch monitor when the cursor moves to it", the cursor stops at the
        monitor's edge and only crosses after an extra push of EDGE_PUSH pixels, so
        reaching for something at the edge doesn't flip to the next monitor."""
        x, y = mouse_ctl.position
        m = self.mon()
        left, top = m["left"], m["top"]
        right, bottom = left + m["width"] - 1, top + m["height"] - 1
        nx, ny = x + dx, y + dy
        cx, cy = min(max(nx, left), right), min(max(ny, top), bottom)
        over = abs(nx - cx) + abs(ny - cy)
        if not over or self.monitor_at(nx, ny) in (None, self.monitor):
            if not over:
                self.edge_push = 0
            return dx, dy
        now = time.monotonic()
        if now - self.edge_time > EDGE_RESET:
            self.edge_push = 0  # a pause starts the push over
        self.edge_time = now
        self.edge_push += over
        if self.edge_push >= self.edge_threshold:
            self.edge_push = 0
            return dx, dy
        return cx - x, cy - y

    def handle_input(self, msg):
        t = msg.get("t")
        if t == "move":
            mouse_ctl.position = self.to_abs(msg["x"], msg["y"])
        elif t == "rel":
            dx, dy = int(msg["dx"]), int(msg["dy"])
            if self.follow and self.monitor != 0:
                dx, dy = self.sticky_edge(dx, dy)
            mouse_ctl.move(dx, dy)
            self.last_seq = int(msg.get("s", self.last_seq))
            self.cursor_kick.set()
        elif t == "ack":
            self.on_ack()
        elif t == "down":
            if "x" in msg:
                mouse_ctl.position = self.to_abs(msg["x"], msg["y"])
            mouse_ctl.press(BUTTONS[msg.get("b", "left")])
        elif t == "up":
            if "x" in msg:
                mouse_ctl.position = self.to_abs(msg["x"], msg["y"])
            mouse_ctl.release(BUTTONS[msg.get("b", "left")])
        elif t == "click":
            if "x" in msg:
                mouse_ctl.position = self.to_abs(msg["x"], msg["y"])
            mouse_ctl.click(BUTTONS[msg.get("b", "left")], int(msg.get("n", 1)))
        elif t == "scroll":
            mouse_ctl.scroll(int(msg.get("dx", 0)), int(msg.get("dy", 0)))
        elif t == "text":
            kbd_ctl.type(str(msg["text"])[:2000])
        elif t == "key":
            k = resolve_key(msg["key"])
            kbd_ctl.press(k)
            kbd_ctl.release(k)
        elif t == "combo":
            keys = [resolve_key(k) for k in msg["keys"]]
            for k in keys:
                kbd_ctl.press(k)
            for k in reversed(keys):
                kbd_ctl.release(k)
        elif t == "config":
            if "monitor" in msg:
                self.mons = list_monitors()
                self.monitor = max(0, min(int(msg["monitor"]), len(self.mons) - 1))
                self.crop = None
            if "fps" in msg:
                self.fps = max(1, min(int(msg["fps"]), 60))
            if "quality" in msg:
                self.quality = max(10, min(int(msg["quality"]), 95))
                self.cur_quality = self.quality
            if "adaptive" in msg:
                self.adaptive = bool(msg["adaptive"])
            if "maxWidth" in msg:
                self.max_width = max(320, min(int(msg["maxWidth"]), 7680))
            if "follow" in msg:
                self.follow = bool(msg["follow"])
            if "crop" in msg:
                self.crop = valid_crop(msg["crop"])
            if "edge" in msg:
                self.edge_threshold = max(0, min(int(msg["edge"]), 2000))
            if "priority" in msg:
                self.priority = bool(msg["priority"])
            if "patches" in msg:
                self.patching = bool(msg["patches"])
            if "audio" in msg:
                self.set_audio(bool(msg["audio"]))
            self.force = True
            self.busy_until = time.monotonic() + IDLE_AFTER
            self.wake.set()
            return True
        elif t == "refresh":
            self.force = True
        elif t == "clip":
            self.set_clipboard(msg.get("text", ""), bool(msg.get("paste")))
        if t in ("move", "down", "up", "click"):
            self.cursor_kick.set()
        if t != "ack":
            self.busy_until = time.monotonic() + IDLE_AFTER
            self.wake.set()
        if self.priority and t in ("move", "rel", "down", "up", "click", "scroll"):
            local_mouse.remote_activity()
        return False


def make_app(auth, status=None, peers=None):
    status = status or Status()
    async def index(request):
        return web.FileResponse(CLIENT_DIR / "index.html")

    async def login(request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        token, wait = auth.login(body.get("pin", ""), body.get("device", ""), bool(body.get("remember")))
        if token:
            return web.json_response({"token": token})
        if wait:
            return web.json_response({"error": f"Too many attempts. Try again in {wait}s."}, status=429)
        return web.json_response({"error": "Wrong PIN"}, status=401)

    async def ping(request):
        return web.json_response({"ok": True, "app": "remote-desktop", "name": socket.gethostname()})

    async def peers_handler(request):
        """Other PCs running Remote Desktop that this device could switch to."""
        token = request.headers.get("X-Token") or request.query.get("token", "")
        if not auth.check(token):
            raise web.HTTPUnauthorized()
        found = await peers() if peers else []
        return web.json_response({"self": socket.gethostname(), "computers": found})

    async def ws_handler(request):
        if not auth.check(request.query.get("token", "")):
            raise web.HTTPUnauthorized()
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1024 * 1024)
        await ws.prepare(request)
        sess = Session(ws)
        await sess.hello()
        peer = request.remote
        print(f"client connected: {peer}")
        status.clients.append(peer)
        local_mouse.acquire()
        tasks = [asyncio.create_task(c) for c in (sess.frame_loop(), sess.cursor_loop(), sess.stats_loop(), sess.clip_loop(), sess.audio_loop())]
        try:
            async for m in ws:
                if m.type != WSMsgType.TEXT:
                    continue
                try:
                    msg = json.loads(m.data)
                    if sess.handle_input(msg) and "monitor" in msg:
                        await sess.hello()
                except Exception as e:
                    print(f"bad input {m.data[:200]!r}: {e}")
        finally:
            for task in tasks:
                task.cancel()
            status.clients.remove(peer)
            local_mouse.release()
            print(f"client disconnected: {peer}")
        return ws

    @web.middleware
    async def no_cache(request, handler):
        resp = await handler(request)
        if isinstance(resp, web.StreamResponse) and not isinstance(resp, web.WebSocketResponse):
            resp.headers["Cache-Control"] = "no-cache"
        return resp

    app = web.Application(middlewares=[no_cache])
    app.router.add_get("/", index)
    app.router.add_post("/api/login", login)
    app.router.add_get("/api/ping", ping)
    app.router.add_get("/api/computers", peers_handler)
    app.router.add_get("/ws", ws_handler)
    files.add_routes(app, auth)
    app.router.add_static("/", CLIENT_DIR)
    return app


def ensure_self_signed_cert():
    """Create (once) a self-signed certificate so the phone gets a secure context
    (needed for keep-screen-awake and full-screen install)."""
    base = data_dir()
    cert, key = base / "cert.pem", base / "key.pem"
    if cert.exists() and key.exists():
        return str(cert), str(key)
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    pk = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Remote Desktop Host")])
    alt = [x509.DNSName(socket.gethostname()), x509.DNSName("localhost")]
    alt += [x509.IPAddress(ipaddress.ip_address(ip)) for ip in local_ips() + ["127.0.0.1"]]
    now = datetime.datetime.now(datetime.timezone.utc)
    crt = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name).public_key(pk.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=3650))
        .add_extension(x509.SubjectAlternativeName(alt), critical=False)
        .sign(pk, hashes.SHA256())
    )
    key.write_bytes(pk.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption()))
    cert.write_bytes(crt.public_bytes(serialization.Encoding.PEM))
    return str(cert), str(key)


TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")


def tailscale_exe():
    import shutil

    exe = shutil.which("tailscale")
    if not exe and sys.platform == "win32":
        cand = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tailscale" / "tailscale.exe"
        exe = str(cand) if cand.exists() else None
    return exe


def run_tailscale(*args, timeout=10):
    import subprocess

    exe = tailscale_exe()
    if not exe:
        return None
    try:
        r = subprocess.run([exe, *args], capture_output=True, text=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r if r.returncode == 0 else None
    except Exception:
        return None


def tailscale_state():
    """'missing' (not installed), 'needs_login', 'running' or 'starting'."""
    if not tailscale_exe():
        return "missing"
    r = run_tailscale("status", "--json", timeout=5)
    try:
        backend = json.loads(r.stdout).get("BackendState", "") if r else ""
    except Exception:
        backend = ""
    if backend in ("NeedsLogin", "NeedsMachineAuth", "Stopped"):
        return "needs_login"
    return "running" if backend == "Running" else "starting"


def tailscale_login():
    """Start Tailscale's sign-in and open its sign-in page in the browser."""
    import subprocess
    import webbrowser

    exe = tailscale_exe()
    if not exe:
        webbrowser.open("https://tailscale.com/download/windows")
        return

    def run():
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.Popen([exe, "up"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
        except Exception:
            pass
        for _ in range(30):  # the sign-in link shows up in the status a moment later
            time.sleep(1)
            r = run_tailscale("status", "--json", timeout=5)
            try:
                data = json.loads(r.stdout) if r else {}
            except Exception:
                data = {}
            if data.get("AuthURL"):
                webbrowser.open(data["AuthURL"])
                return
            if data.get("BackendState") == "Running":
                return
        gui = Path(exe).with_name("tailscale-ipn.exe")  # fall back to Tailscale's own window
        if gui.exists():
            subprocess.Popen([str(gui)], creationflags=flags)

    threading.Thread(target=run, daemon=True, name="ts-login").start()


def tailscale_ips():
    """IPv4 addresses Tailscale gave this PC (empty if not installed or not signed in)."""
    r = run_tailscale("ip", "-4", timeout=5)
    return [ip.strip() for ip in r.stdout.split() if ip.strip()] if r else []


_ts_warned = []


def tailscale_cert():
    """Get a real HTTPS certificate for this PC's Tailscale name (pc.tailnet.ts.net).
    Works once "HTTPS Certificates" is enabled in the Tailscale admin console.
    Returns (hostname, cert_path, key_path) or None."""
    r = run_tailscale("status", "--json", timeout=5)
    if not r:
        return None
    try:
        name = json.loads(r.stdout)["Self"]["DNSName"].rstrip(".")
    except Exception:
        return None
    if not name:
        return None
    cert, key = data_dir() / "tailscale-cert.pem", data_dir() / "tailscale-key.pem"
    if not run_tailscale("cert", "--cert-file", str(cert), "--key-file", str(key), name, timeout=60):
        if not _ts_warned:
            _ts_warned.append(1)
            print("Tailscale HTTPS certificate not available (enable HTTPS Certificates in the Tailscale admin console)")
        return None
    return name, str(cert), str(key)


def local_ips():
    primary, ips = None, set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        primary = s.getsockname()[0]
        s.close()
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except Exception:
        pass
    ips.update(tailscale_ips())
    ips = {ip for ip in ips if not ip.startswith(("127.", "169.254."))}
    if primary:
        ips.discard(primary)
    # Default-route (usually Wi-Fi/Ethernet) address first.
    return ([primary] if primary else []) + sorted(ips) or ["127.0.0.1"]


def is_tailscale(ip):
    try:
        return ipaddress.ip_address(ip) in TAILSCALE_NET
    except ValueError:
        return False


def load_settings():
    try:
        return json.loads((data_dir() / "settings.json").read_text())
    except Exception:
        return {}


def save_settings(settings):
    (data_dir() / "settings.json").write_text(json.dumps(settings, indent=1))


def valid_pin(pin):
    return pin.isdigit() and 4 <= len(pin) <= 10


class Host:
    """Everything the GUI or console needs to show: addresses, PIN, status."""

    def __init__(self, args):
        if not args.no_tls and not (args.cert and args.key):
            args.cert, args.key = ensure_self_signed_cert()
        self.args = args
        self.settings = {} if args.no_persist else load_settings()
        if args.pin:
            self.pin = args.pin
        else:
            self.pin = self.settings.get("pin") or f"{secrets.randbelow(10**6):06d}"
            if not args.no_persist and self.settings.get("pin") != self.pin:
                self.settings["pin"] = self.pin
                save_settings(self.settings)
        self.ssl_ctx = None
        self.ts_name = None
        self._ts_ctx = None
        self._ts_lock = threading.Lock()
        if args.cert and args.key:
            self.ssl_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            self.ssl_ctx.load_cert_chain(args.cert, args.key)

            def pick(sock, server_name, _ctx):
                # Serve the trusted Tailscale certificate to clients that connect by that name.
                if self._ts_ctx and server_name and self.ts_name and server_name.lower() == self.ts_name.lower():
                    sock.context = self._ts_ctx

            self.ssl_ctx.sni_callback = pick
            if not args.no_persist:
                self.setup_tailscale()
        self.scheme = "https" if self.ssl_ctx else "http"
        self.auth = Auth(self.pin, None if args.no_persist else data_dir() / "devices.json")
        self.status = Status()

    def setup_tailscale(self):
        """Load the Tailscale certificate if we can. Returns True once it's in use."""
        with self._ts_lock:
            if self.ts_name or not self.ssl_ctx:
                return bool(self.ts_name)
            ts = tailscale_cert()
            if not ts:
                return False
            name, cert, key = ts
            ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            try:
                ctx.load_cert_chain(cert, key)
            except Exception as e:
                print(f"Tailscale certificate could not be loaded: {e}")
                return False
            self._ts_ctx, self.ts_name = ctx, name
            print(f"Tailscale ready: https://{name}:{self.args.port}")

        def renew():
            # Tailscale certificates last 90 days; `tailscale cert` renews when due.
            while True:
                time.sleep(24 * 3600)
                again = tailscale_cert()
                if again:
                    try:
                        self._ts_ctx.load_cert_chain(again[1], again[2])  # new connections use it
                    except Exception as e:
                        print(f"Tailscale certificate reload failed: {e}")

        threading.Thread(target=renew, daemon=True, name="ts-cert").start()
        return True

    def watch_tailscale(self, on_change, every=10, for_seconds=900):
        """When Windows starts us at login, Tailscale is often still connecting.
        Keep checking for a while and call on_change() when its address appears."""
        if self.args.no_persist or not tailscale_exe():
            return

        def run():
            before = self.urls()
            deadline = time.monotonic() + for_seconds
            while time.monotonic() < deadline and not self.ts_name:
                time.sleep(every)
                self.setup_tailscale()
                now = self.urls()
                if now != before:
                    before = now
                    on_change()

        threading.Thread(target=run, daemon=True, name="ts-watch").start()

    async def find_peers(self):
        """Other computers on this Tailscale network that run Remote Desktop:
        [{"name", "url"}]. Checked at most once a minute."""
        now = time.monotonic()
        cache = getattr(self, "_peers", None)
        if cache and now - cache[0] < 60:
            return cache[1]
        loop = asyncio.get_running_loop()
        r = await loop.run_in_executor(None, lambda: run_tailscale("status", "--json", timeout=5))
        try:
            peers = list((json.loads(r.stdout).get("Peer") or {}).values()) if r else []
        except Exception:
            peers = []
        port = self.args.port
        import aiohttp

        async def probe(p):
            ips = [ip for ip in p.get("TailscaleIPs") or [] if ":" not in ip]
            if not p.get("Online") or not ips:
                return None
            try:
                timeout = aiohttp.ClientTimeout(total=3)
                async with aiohttp.ClientSession(timeout=timeout) as s:
                    async with s.get(f"https://{ips[0]}:{port}/api/ping", ssl=False) as resp:
                        info = await resp.json()
                if info.get("app") != "remote-desktop":
                    return None
            except Exception:
                return None
            dns = (p.get("DNSName") or "").rstrip(".")
            return {"name": info.get("name") or p.get("HostName") or ips[0],
                    "url": f"https://{dns or ips[0]}:{port}/"}

        found = [x for x in await asyncio.gather(*(probe(p) for p in peers)) if x]
        found.sort(key=lambda x: x["name"].lower())
        self._peers = (now, found)
        return found

    # The window calls these (gui.py can't import this module: it runs as __main__).
    tailscale_state = staticmethod(tailscale_state)
    tailscale_login = staticmethod(tailscale_login)

    def remember(self, key, value):
        if self.args.no_persist or self.settings.get(key) == value:
            return
        self.settings[key] = value
        try:
            save_settings(self.settings)
        except OSError:
            pass

    def change_pin(self, pin):
        if not valid_pin(pin):
            raise ValueError("The PIN must be 4 to 10 digits.")
        self.pin = pin
        self.auth.set_pin(pin)
        if not self.args.no_persist:
            self.settings["pin"] = pin
            save_settings(self.settings)

    def addresses(self):
        """[(label, url)]: home network first, then Tailscale ("away from home")."""
        home, away = [], []
        for ip in local_ips():
            url = f"{self.scheme}://{ip}:{self.args.port}"
            (away if is_tailscale(ip) else home).append(url)
        if self.ts_name:
            # Trusted certificate, and the name works at home too while Tailscale is on.
            away = [f"https://{self.ts_name}:{self.args.port}"]
        out = [("At home (same Wi-Fi)", u) for u in home]
        out += [("Away from home (Tailscale)", u) for u in away]
        return out

    def urls(self):
        return [u for _, u in self.addresses()]


    def app(self):
        return make_app(self.auth, self.status, self.find_peers)

    def print_banner(self):
        print("=" * 52)
        print(" Remote Desktop host is running")
        for m in list_monitors()[1:]:
            print(f"  {m['name']}: {m['width']}x{m['height']} at ({m['left']},{m['top']})")
        print(" Open on your phone/tablet:")
        for label, u in self.addresses():
            print(f"   {u}   ({label})")
        print(f" PIN: {self.pin}")
        print("=" * 52)

    def run_forever(self):
        web.run_app(self.app(), host=self.args.host, port=self.args.port, ssl_context=self.ssl_ctx, print=None)

    def start_in_thread(self):
        """Run the server on a background thread (used by the GUI)."""
        ready = threading.Event()
        errors = []

        def run():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            runner = web.AppRunner(self.app())
            try:
                loop.run_until_complete(runner.setup())
                site = web.TCPSite(runner, self.args.host, self.args.port, ssl_context=self.ssl_ctx)
                loop.run_until_complete(site.start())
            except Exception as e:
                errors.append(e)
                ready.set()
                return
            ready.set()
            loop.run_forever()

        threading.Thread(target=run, daemon=True, name="server").start()
        ready.wait()
        if errors:
            raise errors[0]


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="Remote desktop host agent")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8443)
    p.add_argument("--pin", default=os.environ.get("RD_PIN"), help="PIN (default: the saved one, random on first run)")
    p.add_argument("--cert", help="TLS certificate (PEM)")
    p.add_argument("--key", help="TLS private key (PEM)")
    p.add_argument("--no-tls", action="store_true", help="serve plain HTTP instead of HTTPS")
    p.add_argument("--headless", action="store_true", help="no window; print the address and PIN to the console")
    p.add_argument("--minimized", action="store_true", help="start with the window minimized")
    p.add_argument("--no-persist", action="store_true", help="don't read or save the PIN, devices or Tailscale cert")
    p.add_argument("--gui-test-seconds", type=float, default=0, help=argparse.SUPPRESS)
    return p.parse_args(argv)


def main():
    if sys.stdout is None:  # windowed .exe has no console; keep a log instead
        log = open(data_dir() / "host.log", "a", buffering=1, encoding="utf-8")
        sys.stdout = sys.stderr = log
    args = parse_args()
    if sys.platform == "win32":
        # Load the fast (DXGI) capture in the background so the first picture isn't delayed.
        def warm_up():
            capture_dxgi.available()
            print(f"capture: {capture_dxgi.status()}")
            try:
                import soundcard  # noqa: F401  (loaded early so turning sound on is instant)
                print("sound: ready")
            except Exception as e:
                print(f"sound: unavailable ({type(e).__name__}: {e})")
        threading.Thread(target=warm_up, daemon=True).start()
    host = Host(args)
    if args.headless:
        host.print_banner()
        host.watch_tailscale(host.print_banner)
        host.run_forever()
        return
    import gui  # tkinter window with the QR code

    gui.run(host)


if __name__ == "__main__":
    main()
