"""Windows sound check: record what the speakers play (loopback) for one second."""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "host"))
import audio  # noqa: E402


async def main():
    listener = audio.subscribe(asyncio.get_running_loop())
    got = 0
    try:
        end = asyncio.get_running_loop().time() + 3
        while asyncio.get_running_loop().time() < end and got < 50:
            try:
                packet = await asyncio.wait_for(listener.queue.get(), timeout=1)
            except asyncio.TimeoutError:
                continue
            assert packet[:2] == audio.MAGIC and len(packet) == 2 + audio.CHUNK * 4, len(packet)
            got += 1
    finally:
        audio.unsubscribe(listener)
    if got == 0:
        # GitHub's Windows machines usually have no sound device; the app then shows a message.
        print(f"::warning::no sound captured on this machine ({audio.last_error or 'no data'})")
    else:
        print(f"::notice::sound capture ok: {got} packets of 20 ms")


def meters():
    """The volume meters that decide which extra devices to record must load."""
    import threading

    out = {}

    def run():
        audio._com_init()
        _, AudioUtilities, _ = audio._import_pycaw()

        ids = [d.id for d in AudioUtilities.GetAllDevices(data_flow=0, device_state=1)]  # active outputs
        out["ids"] = ids
        out["meters"] = audio._peak_meters(ids)
        out["peaks"] = [round(f(), 4) for f in out["meters"].values()]

    t = threading.Thread(target=run)
    t.start()
    t.join(20)
    assert "ids" in out, "pycaw could not list devices"
    assert len(out["meters"]) == len(out["ids"]), "some volume meters could not be read"
    print(f"::notice::volume meters ok: {len(out['ids'])} output devices, peaks {out['peaks']}")


meters()
asyncio.run(main())
