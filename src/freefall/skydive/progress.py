"""Per-utterance observations and anti-loop guard for the next model request. Never synthesize input."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field

from .context import FailureRecord
from .dsl import ActionCommand
from .vision import TILE_GRID_LUMA_BYTES, TileDiffDetector

AVOID_RADIUS_PX = 16
AVOID_RADIUS_SQ = AVOID_RADIUS_PX * AVOID_RADIUS_PX
_SAME_SCREEN_RATIO_LIMIT = 0.08
_CLICK_VERBS = frozenset({"click", "double_click", "right_click"})


@dataclass
class ClickZoneState:
    """Tracked click cluster anchored on the first hit within a 16px pixel radius."""

    x_px: int
    y_px: int
    x_norm: int
    y_norm: int
    frame_w: int = 0
    frame_h: int = 0
    hits: int = 1
    failed_hits: int = 0
    last_reason: str = ""
    anchor_jpeg: bytes | None = None
    anchor_luma: bytes | None = None
    anchor_hash: str = ""
    prompted: bool = False


def _norm_to_px(x_norm: int, y_norm: int, width: int, height: int) -> tuple[int, int]:
    px = max(0, min(max(0, width - 1), round(x_norm * width / 1000.0)))
    py = max(0, min(max(0, height - 1), round(y_norm * height / 1000.0)))
    return px, py


def _frame_stalled(
    before: bytes | None,
    after: bytes | None,
    *,
    before_luma: bytes | None = None,
    after_luma: bytes | None = None,
) -> bool:
    """True when `after` shows no substantial screen progression compared to `before`."""
    if (
        before_luma is not None
        and after_luma is not None
        and len(before_luma) == TILE_GRID_LUMA_BYTES
        and len(after_luma) == TILE_GRID_LUMA_BYTES
    ):
        if before_luma == after_luma:
            return True
        return TileDiffDetector()._change_ratio(before_luma, after_luma) < _SAME_SCREEN_RATIO_LIMIT
    if before is None or after is None:
        return True
    if before == after:
        return True
    detector = TileDiffDetector()
    detector.feed(before, 0)
    _, ratio, _ = detector.feed(after, 0)
    return ratio < _SAME_SCREEN_RATIO_LIMIT


@dataclass
class TaskProgress:
    """Track repeated observations and same-zone ineffective clicks without synthesizing input."""

    waits: int = 0
    scrolls: int = 0
    direction: tuple[int, int] | None = None
    last_delta: tuple[int, int] = (0, 0)
    wait_source: bytes | None = None
    wait_source_luma: bytes | None = None
    needs_inspect: bool = False
    click_zones: list[ClickZoneState] = field(default_factory=list)
    _blocked_zone_hits: int = 0

    def hydrate_failures(
        self,
        failures: Iterable[FailureRecord],
        *,
        frame_w: int = 1000,
        frame_h: int = 1000,
        frame_jpeg: bytes | None = None,
        anchor_jpegs: dict[str, bytes] | None = None,
        frame_luma: bytes | None = None,
        anchor_lumas: dict[str, bytes] | None = None,
    ) -> None:
        """Seed active 16px avoid zones only when source geometry and screen still match."""
        import hashlib

        cur_hash = hashlib.sha256(frame_jpeg).hexdigest()[:16] if frame_jpeg else ""
        for fail in failures:
            if fail.verb not in _CLICK_VERBS or fail.x_norm is None or fail.y_norm is None:
                continue
            # Never reuse stale pixel coords across a changed capture resolution.
            if fail.frame_w > 0 and fail.frame_h > 0 and (fail.frame_w != frame_w or fail.frame_h != frame_h):
                continue
            saved_anchor = (anchor_jpegs or {}).get(fail.frame_hash) if fail.frame_hash else None
            saved_luma = (anchor_lumas or {}).get(fail.frame_hash) if fail.frame_hash else None
            if saved_anchor is not None and frame_jpeg is not None:
                if not _frame_stalled(saved_anchor, frame_jpeg, before_luma=saved_luma, after_luma=frame_luma):
                    continue
                anchor_jpeg = saved_anchor
                anchor_luma = saved_luma
            elif fail.frame_hash and cur_hash and fail.frame_hash != cur_hash:
                # Without the saved original JPEG, only trust exact frame-hash match to avoid false blocks.
                continue
            else:
                anchor_jpeg = frame_jpeg
                anchor_luma = frame_luma

            if fail.x_px is not None and fail.y_px is not None and (fail.frame_w == 0 or fail.frame_w == frame_w):
                x_px, y_px = fail.x_px, fail.y_px
            else:
                x_px, y_px = _norm_to_px(fail.x_norm, fail.y_norm, frame_w, frame_h)
            existing = self._find_zone(x_px, y_px, frame_w, frame_h)
            if existing is not None:
                existing.hits = max(existing.hits + 1, fail.hits)
                existing.failed_hits += 1
                existing.last_reason = fail.reason or existing.last_reason
            else:
                self.click_zones.append(
                    ClickZoneState(
                        x_px=x_px,
                        y_px=y_px,
                        x_norm=fail.x_norm,
                        y_norm=fail.y_norm,
                        frame_w=frame_w,
                        frame_h=frame_h,
                        hits=max(1, fail.hits),
                        failed_hits=1,
                        last_reason=fail.reason,
                        anchor_jpeg=anchor_jpeg,
                        anchor_luma=anchor_luma,
                        anchor_hash=fail.frame_hash or cur_hash,
                    )
                )
        if len(self.click_zones) > 8:
            del self.click_zones[:-8]

    def _find_zone(self, x_px: int, y_px: int, frame_w: int = 0, frame_h: int = 0) -> ClickZoneState | None:
        for zone in self.click_zones:
            if zone.frame_w > 0 and frame_w > 0 and (zone.frame_w != frame_w or zone.frame_h != frame_h):
                continue
            dx = zone.x_px - x_px
            dy = zone.y_px - y_px
            if dx * dx + dy * dy <= AVOID_RADIUS_SQ:
                return zone
        return None

    def observe(self, action: ActionCommand | None, jpeg: bytes, *, frame_luma: bytes | None = None) -> None:
        self.wait_source = jpeg if action and action.verb == "wait" else None
        self.wait_source_luma = frame_luma if self.wait_source is not None else None
        if self.wait_source is None:
            self.waits = 0
        if action is None or action.verb != "scroll":
            self.direction = None
            self.scrolls = 0
            return
        dx, dy = action.args["dx"], action.args["dy"]
        direction = ((dx > 0) - (dx < 0), (dy > 0) - (dy < 0))
        self.scrolls = self.scrolls + 1 if direction == self.direction else 1
        self.direction = direction
        self.last_delta = (dx, dy)

    def observe_click(
        self,
        action: ActionCommand,
        *,
        frame_jpeg: bytes,
        frame_w: int,
        frame_h: int,
        receipt: str,
        failed: bool,
        after_jpeg: bytes | None = None,
        frame_luma: bytes | None = None,
        after_luma: bytes | None = None,
    ) -> ClickZoneState | None:
        """Track click/double_click/right_click outcomes inside a 16px pixel radius."""
        if action.verb not in _CLICK_VERBS:
            return None
        import hashlib

        x_norm = int(action.args["x"])
        y_norm = int(action.args["y"])
        x_px, y_px = _norm_to_px(x_norm, y_norm, frame_w, frame_h)

        # If a non-failed click genuinely moved the screen forward, drop stale dead zones.
        if (
            not failed
            and after_jpeg is not None
            and not _frame_stalled(frame_jpeg, after_jpeg, before_luma=frame_luma, after_luma=after_luma)
        ):
            self.click_zones.clear()
            return None

        zone = self._find_zone(x_px, y_px, frame_w, frame_h)
        if zone is not None:
            if zone.anchor_jpeg is not None and not _frame_stalled(
                zone.anchor_jpeg, frame_jpeg, before_luma=zone.anchor_luma, after_luma=frame_luma
            ):
                # Screen had already changed since the earlier failure: start a fresh zone.
                self.click_zones.remove(zone)
                zone = None
        elif not failed:
            # A successful click in a new region breaks any consecutive same-zone
            # stall streak (e.g. clicking 1 -> 5 -> x -> 1 on a small Calculator
            # whose digit updates change <8% of the full screen). Keep zones that
            # actually failed (e.g. obstructed or refused).
            self.click_zones = [z for z in self.click_zones if z.failed_hits > 0]

        if zone is not None:
            if not failed and zone.last_reason == "stale_target":
                # A successful click after a transient pre-send stale_target proves the
                # region is live; reset its streak instead of escalating to same-zone stall.
                zone.hits = 1
                zone.failed_hits = 0
                zone.last_reason = receipt or ""
                zone.anchor_jpeg = frame_jpeg
                zone.anchor_hash = hashlib.sha256(frame_jpeg).hexdigest()[:16]
                zone.anchor_luma = frame_luma
                return zone
            zone.hits += 1
            if failed:
                zone.failed_hits += 1
            zone.last_reason = receipt or zone.last_reason
            if zone.hits >= 2:
                self.needs_inspect = True
                zone.prompted = False
            return zone

        new_zone = ClickZoneState(
            x_px=x_px,
            y_px=y_px,
            x_norm=x_norm,
            y_norm=y_norm,
            frame_w=frame_w,
            frame_h=frame_h,
            hits=1,
            failed_hits=1 if failed else 0,
            last_reason=receipt,
            anchor_jpeg=frame_jpeg,
            anchor_luma=frame_luma,
            anchor_hash=hashlib.sha256(frame_jpeg).hexdigest()[:16],
        )
        self.click_zones.append(new_zone)
        if len(self.click_zones) > 8:
            del self.click_zones[:-8]
        return new_zone

    def should_block_click(
        self,
        action: ActionCommand,
        *,
        frame_jpeg: bytes,
        frame_w: int,
        frame_h: int,
        frame_luma: bytes | None = None,
    ) -> ClickZoneState | None:
        """Prevent a 3rd blind click into an unchanged 16px zone that already failed/stalled twice."""
        if action.verb not in _CLICK_VERBS or not self.click_zones:
            return None
        x_norm = int(action.args["x"])
        y_norm = int(action.args["y"])
        x_px, y_px = _norm_to_px(x_norm, y_norm, frame_w, frame_h)
        zone = self._find_zone(x_px, y_px, frame_w, frame_h)
        if zone is None or zone.hits < 2:
            return None
        if zone.anchor_jpeg is not None and not _frame_stalled(
            zone.anchor_jpeg, frame_jpeg, before_luma=zone.anchor_luma, after_luma=frame_luma
        ):
            self.click_zones.remove(zone)
            return None
        self._blocked_zone_hits += 1
        self.needs_inspect = True
        return zone

    def consume_inspect_flag(self) -> bool:
        flag = self.needs_inspect
        self.needs_inspect = False
        return flag

    def limit_message(self) -> str:
        detail = ""
        if self.wait_source is not None:
            detail = "，最后在等待画面更新"
        elif self.scrolls:
            detail = f"，最后连续滚动了 {self.scrolls} 次"
        elif any(z.hits >= 2 for z in self.click_zones):
            detail = "，最后连续点击同一区域未见进展"
        return f"本轮已到步数上限{detail}，尚未确认任务完成。请告诉我接下来要做哪一步。"

    def next_hint(self, jpeg: bytes, *, frame_luma: bytes | None = None) -> str:
        hints: list[str] = []
        before, self.wait_source = self.wait_source, None
        before_luma, self.wait_source_luma = self.wait_source_luma, None
        if before is not None:
            changed = False
            if (
                before_luma is not None
                and frame_luma is not None
                and len(before_luma) == TILE_GRID_LUMA_BYTES
                and len(frame_luma) == TILE_GRID_LUMA_BYTES
            ):
                detector = TileDiffDetector()
                changed = detector._change_ratio(before_luma, frame_luma) >= detector.changed_tile_ratio
            elif before != jpeg:
                # Do not disturb the live detector's pending wait or settling clock.
                detector = TileDiffDetector()
                detector.feed(before, 0)
                changed, _, _ = detector.feed(jpeg, 0)
            self.waits = 0 if changed else self.waits + 1
        if self.waits and self.waits % 3 == 0:
            hints.append(
                f"连续等待 {self.waits} 次，未见明显画面变化。重新查看当前画面，核对原目标。"
                "如无加载迹象，换一条有依据的路径或说明卡点。不要重放结果不明的操作。"
            )
        if self.scrolls and self.scrolls % 3 == 0:
            dx, dy = self.last_delta
            hints.append(
                f"同向连续滚动 {self.scrolls} 次。上次请求 DX={dx} DY={dy} 像素。"
                "对照画面检查实际位移。若需长距离移动且进展很小，调整像素步长。"
                "内容移动不代表已经到底或翻页。核对页码和可见的导航控件，无法判断时请询问用户。"
            )
        for zone in list(self.click_zones):
            if zone.anchor_jpeg is not None and not _frame_stalled(
                zone.anchor_jpeg, jpeg, before_luma=zone.anchor_luma, after_luma=frame_luma
            ):
                self.click_zones.remove(zone)
                continue
            if zone.hits >= 2 and not zone.prompted:
                zone.prompted = True
                self.needs_inspect = True
                reason = f"（原因：{zone.last_reason}）" if zone.last_reason else ""
                hints.append(
                    f"连续 {zone.hits} 次在 ({zone.x_norm}, {zone.y_norm}) 同一区域点击无进展或失败{reason}。"
                    "禁止继续重复点击该区域或原地打转；已切换高分画面 inspect，请核对当前界面或弹窗后换路、改用快捷键或询问用户。"
                )
        return "\n".join(hints)
