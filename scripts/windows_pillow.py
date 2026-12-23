"""Run the shared release-time Pillow pruning and JPEG check inside a staged Windows brain."""

import runpy
import sys
from pathlib import Path


def main():
    runtime = Path(sys.executable).resolve().parent
    if runtime.name.lower() != "python" or runtime.parent.name.lower() != "brain" or not sys.flags.isolated:
        raise SystemExit("Expected the staged brain/python/python.exe -I")
    shared = runpy.run_path(str(Path(__file__).with_name("dmg_brain.py")))
    shared["_prune_imagemath"](runtime / "Lib" / "site-packages")
    exec(shared["PILLOW_SMOKE"], {})


if __name__ == "__main__":
    main()
