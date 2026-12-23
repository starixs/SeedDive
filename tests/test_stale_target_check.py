"""Targeted freshness checks for pointer commands (dispatch.stale)."""

from io import BytesIO

from PIL import Image

from freefall.commands import parse_line
from freefall.server.dispatch import stale
from freefall.types import Frame


def _frame(img: Image.Image, seq: int, t: float) -> Frame:
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=70)
    return Frame(buf.getvalue(), img.width, img.height, t, seq=seq, meta={"display": 1, "scale": 2.0})


def test_blinking_caret_at_click_point_is_not_stale():
    base = Image.new("RGB", (640, 400), (255, 255, 255))
    # Draw an input box border around (320, 340)
    for x in range(200, 440):
        base.putpixel((x, 320), (200, 200, 200))
        base.putpixel((x, 360), (200, 200, 200))
    blink = base.copy()
    # 2px wide x 14px tall vertical caret right at click point (320, 340)
    for y in range(333, 347):
        blink.putpixel((320, y), (20, 20, 20))
        blink.putpixel((321, y), (20, 20, 20))

    f1 = _frame(base, seq=1, t=1.0)
    f2 = _frame(blink, seq=2, t=3.5)
    assert not stale(parse_line("click 320 340"), f1, f2, now=3.6)


def test_minor_luma_jitter_at_click_point_is_not_stale():
    base = Image.new("RGB", (400, 300), (240, 240, 240))
    jitter = Image.new("RGB", (400, 300), (235, 235, 235))
    f1 = _frame(base, seq=1, t=1.0)
    f2 = _frame(jitter, seq=2, t=3.5)
    assert not stale(parse_line("click 200 150"), f1, f2, now=3.6)


def test_real_ui_change_at_click_point_remains_stale():
    base = Image.new("RGB", (400, 300), (255, 255, 255))
    changed = base.copy()
    # An 8x8 icon/button badge appears at the click target
    changed.paste((20, 20, 20), (196, 146, 204, 154))
    f1 = _frame(base, seq=1, t=1.0)
    f2 = _frame(changed, seq=2, t=3.5)
    assert stale(parse_line("click 200 150"), f1, f2, now=3.6)


def test_unrelated_change_elsewhere_is_not_stale():
    base = Image.new("RGB", (640, 400), (255, 255, 255))
    changed = base.copy()
    changed.paste((0, 0, 0), (10, 10, 80, 50))
    f1 = _frame(base, seq=1, t=1.0)
    f2 = _frame(changed, seq=2, t=3.5)
    assert not stale(parse_line("click 320 340"), f1, f2, now=3.6)


def test_drag_still_detects_narrow_change_in_drag_region():
    base = Image.new("RGB", (400, 300), (255, 255, 255))
    changed = base.copy()
    for y in range(100, 120):
        changed.putpixel((105, y), (0, 0, 0))
        changed.putpixel((106, y), (0, 0, 0))
    f1 = _frame(base, seq=1, t=1.0)
    f2 = _frame(changed, seq=2, t=3.5)
    assert stale(parse_line("drag 100 100 120 120"), f1, f2, now=3.6)
