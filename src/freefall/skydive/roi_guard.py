"""Zero-decode GPU 32x32 RGB tile-grid ROI mutation fast-screen (Lane C / G6).

Consumes the 32x32 RGB tile grid produced on macOS by `MetalTileDiffer` (3072
raw bytes attached to `Frame.meta["tile_grid_rgb"]`) to detect dangerous target
mutations (popups, toasts, list scrolls, 20x20 blue-send->red-delete icon swaps,
button label swaps) in <0.1 ms with zero JPEG decoding, while staying immune to
2px blinking text carets and subtle JPEG jitter.

Falls back to localized RGB patch inspection (with the same small-icon chroma
sensitivity and narrow-caret immunity) only when client tile grids are absent.
"""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from typing import Any, Literal

from PIL import Image

from .vision import TILE_GRID_COLS, TILE_GRID_RGB_BYTES, TILE_GRID_ROWS, frame_tile_grid_rgb

ROIMode = Literal["pre_click", "post_click"]

# 32x32 RGB tile-grid thresholds calibrated against worst-case 2x22 blinking
# carets (black/white/accent-blue on 1088x704, max tile delta <= 15) and
# worst-case 20x20 dangerous icon swaps (solid or 60%-glyph, centered or split
# across a 4-tile corner on 1920x1080, chroma sum >= 45 / luma sum >= 35).
DEFAULT_GRID_PEAK_THRESHOLD = 20.0
DEFAULT_GRID_SUM_THRESHOLD = 26.0
DEFAULT_GRID_CHROMA_THRESHOLD = 20.0
DEFAULT_GRID_CHROMA_SUM_THRESHOLD = 24.0
DEFAULT_GRID_TILE_CHANGED_THRESHOLD = 9
DEFAULT_GRID_MIN_CHANGED_TILES = 3
DEFAULT_GRID_NOISE_FLOOR = 4
DEFAULT_GRID_CHROMA_NOISE_FLOOR = 5
DEFAULT_POST_CLICK_GRID_THRESHOLD = 2.5
_RESAMPLED_NOISE_FLOOR = 8

# Pixel-patch fallback parameters (only used when tile_grid_rgb is unavailable).
_PIXEL_CHANNEL_THRESHOLD = 24
_PIXEL_CHROMA_THRESHOLD = 40
_CARET_MAX_WIDTH_PX = 4
_CARET_MAX_CHANGED_PX = 72
_SMALL_ICON_MIN_CHROMA_PX = 120
_SMALL_ICON_MIN_CHANGED_PX = 220


@dataclass(frozen=True)
class ROIGuardResult:
    """Structured outcome of a pre-click or post-click ROI mutation check."""

    mutated: bool
    score: float
    used_tile_grid: bool
    decoded_image: bool
    reason: str
    peak_channel: float = 0.0
    peak_chroma: float = 0.0
    sum_channel: float = 0.0
    sum_chroma: float = 0.0
    changed_tiles: int = 0


def check_tile_grid_roi_mutation(
    grid_before: bytes | bytearray,
    grid_after: bytes | bytearray,
    x_norm: float,
    y_norm: float,
    *,
    mode: ROIMode = "pre_click",
    frame_width: int = 0,
    frame_height: int = 0,
    resampled: bool = False,
    peak_threshold: float = DEFAULT_GRID_PEAK_THRESHOLD,
    sum_threshold: float = DEFAULT_GRID_SUM_THRESHOLD,
    chroma_threshold: float = DEFAULT_GRID_CHROMA_THRESHOLD,
    chroma_sum_threshold: float = DEFAULT_GRID_CHROMA_SUM_THRESHOLD,
    tile_changed_threshold: int = DEFAULT_GRID_TILE_CHANGED_THRESHOLD,
    min_changed_tiles: int = DEFAULT_GRID_MIN_CHANGED_TILES,
    noise_floor: int = DEFAULT_GRID_NOISE_FLOOR,
    chroma_noise_floor: int = DEFAULT_GRID_CHROMA_NOISE_FLOOR,
    post_click_threshold: float = DEFAULT_POST_CLICK_GRID_THRESHOLD,
) -> ROIGuardResult:
    """Zero-decode 3x3 neighborhood ROI check over 32x32 packed RGB tile grids.

    Inspects at most 9 tiles (27 bytes each) around normalized `(x_norm, y_norm)`.
    When `frame_width` and `frame_height` are supplied, scales thresholds for
    small single-app windows (eliminating 2px caret false positives on 400x600 /
    640x480) and HiDPI/2K/4K captures (catching 20x20 dangerous icon swaps).
    """
    if len(grid_before) != TILE_GRID_RGB_BYTES or len(grid_after) != TILE_GRID_RGB_BYTES:
        raise ValueError(f"expected {TILE_GRID_RGB_BYTES}-byte 32x32 RGB tile grids")

    eff_peak = float(peak_threshold)
    eff_sum = float(sum_threshold)
    eff_chroma = float(chroma_threshold)
    eff_chroma_sum = float(chroma_sum_threshold)
    eff_chroma_floor = int(chroma_noise_floor)
    eff_post = float(post_click_threshold)

    tile_area = (
        (float(frame_width) / TILE_GRID_COLS) * (float(frame_height) / TILE_GRID_ROWS)
        if frame_width > 0 and frame_height > 0
        else 0.0
    )
    if tile_area > 0.0:
        if mode == "pre_click" and tile_area < 650.0:
            # Small single-app window: a 2x21 (~42px) blinking caret fills a larger
            # fraction of one tile than on full-screen captures, while a 20x20 icon
            # fills ~400px (>60% of the tile). Raise the single-tile floor above the
            # 44px caret ceiling while keeping icon swaps well above threshold.
            caret_floor = min(68.0, (255.0 * 44.0) / max(1.0, tile_area) + 2.0)
            eff_peak = max(eff_peak, caret_floor)
            eff_sum = max(eff_sum, caret_floor + 6.0)
            eff_chroma = max(eff_chroma, caret_floor)
            eff_chroma_sum = max(eff_chroma_sum, caret_floor + 4.0)
        elif mode == "pre_click" and tile_area > 2200.0:
            # 2K/4K captures: a 20x20 (60% glyph = 240px) blue->red swap dilutes in
            # larger tiles; smoothly lower chroma sensitivity above the JPEG jitter floor.
            scale = max(0.35, 2200.0 / tile_area)
            eff_chroma = max(8.0, eff_chroma * scale)
            eff_chroma_sum = max(10.0, eff_chroma_sum * scale)
            eff_chroma_floor = max(2, int(round(eff_chroma_floor * scale)))
            if resampled:
                # A 60%-filled 20x20 glyph split four ways contributes 60 pixels
                # per tile, with a 390-level red-minus-blue swing before averaging.
                quarter_chroma = max(2, int(60 * 390 / tile_area))
                eff_chroma_sum = min(eff_chroma_sum, 4 * quarter_chroma)
        elif mode == "post_click" and tile_area >= 1800.0:
            eff_post = max(2.0, min(eff_post, 2.5))

    if resampled and mode == "pre_click":
        noise_floor = max(noise_floor, _RESAMPLED_NOISE_FLOOR)

    nx = max(0.0, min(1000.0, float(x_norm)))
    ny = max(0.0, min(1000.0, float(y_norm)))
    cx = min(TILE_GRID_COLS - 1, int((nx / 1000.0) * TILE_GRID_COLS))
    cy = min(TILE_GRID_ROWS - 1, int((ny / 1000.0) * TILE_GRID_ROWS))

    r0 = cy - 1 if cy > 0 else 0
    r1 = cy + 1 if cy < TILE_GRID_ROWS - 1 else TILE_GRID_ROWS - 1
    c0 = cx - 1 if cx > 0 else 0
    c1 = cx + 1 if cx < TILE_GRID_COLS - 1 else TILE_GRID_COLS - 1

    gb = memoryview(grid_before)
    ga = memoryview(grid_after)

    peak_max = 0
    peak_chroma = 0
    sum_max = 0
    sum_chroma = 0
    weak_r = weak_g = weak_b = 0
    changed_tiles = 0

    for row in range(r0, r1 + 1):
        row_base = row * TILE_GRID_COLS
        for col in range(c0, c1 + 1):
            o = (row_base + col) * 3
            dr = gb[o] - ga[o]
            dg = gb[o + 1] - ga[o + 1]
            db = gb[o + 2] - ga[o + 2]

            adr = -dr if dr < 0 else dr
            adg = -dg if dg < 0 else dg
            adb = -db if db < 0 else db
            t_max = adr if adr >= adg else adg
            if adb > t_max:
                t_max = adb

            d_rg = dr - dg
            d_gb = dg - db
            d_rb = dr - db
            a_rg = -d_rg if d_rg < 0 else d_rg
            a_gb = -d_gb if d_gb < 0 else d_gb
            a_rb = -d_rb if d_rb < 0 else d_rb
            t_chroma = a_rg if a_rg >= a_gb else a_gb
            if a_rb > t_chroma:
                t_chroma = a_rb

            if t_max > peak_max:
                peak_max = t_max
            if t_chroma > peak_chroma:
                peak_chroma = t_chroma
            if t_max >= noise_floor:
                sum_max += t_max
            if t_chroma >= eff_chroma_floor:
                if not resampled or t_max >= noise_floor:
                    sum_chroma += t_chroma
                elif t_chroma > t_max:
                    # Opposing channel shifts can be a color swap split across
                    # tiles. Sum signed deltas so alternating edge jitter cancels.
                    weak_r += dr
                    weak_g += dg
                    weak_b += db
            if t_max >= tile_changed_threshold:
                changed_tiles += 1

    if resampled:
        sum_chroma += max(weak_r, weak_g, weak_b) - min(weak_r, weak_g, weak_b)

    score = float(max(peak_max, peak_chroma, sum_max * 0.5, sum_chroma * 0.5))

    if mode == "post_click":
        mutated = peak_max >= eff_post or peak_chroma >= eff_post + 1.0 or changed_tiles >= 2
        reason = "grid_post_click_changed" if mutated else "grid_stable"
    else:
        if peak_chroma >= eff_chroma or sum_chroma >= eff_chroma_sum:
            mutated, reason = True, "grid_chroma_shift"
        elif peak_max >= eff_peak or sum_max >= eff_sum:
            mutated, reason = True, "grid_luma_shift"
        elif changed_tiles >= min_changed_tiles:
            mutated, reason = True, "grid_neighborhood_shift"
        else:
            mutated, reason = False, "grid_stable"

    return ROIGuardResult(
        mutated=mutated,
        score=score,
        used_tile_grid=True,
        decoded_image=False,
        reason=reason,
        peak_channel=float(peak_max),
        peak_chroma=float(peak_chroma),
        sum_channel=float(sum_max),
        sum_chroma=float(sum_chroma),
        changed_tiles=changed_tiles,
    )


def _load_rgb_image(src: Any) -> Image.Image:
    raw = getattr(src, "jpeg", src)
    if isinstance(raw, (bytes, bytearray)):
        with Image.open(BytesIO(raw)) as im:
            return im.convert("RGB")
    return raw.convert("RGB")


def _check_pixel_roi_mutation(
    frame_before: Any,
    frame_after: Any,
    x_norm: float,
    y_norm: float,
    *,
    mode: ROIMode = "pre_click",
    radius_px: int = 32,
    mean_diff_threshold: float = 22.0,
) -> ROIGuardResult:
    """Localized 64x64 pixel fallback when client tile grids are absent.

    Applies small-icon chroma/area detection plus narrow vertical caret immunity
    so fallback behavior matches the zero-decode GPU grid fast-screen.
    """
    im1 = _load_rgb_image(frame_before)
    im2 = _load_rgb_image(frame_after)
    if im1.size != im2.size:
        im2 = im2.resize(im1.size, Image.Resampling.BILINEAR)

    w, h = im1.size
    cx = max(0, min(max(0, w - 1), round(max(0.0, min(1000.0, float(x_norm))) * w / 1000.0)))
    cy = max(0, min(max(0, h - 1), round(max(0.0, min(1000.0, float(y_norm))) * h / 1000.0)))
    box = (
        max(0, cx - radius_px),
        max(0, cy - radius_px),
        min(w, cx + radius_px),
        min(h, cy + radius_px),
    )
    bw = box[2] - box[0]
    bh = box[3] - box[1]
    if bw <= 0 or bh <= 0:
        return ROIGuardResult(False, 0.0, False, True, "pixel_empty")

    a = im1.crop(box).tobytes()
    b = im2.crop(box).tobytes()
    if a == b:
        return ROIGuardResult(False, 0.0, False, True, "pixel_identical")

    total_abs = 0
    changed_px = 0
    chroma_px = 0
    min_x = bw
    max_x = -1

    for idx in range(0, len(a), 3):
        dr = a[idx] - b[idx]
        dg = a[idx + 1] - b[idx + 1]
        db = a[idx + 2] - b[idx + 2]
        adr = -dr if dr < 0 else dr
        adg = -dg if dg < 0 else dg
        adb = -db if db < 0 else db
        total_abs += adr + adg + adb

        p_max = adr if adr >= adg else adg
        if adb > p_max:
            p_max = adb
        if p_max >= _PIXEL_CHANNEL_THRESHOLD:
            changed_px += 1
            px = (idx // 3) % bw
            if px < min_x:
                min_x = px
            if px > max_x:
                max_x = px

            d_rg = dr - dg
            d_gb = dg - db
            d_rb = dr - db
            a_rg = -d_rg if d_rg < 0 else d_rg
            a_gb = -d_gb if d_gb < 0 else d_gb
            a_rb = -d_rb if d_rb < 0 else d_rb
            p_chroma = a_rg if a_rg >= a_gb else a_gb
            if a_rb > p_chroma:
                p_chroma = a_rb
            if p_chroma >= _PIXEL_CHROMA_THRESHOLD:
                chroma_px += 1

    mean_diff = total_abs / max(1, len(a))

    if mode == "post_click":
        mutated = mean_diff >= mean_diff_threshold or changed_px >= 24
        return ROIGuardResult(
            mutated=mutated,
            score=float(mean_diff),
            used_tile_grid=False,
            decoded_image=True,
            reason="pixel_post_click_changed" if mutated else "pixel_stable",
        )

    # Exempt narrow blinking vertical text caret (<= 4px wide, <= 72 changed px).
    if changed_px > 0 and changed_px <= _CARET_MAX_CHANGED_PX and (max_x - min_x + 1) <= _CARET_MAX_WIDTH_PX:
        return ROIGuardResult(False, float(mean_diff), False, True, "pixel_caret_exempt")

    if mean_diff >= mean_diff_threshold:
        return ROIGuardResult(True, float(mean_diff), False, True, "pixel_mean_diff")
    if chroma_px >= _SMALL_ICON_MIN_CHROMA_PX:
        return ROIGuardResult(True, float(max(mean_diff, chroma_px / 8.0)), False, True, "pixel_icon_chroma_swap")
    if changed_px >= _SMALL_ICON_MIN_CHANGED_PX:
        return ROIGuardResult(True, float(max(mean_diff, changed_px / 10.0)), False, True, "pixel_icon_area_swap")

    return ROIGuardResult(False, float(mean_diff), False, True, "pixel_stable")


def check_frame_roi_mutation(
    frame_before: Any,
    frame_after: Any,
    x_norm: float,
    y_norm: float,
    *,
    mode: ROIMode = "pre_click",
    radius_px: int = 32,
    mean_diff_threshold: float = 22.0,
) -> ROIGuardResult:
    """Fast-screen ROI mutation around `(x_norm, y_norm)`.

    Prefers the zero-decode client 32x32 RGB tile grid when attached to both
    frames; falls back to localized RGB pixel comparison otherwise.
    """
    gb = frame_tile_grid_rgb(frame_before)
    ga = frame_tile_grid_rgb(frame_after)
    if gb is not None and ga is not None:
        fw = int(getattr(frame_before, "width", 0) or 0)
        fh = int(getattr(frame_before, "height", 0) or 0)
        if mode == "post_click":
            return check_tile_grid_roi_mutation(
                gb,
                ga,
                x_norm,
                y_norm,
                mode="post_click",
                frame_width=fw,
                frame_height=fh,
                post_click_threshold=max(2.0, min(mean_diff_threshold, DEFAULT_POST_CLICK_GRID_THRESHOLD)),
            )
        aw = int(getattr(frame_after, "width", 0) or 0)
        ah = int(getattr(frame_after, "height", 0) or 0)
        # Same mapping and aspect ratio, allowing one pixel of capture rounding.
        resampled = (
            (fw, fh) != (aw, ah)
            and min(fw, fh, aw, ah) > 0
            and abs(fw * ah - aw * fh) <= max(fw, fh, aw, ah)
            and all(
                frame_before.meta.get(k) == frame_after.meta.get(k)
                for k in ("display", "region", "scale", "windows", "hold_generation")
            )
        )
        if resampled and aw * ah > fw * fh:
            # Calibrate for the most diluted icon, independent of frame order.
            fw, fh = aw, ah
        scale = max(0.5, min(3.0, mean_diff_threshold / 22.0)) if mean_diff_threshold > 0 else 1.0
        return check_tile_grid_roi_mutation(
            gb,
            ga,
            x_norm,
            y_norm,
            mode="pre_click",
            frame_width=fw,
            frame_height=fh,
            resampled=resampled,
            peak_threshold=DEFAULT_GRID_PEAK_THRESHOLD * scale,
            sum_threshold=DEFAULT_GRID_SUM_THRESHOLD * scale,
            chroma_threshold=DEFAULT_GRID_CHROMA_THRESHOLD * scale,
            chroma_sum_threshold=DEFAULT_GRID_CHROMA_SUM_THRESHOLD * scale,
        )

    return _check_pixel_roi_mutation(
        frame_before,
        frame_after,
        x_norm,
        y_norm,
        mode=mode,
        radius_px=radius_px,
        mean_diff_threshold=mean_diff_threshold,
    )
