"""Vision pipeline for Skydive mode: 32x32 dual-budget full-screen scaling,
unified 0-1000 coordinate mapping, tile change/settle detection, pre-click ROI
mutation guard, and optional data-driven click calibration / AX snapping.
"""

from __future__ import annotations

import asyncio
import base64
import math
import time
from dataclasses import dataclass
from io import BytesIO
from typing import Sequence

from PIL import Image, ImageChops, ImageDraw

TILE_SIZE = 32
CRUISE_TOKEN_BUDGET = 768
INSPECT_TOKEN_BUDGET = 2048
MIN_LIFT_RATIO = 0.41


@dataclass(frozen=True)
class ScaledFrame:
    jpeg: bytes
    width: int
    height: int
    src_width: int
    src_height: int
    frame_ts: float
    seq: int
    tiles: int
    tier: str  # "cruise" | "inspect"

    def b64(self) -> str:
        return base64.b64encode(self.jpeg).decode("ascii")

    def data_url(self) -> str:
        return "data:image/jpeg;base64," + self.b64()


@dataclass(frozen=True)
class ClickCalibration:
    """Optional client-side coordinate calibration derived from measured bias.

    Defaults to zero offset and no snapping so the raw pure-vision baseline is
    always measured honestly first.
    """

    dx_norm: float = 0.0
    dy_norm: float = 0.0
    snap_radius_norm: float = 0.0  # > 0 enables snapping to nearest known control box center

    def apply(
        self,
        x_norm: int,
        y_norm: int,
        controls: Sequence[tuple[int, int, int, int]] = (),
    ) -> tuple[int, int, bool]:
        """Return (calibrated_x, calibrated_y, snapped)."""
        cx = max(0, min(1000, round(x_norm + self.dx_norm)))
        cy = max(0, min(1000, round(y_norm + self.dy_norm)))
        if self.snap_radius_norm <= 0 or not controls:
            return cx, cy, False

        # If already inside a known control box, keep exact point (or center if tiny).
        for x1, y1, x2, y2 in controls:
            if x1 <= cx <= x2 and y1 <= cy <= y2:
                return cx, cy, False

        best_dist = self.snap_radius_norm
        best_pt: tuple[int, int] | None = None
        for x1, y1, x2, y2 in controls:
            mx = (x1 + x2) / 2.0
            my = (y1 + y2) / 2.0
            # Distance to box edge, not just center, to respect wide buttons.
            nx = min(max(cx, x1), x2)
            ny = min(max(cy, y1), y2)
            dist = math.hypot(cx - nx, cy - ny)
            if dist <= best_dist:
                best_dist = dist
                best_pt = (round(mx), round(my))

        if best_pt is not None:
            return best_pt[0], best_pt[1], True
        return cx, cy, False


def compute_tile_dimensions(
    src_width: int,
    src_height: int,
    budget_tokens: int = CRUISE_TOKEN_BUDGET,
    tile_size: int = TILE_SIZE,
) -> tuple[int, int, int]:
    """Compute (width, height, tile_count) aligned to `tile_size` within budget.

    - Never crops pixels: preserves full-screen aspect ratio.
    - Caps tile count `(w/32) * (h/32) <= budget_tokens`.
    - Gently lifts very small images below `0.41x` of target area so dense text
      stays legible without exceeding the token cap.
    """
    src_w = max(tile_size, int(src_width))
    src_h = max(tile_size, int(src_height))
    target_pixels = budget_tokens * (tile_size * tile_size)
    src_pixels = src_w * src_h

    if src_pixels > target_pixels:
        scale = math.sqrt(target_pixels / src_pixels)
    elif src_pixels < target_pixels * (MIN_LIFT_RATIO**2):
        # Lift tiny windows modestly while staying <= 1.5x original scale.
        scale = min(1.5, math.sqrt((target_pixels * (MIN_LIFT_RATIO**2)) / src_pixels))
    else:
        scale = 1.0

    ideal_cols = (src_w * scale) / tile_size
    ideal_rows = (src_h * scale) / tile_size
    src_ar = src_w / src_h

    # Search nearby 32x32 grid sizes within budget to minimize aspect-ratio
    # distortion while keeping high effective pixel utilization (no letterboxing).
    target_tiles = min(budget_tokens, max(1, int(round(ideal_cols * ideal_rows))))
    min_tiles = max(1, int(math.floor(target_tiles * 0.88)))
    c_lo = max(1, int(math.floor(ideal_cols)) - 3)
    c_hi = max(1, int(math.ceil(ideal_cols)) + 2)
    r_lo = max(1, int(math.floor(ideal_rows)) - 3)
    r_hi = max(1, int(math.ceil(ideal_rows)) + 2)

    best: tuple[float, int, int, int] | None = None
    for c in range(c_lo, c_hi + 1):
        for r in range(r_lo, r_hi + 1):
            tiles = c * r
            if tiles > budget_tokens or tiles < min_tiles:
                continue
            distort = abs((c / r) / src_ar - 1.0)
            cand = (distort, -tiles, c, r)
            if best is None or cand < best:
                best = cand

    if best is not None:
        _, _, cols, rows = best
    else:
        cols = max(1, round(ideal_cols))
        rows = max(1, round(ideal_rows))
        while cols * rows > budget_tokens:
            if cols >= rows and cols > 1:
                cols -= 1
            elif rows > 1:
                rows -= 1
            else:
                break

    return cols * tile_size, rows * tile_size, cols * rows


def scale_frame(
    image: bytes | Image.Image,
    *,
    frame_ts: float,
    seq: int,
    tier: str = "cruise",
    budget_tokens: int | None = None,
    quality: int | None = None,
    cursor_norm: tuple[int, int] | None = None,
) -> ScaledFrame:
    """Scale a full-screen frame to 32x32-aligned cruise (768) or inspect (2048) budget."""
    budget = budget_tokens or (INSPECT_TOKEN_BUDGET if tier == "inspect" else CRUISE_TOKEN_BUDGET)
    jpeg_quality = quality if quality is not None else (90 if tier == "inspect" else 80)
    if isinstance(image, (bytes, bytearray)):
        with Image.open(BytesIO(image)) as im:
            src_w, src_h = im.size
            dst_w, dst_h, tiles = compute_tile_dimensions(src_w, src_h, budget_tokens=budget)
            # Zero-copy fast path: already JPEG at exact 32x32-aligned dimensions.
            if (
                im.format == "JPEG"
                and (dst_w, dst_h) == (src_w, src_h)
                and len(image) <= 180_000
            ):
                return ScaledFrame(
                    jpeg=bytes(image),
                    width=dst_w,
                    height=dst_h,
                    src_width=src_w,
                    src_height=src_h,
                    frame_ts=frame_ts,
                    seq=seq,
                    tiles=tiles,
                    tier=tier,
                )
            rgb = im.convert("RGB")
    else:
        rgb = image.convert("RGB")
        src_w, src_h = rgb.size
        dst_w, dst_h, tiles = compute_tile_dimensions(src_w, src_h, budget_tokens=budget)

    if (dst_w, dst_h) != (src_w, src_h):
        resized = rgb.resize((dst_w, dst_h), Image.Resampling.LANCZOS)
    else:
        resized = rgb

    out = BytesIO()
    # Keep pixels clean: pointer position is conveyed via text `cursor=(x,y)`
    # without painting a circle over small buttons or text.
    resized.save(out, format="JPEG", quality=jpeg_quality, subsampling=0 if tier == "inspect" else 2)
    return ScaledFrame(
        jpeg=out.getvalue(),
        width=dst_w,
        height=dst_h,
        src_width=src_w,
        src_height=src_h,
        frame_ts=frame_ts,
        seq=seq,
        tiles=tiles,
        tier=tier,
    )


def norm_to_logical(
    x_norm: float,
    y_norm: float,
    logical_width: float,
    logical_height: float,
    origin_x: float = 0.0,
    origin_y: float = 0.0,
) -> tuple[float, float]:
    """Map model 0-1000 normalized coordinates to OS logical desktop points."""
    x = origin_x + (max(0.0, min(1000.0, x_norm)) / 1000.0) * logical_width
    y = origin_y + (max(0.0, min(1000.0, y_norm)) / 1000.0) * logical_height
    return x, y


def logical_to_norm(
    x_pt: float,
    y_pt: float,
    logical_width: float,
    logical_height: float,
    origin_x: float = 0.0,
    origin_y: float = 0.0,
) -> tuple[int, int]:
    """Map OS logical desktop points back to model 0-1000 normalized coordinates."""
    if logical_width <= 0 or logical_height <= 0:
        return 0, 0
    xn = ((x_pt - origin_x) / logical_width) * 1000.0
    yn = ((y_pt - origin_y) / logical_height) * 1000.0
    return max(0, min(1000, round(xn))), max(0, min(1000, round(yn)))


class TileDiffDetector:
    """32x32-grid luminance change detector for event-driven frame triggering
    and post-action UI settle detection (150ms stability window).
    """

    def __init__(
        self,
        *,
        grid_cols: int = 32,
        grid_rows: int = 32,
        pixel_threshold: int = 12,
        changed_tile_ratio: float = 0.015,
        settle_ms: float = 150.0,
    ) -> None:
        self.grid_cols = grid_cols
        self.grid_rows = grid_rows
        self.pixel_threshold = pixel_threshold
        self.changed_tile_ratio = changed_tile_ratio
        self.settle_ms = settle_ms
        self._last_grid: bytes | None = None
        self._last_change_ts: float = 0.0
        self._saw_motion_since_action: bool = False
        self._wait_event: asyncio.Event | None = None
        self._wait_grid: bytes | None = None

    @property
    def waiting_for_change(self) -> bool:
        return self._wait_event is not None

    async def wait_for_change(self, source: bytes, remaining_ms: float, latest: bytes | None = None) -> str | None:
        """Wait for a different, stable view within the original time budget."""
        if remaining_ms <= self.settle_ms:
            await asyncio.sleep(remaining_ms / 1000.0)
            return None
        signal = asyncio.Event()
        try:
            async with asyncio.timeout(remaining_ms / 1000.0):
                self._last_grid = self._wait_grid = self._luma_grid(source)
                self.mark_action_dispatched(time.monotonic())
                self._wait_event = signal
                if latest is not None and latest != source:
                    self.feed(latest, time.monotonic())
                while not signal.is_set():
                    await signal.wait()
                return "screen_settled"
        except TimeoutError:
            return None
        finally:
            self._wait_event = self._wait_grid = None

    def _luma_grid(self, image: bytes | Image.Image) -> bytes:
        if isinstance(image, (bytes, bytearray)):
            with Image.open(BytesIO(image)) as im:
                small = im.convert("L").resize((self.grid_cols, self.grid_rows), Image.Resampling.BILINEAR)
        else:
            small = image.convert("L").resize((self.grid_cols, self.grid_rows), Image.Resampling.BILINEAR)
        return small.tobytes()

    def _change_ratio(self, before: bytes, after: bytes) -> float:
        changed = sum(abs(a - b) >= self.pixel_threshold for a, b in zip(before, after))
        return changed / max(1, len(after))

    def frame_change_ratio(self, before: bytes, after: bytes) -> float:
        """Compute global 32x32 RGB tile change ratio without mutating live state."""
        size = (self.grid_cols, self.grid_rows)
        with Image.open(BytesIO(before)) as a, Image.open(BytesIO(after)) as b:
            ga = a.convert("RGB").resize(size, Image.Resampling.BILINEAR).tobytes()
            gb = b.convert("RGB").resize(size, Image.Resampling.BILINEAR).tobytes()
        thresh = max(8, self.pixel_threshold)
        total = self.grid_cols * self.grid_rows
        changed = sum(
            max(abs(ga[i] - gb[i]), abs(ga[i + 1] - gb[i + 1]), abs(ga[i + 2] - gb[i + 2])) >= thresh
            for i in range(0, len(ga), 3)
        )
        return changed / max(1, total)

    def click_in_transition(self, before: bytes, after: bytes, x: int, y: int, threshold: float) -> bool:
        """Compare these two frames without advancing the live detector."""
        with Image.open(BytesIO(before)) as a, Image.open(BytesIO(after)) as b:
            if self._change_ratio(self._luma_grid(a), self._luma_grid(b)) < self.changed_tile_ratio:
                return False
            visible, _ = check_roi_mutation(a, b, x, y, mean_diff_threshold=threshold)
            return not visible

    def mark_action_dispatched(self, ts: float) -> None:
        self._saw_motion_since_action = False
        self._last_change_ts = ts

    def feed(self, image: bytes | Image.Image, ts: float) -> tuple[bool, float, bool]:
        """Feed a frame.

        Returns `(changed, changed_ratio, settled)` where:
        - `changed`: True if tile fraction exceeding `pixel_threshold` >= `changed_tile_ratio`.
        - `changed_ratio`: fraction of changed grid tiles in [0.0, 1.0].
        - `settled`: True if motion happened after an action and the screen has
          remained stable for at least `settle_ms`.
        """
        grid = self._luma_grid(image)
        if self._last_grid is None:
            self._last_grid = grid
            self._last_change_ts = ts
            return True, 1.0, False

        ratio = self._change_ratio(self._last_grid, grid)
        changed = ratio >= self.changed_tile_ratio
        if changed:
            if self._wait_event is not None:
                self._wait_event.clear()
            self._last_grid = grid
            self._last_change_ts = ts
            self._saw_motion_since_action = True
            return True, ratio, False

        settled = self._saw_motion_since_action and ((ts - self._last_change_ts) * 1000.0 >= self.settle_ms)
        if settled and self._wait_event is not None and self._wait_grid is not None:
            # A flash that reverted to the source isn't a new view.
            settled = (
                not self._wait_event.is_set() and self._change_ratio(self._wait_grid, grid) >= self.changed_tile_ratio
            )
            if settled:
                self._wait_event.set()
        return False, ratio, settled

    def reset(self) -> None:
        self._last_grid = None
        self._last_change_ts = 0.0
        self._saw_motion_since_action = False


def check_roi_mutation(
    frame_before: bytes | Image.Image,
    frame_after: bytes | Image.Image,
    x_norm: float,
    y_norm: float,
    *,
    radius_px: int = 32,
    mean_diff_threshold: float = 22.0,
) -> tuple[bool, float]:
    """Fast local ROI pixel diff around click point `(x_norm, y_norm)`.

    Returns `(mutated, mean_abs_diff)`. Catches sudden popups or layout shifts
    that happened during commercial API RTT so stale clicks are aborted locally.
    """

    def _load(src: bytes | Image.Image) -> Image.Image:
        if isinstance(src, (bytes, bytearray)):
            with Image.open(BytesIO(src)) as im:
                return im.convert("RGB")
        return src.convert("RGB")

    im1 = _load(frame_before)
    im2 = _load(frame_after)
    if im1.size != im2.size:
        im2 = im2.resize(im1.size, Image.Resampling.BILINEAR)

    w, h = im1.size
    cx = int(round((max(0.0, min(1000.0, x_norm)) / 1000.0) * max(1, w - 1)))
    cy = int(round((max(0.0, min(1000.0, y_norm)) / 1000.0) * max(1, h - 1)))
    box = (
        max(0, cx - radius_px),
        max(0, cy - radius_px),
        min(w, cx + radius_px),
        min(h, cy + radius_px),
    )
    if box[2] <= box[0] or box[3] <= box[1]:
        return False, 0.0

    diff = ImageChops.difference(im1.crop(box), im2.crop(box))
    raw = diff.tobytes()
    mean_diff = sum(raw) / max(1, len(raw))
    return mean_diff >= mean_diff_threshold, mean_diff
