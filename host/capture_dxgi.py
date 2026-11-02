"""Fast Windows screen capture through DXGI Desktop Duplication (via dxcam).

Compared with the classic GDI copy that mss does, Desktop Duplication hands us
the picture the graphics card already composed, so a grab takes a few
milliseconds, and Windows tells us when nothing on a monitor changed, so idle
monitors cost almost nothing.

Everything here is optional: if dxcam is missing or any call fails, `grab`
returns False/raises and the caller falls back to mss.
"""

import threading
import time

from changes import Tracker

_lock = threading.Lock()
_state = {"tried": False, "ok": False, "dxcam": None, "map": {}, "error": None}
_outputs = {}  # (left, top, width, height) -> _Output


class _Output:
    def __init__(self, cam):
        self.cam = cam
        self.changes = Tracker()  # latest BGRA picture + what changed recently
        self.last_check = 0.0
        self.failures = 0


def _init():
    _state["tried"] = True
    try:
        import dxcam  # noqa: F401

        factory = vars(dxcam)["__factory"]
        mapping = {}
        for d, outs in enumerate(factory.outputs):
            for o, out in enumerate(outs):
                out.update_desc()
                r = out.desc.DesktopCoordinates
                mapping[(r.left, r.top, r.right - r.left, r.bottom - r.top)] = (d, o)
        _state.update(dxcam=dxcam, map=mapping, ok=bool(mapping))
        if not mapping:
            _state["error"] = "no outputs"
    except Exception as e:  # not Windows, no GPU access, remote session, ...
        _state["error"] = f"{type(e).__name__}: {e}"


def available():
    with _lock:
        if not _state["tried"]:
            _init()
        return _state["ok"]


def status():
    return "DXGI" if _state["ok"] else f"GDI ({_state['error'] or 'not tried'})"


def _output_for(mon):
    key = (mon["left"], mon["top"], mon["width"], mon["height"])
    out = _outputs.get(key)
    if out is None:
        where = _state["map"].get(key)
        if where is None:
            return None
        cam = _state["dxcam"].create(device_idx=where[0], output_idx=where[1], output_color="BGRA",
                                     processor_backend="numpy", max_buffer_len=2)
        out = _outputs[key] = _Output(cam)
    return out


def grab(mon):
    """Return (bgra_array, frame_id, tracker) for one monitor, or None to fall back to mss.

    The array is shared and must not be modified. frame_id only changes when
    pixels changed, and tracker.since(frame_id) tells what changed after it.
    """
    if not available():
        return None
    with _lock:
        out = _output_for(mon)
        if out is None or out.failures >= 3:
            return None
        now = time.monotonic()
        # Several sessions can ask in the same instant; one DXGI poll serves them all.
        if now - out.last_check >= 0.004 or out.changes.frame is None:
            out.last_check = now
            try:
                arr = out.cam.grab()
            except Exception as e:
                out.failures += 1
                print(f"DXGI capture failed ({out.failures}/3): {e}")
                return None
            if arr is not None:
                out.failures = 0
                # Windows also reports frames where only the mouse moved; those don't count.
                out.changes.update(arr)
        frame = out.changes.frame
        if frame is None:
            return None  # nothing presented yet: let mss take the first picture
        if frame.shape[0] != mon["height"] or frame.shape[1] != mon["width"]:
            out.changes = Tracker()  # resolution or rotation changed; mss until the next frame
            return None
        return frame, out.changes.frame_id, out.changes


def reset():
    """Forget cameras, e.g. after monitors were added, removed or rearranged."""
    with _lock:
        for out in _outputs.values():
            try:
                out.cam.release()
            except Exception:
                pass
        _outputs.clear()
        _state.update(tried=False, ok=False, map={}, error=None)
