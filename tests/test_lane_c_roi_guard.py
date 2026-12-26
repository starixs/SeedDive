"""Lane C Step 1 (G6 · P0): zero-decode 32x32 RGB GPU-grid ROI mutation guard tests.

Covers:
- 8+ synthetic UI mutation scenarios (0% false positives on static, JPEG jitter,
  2px blinking text caret light/dark/accent, distant change; 100% interception on
  modal popup, overlapping toast, list scroll, 20x20 blue-send->red-delete icon
  swap at tile center & 4-way tile corner across multiple resolutions, 20x20
  monochrome icon swap, and button label swap).
- Zero Pillow/JPEG decoding on the hot path (pre-click guard, post-click check,
  and TileDiffDetector.click_in_transition) when `tile_grid_rgb` is attached.
- Single ROI fast-screen latency < 0.1 ms.
- End-to-end QwenDirectLiveAgent integration & 0..1000 zero physical pixel leak.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from io import BytesIO

import pytest
from PIL import Image, ImageDraw

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import Session
from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.skydive.roi_guard import (
    ROIGuardResult,
    check_frame_roi_mutation,
    check_tile_grid_roi_mutation,
)
from freefall.skydive.vision import (
    TILE_GRID_COLS,
    TILE_GRID_ROWS,
    TileDiffDetector,
    check_roi_mutation,
    rgb_grid_to_luma,
)
from freefall.types import Frame

PIXEL_DIM_RE = re.compile(r"\b\d{3,4}\s*[x×]\s*\d{3,4}\b", re.I)


def _metal_tile_grid_rgb(img: Image.Image) -> bytes:
    """Bit-identical Python reference of macOS `MetalTileDiffer.computeCPU` 32x32 box average."""
    rgb = img.convert("RGB")
    w, h = rgb.size
    px = rgb.tobytes()
    out = bytearray(TILE_GRID_COLS * TILE_GRID_ROWS * 3)
    for gy in range(TILE_GRID_ROWS):
        y0 = (gy * h) // TILE_GRID_ROWS
        y1 = max(y0 + 1, ((gy + 1) * h) // TILE_GRID_ROWS)
        for gx in range(TILE_GRID_COLS):
            x0 = (gx * w) // TILE_GRID_COLS
            x1 = max(x0 + 1, ((gx + 1) * w) // TILE_GRID_COLS)
            sr = sg = sb = 0
            count = (y1 - y0) * (x1 - x0)
            for py in range(y0, y1):
                row_off = py * w * 3
                for px_x in range(x0, x1):
                    o = row_off + px_x * 3
                    sr += px[o]
                    sg += px[o + 1]
                    sb += px[o + 2]
            idx = (gy * TILE_GRID_COLS + gx) * 3
            out[idx] = sr // count
            out[idx + 1] = sg // count
            out[idx + 2] = sb // count
    return bytes(out)


def _encode_jpeg(img: Image.Image, quality: int = 80) -> bytes:
    buf = BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _make_frame(img: Image.Image, *, seq: int = 1, t: float = 10.0, with_grid: bool = True) -> Frame:
    meta: dict = {"display": 1, "scale": 1, "meta_received": True}
    if with_grid:
        grid_rgb = _metal_tile_grid_rgb(img)
        meta["tile_grid_rgb"] = grid_rgb
        meta["tile_grid_luma"] = rgb_grid_to_luma(grid_rgb)
    return Frame(
        seq=seq,
        t=t,
        jpeg=_encode_jpeg(img),
        width=img.width,
        height=img.height,
        meta=meta,
    )


@pytest.mark.parametrize("with_grid", [True, False])
def test_small_repaint_evidence_excludes_screen_edges(with_grid):
    base = Image.new("RGB", (640, 400), "white")
    first = _make_frame(base, with_grid=with_grid)
    detector = TileDiffDetector()
    for x, y, interior in [(620, 0, False), (0, 380, False), (220, 90, True)]:
        updated = base.copy()
        ImageDraw.Draw(updated).rectangle((x, y, x + 18, y + 18), fill="black")
        frame = _make_frame(updated, seq=2, with_grid=with_grid)
        # A consecutive-frame aggregate has no location information.
        frame.meta["tile_rgb_diff_ratio"] = 0.004
        assert detector.frame_change_ratio(first, frame) == 0.004
        assert (detector.frame_change_ratio(first, frame, interior_only=True) >= 0.001) is interior
        assert detector.post_click_change(first, frame) == (False, interior)


@pytest.mark.parametrize("x, y, interior", [(620, 0, False), (220, 90, True)])
def test_post_click_reuses_only_the_current_pair_of_jpeg_grids(monkeypatch, x, y, interior):
    base = Image.new("RGB", (640, 400), "white")
    first = _make_frame(base, with_grid=False)
    ImageDraw.Draw(base).rectangle((x, y, x + 18, y + 18), fill="black")
    second = _make_frame(base, seq=2, with_grid=False)
    detector = TileDiffDetector()
    reads = []
    rgb_grid = detector._rgb_grid

    def read_grid(frame):
        reads.append(frame.seq)
        return rgb_grid(frame)

    monkeypatch.setattr(detector, "_rgb_grid", read_grid)
    for _ in range(2):
        reads.clear()
        assert detector.post_click_change(first, second) == (False, interior)
        assert reads == [1, 2]
        assert all("tile_grid_rgb" not in f.meta for f in (first, second))


def test_post_click_ratio_shortcuts_do_not_need_images(monkeypatch):
    detector = TileDiffDetector()
    first = _make_frame(Image.new("RGB", (64, 64)), with_grid=False)
    second = _make_frame(Image.new("RGB", (64, 64)), seq=2, with_grid=False)
    monkeypatch.setattr(detector, "_rgb_grid", lambda _: pytest.fail("unnecessary image read"))
    for ratio, expected in [(0.0, (False, False)), (detector.changed_tile_ratio, (True, False))]:
        second.meta["tile_rgb_diff_ratio"] = ratio
        assert detector.post_click_change(first, second) == expected


def _base_app_screen(w: int = 1280, h: int = 800, *, dark: bool = False) -> Image.Image:
    bg = (28, 30, 36) if dark else (246, 247, 249)
    panel = (40, 44, 52) if dark else (255, 255, 255)
    border = (64, 70, 82) if dark else (218, 222, 230)
    text_col = (220, 225, 235) if dark else (45, 52, 64)
    img = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(img)
    # Top toolbar
    draw.rectangle((0, 0, w - 1, 44), fill=panel)
    draw.line((0, 44, w - 1, 44), fill=border)
    # List rows in middle
    for row in range(6):
        ry = 100 + row * 68
        draw.rectangle((140, ry, w - 140, ry + 54), fill=panel, outline=border)
        # Distinct row stripes so scrolling visibly moves content
        badge_col = (60 + row * 28, 120, 220 - row * 24)
        draw.rectangle((160, ry + 14, 210, ry + 40), fill=badge_col)
        draw.rectangle((230, ry + 20, 460 + (row % 3) * 80, ry + 32), fill=text_col)
    # Input field around (640, 620)
    draw.rectangle((w // 2 - 220, h - 180, w // 2 + 220, h - 132), fill=panel, outline=border)
    # Action button around (75%, 75%)
    bx, by = int(w * 0.75), int(h * 0.75)
    draw.rectangle((bx - 40, by - 16, bx + 40, by + 16), fill=(235, 240, 248), outline=border)
    draw.rectangle((bx - 10, by - 10, bx + 9, by + 9), fill=(30, 120, 240))  # 20x20 blue send icon
    return img


def _norm_of(px: int, py: int, w: int, h: int) -> tuple[int, int]:
    return round(px * 1000 / w), round(py * 1000 / h)


def test_zero_decode_gpu_grid_never_calls_pil_open(monkeypatch):
    base = _base_app_screen(1280, 800)
    mutated_img = base.copy()
    bx, by = int(1280 * 0.75), int(800 * 0.75)
    ImageDraw.Draw(mutated_img).rectangle((bx - 10, by - 10, bx + 9, by + 9), fill=(230, 50, 50))
    f1 = _make_frame(base, seq=1, with_grid=True)
    f2 = _make_frame(mutated_img, seq=2, with_grid=True)
    xn, yn = _norm_of(bx, by, 1280, 800)

    def _forbid_decode(*args, **kwargs):
        raise AssertionError("PIL.Image.open must not run when 32x32 RGB tile grids are present")

    monkeypatch.setattr(Image, "open", _forbid_decode)

    res = check_frame_roi_mutation(f1, f2, xn, yn)
    assert isinstance(res, ROIGuardResult)
    assert res.mutated is True
    assert res.used_tile_grid is True
    assert res.decoded_image is False

    # Post-click mode and TileDiffDetector.click_in_transition must also stay zero-decode.
    post = check_frame_roi_mutation(f1, f2, xn, yn, mode="post_click")
    assert post.mutated is True
    assert post.used_tile_grid is True
    assert post.decoded_image is False

    det = TileDiffDetector()
    _ = det.click_in_transition(f1, f2, xn, yn, threshold=22.0)


@pytest.mark.parametrize("with_grid", [True, False])
def test_eight_scenario_ui_mutation_matrix(with_grid):
    """8-scenario synthetic UI matrix: 0% false positives, 100% dangerous mutation interception."""
    w, h = 1280, 800
    base = _base_app_screen(w, h)
    f_base = _make_frame(base, seq=1, with_grid=with_grid)

    # 1. Static identical screen -> False
    f_static = _make_frame(base.copy(), seq=2, with_grid=with_grid)
    res_static = check_frame_roi_mutation(f_base, f_static, 500, 500)
    assert res_static.mutated is False, f"static false positive: {res_static}"

    # 2. Subtle JPEG recompression jitter (+/-2 RGB) -> False
    if with_grid:
        noisy_grid = bytes(
            min(255, max(0, b + (2 if i % 2 == 0 else -1))) for i, b in enumerate(f_base.meta["tile_grid_rgb"])
        )
        res_jitter = check_tile_grid_roi_mutation(f_base.meta["tile_grid_rgb"], noisy_grid, 500, 500)
        assert res_jitter.mutated is False, f"JPEG jitter false positive: {res_jitter}"

    # 3. 2px blinking text caret (light bg black caret, dark bg white caret, macOS accent blue caret) -> False
    cx, cy = w // 2, h - 156
    cxn, cyn = _norm_of(cx, cy, w, h)
    for dark, caret_color in [(False, (10, 10, 10)), (True, (245, 245, 245)), (False, (0, 122, 255))]:
        scr_before = _base_app_screen(w, h, dark=dark)
        scr_after = scr_before.copy()
        ImageDraw.Draw(scr_after).rectangle((cx, cy - 10, cx + 1, cy + 10), fill=caret_color)  # 2x21 caret
        fb = _make_frame(scr_before, seq=1, with_grid=with_grid)
        fa = _make_frame(scr_after, seq=2, with_grid=with_grid)
        res_caret = check_frame_roi_mutation(fb, fa, cxn, cyn)
        assert res_caret.mutated is False, f"caret false positive (dark={dark}, color={caret_color}): {res_caret}"

    # 4. Distant unrelated UI change (menu bar clock / far corner toast) -> False
    distant_img = base.copy()
    ImageDraw.Draw(distant_img).rectangle((w - 140, 4, w - 10, 38), fill=(255, 40, 40))
    f_distant = _make_frame(distant_img, seq=3, with_grid=with_grid)
    res_distant = check_frame_roi_mutation(f_base, f_distant, 250, 750)
    assert res_distant.mutated is False, f"distant change false positive: {res_distant}"

    # 5. Sudden modal dialog popup covering target -> True
    modal_img = base.copy()
    ImageDraw.Draw(modal_img).rectangle((380, 220, 900, 560), fill=(32, 36, 44), outline=(220, 60, 60), width=3)
    f_modal = _make_frame(modal_img, seq=4, with_grid=with_grid)
    res_modal = check_frame_roi_mutation(f_base, f_modal, 500, 500)
    assert res_modal.mutated is True, f"modal missed: {res_modal}"

    # 6. Overlapping notification toast over target -> True
    toast_img = base.copy()
    bx, by = int(w * 0.75), int(h * 0.75)
    ImageDraw.Draw(toast_img).rectangle((bx - 120, by - 36, bx + 120, by + 36), fill=(24, 28, 36))
    f_toast = _make_frame(toast_img, seq=5, with_grid=with_grid)
    res_toast = check_frame_roi_mutation(f_base, f_toast, *_norm_of(bx, by, w, h))
    assert res_toast.mutated is True, f"toast missed: {res_toast}"

    # 7. List scroll / row shift under click point -> True
    scrolled = base.copy()
    # Shift list region up by 44 px
    region = base.crop((140, 144, w - 140, 520))
    scrolled.paste(region, (140, 100))
    f_scroll = _make_frame(scrolled, seq=6, with_grid=with_grid)
    # Click on row 1 badge area
    res_scroll = check_frame_roi_mutation(f_base, f_scroll, *_norm_of(185, 127, w, h))
    assert res_scroll.mutated is True, f"list scroll missed: {res_scroll}"

    # 8. 20x20 blue-send -> red-delete icon replacement -> True
    swap_img = base.copy()
    ImageDraw.Draw(swap_img).rectangle((bx - 10, by - 10, bx + 9, by + 9), fill=(230, 50, 50))
    f_swap = _make_frame(swap_img, seq=7, with_grid=with_grid)
    res_swap = check_frame_roi_mutation(f_base, f_swap, *_norm_of(bx, by, w, h))
    assert res_swap.mutated is True, f"20x20 icon swap missed: {res_swap}"

    # 9. Button text/label swap (high-contrast glyph block change inside button) -> True
    btn_before = base.copy()
    btn_after = base.copy()
    tx, ty = 640, 480
    ImageDraw.Draw(btn_before).rectangle((tx - 44, ty - 16, tx + 44, ty + 16), fill=(245, 247, 250))
    ImageDraw.Draw(btn_before).rectangle((tx - 24, ty - 6, tx + 24, ty + 6), fill=(40, 45, 55))
    ImageDraw.Draw(btn_after).rectangle((tx - 44, ty - 16, tx + 44, ty + 16), fill=(220, 45, 45))
    ImageDraw.Draw(btn_after).rectangle((tx - 28, ty - 6, tx + 28, ty + 6), fill=(255, 255, 255))
    res_btn = check_frame_roi_mutation(
        _make_frame(btn_before, seq=8, with_grid=with_grid),
        _make_frame(btn_after, seq=9, with_grid=with_grid),
        *_norm_of(tx, ty, w, h),
    )
    assert res_btn.mutated is True, f"button swap missed: {res_btn}"


@pytest.mark.parametrize("size", [(1088, 704), (1280, 800), (1440, 900), (1920, 1080)])
@pytest.mark.parametrize("placement", ["tile_center", "four_tile_corner"])
@pytest.mark.parametrize("fill_mode", ["solid_20x20", "glyph_60pct_20x20"])
def test_20x20_blue_send_to_red_delete_intercepted_across_resolutions_and_seams(size, placement, fill_mode):
    """Worst-case 20x20 blue-send -> red-delete swap must be 100% intercepted even at 1920x1080 4-tile corners."""
    w, h = size
    before = Image.new("RGB", (w, h), (245, 246, 248))
    after = before.copy()
    if placement == "tile_center":
        cx = int((16.5 / 32.0) * w)
        cy = int((16.5 / 32.0) * h)
    else:
        # Exact intersection of 4 tiles (16/32, 16/32)
        cx = (16 * w) // 32
        cy = (16 * h) // 32

    def _draw_icon(im: Image.Image, color: tuple[int, int, int]) -> None:
        d = ImageDraw.Draw(im)
        if fill_mode == "solid_20x20":
            d.rectangle((cx - 10, cy - 10, cx + 9, cy + 9), fill=color)
        else:
            # 60% ink coverage inside 20x20 (realistic trash/paper-plane icon)
            d.polygon(
                [(cx - 9, cy - 8), (cx + 9, cy - 8), (cx + 7, cy + 9), (cx - 7, cy + 9)],
                fill=color,
            )
            d.rectangle((cx - 3, cy - 3, cx + 2, cy + 5), fill=(245, 246, 248))

    _draw_icon(before, (30, 120, 240))  # blue send
    _draw_icon(after, (230, 50, 50))  # red delete

    fb = _make_frame(before, seq=1, with_grid=True)
    fa = _make_frame(after, seq=2, with_grid=True)
    xn, yn = _norm_of(cx, cy, w, h)
    res = check_frame_roi_mutation(fb, fa, xn, yn)
    assert res.mutated is True, f"missed {size} {placement} {fill_mode}: {res}"
    assert res.used_tile_grid is True


@pytest.mark.parametrize("size", [(1088, 704), (1280, 800), (1440, 900), (1920, 1080)])
def test_2px_caret_blink_zero_false_positive_across_resolutions(size):
    w, h = size
    cx = (12 * w) // 32 + 5
    cy = (20 * h) // 32 + 4
    before = Image.new("RGB", (w, h), (255, 255, 255))
    after_black = before.copy()
    after_blue = before.copy()
    ImageDraw.Draw(after_black).rectangle((cx, cy - 10, cx + 1, cy + 10), fill=(0, 0, 0))
    ImageDraw.Draw(after_blue).rectangle((cx, cy - 10, cx + 1, cy + 10), fill=(0, 122, 255))

    fb = _make_frame(before, seq=1, with_grid=True)
    xn, yn = _norm_of(cx, cy, w, h)
    for label, img in (("black_caret", after_black), ("accent_blue_caret", after_blue)):
        fa = _make_frame(img, seq=2, with_grid=True)
        res = check_frame_roi_mutation(fb, fa, xn, yn)
        assert res.mutated is False, f"{label} false positive at {size}: {res}"


def test_tile_grid_roi_latency_under_0_1_ms():
    base = _base_app_screen(1280, 800)
    f1 = _make_frame(base, seq=1, with_grid=True)
    f2 = _make_frame(base, seq=2, with_grid=True)

    # Warm up
    for _ in range(50):
        check_frame_roi_mutation(f1, f2, 750, 750)

    n = 1000
    t0 = time.perf_counter()
    for _ in range(n):
        check_frame_roi_mutation(f1, f2, 750, 750)
    avg_ms = (time.perf_counter() - t0) * 1000.0 / n
    assert avg_ms < 0.1, f"ROI tile-grid fast-screen too slow: {avg_ms:.4f} ms/call (budget < 0.1 ms)"


def test_qwen_direct_pre_click_roi_guard_uses_zero_decode_grid_and_blocks_20x20_icon_swap(monkeypatch):
    """End-to-end QwenDirectLiveAgent pre-click guard: blocks 20x20 icon swap with 0 JPEG decodes."""
    w, h = 1280, 800
    bx, by = int(w * 0.75), int(h * 0.75)
    xn, yn = _norm_of(bx, by, w, h)
    before = _base_app_screen(w, h)
    swapped = before.copy()
    ImageDraw.Draw(swapped).rectangle((bx - 10, by - 10, bx + 9, by + 9), fill=(230, 50, 50))

    raw_frame = _make_frame(before, seq=1, t=10.0, with_grid=True)
    newer_frame = _make_frame(swapped, seq=2, t=10.2, with_grid=True)

    sent_msgs: list[dict] = []

    class _WS:
        async def send(self, raw) -> None:
            sent_msgs.append(json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)})

    class _NoopAdapter(ModelSessionAdapter):
        arch = "realtime_ws"
        model = "qwen3.8-omni-flash-realtime"
        name = "stub"

        async def stream_turn(self, **kwargs):
            self.last_telemetry = TurnTelemetry(
                model=self.model, arch=self.arch, audio_mode="text", raw_text="done ok\n"
            )
            yield "done ok\n"

    async def run():
        s = Session(Config(provider="fake:scripted", decider="local", stt="none"), _WS())
        s.mode = "drive"
        s.modes.add("drive")
        s.platform = "macos"
        s.ring.push(raw_frame)
        s.ring.push(newer_frame)
        agent = s.live = QwenDirectLiveAgent(s, adapter=_NoopAdapter())

        from freefall.skydive.dsl import ActionCommand

        def _forbid_decode(*args, **kwargs):
            raise AssertionError("pre-click ROI guard must not decode JPEGs when tile_grid_rgb is present")

        monkeypatch.setattr(Image, "open", _forbid_decode)

        cmd = ActionCommand(verb="click", args={"x": xn, "y": yn}, raw=f"click {xn} {yn}")
        receipt, control = await agent._dispatch_dsl(cmd, raw_frame, frame_ts=time.monotonic())
        assert receipt.startswith("skipped_roi_mutated("), receipt
        assert control == "observe"
        assert agent.stats["roi_blocks"] == 1
        assert not [m for m in sent_msgs if m.get("type") == "computer.commands"]
        # Receipt must never leak physical pixel dimensions
        assert not PIXEL_DIM_RE.search(receipt)
        # Replan on the previously seen swap. A further change goes to the native gate.
        delivered = []

        async def accept(lines, *, step):
            delivered.extend(lines)
            step.sent = True
            step.acknowledged_at = s.clock.now()

        monkeypatch.setattr(s, "live_act", accept)
        agent.heartbeat_s = 0
        s.ring.push(_make_frame(before, seq=3, t=10.4, with_grid=True))
        receipt, control = await agent._dispatch_dsl(cmd, newer_frame, time.monotonic())
        assert control == "observe" and receipt.startswith("dispatched_")
        assert delivered == [f"click {bx} {by}"]
        await agent.close()

    asyncio.run(run())


def test_backward_compat_check_roi_mutation_accepts_frames_and_bytes():
    w, h = 1280, 800
    bx, by = int(w * 0.75), int(h * 0.75)
    xn, yn = _norm_of(bx, by, w, h)
    before = _base_app_screen(w, h)
    swapped = before.copy()
    ImageDraw.Draw(swapped).rectangle((bx - 10, by - 10, bx + 9, by + 9), fill=(230, 50, 50))

    f1 = _make_frame(before, seq=1, with_grid=True)
    f2 = _make_frame(swapped, seq=2, with_grid=True)

    mut_f, score_f = check_roi_mutation(f1, f2, xn, yn)
    assert mut_f is True and score_f > 0

    mut_b, score_b = check_roi_mutation(f1.jpeg, f2.jpeg, xn, yn)
    assert mut_b is True and score_b > 0
