"""Remote desktop host agent.

Captures each monitor, streams it as JPEG frames over a WebSocket, and injects
mouse/keyboard input sent by the phone/tablet web client.

Run:  python server.py [--port 8443] [--pin 123456] [--cert cert.pem --key key.pem] [--no-tls]
"""
import argparse
import asyncio
import hmac
import io
import json
import os
import secrets
import socket
import ssl
import sys
import threading
import time
import zlib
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
from PIL import Image
from pynput import keyboard, mouse

if getattr(sys, "frozen", False):  # PyInstaller bundle
    CLIENT_DIR = Path(sys._MEIPASS) / "client"
else:
    CLIENT_DIR = Path(__file__).resolve().parent.parent / "client"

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


def resolve_key(name):
    if name in KEYS:
        return KEYS[name]
    if len(name) == 1:
        return keyboard.KeyCode.from_char(name)
    raise ValueError(f"unknown key {name!r}")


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
    def __init__(self, pin):
        self.pin = pin
        self.tokens = set()
        self.failures = 0
        self.locked_until = 0.0

    def login(self, pin):
        now = time.monotonic()
        if now < self.locked_until:
            return None, int(self.locked_until - now) + 1
        if hmac.compare_digest(str(pin).encode(), self.pin.encode()):
            self.failures = 0
            token = secrets.token_urlsafe(32)
            self.tokens.add(token)
            return token, 0
        self.failures += 1
        if self.failures >= MAX_LOGIN_FAILURES:
            self.failures = 0
            self.locked_until = now + LOCKOUT_SECONDS
        return None, 0

    def check(self, token):
        return bool(token) and any(hmac.compare_digest(token, t) for t in self.tokens)


class Session:
    """One connected client: its view settings and the frame loop."""

    def __init__(self, ws):
        self.ws = ws
        self.monitor = 1
        self.fps = 20
        self.quality = 60
        self.max_width = 1920
        self.follow = False  # switch monitor automatically when the cursor leaves it
        self.force = True
        self.mons = list_monitors()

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

    def grab(self, last_crc):
        # mss keeps OS handles that are bound to the thread that created them, so each
        # session gets one dedicated capture thread that owns its mss instance.
        sct = getattr(_tls, "sct", None)
        if sct is None:
            sct = _tls.sct = new_mss()
        m = self.mon()
        shot = sct.grab({"left": m["left"], "top": m["top"], "width": m["width"], "height": m["height"]})
        crc = zlib.crc32(shot.bgra)
        if crc == last_crc and not self.force:
            return None, crc
        img = Image.frombuffer("RGB", shot.size, shot.bgra, "raw", "BGRX")
        if img.width > self.max_width:
            h = round(img.height * self.max_width / img.width)
            img = img.resize((self.max_width, h), Image.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=self.quality, optimize=False)
        return buf.getvalue(), crc

    async def frame_loop(self):
        loop = asyncio.get_running_loop()
        last_crc = None
        last_cursor = None
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="capture")
        try:
            while not self.ws.closed:
                start = time.monotonic()
                nx, ny, ax, ay = self.cursor_norm()
                if self.follow and self.monitor != 0 and not (0 <= nx <= 1 and 0 <= ny <= 1):
                    idx = self.monitor_at(ax, ay)
                    if idx:
                        self.monitor = idx
                        self.force = True
                        await self.send_json({"t": "switched", "current": idx})
                        nx, ny, ax, ay = self.cursor_norm()
                cur = (round(nx, 4), round(ny, 4))
                if cur != last_cursor:
                    last_cursor = cur
                    await self.send_json({"t": "cursor", "x": cur[0], "y": cur[1]})
                try:
                    data, last_crc = await loop.run_in_executor(pool, self.grab, last_crc)
                except Exception as e:  # e.g. secure desktop / UAC prompt is up
                    print(f"capture failed: {e}")
                    data = None
                    await asyncio.sleep(0.5)
                if data is not None:
                    self.force = False
                    await self.ws.send_bytes(data)
                elapsed = time.monotonic() - start
                await asyncio.sleep(max(0.0, 1.0 / self.fps - elapsed))
        finally:
            pool.submit(_close_sct)
            pool.shutdown(wait=False)

    def handle_input(self, msg):
        t = msg.get("t")
        if t == "move":
            mouse_ctl.position = self.to_abs(msg["x"], msg["y"])
        elif t == "rel":
            mouse_ctl.move(int(msg["dx"]), int(msg["dy"]))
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
            if "fps" in msg:
                self.fps = max(1, min(int(msg["fps"]), 60))
            if "quality" in msg:
                self.quality = max(10, min(int(msg["quality"]), 95))
            if "maxWidth" in msg:
                self.max_width = max(320, min(int(msg["maxWidth"]), 7680))
            if "follow" in msg:
                self.follow = bool(msg["follow"])
            self.force = True
            return True
        elif t == "refresh":
            self.force = True
        return False


def make_app(auth):
    async def index(request):
        return web.FileResponse(CLIENT_DIR / "index.html")

    async def login(request):
        try:
            body = await request.json()
        except Exception:
            body = {}
        token, wait = auth.login(body.get("pin", ""))
        if token:
            return web.json_response({"token": token})
        if wait:
            return web.json_response({"error": f"Too many attempts. Try again in {wait}s."}, status=429)
        return web.json_response({"error": "Wrong PIN"}, status=401)

    async def ws_handler(request):
        if not auth.check(request.query.get("token", "")):
            raise web.HTTPUnauthorized()
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=64 * 1024)
        await ws.prepare(request)
        sess = Session(ws)
        await sess.hello()
        peer = request.remote
        print(f"client connected: {peer}")
        frames = asyncio.create_task(sess.frame_loop())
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
            frames.cancel()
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
    app.router.add_get("/ws", ws_handler)
    app.router.add_static("/", CLIENT_DIR)
    return app


def ensure_self_signed_cert():
    """Create (once) a self-signed certificate so the phone gets a secure context
    (needed for keep-screen-awake and full-screen install)."""
    base = Path(os.environ.get("APPDATA") or Path.home() / ".config") / "RemoteDesktopHost"
    cert, key = base / "cert.pem", base / "key.pem"
    if cert.exists() and key.exists():
        return str(cert), str(key)
    import datetime
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    base.mkdir(parents=True, exist_ok=True)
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


def local_ips():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except Exception:
        pass
    ips.discard("127.0.0.1")
    return sorted(ips) or ["127.0.0.1"]


def main():
    p = argparse.ArgumentParser(description="Remote desktop host agent")
    p.add_argument("--host", default="0.0.0.0")
    p.add_argument("--port", type=int, default=8443)
    p.add_argument("--pin", default=os.environ.get("RD_PIN"), help="pairing PIN (random if omitted)")
    p.add_argument("--cert", help="TLS certificate (PEM)")
    p.add_argument("--key", help="TLS private key (PEM)")
    p.add_argument("--no-tls", action="store_true", help="serve plain HTTP instead of HTTPS")
    args = p.parse_args()
    if not args.no_tls and not (args.cert and args.key):
        args.cert, args.key = ensure_self_signed_cert()

    pin = args.pin or f"{secrets.randbelow(10**6):06d}"
    ssl_ctx = None
    if args.cert and args.key:
        ssl_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ssl_ctx.load_cert_chain(args.cert, args.key)
    scheme = "https" if ssl_ctx else "http"

    print("=" * 52)
    print(" Remote Desktop host is running")
    for m in list_monitors()[1:]:
        print(f"  {m['name']}: {m['width']}x{m['height']} at ({m['left']},{m['top']})")
    print(" Open on your phone/tablet (same Wi-Fi):")
    for ip in local_ips():
        print(f"   {scheme}://{ip}:{args.port}")
    print(f" Pairing PIN: {pin}")
    print("=" * 52)

    web.run_app(make_app(Auth(pin)), host=args.host, port=args.port, ssl_context=ssl_ctx, print=None)


if __name__ == "__main__":
    main()
