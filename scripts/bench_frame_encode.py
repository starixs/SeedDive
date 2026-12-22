"""Time the encoders that prepare a screenshot for the Seed realtime paths.

    .venv/bin/python scripts/bench_frame_encode.py
    PYTHONPATH=../before/src .venv/bin/python scripts/bench_frame_encode.py > before.json
    PYTHONPATH=../after/src .venv/bin/python scripts/bench_frame_encode.py > after.json
    .venv/bin/python scripts/bench_frame_encode.py --compare before.json after.json

No screen, keys, models or network. Each size is one synthetic screenshot
encoded with Pillow, then measured the four ways the realtime code turns it
into a frame: the Seed view (`seed_view.encode_view`), the scene check
(`seed_view.same_scene` between the screenshot and a copy with one small
mark), the Seed-Realtime picture (`seed_realtime._jpeg`) and the Live frame
thumbnail (`live.agent.LiveAgent._prepare_frame` without a baseline).
Every call starts from the JPEG bytes, so no view or pixel cache is hit.
Medians are milliseconds over `--runs` calls. --compare prints both files
side by side and requires the same sizes in each.
"""

from __future__ import annotations

import argparse
import base64
import json
import platform
import statistics
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageDraw, ImageFont

from freefall.live import agent as live_agent
from freefall.live import seed_realtime
from freefall.live.seed_view import encode_view, same_scene
from freefall.types import Frame

SIZES = ((2880, 1800), (3024, 1964), (2560, 1600), (3840, 2160), (1440, 900))
METRICS = ("encode_view", "same_scene", "seed_jpeg", "live_thumb")


def screen(size: tuple[int, int], mark: bool = False) -> bytes:
    """A synthetic window: title bar, text rows on the left, panels on the right."""
    width, height = size
    image = Image.new("RGB", size, "#f5f5f7")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=max(12, width // 100))
    step = max(16, height // 45)
    for i in range(height // step):
        y = 20 + i * step
        draw.rectangle((20, y, int(width * 0.7), y + step - 4), fill=(232, 235, 242))
        draw.text((30, y + 2), f"Line {i}: The quick brown fox 0123456789 中文测试", font=font, fill=(25, 25, 35))
    for i in range(5):
        x, y = int(width * 0.74), 30 + i * (height // 6)
        draw.rectangle((x, y, width - 15, y + height // 8), fill=(50 + 30 * i, 110 + 10 * i, 205 - 20 * i))
    if mark:
        draw.rectangle((width // 2, height // 2, width // 2 + 12, height // 2 + 12), fill="#112233")
    out = BytesIO()
    image.save(out, "JPEG", quality=85)
    return out.getvalue()


def measure(size: tuple[int, int], runs: int) -> dict:
    jpeg, marked = screen(size), screen(size, mark=True)
    view = encode_view(Frame(jpeg, *size, 1.0, seq=17, meta={"display": 7, "windows": 1}), {}, private=True)

    def once(fn) -> float:
        started = time.perf_counter()
        fn()
        return (time.perf_counter() - started) * 1000

    def median(fn) -> float:
        once(fn)  # warm imports and allocator
        return round(statistics.median([once(fn) for _ in range(runs)]), 2)

    frame = Frame(jpeg, *size, 1.0, seq=17, meta={"display": 7, "windows": 1})
    agent = SimpleNamespace(crop_below=0.1)
    return dict(
        size=list(size),
        view=[view.width, view.height],
        view_bytes=len(base64.b64decode(view.image)),
        encode_view=median(lambda: encode_view(frame, {}, private=True)),
        same_scene=median(lambda: same_scene(jpeg, marked)),
        seed_jpeg=median(lambda: seed_realtime._jpeg(jpeg)),
        live_thumb=median(lambda: live_agent.LiveAgent._prepare_frame(agent, frame, None, False)),
    )


def compare(left: dict, right: dict) -> dict:
    old = {tuple(row["size"]): row for row in left["rows"]}
    new = {tuple(row["size"]): row for row in right["rows"]}
    if old.keys() != new.keys():
        raise ValueError("both files must measure the same sizes")
    rows = []
    for size in old:
        row = {"size": list(size)}
        for metric in METRICS:
            before, after = old[size][metric], new[size][metric]
            row[metric] = dict(before=before, after=after, speedup=round(before / after, 2) if after else None)
        rows.append(row)
    return dict(rows=rows)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--runs", type=int, default=9, help="samples per metric (default 9)")
    parser.add_argument("--sizes", nargs="+", help="WxH list, e.g. 2880x1800 2560x1600")
    parser.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"), help="two saved JSON files")
    args = parser.parse_args(argv)
    try:
        if args.compare:
            left, right = (json.loads(Path(path).read_text(encoding="utf-8")) for path in args.compare)
            print(json.dumps(compare(left, right), indent=2, ensure_ascii=False))
            return 0
        if args.runs < 1:
            parser.error("--runs must be positive")
        sizes = SIZES if not args.sizes else [tuple(map(int, s.lower().split("x"))) for s in args.sizes]
        if any(len(size) != 2 or min(size) < 1 for size in sizes):
            parser.error("--sizes takes WxH pairs")
        report = dict(
            schema="frame-encode-v1",
            platform=platform.platform(),
            python=platform.python_version(),
            runs=args.runs,
            rows=[measure(size, args.runs) for size in sizes],
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
