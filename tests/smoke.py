"""Smoke test: start the host, log in with the PIN, and receive the monitor list and one frame."""
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import aiohttp

PORT = 8799
PIN = "135790"
ROOT = Path(__file__).resolve().parent.parent


async def check():
    async with aiohttp.ClientSession() as s:
        for _ in range(50):
            try:
                async with s.get(f"http://127.0.0.1:{PORT}/") as r:
                    assert r.status == 200
                    break
            except aiohttp.ClientConnectionError:
                await asyncio.sleep(0.2)
        async with s.post(f"http://127.0.0.1:{PORT}/api/login", json={"pin": "000000"}) as r:
            assert r.status == 401, r.status
        async with s.get(f"http://127.0.0.1:{PORT}/api/ping") as r:
            assert r.status == 200
        async with s.post(f"http://127.0.0.1:{PORT}/api/login", json={"pin": PIN}) as r:
            token = (await r.json())["token"]
    # Files: list places, upload into a temp folder, download it back
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        async with aiohttp.ClientSession(headers={"X-Token": token}) as s:
            async with s.get(f"http://127.0.0.1:{PORT}/api/files/list") as r:
                assert r.status == 200 and (await r.json())["places"], r.status
            form = aiohttp.FormData()
            form.add_field("file", "smoke ✓".encode(), filename="smoke test.txt")
            async with s.post(f"http://127.0.0.1:{PORT}/api/files/upload", params={"dir": tmp}, data=form) as r:
                saved = (await r.json())["saved"]
                assert r.status == 200 and saved[0]["name"] == "smoke test.txt", saved
            async with s.get(f"http://127.0.0.1:{PORT}/api/files/get",
                             params={"path": str(Path(tmp) / "smoke test.txt")}) as r:
                assert (await r.read()).decode() == "smoke ✓"
        # The host must let go of the file once the download is done (Windows locks open files).
        target = Path(tmp) / "smoke test.txt"
        for _ in range(40):
            try:
                target.unlink()
                break
            except PermissionError:
                await asyncio.sleep(0.05)
        assert not target.exists(), "host kept the downloaded file open"
        print("files ok")
    except_ok = False
    async with aiohttp.ClientSession() as s:
        try:
            await s.ws_connect(f"http://127.0.0.1:{PORT}/ws?token=bad")
        except aiohttp.WSServerHandshakeError as e:
            except_ok = e.status == 401
        assert except_ok, "bad token must be rejected"
        async with s.ws_connect(f"http://127.0.0.1:{PORT}/ws?token={token}") as ws:
            got_monitors = got_frame = False
            deadline = time.monotonic() + 15
            while not (got_monitors and got_frame) and time.monotonic() < deadline:
                msg = await ws.receive(timeout=10)
                if msg.type == aiohttp.WSMsgType.TEXT:
                    data = json.loads(msg.data)
                    if data["t"] == "monitors":
                        print("monitors:", [(m["name"], m["width"], m["height"]) for m in data["monitors"]])
                        got_monitors = len(data["monitors"]) >= 2
                elif msg.type == aiohttp.WSMsgType.BINARY:
                    assert msg.data[:2] == b"\xff\xd8", "frame is not a JPEG"
                    print("frame bytes:", len(msg.data))
                    got_frame = True
            assert got_monitors and got_frame
            backend = None
            deadline = time.monotonic() + 5
            while backend is None and time.monotonic() < deadline:
                msg = await ws.receive(timeout=5)
                if msg.type == aiohttp.WSMsgType.TEXT:
                    data = json.loads(msg.data)
                    if data["t"] == "stats" and data.get("capture"):
                        backend = data["capture"]
            print(f"::notice::screen capture used: {backend}")
            await ws.send_str(json.dumps({"t": "move", "x": 0.5, "y": 0.5}))
            await ws.send_str(json.dumps({"t": "config", "monitor": 0, "quality": 40}))
            msg = await ws.receive(timeout=10)
    print("smoke test passed")


def main():
    cmd = sys.argv[1:] or [sys.executable, str(ROOT / "host" / "server.py")]
    # SMOKE_GUI=1 runs with the window open (closes itself) instead of --headless.
    mode = ["--gui-test-seconds", "40"] if os.environ.get("SMOKE_GUI") else ["--headless"]
    proc = subprocess.Popen(cmd + ["--port", str(PORT), "--pin", PIN, "--no-tls", "--no-persist"] + mode)
    log = Path(os.environ.get("APPDATA", "")) / "RemoteDesktopHost" / "host.log"
    log_start = log.stat().st_size if log.exists() else 0
    try:
        asyncio.run(check())
        if os.environ.get("SMOKE_GUI") and sys.argv[1:]:  # testing the built exe
            # Windowed exe logs to a file instead of stdout. The server answers before the
            # window has finished building, so wait for the window's line rather than racing it.
            deadline = time.monotonic() + 30
            text = ""
            while time.monotonic() < deadline:
                if log.exists():
                    with open(log, encoding="utf-8", errors="replace") as f:
                        f.seek(log_start)
                        text = f.read()
                    if "gui ok" in text:
                        break
                time.sleep(0.5)
            print(text[-2000:])
            assert "gui ok" in text, "window did not open"
            for key in ("capture:", "sound:"):
                lines = [line for line in text.splitlines() if line.startswith(key)]
                print(f"::notice::exe {lines[-1] if lines else key + ' (not logged yet)'}")
    finally:
        proc.terminate()


if __name__ == "__main__":
    try:
        main()
    except BaseException:
        import traceback

        # ::error:: lines become check-run annotations, readable without the full log
        print("::error::" + traceback.format_exc().replace("\n", "%0A"))
        raise
