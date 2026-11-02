"""Windows clipboard round-trip: write text, read it back, sequence number changes."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "host"))
import clipboard  # noqa: E402

text = "Remote Desktop clipboard check ✓\nsecond line"
before = clipboard.sequence()
if not clipboard.set_text(text):
    print("::error::clipboard.set_text failed")
    sys.exit(1)
got = clipboard.get_text()
if got is None or got.replace("\r\n", "\n") != text:
    print(f"::error::clipboard read back {got!r}")
    sys.exit(1)
if before is not None and clipboard.sequence() == before:
    print("::error::clipboard sequence number did not change")
    sys.exit(1)
print("clipboard ok")
