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


asyncio.run(main())
