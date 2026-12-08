"""Windows installer check: a silent install puts the app in place, sets "Start with
Windows" and starts it; running the setup again (what automatic updates do) replaces
the running copy and starts it again; uninstalling removes it."""
import os
import ssl
import subprocess
import sys
import time
import urllib.request
import winreg
from pathlib import Path

SETUP = Path(sys.argv[1]).resolve()
APP = Path(os.environ["LOCALAPPDATA"]) / "Programs" / "Remote Desktop" / "RemoteDesktopHost.exe"
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
CTX = ssl.create_default_context()
CTX.check_hostname = False
CTX.verify_mode = ssl.CERT_NONE


def run_key():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            return winreg.QueryValueEx(k, "RemoteDesktopHost")[0]
    except OSError:
        return None


def app_pids():
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq RemoteDesktopHost.exe", "/FO", "CSV", "/NH"],
                         capture_output=True, text=True).stdout
    return [line.split('","')[1] for line in out.splitlines() if line.startswith('"RemoteDesktopHost.exe"')]


def answering(timeout=60):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            with urllib.request.urlopen("https://127.0.0.1:8443/api/ping", context=CTX, timeout=3) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(1)
    return False


def install():
    r = subprocess.run([str(SETUP), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/AUTOUPDATE=1"], timeout=300)
    assert r.returncode == 0, f"setup exit code {r.returncode}"


install()
assert APP.exists(), f"app not installed at {APP}"
assert run_key() and str(APP) in run_key(), f"Start with Windows not set: {run_key()}"
assert answering(), "installed app did not start"
first = app_pids()
print(f"installed and running (pid {first})")

install()  # what an automatic update does
assert answering(), "app did not come back after the update"
second = app_pids()
# A one-file PyInstaller app runs as two processes (a small launcher plus the app itself).
assert 1 <= len(second) <= 2, f"expected one running copy after the update, got {second}"
assert not set(first) & set(second), f"the old copy kept running: {first} -> {second}"
print(f"update replaced the running copy (pid {first} -> {second})")

subprocess.run([str(APP.parent / "unins000.exe"), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"], timeout=120)
for _ in range(30):
    if not APP.exists():
        break
    time.sleep(1)
assert not APP.exists(), "uninstall left the app behind"
assert run_key() is None, "uninstall left Start with Windows behind"
assert not app_pids(), "uninstall left the app running"
print("::notice::installer ok: install, self-update and uninstall all work")
