"""Send the PC's sound to connected devices.

On Windows this records what every output device is playing (WASAPI loopback, via
the soundcard package) and mixes it: nothing changes on the PC, it keeps playing normally.
One capture thread serves every connected device and only runs while at least
one of them has sound turned on.

Packets are b"AU" + 20 ms of 16-bit little-endian stereo PCM at RATE Hz.
"""

import asyncio
import math
import os
import sys
import threading
import time
import warnings

RATE = 32000          # Windows resamples to this; plenty for voices, videos and music
CHUNK = RATE // 50    # 20 ms per packet
MAX_QUEUED = 10       # drop old sound rather than fall behind (keeps delay under ~0.2 s)
MAGIC = b"AU"

_lock = threading.Lock()
_listeners = set()
_thread = None
last_error = None


class Listener:
    def __init__(self, loop):
        self.loop = loop
        self.queue = asyncio.Queue()

    def _push(self, packet):  # runs on the event loop
        while self.queue.qsize() >= MAX_QUEUED:
            self.queue.get_nowait()
        self.queue.put_nowait(packet)


def subscribe(loop):
    global _thread
    listener = Listener(loop)
    with _lock:
        _listeners.add(listener)
        if _thread is None:
            _thread = threading.Thread(target=_run, name="audio", daemon=True)
            _thread.start()
    return listener


def unsubscribe(listener):
    with _lock:
        _listeners.discard(listener)


def _com_init():
    """Make sure this thread can use Windows' audio (COM) APIs."""
    import ctypes

    ctypes.windll.ole32.CoInitializeEx(None, 0)  # multithreaded; harmless if already done


def _windows_source():
    """Mix what every output device on the PC is playing (speakers, headset, monitor
    speakers...). The default device sets the pace; the others are added in when
    they have sound ready."""
    import collections

    import numpy as np
    import soundcard as sc

    warnings.filterwarnings("ignore", message="data discontinuity")
    _com_init()
    default = sc.default_speaker()
    others = [s for s in sc.all_speakers() if s.id != default.id]
    stop = threading.Event()
    extra = []  # one queue of 20 ms blocks per other device

    def record_other(speaker, q):
        _com_init()
        try:
            mic = sc.get_microphone(id=str(speaker.id), include_loopback=True)
            with mic.recorder(samplerate=RATE, channels=2, blocksize=CHUNK) as rec:
                while not stop.is_set():
                    q.append(rec.record(numframes=CHUNK))
        except Exception as e:
            print(f"audio: can't listen to {speaker.name}: {e}")

    for speaker in others:
        q = collections.deque(maxlen=10)  # keeps at most 0.2 s, so slow devices can't add delay
        extra.append(q)
        threading.Thread(target=record_other, args=(speaker, q), daemon=True, name="audio-extra").start()
    names = ", ".join([default.name] + [s.name for s in others])
    print(f"audio: sending sound from {names}")
    mic = sc.get_microphone(id=str(default.id), include_loopback=True)
    try:
        with mic.recorder(samplerate=RATE, channels=2, blocksize=CHUNK) as rec:
            while True:
                data = rec.record(numframes=CHUNK)
                for q in extra:
                    if q:
                        data = data + q.popleft()
                yield (np.clip(data, -1.0, 1.0) * 32767).astype("<i2").tobytes()
    finally:
        stop.set()


def _test_tone_source():
    """A quiet 440 Hz beep, for testing without a sound card (RD_TEST_AUDIO=1)."""
    import struct

    n, start = 0, time.monotonic()
    while True:
        samples = []
        for i in range(CHUNK):
            v = int(6000 * math.sin(2 * math.pi * 440 * (n + i) / RATE))
            samples += (v, v)
        n += CHUNK
        yield struct.pack(f"<{len(samples)}h", *samples)
        time.sleep(max(0.0, start + n / RATE - time.monotonic()))


def _run():
    global _thread, last_error
    try:
        if os.environ.get("RD_TEST_AUDIO"):
            source = _test_tone_source()
        elif sys.platform == "win32":
            source = _windows_source()
        else:
            raise RuntimeError("sound is only supported on Windows")
        last_error = None
        for pcm in source:
            with _lock:
                listeners = list(_listeners)
                if not listeners:
                    break
            packet = MAGIC + pcm
            for listener in listeners:
                try:
                    listener.loop.call_soon_threadsafe(listener._push, packet)
                except RuntimeError:  # that connection's loop is gone
                    unsubscribe(listener)
    except Exception as e:
        last_error = f"{type(e).__name__}: {e}"
        print(f"audio failed: {last_error}")
    finally:
        with _lock:
            _thread = None
            restart = bool(_listeners) and last_error is None
        if restart:  # someone turned sound on while we were stopping
            with _lock:
                if _thread is None:
                    _thread = threading.Thread(target=_run, name="audio", daemon=True)
                    _thread.start()
