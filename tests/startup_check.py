"""Windows only: the "Start with Windows" checkbox writes and removes the Run registry value."""
import sys
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "host"))

try:
    import gui

    print("command:", gui.startup_command())
    gui.set_startup(True)
    assert gui.get_startup(), "value not found after enabling"
    gui.set_startup(False)
    assert not gui.get_startup(), "value still present after disabling"
    print("startup ok")
except Exception:
    # ::error:: lines become check-run annotations, readable without the full log
    print("::error::" + traceback.format_exc().replace("\n", "%0A"))
    sys.exit(1)
