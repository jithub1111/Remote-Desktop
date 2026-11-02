"""Keep track of which part of a screen changed between pictures."""

import collections
import threading

import numpy as np


def changed_box(old, new):
    """Bounding box (x0, y0, x1, y1) of pixels that differ, or None if identical.
    Comparing 4-byte BGRA pixels as single numbers keeps this to a few milliseconds."""
    if old is None or old.shape != new.shape:
        return (0, 0, new.shape[1], new.shape[0])
    a = old.view(np.uint32).reshape(old.shape[:2])
    b = new.view(np.uint32).reshape(new.shape[:2])
    diff = a != b
    rows = np.flatnonzero(diff.any(axis=1))
    if rows.size == 0:
        return None
    cols = np.flatnonzero(diff[rows[0]:rows[-1] + 1].any(axis=0))
    return (int(cols[0]), int(rows[0]), int(cols[-1]) + 1, int(rows[-1]) + 1)


class Tracker:
    """Latest picture of one screen, a counter that only moves when pixels change,
    and what changed in each recent step."""

    def __init__(self):
        self.frame = None
        self.frame_id = 0
        self.history = collections.deque(maxlen=120)  # (frame_id, box)
        self.lock = threading.Lock()  # one thread updates while sessions read

    def update(self, arr):
        box = changed_box(self.frame, arr)
        if box is not None:
            with self.lock:
                self.frame = arr
                self.frame_id += 1
                self.history.append((self.frame_id, box))
        return self.frame_id

    def since(self, frame_id):
        """Union of everything that changed after frame_id, or None if unknown."""
        with self.lock:
            history = list(self.history)
        if not history or history[0][0] > frame_id + 1:
            return None
        boxes = [b for fid, b in history if fid > frame_id]
        if not boxes:
            return None
        return (min(b[0] for b in boxes), min(b[1] for b in boxes),
                max(b[2] for b in boxes), max(b[3] for b in boxes))
