"""Vision pipeline for Skydive mode: 32x32 dual-budget full-screen scaling,
unified 0-1000 coordinate mapping, tile change/settle detection, pre-click ROI
mutation guard, and optional data-driven click calibration / AX snapping.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import math
import threading
import time
from dataclasses import dataclass, replace
from io import BytesIO
from typing import TYPE_CHECKING, Any, Sequence

from PIL import Image, ImageFile

from ..config import Config

if TYPE_CHECKING:
    from ..types import Frame
    from .dsl import ActionCommand

TILE_SIZE = 32
TILE_GRID_COLS = 32
TILE_GRID_ROWS = 32
TILE_GRID_TILES = TILE_GRID_COLS * TILE_GRID_ROWS
TILE_GRID_RGB_BYTES = TILE_GRID_TILES * 3
TILE_GRID_LUMA_BYTES = TILE_GRID_TILES
MAX_DIFF_TILES = 32
PIXEL_DIFF_DEFAULT_MIN_PX = 10
PIXEL_DIFF_DEFAULT_MIN_DELTA = 12
CRUISE_TOKEN_BUDGET = 768
INSPECT_TOKEN_BUDGET = 2048
INSPECT_CAPTURE_MAX_EDGE = 2048
# DashScope `qwen3.8-omni-flash-realtime` enforces a hard 256 KiB (262,144 B)
# single WebSocket frame limit (close code 1009; Raixis maps it to 4503) and
# server-side downsamples each `input_image_buffer.append` frame to ~594-640
# video tokens (~1056x576 / 1024x640).
# 185,000 B JPEG -> 246,668 B Base64 -> ~246,718 B (~240.9 KiB) JSON payload,
# keeping ~15.1 KiB headroom below 256 KiB for both Direct and Hosted modes.
REALTIME_MAX_IMAGE_BYTES = 185_000
# Backwards-compatible alias kept for callers/tests referencing the PR #461 name.
HOSTED_REALTIME_MAX_IMAGE_BYTES = REALTIME_MAX_IMAGE_BYTES
# Server-aligned full-screen inspect budget for qwen3.8-omni-flash-realtime:
# keeps ~1472x832 / 1440x896 with Q78-92 (4:4:4 when budget permits) under 185 KB.
INSPECT_REALTIME_TOKEN_BUDGET = 1280
# Focused local ROI crop budget aligned 1:1 to upstream ~600-token ViT grid
# (e.g. 1024x640 or 1024x576 at Q86-92 4:4:4, <= 185 KB).
ROI_CROP_TOKEN_BUDGET = 640
ROI_CROP_FRACTION = 0.45
_WS_IMAGE_JSON_OVERHEAD = len('{"type": "input_image_buffer.append", "image": ""}')
MIN_LIFT_RATIO = 0.41


def validate_diff_tiles(raw: Any) -> list[tuple[int, int, int, int, int]] | None:
    """Validate wire `diff_tiles` entries at the protocol boundary.

    Each entry is `[tile_idx, changed_px, max_delta, span_w, span_h]` on the
    32x32 grid. Rejects booleans, non-integers, out-of-range values, and lists
    exceeding `MAX_DIFF_TILES`.
    """
    if not isinstance(raw, list) or len(raw) > MAX_DIFF_TILES:
        return None
    out: list[tuple[int, int, int, int, int]] = []
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) != 5:
            return None
        if any(type(v) is not int for v in item):
            return None
        idx, px, delta, sw, sh = item
        if not (0 <= idx < TILE_GRID_TILES):
            return None
        if not (1 <= px <= 16_000_000):
            return None
        if not (1 <= delta <= 255):
            return None
        if not (1 <= sw <= 16_384 and 1 <= sh <= 16_384):
            return None
        out.append((idx, px, delta, sw, sh))
    return out


def frame_diff_tiles(source: Any) -> tuple[list[tuple[int, int, int, int, int]] | None, bool]:
    """Return `(diff_tiles, overflow)` attached to a Frame, or `(None, False)` when absent."""
    meta = getattr(source, "meta", None)
    if not isinstance(meta, dict):
        return None, False
    overflow = meta.get("diff_tile_overflow") is True
    tiles = meta.get("diff_tiles")
    if isinstance(tiles, list):
        return tiles, overflow
    if overflow:
        return [], True
    return None, False


class PixelDiffTracker:
    """Stateful ambient-noise filter and post-action visual confirmation over
    client-computed lossless 32x32 `diff_tiles`.

    Learns tiles that mutate spontaneously across repeated idle frames (taskbar
    clock, animations, already-blinking carets) without hardcoding UI geometry,
    then confirms small real UI changes (single digits, checkboxes, 1px focus
    rings) in <0.1 ms with zero JPEG decoding.
    """

    def __init__(
        self,
        *,
        ambient_ttl_s: float = 20.0,
        ambient_candidate_window_s: float = 10.0,
        min_ambient_hits: int = 2,
        ambient_cooldown_s: float = 0.8,
        min_px: int = PIXEL_DIFF_DEFAULT_MIN_PX,
        min_delta: int = PIXEL_DIFF_DEFAULT_MIN_DELTA,
    ) -> None:
        self.ambient_ttl_s = ambient_ttl_s
        self.ambient_candidate_window_s = ambient_candidate_window_s
        self.min_ambient_hits = max(1, min_ambient_hits)
        self.ambient_cooldown_s = max(0.0, ambient_cooldown_s)
        self.min_px = min_px
        self.min_delta = min_delta
        # Confirmed ambient tiles: tile_idx -> (last_seen_ts, max_ambient_px)
        self._ambient: dict[int, tuple[float, int]] = {}
        # Single-hit / pre-promotion candidates: tile_idx -> (last_seen_ts, hits, max_px)
        self._ambient_candidates: dict[int, tuple[float, int, int]] = {}
        self._ambient_muted_until: float = 0.0
        self._lock = threading.Lock()

    def reset(self) -> None:
        with self._lock:
            self._ambient.clear()
            self._ambient_candidates.clear()
            self._ambient_muted_until = 0.0

    def note_action_finished(self, now: float) -> None:
        """Pause ambient learning briefly so trailing post-action settle frames
        are never mistaken for background noise."""
        with self._lock:
            self._ambient_muted_until = max(self._ambient_muted_until, now + self.ambient_cooldown_s)

    def _prune(self, now: float) -> None:
        cutoff = now - self.ambient_ttl_s
        for idx in [k for k, (ts, _) in self._ambient.items() if ts < cutoff]:
            self._ambient.pop(idx, None)
        cand_cutoff = now - self.ambient_candidate_window_s
        for idx in [k for k, (ts, _, _) in self._ambient_candidates.items() if ts < cand_cutoff]:
            self._ambient_candidates.pop(idx, None)

    def record_ambient(self, frame: Any, now: float) -> None:
        """Record tiles changing spontaneously outside an action window.

        Requires repeated spontaneous hits (`min_ambient_hits`) outside the
        post-action cooldown before promoting a tile into `_ambient` so a
        one-off settle frame or tooltip never poisons future detections.
        """
        tiles, overflow = frame_diff_tiles(frame)
        if tiles is None or overflow:
            return
        with self._lock:
            if now < self._ambient_muted_until:
                return
            self._prune(now)
            for idx, px, delta, _sw, _sh in tiles:
                if px < 1 or delta < 1:
                    continue
                existing = self._ambient.get(idx)
                if existing is not None:
                    self._ambient[idx] = (now, max(existing[1], px))
                    continue
                cand = self._ambient_candidates.get(idx)
                hits = (cand[1] + 1) if cand is not None else 1
                max_px = max(cand[2], px) if cand is not None else px
                if hits >= self.min_ambient_hits:
                    self._ambient[idx] = (now, max_px)
                    self._ambient_candidates.pop(idx, None)
                else:
                    self._ambient_candidates[idx] = (now, hits, max_px)

    @staticmethod
    def may_decode_jpeg(frames: Sequence[Any], raw_frame: Any | None) -> bool:
        """Return True only when classify_change may need full-res JPEG decode."""
        if raw_frame is None:
            return False
        raw_bytes = getattr(raw_frame, "jpeg", None)
        if not isinstance(raw_bytes, (bytes, bytearray)):
            return False
        parsed_count = 0
        latest = None
        for f in frames:
            tiles, _overflow = frame_diff_tiles(f)
            if tiles is not None:
                parsed_count += 1
                latest = f
        if parsed_count <= 1 or latest is None or latest is raw_frame:
            return False
        cur_bytes = getattr(latest, "jpeg", None)
        return isinstance(cur_bytes, (bytes, bytearray)) and raw_bytes != cur_bytes

    @staticmethod
    def _click_tiles(x_norm: float, y_norm: float, *, edge_margin: float = 0.2) -> set[int]:
        """Exact tile under the click point plus immediate neighbor only when
        the click lands near a tile boundary (avoids whitelisting a wide 3x3 box)."""
        fx = max(0.0, min(999.999, float(x_norm))) * TILE_GRID_COLS / 1000.0
        fy = max(0.0, min(999.999, float(y_norm))) * TILE_GRID_ROWS / 1000.0
        col = min(TILE_GRID_COLS - 1, int(fx))
        row = min(TILE_GRID_ROWS - 1, int(fy))
        cols = {col}
        rows = {row}
        if fx - col < edge_margin and col > 0:
            cols.add(col - 1)
        if (col + 1) - fx < edge_margin and col + 1 < TILE_GRID_COLS:
            cols.add(col + 1)
        if fy - row < edge_margin and row > 0:
            rows.add(row - 1)
        if (row + 1) - fy < edge_margin and row + 1 < TILE_GRID_ROWS:
            rows.add(row + 1)
        return {r * TILE_GRID_COLS + c for r in rows for c in cols}

    @staticmethod
    def _pointer_tiles(x_norm: float, y_norm: float) -> set[int]:
        xc = max(0.0, min(1000.0, float(x_norm)))
        yc = max(0.0, min(1000.0, float(y_norm)))
        c0 = min(TILE_GRID_COLS - 1, max(0, int((xc - 14.0) * TILE_GRID_COLS / 1000.0)))
        c1 = min(TILE_GRID_COLS - 1, max(0, int((xc + 18.0) * TILE_GRID_COLS / 1000.0)))
        r0 = min(TILE_GRID_ROWS - 1, max(0, int((yc - 14.0) * TILE_GRID_ROWS / 1000.0)))
        r1 = min(TILE_GRID_ROWS - 1, max(0, int((yc + 28.0) * TILE_GRID_ROWS / 1000.0)))
        return {r * TILE_GRID_COLS + c for r in range(r0, r1 + 1) for c in range(c0, c1 + 1)}

    def classify_change(
        self,
        frames: Sequence[Any],
        *,
        now: float,
        click_norm: tuple[float, float] | None = None,
        pointer_before_norm: tuple[float, float] | None = None,
        raw_frame: Any | None = None,
        min_px: int | None = None,
        min_delta: int | None = None,
    ) -> tuple[bool, bool] | None:
        """Judge post-action `frames` and separate observation from replay-guard evidence.

        Returns `None` when none of `frames` carry `diff_tiles` metadata so
        callers fall back to legacy JPEG / tile-grid comparison. Otherwise
        returns `(meaningful, strong_evidence)`:
        - `meaningful`: True when a genuine UI change occurred (including small
          interior remote updates such as a single Calculator result digit).
        - `strong_evidence`: True only when the change is strong enough to clear
          anti-replay guards for the same click (clicked tile mutated, overflow,
          or a large >= 400 px change), preventing first-time unrelated remote
          noise from authorizing duplicate clicks.

        When `frames` contains multiple incremental post-action frames and
        `raw_frame` is supplied, any hit that could have reverted in a later
        frame (e.g. flash on frame N then revert + ambient clock on frame N+1)
        is verified against `raw_frame` on only that specific 32x32 tile.
        """
        parsed: list[tuple[Any, list[tuple[int, int, int, int, int]], bool]] = []
        for f in frames:
            tiles, overflow = frame_diff_tiles(f)
            if tiles is not None:
                parsed.append((f, tiles, overflow))
        if not parsed:
            return None

        with self._lock:
            self._prune(now)
            ambient_snapshot = dict(self._ambient)
        eff_px = self.min_px if min_px is None else min_px
        eff_delta = self.min_delta if min_delta is None else min_delta
        click_tiles = self._click_tiles(click_norm[0], click_norm[1]) if click_norm else set()
        old_ptr_tiles = (
            self._pointer_tiles(pointer_before_norm[0], pointer_before_norm[1]) - click_tiles
            if pointer_before_norm is not None
            else set()
        )

        # Count how many frames each tile appeared in; >1 across multiple frames
        # can indicate a flash-then-revert pair on that tile.
        tile_hits: dict[int, int] = {}
        if len(parsed) > 1:
            for _f, tiles, _overflow in parsed:
                for idx, px, delta, _sw, _sh in tiles:
                    if px >= eff_px and delta >= eff_delta:
                        tile_hits[idx] = tile_hits.get(idx, 0) + 1

        latest_frame = parsed[-1][0]
        multi_frame = len(parsed) > 1
        decoded_pair: tuple[Image.Image, Image.Image] | None = None
        decode_failed = False

        def _net_tile_changed(tile_idx: int) -> bool:
            nonlocal decoded_pair, decode_failed
            if raw_frame is None or raw_frame is latest_frame:
                return True
            raw_bytes = getattr(raw_frame, "jpeg", None)
            cur_bytes = getattr(latest_frame, "jpeg", None)
            if not isinstance(raw_bytes, (bytes, bytearray)) or not isinstance(cur_bytes, (bytes, bytearray)):
                return True
            if raw_bytes == cur_bytes:
                return False
            if decoded_pair is None:
                if decode_failed:
                    return True
                try:
                    with Image.open(BytesIO(raw_bytes)) as im_a, Image.open(BytesIO(cur_bytes)) as im_b:
                        decoded_pair = (im_a.convert("RGB"), im_b.convert("RGB"))
                except Exception:
                    decode_failed = True
                    return True
            a, b = decoded_pair
            if a.size != b.size:
                return True
            w, h = a.size
            col = tile_idx % TILE_GRID_COLS
            row = tile_idx // TILE_GRID_COLS
            x0 = (col * w) // TILE_GRID_COLS
            x1 = max(x0 + 1, ((col + 1) * w) // TILE_GRID_COLS)
            y0 = (row * h) // TILE_GRID_ROWS
            y1 = max(y0 + 1, ((row + 1) * h) // TILE_GRID_ROWS)
            ca = a.crop((x0, y0, x1, y1)).tobytes()
            cb = b.crop((x0, y0, x1, y1)).tobytes()
            # JPEG-tolerant net check on just this single ~60x34 tile.
            net_thresh = max(eff_delta, 16)
            changed_px = 0
            for i in range(0, len(ca) - 2, 3):
                if (
                    abs(ca[i] - cb[i]) >= net_thresh
                    or abs(ca[i + 1] - cb[i + 1]) >= net_thresh
                    or abs(ca[i + 2] - cb[i + 2]) >= net_thresh
                ):
                    changed_px += 1
                    if changed_px >= eff_px:
                        return True
            return False

        saw_remote_meaningful = False
        for frame_obj, tiles, overflow in parsed:
            is_latest = frame_obj is latest_frame
            if overflow:
                # Windows also marks overflow when only the adjacent emitted
                # grids differ from one another. Without sparse locations, let
                # the click ROI and normal grid thresholds check the latest view.
                if (
                    click_norm is not None
                    and frame_obj.meta.get("diff_tiles") == []
                    and any(
                        isinstance(v, (int, float)) and 0 < v < 1
                        for v in (frame_obj.meta.get("tile_diff_ratio"), frame_obj.meta.get("tile_rgb_diff_ratio"))
                    )
                ):
                    if is_latest:
                        return None
                    continue
                if (
                    multi_frame
                    and not is_latest
                    and raw_frame is not None
                    and getattr(raw_frame, "jpeg", None) == getattr(latest_frame, "jpeg", None)
                ):
                    continue
                return True, True
            for idx, px, delta, sw, sh in tiles:
                if px < eff_px or delta < eff_delta:
                    continue
                if idx in click_tiles:
                    if multi_frame and (not is_latest or tile_hits.get(idx, 0) > 1):
                        if not _net_tile_changed(idx):
                            continue
                    return True, True
                amb = ambient_snapshot.get(idx)
                if amb is not None:
                    # Escape hatch: a major real UI change landing on a small
                    # ambient tile (e.g. popup/content load) still counts.
                    if px >= max(amb[1] * 3, 400):
                        if multi_frame and (not is_latest or tile_hits.get(idx, 0) > 1):
                            if not _net_tile_changed(idx):
                                continue
                        return True, True
                    continue
                if idx in old_ptr_tiles and px < 160 and sw <= 32 and sh <= 32:
                    # Cursor sprite disappearing from its pre-click resting tile.
                    continue
                if sw <= 4 and sh <= 48 and px < 160:
                    # Isolated remote narrow vertical bar (blinking caret elsewhere).
                    continue
                if (
                    click_norm is not None
                    and px < 400
                    and (idx < TILE_GRID_COLS or idx >= TILE_GRID_TILES - TILE_GRID_COLS)
                ):
                    # First-time small change on top/bottom edge strip (menu bar /
                    # taskbar clock) away from the click point: mirrors legacy
                    # `interior_only=True` so unlearned corner ticks never confirm
                    # an unrelated click.
                    continue
                if multi_frame and (not is_latest or tile_hits.get(idx, 0) > 1):
                    if not _net_tile_changed(idx):
                        continue
                if px >= 400:
                    return True, True
                saw_remote_meaningful = True
        if saw_remote_meaningful:
            return True, False
        return False, False

    def meaningful_change(
        self,
        frames: Sequence[Any],
        *,
        now: float,
        click_norm: tuple[float, float] | None = None,
        pointer_before_norm: tuple[float, float] | None = None,
        raw_frame: Any | None = None,
        min_px: int | None = None,
        min_delta: int | None = None,
    ) -> bool | None:
        """Judge whether post-action `frames` contain a real UI change."""
        res = self.classify_change(
            frames,
            now=now,
            click_norm=click_norm,
            pointer_before_norm=pointer_before_norm,
            raw_frame=raw_frame,
            min_px=min_px,
            min_delta=min_delta,
        )
        return None if res is None else res[0]


def decode_tile_grid_rgb(encoded: Any) -> bytes | None:
    """Decode and validate a base64 32x32 RGB tile grid (exact 3072 raw bytes)."""
    if not isinstance(encoded, str) or not 1 <= len(encoded) <= 4096:
        return None
    try:
        raw = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError):
        return None
    if len(raw) != TILE_GRID_RGB_BYTES:
        return None
    return raw


def rgb_grid_to_luma(rgb: bytes) -> bytes:
    """Convert tightly packed RGB tile bytes into BT.601 luma matching Pillow `convert('L')` and Swift Metal."""
    if len(rgb) % 3 != 0:
        raise ValueError("rgb tile grid length must be a multiple of 3")
    mv = memoryview(rgb)
    return bytes((mv[i] * 299 + mv[i + 1] * 587 + mv[i + 2] * 114 + 500) // 1000 for i in range(0, len(mv), 3))


def frame_tile_grid_rgb(source: Any) -> bytes | None:
    """Return precomputed 32x32 RGB tile bytes attached to a Frame, if valid."""
    meta = getattr(source, "meta", None)
    if not isinstance(meta, dict):
        return None
    rgb = meta.get("tile_grid_rgb")
    if isinstance(rgb, (bytes, bytearray)) and len(rgb) == TILE_GRID_RGB_BYTES:
        return bytes(rgb)
    encoded = meta.get("tile_grid")
    if isinstance(encoded, str):
        decoded = decode_tile_grid_rgb(encoded)
        if decoded is not None:
            meta["tile_grid_rgb"] = decoded
            return decoded
    return None


def frame_tile_grid_luma(source: Any) -> bytes | None:
    """Return precomputed 32x32 luma tile bytes attached to a Frame (cached from RGB if needed)."""
    meta = getattr(source, "meta", None)
    if not isinstance(meta, dict):
        return None
    luma = meta.get("tile_grid_luma")
    if isinstance(luma, (bytes, bytearray)) and len(luma) == TILE_GRID_LUMA_BYTES:
        return bytes(luma)
    rgb = frame_tile_grid_rgb(source)
    if rgb is None:
        return None
    computed = rgb_grid_to_luma(rgb)
    meta["tile_grid_luma"] = computed
    return computed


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
    requested_tier: str = ""
    jpeg_quality: int = 0
    subsampling: int = -1
    downgraded: bool = False
    crop_box: tuple[int, int, int, int] | None = None

    def __post_init__(self) -> None:
        if not self.requested_tier:
            object.__setattr__(self, "requested_tier", self.tier)

    def b64(self) -> str:
        return base64.b64encode(self.jpeg).decode("ascii")

    def data_url(self) -> str:
        return "data:image/jpeg;base64," + self.b64()

    @property
    def wire_json_bytes(self) -> int:
        """Approximate UTF-8 byte length of an `input_image_buffer.append` JSON frame."""
        return ((len(self.jpeg) + 2) // 3) * 4 + _WS_IMAGE_JSON_OVERHEAD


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


def _minimum_tiles(target: int) -> int:
    return max(1, math.floor(target * 0.88))


def is_cruise_size(width: int, height: int) -> bool:
    """Without source bounds, recognize a full-budget downscaled cruise grid."""
    tiles = (width // TILE_SIZE) * (height // TILE_SIZE)
    return (
        width % TILE_SIZE == 0
        and height % TILE_SIZE == 0
        and _minimum_tiles(CRUISE_TOKEN_BUDGET) <= tiles <= CRUISE_TOKEN_BUDGET
    )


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
    min_tiles = _minimum_tiles(target_tiles)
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


def same_surface_geometry(frame: Frame, latest: Frame) -> bool:
    return all(
        frame.meta.get(k) == latest.meta.get(k) for k in ("display", "region", "scale", "windows", "hold_generation")
    )


def same_scaled_surface(frame: Frame, latest: Frame) -> bool:
    """Allow one pixel of rounding when capturing at different long-edge caps."""
    if frame.width <= 0 or frame.height <= 0 or latest.width <= 0 or latest.height <= 0:
        return False
    return abs(frame.width * latest.height - latest.width * frame.height) <= max(
        frame.width, latest.width, frame.height, latest.height
    )


def matches_capture_sizes(frame: Frame, latest: Frame) -> bool:
    """After checking shared geometry, accept proportional or tile-aligned scaling."""
    return same_scaled_surface(frame, latest) or same_tiled_surface(frame, latest)


def _valid_scale(scale: object) -> bool:
    return isinstance(scale, (int, float)) and not isinstance(scale, bool) and 0 < scale < 1e8


def physical_region_size(region: object, scale: Any) -> tuple[float, float] | None:
    """Validate shared point bounds before applying either capture rounding rule."""
    if (
        not _valid_scale(scale)
        or not isinstance(region, list)
        or len(region) != 4
        or not all(type(v) in (int, float) and abs(v) < 1e8 for v in region)
    ):
        return None
    w, h = region[2] * scale, region[3] * scale
    return (w, h) if 0 < w < 1e8 and 0 < h < 1e8 else None


def same_tiled_surface(frame: Frame, latest: Frame) -> bool:
    """Match both capture sizes after the shared geometry has been checked."""
    if frame.width <= 0 or frame.height <= 0 or latest.width <= 0 or latest.height <= 0:
        return False
    if not (frame.meta.get("meta_received") and latest.meta.get("meta_received")):
        return False
    first = (frame.width, frame.height)
    second = (latest.width, latest.height)
    region = frame.meta.get("region")
    scale = frame.meta.get("scale")
    if region is not None:
        size = physical_region_size(region, scale)
        if size is None:
            return False
        w, h = size
        # Mapping.alignedFrameSize truncates physical pixels. Mapping.frameSize
        # instead caps the unrounded dimensions, then rounds ties away from zero.
        cruise = compute_tile_dimensions(int(w), int(h))[:2]
        if cruise not in (first, second):
            return False
        for edge in (INSPECT_CAPTURE_MAX_EDGE, Config.max_edge):
            k = min(1, edge / max(w, h))
            source = (max(1, int(w * k + 0.5)), max(1, int(h * k + 0.5)))
            if {first, second} == {source, cruise}:
                return True
        return False

    if scale is not None and not _valid_scale(scale):
        return False
    # Uncropped frames omit the source rectangle. Only a capped inspect
    # frame can need rounding compensation. Probe the short edge at +/-0.5
    # pixels using doubled dimensions, still requiring an exact tile grid.
    for (w, h), cruise in ((first, second), (second, first)):
        if compute_tile_dimensions(w, h)[:2] == cruise:
            return True
        if scale is not None and max(w, h) == INSPECT_CAPTURE_MAX_EDGE:
            for delta in (-1, 1):
                candidate = (2 * w, 2 * h + delta) if w > h else (2 * w + delta, 2 * h)
                if compute_tile_dimensions(*candidate)[:2] == cruise:
                    return True
    return False


def compute_roi_crop_box(
    src_width: int,
    src_height: int,
    focus_norm: tuple[int, int],
    *,
    crop_frac: float = ROI_CROP_FRACTION,
) -> tuple[int, int, int, int]:
    """Compute a deterministic integer-pixel local ROI crop box `(x1, y1, x2, y2)`.

    Clamps to `[0, src_width] x [0, src_height]` while preserving a minimum
    crop window so edge and corner targets never collapse into tiny slivers.
    """
    src_w = max(1, int(src_width))
    src_h = max(1, int(src_height))
    frac = max(0.15, min(1.0, float(crop_frac)))
    fx = (max(0.0, min(1000.0, float(focus_norm[0]))) / 1000.0) * src_w
    fy = (max(0.0, min(1000.0, float(focus_norm[1]))) / 1000.0) * src_h
    min_w = min(src_w, 320)
    min_h = min(src_h, 200)
    cw = max(min_w, min(src_w, int(round(src_w * frac))))
    ch = max(min_h, min(src_h, int(round(src_h * frac))))
    x1 = max(0, min(src_w - cw, int(round(fx - cw / 2.0))))
    y1 = max(0, min(src_h - ch, int(round(fy - ch / 2.0))))
    return (x1, y1, x1 + cw, y1 + ch)


def map_crop_norm_to_global_norm(
    x_crop_norm: float,
    y_crop_norm: float,
    crop_box: tuple[int, int, int, int],
    src_width: int,
    src_height: int,
) -> tuple[int, int]:
    """Map local 0-1000 crop coordinates back to full-screen 0-1000 coordinates."""
    x1, y1, x2, y2 = crop_box
    cw = max(1, x2 - x1)
    ch = max(1, y2 - y1)
    gx_px = x1 + (max(0.0, min(1000.0, float(x_crop_norm))) / 1000.0) * cw
    gy_px = y1 + (max(0.0, min(1000.0, float(y_crop_norm))) / 1000.0) * ch
    return (
        max(0, min(1000, round(gx_px * 1000.0 / max(1, src_width)))),
        max(0, min(1000, round(gy_px * 1000.0 / max(1, src_height)))),
    )


def _format_remapped_raw(verb: str, args: dict[str, Any], original_raw: str) -> str:
    """Format canonical global-coordinate DSL text so action history never logs crop-local numbers."""
    if verb in ("click", "double_click", "right_click", "move", "inspect") and "x" in args and "y" in args:
        return f"{verb} {args['x']} {args['y']}"
    if verb == "scroll" and all(k in args for k in ("x", "y", "dx", "dy")):
        return f"scroll {args['x']} {args['y']} {args['dx']} {args['dy']}"
    if verb in ("drag", "draw_line") and all(k in args for k in ("x1", "y1", "x2", "y2")):
        return f"{verb} {args['x1']} {args['y1']} {args['x2']} {args['y2']}"
    if verb == "draw_arrow" and all(k in args for k in ("x1", "y1", "x2", "y2")):
        lbl = str(args.get("label", "")).strip()
        return f"draw_arrow {args['x1']} {args['y1']} {args['x2']} {args['y2']}" + (f" {lbl}" if lbl else "")
    if verb == "draw_box" and all(k in args for k in ("x", "y", "w", "h")):
        lbl = str(args.get("label", "")).strip()
        return f"draw_box {args['x']} {args['y']} {args['w']} {args['h']}" + (f" {lbl}" if lbl else "")
    if verb == "copy" and all(k in args for k in ("x", "y", "w", "h")):
        return f"copy {args['x']} {args['y']} {args['w']} {args['h']}"
    if verb == "draw_circle" and all(k in args for k in ("x", "y", "r")):
        lbl = str(args.get("label", "")).strip()
        return f"draw_circle {args['x']} {args['y']} {args['r']}" + (f" {lbl}" if lbl else "")
    if verb in ("draw_label", "callout") and "x" in args and "y" in args:
        txt = str(args.get("text", "")).strip()
        return f"{verb} {args['x']} {args['y']}" + (f" {txt}" if txt else "")
    if verb == "draw_ink" and isinstance(args.get("points"), list):
        flat = " ".join(f"{px} {py}" for px, py in args["points"])
        return f"draw_ink {flat}".strip()
    return original_raw


def remap_dsl_command_from_crop(
    cmd: ActionCommand,
    crop_box: tuple[int, int, int, int],
    src_width: int,
    src_height: int,
) -> ActionCommand:
    """Translate any coordinate-bearing DSL command from crop-local 0-1000 to full-screen 0-1000.

    Keeps crop geometry confined to the model boundary so downstream click guards,
    action history, protocol serialization, and native executors always operate on
    full-screen coordinates.
    """
    x1, y1, x2, y2 = crop_box
    crop_w = max(1, x2 - x1)
    crop_h = max(1, y2 - y1)
    sw = max(1, int(src_width))
    sh = max(1, int(src_height))
    args = dict(cmd.args)
    verb = cmd.verb

    if verb in ("click", "double_click", "right_click", "move", "scroll", "draw_label", "callout"):
        if "x" in args and "y" in args:
            gx, gy = map_crop_norm_to_global_norm(args["x"], args["y"], crop_box, sw, sh)
            args["x"], args["y"] = gx, gy
            return replace(cmd, args=args, raw=_format_remapped_raw(verb, args, cmd.raw))
        return cmd

    if verb == "inspect":
        if "x" in args and "y" in args:
            gx, gy = map_crop_norm_to_global_norm(args["x"], args["y"], crop_box, sw, sh)
            args["x"], args["y"] = gx, gy
            return replace(cmd, args=args, raw=_format_remapped_raw(verb, args, cmd.raw))
        return cmd

    if verb in ("drag", "draw_arrow", "draw_line"):
        if all(k in args for k in ("x1", "y1", "x2", "y2")):
            gx1, gy1 = map_crop_norm_to_global_norm(args["x1"], args["y1"], crop_box, sw, sh)
            gx2, gy2 = map_crop_norm_to_global_norm(args["x2"], args["y2"], crop_box, sw, sh)
            args["x1"], args["y1"], args["x2"], args["y2"] = gx1, gy1, gx2, gy2
            return replace(cmd, args=args, raw=_format_remapped_raw(verb, args, cmd.raw))
        return cmd

    if verb in ("draw_box", "copy"):
        if all(k in args for k in ("x", "y", "w", "h")):
            gx, gy = map_crop_norm_to_global_norm(args["x"], args["y"], crop_box, sw, sh)
            gw = max(1, min(1000 - gx, round(float(args["w"]) * crop_w / sw)))
            gh = max(1, min(1000 - gy, round(float(args["h"]) * crop_h / sh)))
            args["x"], args["y"], args["w"], args["h"] = gx, gy, gw, gh
            return replace(cmd, args=args, raw=_format_remapped_raw(verb, args, cmd.raw))
        return cmd

    if verb == "draw_circle":
        if all(k in args for k in ("x", "y", "r")):
            gx, gy = map_crop_norm_to_global_norm(args["x"], args["y"], crop_box, sw, sh)
            gr = max(1, min(500, round(float(args["r"]) * min(crop_w, crop_h) / min(sw, sh))))
            args["x"], args["y"], args["r"] = gx, gy, gr
            return replace(cmd, args=args, raw=_format_remapped_raw(verb, args, cmd.raw))
        return cmd

    if verb == "draw_ink":
        pts = args.get("points")
        if isinstance(pts, list) and pts:
            args["points"] = [map_crop_norm_to_global_norm(px, py, crop_box, sw, sh) for px, py in pts]
            return replace(cmd, args=args, raw=_format_remapped_raw(verb, args, cmd.raw))
        return cmd

    return cmd


def _encode_jpeg_bytes(img: Image.Image, quality: int, subsampling: int) -> bytes:
    buf = BytesIO()
    needed_block = img.size[0] * img.size[1] * 3
    if ImageFile.MAXBLOCK < needed_block:
        ImageFile.MAXBLOCK = needed_block
    try:
        img.save(buf, format="JPEG", quality=quality, subsampling=subsampling, optimize=True)
    except OSError:
        # Fallback if libjpeg's 2-pass Huffman optimizer still hits a buffer limit on adversarial input.
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=quality, subsampling=subsampling, optimize=False)
    return buf.getvalue()


def _bsearch_jpeg_quality(
    img: Image.Image,
    *,
    subsampling: int,
    lo_q: int,
    hi_q: int,
    max_bytes: int,
) -> tuple[int, bytes] | None:
    """Binary-search the highest JPEG quality in `[lo_q, hi_q]` fitting `<= max_bytes`."""
    hi = max(1, min(95, hi_q))
    lo = max(1, min(hi, lo_q))
    data_hi = _encode_jpeg_bytes(img, hi, subsampling)
    if len(data_hi) <= max_bytes:
        return hi, data_hi
    if lo == hi:
        return None
    data_lo = _encode_jpeg_bytes(img, lo, subsampling)
    if len(data_lo) > max_bytes:
        return None
    best_q, best_data = lo, data_lo
    left, right = lo + 1, hi - 1
    # Stop within a 2-point quality tolerance (~40% fewer encodes, visually identical).
    while right - left > 1:
        mid = (left + right) // 2
        candidate = _encode_jpeg_bytes(img, mid, subsampling)
        if len(candidate) <= max_bytes:
            best_q, best_data = mid, candidate
            left = mid + 1
        else:
            right = mid - 1
    return best_q, best_data


def _encode_under_byte_cap(
    work_rgb: Image.Image,
    *,
    work_w: int,
    work_h: int,
    initial_budget: int,
    tier: str,
    jpeg_quality: int,
    max_bytes: int,
) -> tuple[bytes, int, int, int, int, int, bool]:
    """Encode `work_rgb` strictly under `max_bytes` via binary-search Q + smooth token ladder."""
    init_w, init_h, init_tiles = compute_tile_dimensions(work_w, work_h, budget_tokens=initial_budget)
    ladder = [initial_budget] + [b for b in (1792, 1536, 1280, 1024, 768, 512, 384, 256) if b < initial_budget]
    hi_q = max(1, min(95, jpeg_quality))

    for idx, bgt in enumerate(ladder):
        dst_w, dst_h, tiles = (
            (init_w, init_h, init_tiles) if idx == 0 else compute_tile_dimensions(work_w, work_h, budget_tokens=bgt)
        )
        resized = (
            work_rgb.resize((dst_w, dst_h), Image.Resampling.LANCZOS)
            if (dst_w, dst_h) != (work_w, work_h)
            else work_rgb
        )
        if idx == 0 and tier == "inspect":
            res_444 = _bsearch_jpeg_quality(
                resized,
                subsampling=0,
                lo_q=78,
                hi_q=hi_q,
                max_bytes=max_bytes,
            )
            if res_444 is not None:
                q, data = res_444
                return data, dst_w, dst_h, tiles, q, 0, False

        is_last = idx == len(ladder) - 1
        lo_q = 25 if is_last else (50 if bgt > 1280 else 58)
        res_420 = _bsearch_jpeg_quality(
            resized,
            subsampling=2,
            lo_q=lo_q,
            hi_q=hi_q,
            max_bytes=max_bytes,
        )
        if res_420 is not None:
            q, data = res_420
            downgraded = tiles < init_tiles
            return data, dst_w, dst_h, tiles, q, 2, downgraded

    # Hard guarantee: shrink further for adversarial high-noise frames or tiny caller caps.
    for emergency_budget in (192, 128, 64, 32, 16):
        dst_w, dst_h, tiles = compute_tile_dimensions(work_w, work_h, budget_tokens=emergency_budget)
        resized = work_rgb.resize((dst_w, dst_h), Image.Resampling.LANCZOS)
        for q in (35, 25, 15, 10):
            data = _encode_jpeg_bytes(resized, q, 2)
            if len(data) <= max_bytes:
                return data, dst_w, dst_h, tiles, q, 2, True

    dst_w, dst_h, tiles = compute_tile_dimensions(work_w, work_h, budget_tokens=8)
    resized = work_rgb.resize((dst_w, dst_h), Image.Resampling.LANCZOS)
    data = _encode_jpeg_bytes(resized, 10, 2)
    return data, dst_w, dst_h, tiles, 10, 2, True


def passthrough_jpeg(
    jpeg: bytes,
    width: int,
    height: int,
    *,
    frame_ts: float,
    seq: int,
    tier: str,
    budget_tokens: int,
    max_bytes: int | None,
) -> ScaledFrame | None:
    """Reuse a validated full-frame JPEG only if scaling would leave it unchanged."""
    cap = REALTIME_MAX_IMAGE_BYTES if max_bytes is None else min(REALTIME_MAX_IMAGE_BYTES, max_bytes)
    if len(jpeg) > cap or width % TILE_SIZE or height % TILE_SIZE:
        return None
    w, h, tiles = compute_tile_dimensions(width, height, budget_tokens=budget_tokens)
    if (w, h) != (width, height):
        return None
    return ScaledFrame(
        jpeg=bytes(jpeg),
        width=w,
        height=h,
        src_width=w,
        src_height=h,
        frame_ts=frame_ts,
        seq=seq,
        tiles=tiles,
        tier=tier,
    )


def scale_frame(
    image: bytes | Image.Image,
    *,
    frame_ts: float,
    seq: int,
    tier: str = "cruise",
    budget_tokens: int | None = None,
    quality: int | None = None,
    cursor_norm: tuple[int, int] | None = None,
    max_bytes: int | None = None,
    crop_focus_norm: tuple[int, int] | None = None,
    crop_frac: float = ROI_CROP_FRACTION,
) -> ScaledFrame:
    """Scale a full-screen frame (or focused local ROI crop) to 32x32-aligned tiles.

    When `max_bytes` is set, uses `optimize=True` + binary-search JPEG quality across
    a smooth resolution ladder so frames stay strictly below the upstream wire limit
    without silently collapsing straight from inspect to cruise.
    """
    is_crop = crop_focus_norm is not None
    default_budget = (
        ROI_CROP_TOKEN_BUDGET if is_crop else (INSPECT_TOKEN_BUDGET if tier == "inspect" else CRUISE_TOKEN_BUDGET)
    )
    budget = budget_tokens or default_budget
    jpeg_quality = quality if quality is not None else (90 if tier == "inspect" else 80)

    if isinstance(image, (bytes, bytearray)):
        with Image.open(BytesIO(image)) as im:
            src_w, src_h = im.size
            if not is_crop and im.format == "JPEG":
                ready = passthrough_jpeg(
                    image,
                    src_w,
                    src_h,
                    frame_ts=frame_ts,
                    seq=seq,
                    tier=tier,
                    budget_tokens=budget,
                    max_bytes=max_bytes,
                )
                if ready is not None:
                    return ready
            rgb = im.convert("RGB")
    else:
        rgb = image.convert("RGB")
        src_w, src_h = rgb.size

    crop_box: tuple[int, int, int, int] | None = None
    work_rgb = rgb
    work_w, work_h = src_w, src_h
    if crop_focus_norm is not None:
        crop_box = compute_roi_crop_box(src_w, src_h, crop_focus_norm, crop_frac=crop_frac)
        work_rgb = rgb.crop(crop_box)
        work_w, work_h = work_rgb.size

    if max_bytes is not None:
        data, dst_w, dst_h, tiles, used_q, used_sub, downgraded = _encode_under_byte_cap(
            work_rgb,
            work_w=work_w,
            work_h=work_h,
            initial_budget=budget,
            tier=tier,
            jpeg_quality=jpeg_quality,
            max_bytes=max_bytes,
        )
        return ScaledFrame(
            jpeg=data,
            width=dst_w,
            height=dst_h,
            src_width=src_w,
            src_height=src_h,
            frame_ts=frame_ts,
            seq=seq,
            tiles=tiles,
            tier=tier,
            requested_tier=tier,
            jpeg_quality=used_q,
            subsampling=used_sub,
            downgraded=downgraded,
            crop_box=crop_box,
        )

    dst_w, dst_h, tiles = compute_tile_dimensions(work_w, work_h, budget_tokens=budget)
    resized = (
        work_rgb.resize((dst_w, dst_h), Image.Resampling.LANCZOS) if (dst_w, dst_h) != (work_w, work_h) else work_rgb
    )
    used_sub = 0 if tier == "inspect" else 2
    data = _encode_jpeg_bytes(resized, jpeg_quality, used_sub)
    return ScaledFrame(
        jpeg=data,
        width=dst_w,
        height=dst_h,
        src_width=src_w,
        src_height=src_h,
        frame_ts=frame_ts,
        seq=seq,
        tiles=tiles,
        tier=tier,
        requested_tier=tier,
        jpeg_quality=jpeg_quality,
        subsampling=used_sub,
        downgraded=False,
        crop_box=crop_box,
    )


def ensure_realtime_image_cap(
    frame: ScaledFrame,
    max_bytes: int = REALTIME_MAX_IMAGE_BYTES,
) -> ScaledFrame:
    """Transport-boundary safeguard guaranteeing a `ScaledFrame` fits under the WS frame ceiling.

    Returns `frame` unchanged (zero-copy) when already within `max_bytes` or when a
    lightweight test double exposes only `b64()` without raw `jpeg` bytes.
    """
    raw = getattr(frame, "jpeg", None)
    if not isinstance(raw, (bytes, bytearray)) or len(raw) <= max_bytes:
        return frame
    tier_cap = (
        (ROI_CROP_TOKEN_BUDGET if frame.crop_box is not None else INSPECT_REALTIME_TOKEN_BUDGET)
        if frame.tier == "inspect"
        else CRUISE_TOKEN_BUDGET
    )
    existing_tiles = frame.tiles if frame.tiles > 0 else tier_cap
    cap_budget = min(existing_tiles, tier_cap)
    reencoded = scale_frame(
        raw,
        frame_ts=frame.frame_ts,
        seq=frame.seq,
        tier=frame.tier,
        budget_tokens=cap_budget,
        max_bytes=max_bytes,
    )
    return replace(
        reencoded,
        src_width=frame.src_width,
        src_height=frame.src_height,
        requested_tier=frame.requested_tier or frame.tier,
        crop_box=frame.crop_box,
        downgraded=reencoded.downgraded or (frame.tiles > 0 and reencoded.tiles < frame.tiles),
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

    async def wait_for_change(self, source: Any, remaining_ms: float, latest: Any | None = None) -> str | None:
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
                if latest is not None and not self._same_source(source, latest):
                    self.feed(latest, time.monotonic())
                while not signal.is_set():
                    await signal.wait()
                return "screen_settled"
        except TimeoutError:
            return None
        finally:
            self._wait_event = self._wait_grid = None

    @staticmethod
    def _same_source(a: Any, b: Any) -> bool:
        if a is b:
            return True
        if isinstance(a, (bytes, bytearray)) and isinstance(b, (bytes, bytearray)):
            return a == b
        aj = getattr(a, "jpeg", None)
        bj = getattr(b, "jpeg", None)
        if aj is not None and bj is not None:
            return getattr(a, "seq", None) == getattr(b, "seq", None) and aj == bj
        return False

    def _luma_grid(self, image: Any) -> bytes:
        if self.grid_cols == TILE_GRID_COLS and self.grid_rows == TILE_GRID_ROWS:
            precomputed = frame_tile_grid_luma(image)
            if precomputed is not None:
                return precomputed
        raw = getattr(image, "jpeg", image)
        if isinstance(raw, (bytes, bytearray)):
            with Image.open(BytesIO(raw)) as im:
                small = im.convert("L").resize((self.grid_cols, self.grid_rows), Image.Resampling.BILINEAR)
        else:
            small = raw.convert("L").resize((self.grid_cols, self.grid_rows), Image.Resampling.BILINEAR)
        return small.tobytes()

    def _rgb_grid(self, image: Any) -> bytes:
        if self.grid_cols == TILE_GRID_COLS and self.grid_rows == TILE_GRID_ROWS:
            precomputed = frame_tile_grid_rgb(image)
            if precomputed is not None:
                return precomputed
        size = (self.grid_cols, self.grid_rows)
        raw = getattr(image, "jpeg", image)
        if isinstance(raw, (bytes, bytearray)):
            with Image.open(BytesIO(raw)) as im:
                return im.convert("RGB").resize(size, Image.Resampling.BILINEAR).tobytes()
        return raw.convert("RGB").resize(size, Image.Resampling.BILINEAR).tobytes()

    def _change_ratio(self, before: bytes, after: bytes) -> float:
        changed = sum(abs(a - b) >= self.pixel_threshold for a, b in zip(before, after))
        return changed / max(1, len(after))

    def frame_change_ratio(self, before: Any, after: Any, *, interior_only: bool = False) -> float:
        """Compute global 32x32 RGB tile change ratio without mutating live state.

        Consumes client-computed Metal tile diff ratios (consecutive frames) or
        32x32 RGB tile grids (arbitrary frame pairs) with zero JPEG decoding,
        falling back to Pillow only when client grids are absent. For small
        off-target repaint evidence, exclude the outer two rows and columns
        where menu-bar and clock updates can bleed into adjacent tiles.
        """
        if not interior_only and (reported := self._reported_ratio(before, after)) is not None:
            return reported
        return self._rgb_ratio(self._rgb_grid(before), self._rgb_grid(after), interior_only=interior_only)

    def post_click_change(self, before: Any, after: Any) -> tuple[bool, bool]:
        """Report a meaningful change or a small interior repaint after the local ROI check."""
        ratio = self._reported_ratio(before, after)
        grids = None
        if ratio is None:
            # A second comparison can reuse these exact grids within this call.
            # Keep them out of frame metadata, which would change the ROI guard.
            grids = self._rgb_grid(before), self._rgb_grid(after)
            ratio = self._rgb_ratio(*grids)
        if ratio >= self.changed_tile_ratio:
            return True, False
        if ratio < 0.001:
            return False, False
        # A client-reported fraction cannot tell a result digit from a clock tick.
        if grids is None:
            grids = self._rgb_grid(before), self._rgb_grid(after)
        return False, self._rgb_ratio(*grids, interior_only=True) >= 0.001

    def _reported_ratio(self, before: Any, after: Any) -> float | None:
        if (
            self.grid_cols == TILE_GRID_COLS
            and self.grid_rows == TILE_GRID_ROWS
            and max(8, self.pixel_threshold) == 12
            and hasattr(before, "seq")
            and hasattr(after, "seq")
            and isinstance(getattr(after, "meta", None), dict)
            and after.seq == before.seq + 1
        ):
            pre_ratio = after.meta.get("tile_rgb_diff_ratio")
            if isinstance(pre_ratio, (int, float)) and not isinstance(pre_ratio, bool) and math.isfinite(pre_ratio):
                if 0.0 <= float(pre_ratio) <= 1.0:
                    return float(pre_ratio)

        return None

    def _rgb_ratio(self, ga: bytes, gb: bytes, *, interior_only: bool = False) -> float:
        thresh = max(8, self.pixel_threshold)
        total = self.grid_cols * self.grid_rows
        changed = sum(
            max(abs(ga[i] - gb[i]), abs(ga[i + 1] - gb[i + 1]), abs(ga[i + 2] - gb[i + 2])) >= thresh
            for i in range(0, len(ga), 3)
            if not interior_only
            or (
                2 <= i // 3 % self.grid_cols < self.grid_cols - 2 and 2 <= i // 3 // self.grid_cols < self.grid_rows - 2
            )
        )
        return changed / max(1, total)

    def click_in_transition(self, before: Any, after: Any, x: int, y: int, threshold: float) -> bool:
        """Compare these two frames without advancing the live detector."""
        luma_before = (
            frame_tile_grid_luma(before)
            if self.grid_cols == TILE_GRID_COLS and self.grid_rows == TILE_GRID_ROWS
            else None
        )
        luma_after = (
            frame_tile_grid_luma(after)
            if self.grid_cols == TILE_GRID_COLS and self.grid_rows == TILE_GRID_ROWS
            else None
        )
        if luma_before is not None and luma_after is not None:
            if self._change_ratio(luma_before, luma_after) < self.changed_tile_ratio:
                return False
            visible, _ = check_roi_mutation(
                before,
                after,
                x,
                y,
                mean_diff_threshold=threshold,
            )
            return not visible

        raw_before = getattr(before, "jpeg", before)
        raw_after = getattr(after, "jpeg", after)
        with Image.open(BytesIO(raw_before)) as a, Image.open(BytesIO(raw_after)) as b:
            if self._change_ratio(self._luma_grid(a), self._luma_grid(b)) < self.changed_tile_ratio:
                return False
            visible, _ = check_roi_mutation(a, b, x, y, mean_diff_threshold=threshold)
            return not visible

    def mark_action_dispatched(self, ts: float) -> None:
        self._saw_motion_since_action = False
        self._last_change_ts = ts

    def feed(self, image: Any, ts: float) -> tuple[bool, float, bool]:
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
    frame_before: Any,
    frame_after: Any,
    x_norm: float,
    y_norm: float,
    *,
    radius_px: int = 32,
    mean_diff_threshold: float = 22.0,
) -> tuple[bool, float]:
    """Fast local ROI mutation check around click point `(x_norm, y_norm)`.

    Consumes zero-decode 32x32 RGB client tile grids when `frame_before` and
    `frame_after` are `Frame` objects carrying `tile_grid_rgb`; falls back to
    localized RGB pixel diff when raw bytes / PIL images are provided.
    Returns `(mutated, score)`.
    """
    from .roi_guard import check_frame_roi_mutation

    mode = "post_click" if mean_diff_threshold <= 8.0 else "pre_click"
    res = check_frame_roi_mutation(
        frame_before,
        frame_after,
        x_norm,
        y_norm,
        mode=mode,
        radius_px=radius_px,
        mean_diff_threshold=mean_diff_threshold,
    )
    return res.mutated, res.score
