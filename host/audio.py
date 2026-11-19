"""Send the PC's sound to connected devices.

On Windows this records what every output device is playing (WASAPI loopback, via
the soundcard package) and mixes it: nothing changes on the PC, it keeps playing normally.
Devices other than the default one are only recorded while their volume meter shows
sound, which keeps Windows Audio from working on silent monitor speakers.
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


def _import_pycaw():
    if "comtypes" not in sys.modules:
        # Importing comtypes sets up COM on this thread; it must match the multithreaded
        # mode that _com_init (and soundcard) already chose, or Windows refuses.
        sys.coinit_flags = 0
    import comtypes
    from pycaw.pycaw import AudioUtilities, IAudioMeterInformation

    return comtypes, AudioUtilities, IAudioMeterInformation


def _peak_meters(ids):
    """{device id: function returning how loud it is playing right now (0.0 = silent)}.
    Reading a meter is free: unlike recording, it doesn't keep Windows Audio busy.
    Returns {} when the meters can't be read (then every device is recorded, as before)."""
    try:
        comtypes, AudioUtilities, IAudioMeterInformation = _import_pycaw()

        enum = AudioUtilities.GetDeviceEnumerator()
        meters = {}
        for dev_id in ids:
            dev = enum.GetDevice(dev_id)
            meter = dev.Activate(IAudioMeterInformation._iid_, comtypes.CLSCTX_ALL, None)
            meters[dev_id] = meter.QueryInterface(IAudioMeterInformation).GetPeakValue
        return meters
    except Exception as e:
        print(f"audio: can't read volume meters, listening to every device ({type(e).__name__}: {e})")
        return {}


SILENT = 1e-4        # quieter than this counts as silence
REST_AFTER = 250     # stop listening to an extra device after 5 s of silence


def _windows_source():
    """Mix what every output device on the PC is playing (speakers, headset, monitor
    speakers...). The default device sets the pace. Other devices are only recorded
    while they actually play something: recording a device keeps Windows Audio
    working on it, and with several monitors that adds up to real CPU and heat."""
    import collections

    import numpy as np
    import soundcard as sc

    warnings.filterwarnings("ignore", message="data discontinuity")
    _com_init()
    default = sc.default_speaker()
    others = [s for s in sc.all_speakers() if s.id != default.id]
    meters = _peak_meters([str(s.id) for s in others])
    stop = threading.Event()
    active = {}  # device id -> queue of 20 ms blocks, while that device is being recorded
    lock = threading.Lock()

    def record_other(speaker, q):
        _com_init()
        dev_id = str(speaker.id)
        quiet = 0
        try:
            mic = sc.get_microphone(id=dev_id, include_loopback=True)
            with mic.recorder(samplerate=RATE, channels=2, blocksize=CHUNK) as rec:
                while not stop.is_set():
                    block = rec.record(numframes=CHUNK)
                    q.append(block)
                    quiet = quiet + 1 if np.abs(block).max(initial=0.0) < SILENT else 0
                    if meters and quiet >= REST_AFTER:
                        break  # gone quiet: the meter check starts us again when it plays
        except Exception as e:
            print(f"audio: can't listen to {speaker.name}: {e}")
        finally:
            with lock:
                active.pop(dev_id, None)

    def start(speaker):
        q = collections.deque(maxlen=10)  # keeps at most 0.2 s, so slow devices can't add delay
        with lock:
            active[str(speaker.id)] = q
        threading.Thread(target=record_other, args=(speaker, q), daemon=True, name="audio-extra").start()

    def check_others():
        for speaker in others:
            dev_id = str(speaker.id)
            if dev_id in active:
                continue
            peak = meters.get(dev_id)
            try:
                playing = peak is None or peak() > SILENT
            except Exception:
                playing = True
            if playing:
                start(speaker)

    names = ", ".join([default.name] + [s.name for s in others])
    print(f"audio: sending sound from {names}" + (" (extra devices only while they play)" if meters else ""))
    check_others()
    mic = sc.get_microphone(id=str(default.id), include_loopback=True)
    try:
        with mic.recorder(samplerate=RATE, channels=2, blocksize=CHUNK) as rec:
            n = 0
            while True:
                data = rec.record(numframes=CHUNK)
                n += 1
                if meters and n % 25 == 0:  # twice a second, see which devices started playing
                    check_others()
                with lock:
                    queues = list(active.values())
                for q in queues:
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
