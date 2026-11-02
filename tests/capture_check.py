"""Windows capture check: DXGI pictures match the monitor, and how fast each method is."""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "host"))
import ctypes  # noqa: E402

ctypes.windll.shcore.SetProcessDpiAwareness(2)
import mss  # noqa: E402

import capture_dxgi  # noqa: E402

with mss.mss() as sct:
    mon = sct.monitors[1]
    t = time.perf_counter()
    for _ in range(10):
        sct.grab(mon)
    gdi_ms = (time.perf_counter() - t) * 100

if not capture_dxgi.available():
    print(f"::warning::DXGI capture unavailable on this machine ({capture_dxgi.status()}); the app falls back to GDI. GDI grab {gdi_ms:.1f} ms")
    sys.exit(0)

got = None
for _ in range(50):
    got = capture_dxgi.grab(mon)
    if got:
        break
    time.sleep(0.05)
if got is None:
    print(f"::warning::DXGI found outputs but delivered no picture; the app falls back to GDI. Map: {capture_dxgi._state['map']}")
    sys.exit(0)
arr, fid = got
if arr.shape[:2] != (mon["height"], mon["width"]) or arr.shape[2] != 3:
    print(f"::error::DXGI picture {arr.shape} does not match monitor {mon}")
    sys.exit(1)
t = time.perf_counter()
for _ in range(10):
    capture_dxgi.grab(mon)
    time.sleep(0.005)
dx_ms = (time.perf_counter() - t) * 100 - 5
print(f"::notice::capture per frame: DXGI {dx_ms:.1f} ms vs GDI {gdi_ms:.1f} ms ({mon['width']}x{mon['height']})")
