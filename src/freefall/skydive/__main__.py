"""Read a recorded Skydive timeline locally."""

from __future__ import annotations

import argparse
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    from .replay import replay

    parser = argparse.ArgumentParser(prog="python -m freefall.skydive")
    sub = parser.add_subparsers(dest="cmd", required=True)
    reader = sub.add_parser("replay", help="View a recorded timeline offline without executing actions")
    reader.add_argument("episode_dir", type=Path, metavar="episode-dir")
    return replay(parser.parse_args(argv).episode_dir)


if __name__ == "__main__":
    raise SystemExit(main())
