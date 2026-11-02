"""Windows: while the PC mouse is held back for a device, our own (injected) moves still work."""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "host"))
import ctypes  # noqa: E402

ctypes.windll.shcore.SetProcessDpiAwareness(2)
from pynput import mouse  # noqa: E402

import local_mouse  # noqa: E402

local_mouse.acquire()
time.sleep(0.5)
assert local_mouse._listener is not None and local_mouse._listener.running, "mouse hook did not start"
ctl = mouse.Controller()
local_mouse.remote_activity()
ctl.position = (100, 100)
time.sleep(0.1)
ctl.move(50, 30)
time.sleep(0.2)
pos = ctl.position
local_mouse.release()
assert local_mouse._listener is None, "mouse hook was not removed"
if pos != (150, 130):
    print(f"::error::injected move was blocked or wrong: {pos}")
    sys.exit(1)
print(f"::notice::PC mouse hold-back ok (our moves pass, blocked physical moves: {local_mouse.blocked})")
