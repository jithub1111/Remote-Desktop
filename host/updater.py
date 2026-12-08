"""Keep the installed app up to date by itself.

Every few hours (and shortly after start) the app asks GitHub which release is the
newest. If it's newer than this copy and no device is connected, it downloads
RemoteDesktopSetup.exe and runs it silently. The setup replaces the app and starts
it again, so the PC is reachable again within a few seconds. Settings, the PIN and
remembered devices live in %APPDATA% and are kept.
"""

import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

REPO = "jithub1111/Remote-Desktop"
LATEST = f"https://github.com/{REPO}/releases/latest"
SETUP_URL = f"https://github.com/{REPO}/releases/latest/download/RemoteDesktopSetup.exe"
FIRST_CHECK = 60          # seconds after start
EVERY = 6 * 3600          # then every 6 hours
UA = {"User-Agent": "RemoteDesktopHost-updater"}

status = "Automatic updates: checking soon"


def current_version():
    """'0.1.40' for builds made by CI, None when running from source."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    try:
        return (base / "version.txt").read_text().strip() or None
    except OSError:
        return None


def parse(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or ""))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def latest_version():
    """Read the newest release's tag from where /releases/latest redirects to
    (no GitHub API, so no rate limit). None if it can't be reached."""
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        opener.open(urllib.request.Request(LATEST, headers=UA), timeout=15)
    except urllib.error.HTTPError as e:
        where = e.headers.get("Location", "") if e.code in (301, 302, 303, 307, 308) else ""
        m = re.search(r"/tag/v?([\d.]+)$", where)
        return m.group(1) if m else None
    except Exception:
        return None
    return None


def newer_available():
    cur, new = current_version(), latest_version()
    if not cur or not new:
        return None
    return new if parse(new) > parse(cur) else None


def install(new):
    """Download the setup and hand over to it. Returns only if that failed."""
    global status
    dest = Path(tempfile.gettempdir()) / f"RemoteDesktopSetup-{new}.exe"
    try:
        req = urllib.request.Request(SETUP_URL, headers=UA)
        with urllib.request.urlopen(req, timeout=120) as r, open(dest, "wb") as f:
            while chunk := r.read(1 << 20):
                f.write(chunk)
        if dest.stat().st_size < 1_000_000:
            raise RuntimeError("download incomplete")
    except Exception as e:
        status = f"Update to {new} failed to download ({type(e).__name__})"
        print(f"update: {status}")
        return
    print(f"update: installing {new}")
    # The setup waits for this copy to close, replaces it and starts the new one.
    subprocess.Popen([str(dest), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/AUTOUPDATE=1"],
                     creationflags=getattr(subprocess, "DETACHED_PROCESS", 0), close_fds=True)
    time.sleep(0.5)
    os._exit(0)


def start(host, enabled):
    """Run the background check. `enabled()` reads the setting each time;
    host.status.clients tells whether someone is connected right now."""
    global status
    if sys.platform != "win32" or not current_version() or host.args.no_persist:
        status = "Automatic updates: only for the installed app"
        return

    def run():
        global status
        time.sleep(FIRST_CHECK)
        while True:
            if enabled():
                new = newer_available()
                if new is None:
                    status = f"Up to date (version {current_version()})"
                else:
                    status = f"Version {new} is available"
                    # Never interrupt someone who is using the PC remotely.
                    while host.status.clients:
                        time.sleep(30)
                    if enabled():
                        install(new)
            else:
                status = f"Version {current_version()} (automatic updates off)"
            time.sleep(EVERY)

    threading.Thread(target=run, daemon=True, name="updater").start()
