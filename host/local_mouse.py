"""Keep the PC's own mouse from fighting the phone/tablet for the pointer.

While a connected device is sending pointer input (and for HOLD seconds after),
movements from a real mouse attached to the PC are dropped. Our own moves are
"injected" by Windows' SendInput and pass through untouched. Clicks and the
keyboard are never blocked, and the hook only exists while a device is connected,
so the PC behaves normally otherwise.
"""

import sys
import threading
import time

HOLD = 2.0          # seconds after the last remote input before the PC mouse works again
WM_MOUSEMOVE = 0x0200
INJECTED = 0x1 | 0x2  # LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED

_lock = threading.Lock()
_users = 0
_listener = None
_until = 0.0
blocked = 0  # how many PC mouse moves were dropped (for tests and the log)


def remote_activity():
    """Call on each pointer input from a device that wants priority."""
    global _until
    _until = time.monotonic() + HOLD


def _filter(msg, data):
    global blocked
    if msg == WM_MOUSEMOVE and not (data.flags & INJECTED) and time.monotonic() < _until:
        blocked += 1
        _listener.suppress_event()  # raises inside pynput: the move never reaches Windows
    return True


def acquire():
    """A device connected: install the hook (Windows only)."""
    global _users, _listener
    if sys.platform != "win32":
        return
    with _lock:
        _users += 1
        if _listener is None:
            from pynput import mouse

            try:
                _listener = mouse.Listener(win32_event_filter=_filter)
                _listener.daemon = True
                _listener.start()
            except Exception as e:
                _listener = None
                print(f"could not watch the PC mouse: {e}")


def release():
    """A device disconnected: remove the hook when none are left."""
    global _users, _listener
    if sys.platform != "win32":
        return
    with _lock:
        _users = max(0, _users - 1)
        if _users == 0 and _listener is not None:
            try:
                _listener.stop()
            except Exception:
                pass
            _listener = None
