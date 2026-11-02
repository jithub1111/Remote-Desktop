"""Read and write the PC's text clipboard.

Windows uses the Win32 clipboard API directly (no extra packages). Other
platforms use xclip when it is installed, otherwise an in-memory stand-in so
the rest of the app (and the tests) still work.
"""

import shutil
import subprocess
import sys
import threading

MAX_CHARS = 200_000

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    _u32 = ctypes.WinDLL("user32", use_last_error=True)
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)

    _u32.OpenClipboard.argtypes = [wintypes.HWND]
    _u32.OpenClipboard.restype = wintypes.BOOL
    _u32.CloseClipboard.restype = wintypes.BOOL
    _u32.EmptyClipboard.restype = wintypes.BOOL
    _u32.GetClipboardData.argtypes = [wintypes.UINT]
    _u32.GetClipboardData.restype = wintypes.HANDLE
    _u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    _u32.SetClipboardData.restype = wintypes.HANDLE
    _u32.GetClipboardSequenceNumber.restype = wintypes.DWORD
    _u32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    _u32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    _k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    _k32.GlobalAlloc.restype = wintypes.HGLOBAL
    _k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    _k32.GlobalLock.restype = wintypes.LPVOID
    _k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    _k32.GlobalUnlock.restype = wintypes.BOOL
    _k32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    _k32.GlobalFree.restype = wintypes.HGLOBAL

    def _open():
        # Another app may hold the clipboard for a moment; retry briefly.
        for _ in range(20):
            if _u32.OpenClipboard(None):
                return True
            threading.Event().wait(0.01)
        return False

    def sequence():
        return int(_u32.GetClipboardSequenceNumber())

    def get_text():
        if not _u32.IsClipboardFormatAvailable(CF_UNICODETEXT) or not _open():
            return None
        try:
            h = _u32.GetClipboardData(CF_UNICODETEXT)
            if not h:
                return None
            p = _k32.GlobalLock(h)
            if not p:
                return None
            try:
                return ctypes.wstring_at(p).replace("\r\n", "\n")[:MAX_CHARS]
            finally:
                _k32.GlobalUnlock(h)
        finally:
            _u32.CloseClipboard()

    def set_text(text):
        text = text[:MAX_CHARS].replace("\r\n", "\n").replace("\n", "\r\n")
        data = ctypes.create_unicode_buffer(text)
        size = ctypes.sizeof(data)
        if not _open():
            return False
        try:
            _u32.EmptyClipboard()
            h = _k32.GlobalAlloc(GMEM_MOVEABLE, size)
            if not h:
                return False
            p = _k32.GlobalLock(h)
            ctypes.memmove(p, data, size)
            _k32.GlobalUnlock(h)
            if not _u32.SetClipboardData(CF_UNICODETEXT, h):
                _k32.GlobalFree(h)
                return False
            return True  # Windows owns the memory now
        finally:
            _u32.CloseClipboard()

else:
    _xclip = shutil.which("xclip")
    _mem = {"text": None, "seq": 0}

    def get_text():
        if _xclip:
            try:
                r = subprocess.run([_xclip, "-selection", "clipboard", "-o"], capture_output=True, timeout=2)
                return r.stdout.decode("utf-8", "replace")[:MAX_CHARS] if r.returncode == 0 else None
            except Exception:
                return None
        return _mem["text"]

    def set_text(text):
        text = text[:MAX_CHARS]
        if _xclip:
            try:
                # xclip stays alive to serve the selection, so don't wait on it.
                p = subprocess.Popen([_xclip, "-selection", "clipboard", "-i"], stdin=subprocess.PIPE,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                p.stdin.write(text.encode("utf-8"))
                p.stdin.close()
                return True
            except Exception:
                return False
        _mem["text"] = text
        _mem["seq"] += 1
        return True

    def sequence():
        # No cheap change counter here; the caller compares text instead.
        return _mem["seq"] if not _xclip else None
