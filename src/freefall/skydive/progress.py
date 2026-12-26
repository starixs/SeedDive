"""Per-utterance observations, progress-driven stall budget, and anti-loop guards.

Never synthesizes desktop input. Replaces blind fixed-step truncation with:
- Zero-decode 32x32 luma state-ring cycle/oscillation detection (allowing
  hub-and-spoke research when genuine deduplicated artifacts/notes are added).
- Anti-pseudo-progress defenses: monotonic scroll decay, deduplicated
  note/internal-step anti-spam, slow-cycle page revisit tracking, and
  separation of pure observation steps (`inspect`/`load_history`/re-observe).
- Graded response: Watchdog reflection + auto-`inspect` on yellow light, clean
  stall halt / checkpoint suspend on red light.
"""

from __future__ import annotations

import hashlib
import re
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field

from .dsl import ActionCommand
from .vision import TILE_GRID_COLS, TILE_GRID_LUMA_BYTES, TILE_GRID_RGB_BYTES, TILE_GRID_ROWS, TileDiffDetector

AVOID_RADIUS_PX = 16
AVOID_RADIUS_SQ = AVOID_RADIUS_PX * AVOID_RADIUS_PX
_CLICK_CYCLE_NORM_RADIUS = 16
_CLICK_CYCLE_NORM_RADIUS_SQ = _CLICK_CYCLE_NORM_RADIUS * _CLICK_CYCLE_NORM_RADIUS
_CLICK_TRAIL_LIMIT = 16
_SAME_SCREEN_RATIO_LIMIT = 0.08
_CYCLE_MEAN_LUMA_LIMIT = 2.0
_STATE_RING_LIMIT = 16
_NOTE_HISTORY_LIMIT = 24
_NOTE_DUP_JACCARD = 0.75
_PAGE_VISIT_LIMIT = 64
_VISIT_QUANTIZATION = bytes(b >> 2 for b in range(256))

_CLICK_VERBS = frozenset({"click", "double_click", "right_click"})
_INTERNAL_VERBS = frozenset({"note", "task"})
_PURE_OBSERVE_VERBS = frozenset({"inspect", "load_history"})

DEFAULT_STALL_LIMIT = 5.0
DEFAULT_WATCHDOG_THRESHOLD = 3.0
DEFAULT_MAX_PRODUCTIVE_SCROLLS = 12
_SCROLLS_WITHOUT_MOTION_PROOF = 6
DEFAULT_MAX_CONSECUTIVE_OBS = 2
DEFAULT_MAX_REVISITS_WITHOUT_ARTIFACT = 3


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


@dataclass(frozen=True)
class StateFingerprint:
    """Lightweight, privacy-free state snapshot for zero-decode cycle detection."""

    step_id: int
    luma: bytes | None
    page_key: tuple[str, str]
    artifact_rev: int
    rgb: bytes | None = None
    fine_hash: str = ""


@dataclass(frozen=True)
class StepOutcomeVerdict:
    """Result of evaluating one step's real forward progress vs stall budget."""

    progressed: bool
    stall_delta: float
    stall_score: float
    stall_reason: str = ""
    watchdog_hint: str = ""
    should_halt: bool = False
    halt_reason: str = ""
    is_cycle: bool = False
    is_observe_only: bool = False


def _norm_to_px(x_norm: int, y_norm: int, width: int, height: int) -> tuple[int, int]:
    px = max(0, min(max(0, width - 1), round(x_norm * width / 1000.0)))
    py = max(0, min(max(0, height - 1), round(y_norm * height / 1000.0)))
    return px, py


def _within_click_radius(a: tuple[int, int], b: tuple[int, int], size: tuple[int, int] | None) -> bool:
    if size is None:
        return a == b
    ax, ay = _norm_to_px(*a, *size)
    bx, by = _norm_to_px(*b, *size)
    return (ax - bx) ** 2 + (ay - by) ** 2 <= AVOID_RADIUS_SQ


def _receipt_status(receipt: str) -> str:
    return receipt.rsplit("->", 1)[-1]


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


def _resolve_luma(jpeg: bytes | None, luma: bytes | None) -> bytes | None:
    if luma is not None and len(luma) == TILE_GRID_LUMA_BYTES:
        return luma
    if jpeg:
        try:
            return TileDiffDetector()._luma_grid(jpeg)
        except Exception:
            return None
    return None


def _rgb_changed(before_rgb: bytes | None, after_rgb: bytes | None) -> bool:
    if (
        before_rgb is None
        or after_rgb is None
        or len(before_rgb) != TILE_GRID_RGB_BYTES
        or len(after_rgb) != TILE_GRID_RGB_BYTES
    ):
        return False
    if before_rgb == after_rgb:
        return False
    changed = 0
    for i in range(0, TILE_GRID_RGB_BYTES, 3):
        dr = abs(before_rgb[i] - after_rgb[i])
        dg = abs(before_rgb[i + 1] - after_rgb[i + 1])
        db = abs(before_rgb[i + 2] - after_rgb[i + 2])
        if max(dr, dg, db) >= 8:
            changed += 1
            if changed >= 5:
                return True
    return False


def _screen_changed(
    before_jpeg: bytes | None,
    after_jpeg: bytes | None,
    *,
    before_luma: bytes | None = None,
    after_luma: bytes | None = None,
    before_rgb: bytes | None = None,
    after_rgb: bytes | None = None,
) -> bool:
    """True when the settled frame meaningfully changed from `before`."""
    if _rgb_changed(before_rgb, after_rgb):
        return True
    la = _resolve_luma(before_jpeg, before_luma)
    lb = _resolve_luma(after_jpeg, after_luma)
    if la is not None and lb is not None:
        if la == lb:
            return False
        # Match the RGB path's five-tile floor for small local edits. A caret
        # or a lone noisy tile is insufficient evidence of forward progress.
        total = changed = 0
        for x, y in zip(la, lb):
            delta = abs(x - y)
            total += delta
            if delta >= 8:
                changed += 1
                if changed >= 5:
                    return True
        return total > _CYCLE_MEAN_LUMA_LIMIT * TILE_GRID_LUMA_BYTES
    if before_jpeg is None or after_jpeg is None:
        return False
    return before_jpeg != after_jpeg


def _scroll_displaced(before: bytes | None, after: bytes | None, delta: tuple[int, int]) -> bool:
    """Check whether content moved along the requested axis using the existing tile grids."""
    if before is None or after is None or before == after or not any(delta):
        return False
    dx, dy = delta
    vertical = abs(dy) >= abs(dx)

    def profile(grid: bytes) -> list[int]:
        if vertical:
            return [sum(grid[i : i + TILE_GRID_COLS]) for i in range(0, TILE_GRID_LUMA_BYTES, TILE_GRID_COLS)]
        return [sum(grid[i::TILE_GRID_COLS]) for i in range(TILE_GRID_COLS)]

    a, b = profile(before), profile(after)
    if (dy if vertical else dx) < 0:
        a, b = b, a
        before, after = after, before
    length = TILE_GRID_ROWS if vertical else TILE_GRID_COLS
    errors = [abs(x - y) for x, y in zip(a, b)]
    error = sum(errors)
    # Require at least half the viewport to overlap and a twofold reduction
    # in mean error after translation. A whole-screen repaint alone is not
    # evidence that scrolling advanced through a document.
    if error:
        for shift in range(1, length // 2 + 1):
            shifted = sum(abs(x - y) for x, y in zip(a[shift:], b))
            if 2 * shifted * length <= error * (length - shift):
                # Cropping away a bar can leave identical blank strips. A fixed
                # sidebar can also line up, so require improvement at both ends
                # of at least one translated pair.
                if len(set(a[shift:])) == 1 or len(set(b[:-shift])) == 1:
                    continue
                if any(abs(a[i + shift] - b[i]) < min(errors[i], errors[i + shift]) for i in range(length - shift)):
                    return True

    # Equal-width rows can move without changing their summed brightness.
    # Require exact matches for at least half of the grid, excluding fixed rows.
    def strips(grid: bytes) -> list[bytes]:
        if vertical:
            return [grid[i : i + TILE_GRID_COLS] for i in range(0, TILE_GRID_LUMA_BYTES, TILE_GRID_COLS)]
        return [grid[i::TILE_GRID_COLS] for i in range(TILE_GRID_COLS)]

    old, new = strips(before), strips(after)
    changed = [x != y for x, y in zip(old, new)]
    if sum(changed) < length // 2:
        return False

    def matching(first: list[bytes], second: list[bytes]) -> list[int]:
        for shift in range(1, length // 2 + 1):
            indices = [
                i for i in range(length - shift) if changed[i] and changed[i + shift] and first[i + shift] == second[i]
            ]
            if len(indices) >= length // 2:
                return indices
        return []

    aligned = matching(old, new)
    if not aligned or matching(new, old):
        return False
    # A narrow animated sidebar can move against an otherwise fixed page.
    # Restrict the cross-axis check to matched rows, excluding unrelated updates.
    width = len(old[0])
    return sum(any(old[i][x] != new[i][x] for i in aligned) for x in range(width)) >= width // 2


def _fine_frame_hash(jpeg: bytes | None) -> str:
    """Zero-decode fine-grained frame digest for distinguishing small progressive UI edits."""
    if not jpeg:
        return ""
    return hashlib.sha256(jpeg).hexdigest()[:16]


def _click_pts_near(a: tuple[int, int], b: tuple[int, int]) -> bool:
    dx = a[0] - b[0]
    dy = a[1] - b[1]
    return dx * dx + dy * dy <= _CLICK_CYCLE_NORM_RADIUS_SQ


def _normalize_page_key(page_key: tuple[str, str] | None) -> tuple[str, str]:
    if not page_key:
        return ("", "")
    app = " ".join(str(page_key[0] or "").split()).strip().casefold()[:80]
    ctx = " ".join(str(page_key[1] or "").split()).strip().casefold()[:120]
    return (app, ctx)


def _note_tokens(text: str) -> frozenset[str]:
    """Build normalized word/2-gram tokens for language-agnostic duplicate-note detection."""
    cleaned = re.sub(r"[\s,.;:!?()\[\]{}\"'`~，。；：！？、（）【】《》“”‘’]+", " ", (text or "").casefold()).strip()
    if not cleaned:
        return frozenset()
    tokens: set[str] = set()
    for part in cleaned.split(" "):
        if not part:
            continue
        if len(part) <= 3:
            tokens.add(part)
        else:
            tokens.add(part)
            for i in range(len(part) - 1):
                tokens.add(part[i : i + 2])
    return frozenset(tokens)


def _watchdog_message(reason: str, *, scrolls: int = 0, waits: int = 0, stall_score: float = 0.0) -> str:
    if reason == "oscillation":
        return (
            "[Watchdog] 检测到界面在最近几步之间来回震荡且未产生新进展。"
            "禁止重复刚才的来回操作，请核对界面状态、换一条路径或关键词，或直接说明卡点。"
        )
    if reason == "click_cycle":
        return (
            "[Watchdog] 检测到正在反复点击同一组按键/区域且未推进目标。"
            "请对照高清画面重新核对目标坐标，或改用键盘直接输入/换一条路径，禁止继续重复相同点击序列。"
        )
    if reason == "page_revisit":
        return (
            "[Watchdog] 检测到当前页面在无新产出的情况下已重复访问多次。"
            "请不要继续原地兜圈：换新关键词/新来源，或汇总已有笔记直接交付。"
        )
    if reason == "scroll_no_displacement":
        return (
            "[Watchdog] 连续滚轮滚动但画面未产生位移（可能已触底或当前控件不响应滚轮）。"
            "请停止机械滚动：核对滚动条或改用点击内容区聚焦 + key pagedown / key down / 页内搜索。"
        )
    if reason == "scroll_no_progress":
        return (
            f"[Watchdog] 已同向连续滚动 {scrolls} 次仍未产生点击、打开或新调研产出。"
            "请停止机械滚动：改用搜索/快捷键/目录导航，或核对当前界面后询问用户。"
        )
    if reason == "internal_loop":
        return (
            "[Watchdog] 连续多步仅记录笔记或重复写相似笔记，未推进实际操作。"
            "请立即执行下一步具体的界面操作，或如果资料已齐备直接 done 汇总交付。"
        )
    if reason == "pure_observe_loop":
        return (
            "[Watchdog] 连续多步仅调用 inspect/load_history 观察而未采取动作。"
            "请基于当前已看到的画面直接决策执行下一步，或用 ask/done 回复用户。"
        )
    if reason == "wait_no_change":
        if stall_score <= DEFAULT_WATCHDOG_THRESHOLD or (waits and waits % 3 == 0):
            # next_hint() already emits the 3-wait reinspection prompt + inspect tier.
            return ""
        return (
            "[Watchdog] 多次等待后画面仍无明显变化。"
            "如无加载迹象，请换一条操作路径、检查是否被弹窗阻挡，或向用户说明现状。"
        )
    if reason == "action_failed":
        return "[Watchdog] 连续操作未生效或被拒。请重新核对当前画面、焦点或权限状态，切勿重复同一失败动作。"
    return (
        "[Watchdog] 连续多步未见实质进展。"
        "请停下来对照原目标核对当前画面，换一条有依据的路径，或整理已完成内容后询问用户。"
    )


@dataclass
class TaskProgress:
    """Track observations, progress-driven stall budget, cycle detection, and anti-loop guards."""

    waits: int = 0
    scrolls: int = 0
    direction: tuple[int, int] | None = None
    last_delta: tuple[int, int] = (0, 0)
    wait_source: bytes | None = None
    wait_source_luma: bytes | None = None
    _pending_inspect: tuple[str, tuple[int, int] | None] | None = None
    click_zones: list[ClickZoneState] = field(default_factory=list)

    # Progress-driven stall budget & anti-pseudo-progress knobs
    stall_limit: float = DEFAULT_STALL_LIMIT
    watchdog_threshold: float = DEFAULT_WATCHDOG_THRESHOLD
    max_productive_scrolls: int = DEFAULT_MAX_PRODUCTIVE_SCROLLS
    max_consecutive_obs: int = DEFAULT_MAX_CONSECUTIVE_OBS
    max_revisits_without_artifact: int = DEFAULT_MAX_REVISITS_WITHOUT_ARTIFACT

    # Live counters & state ring
    stall_score: float = 0.0
    stall_reason: str = ""
    watchdog_fires: int = 0
    artifact_rev: int = 0
    action_steps: int = 0
    observe_steps: int = 0
    consecutive_obs: int = 0
    consecutive_internal: int = 0
    had_external_since_note: bool = True
    _watchdog_fired: bool = False
    _pending_watchdog_hint: str = ""
    _state_ring: deque[StateFingerprint] = field(default_factory=lambda: deque(maxlen=_STATE_RING_LIMIT))
    _last_click_point: tuple[int, int] | None = None
    _small_click_trail: deque[tuple[int, int]] = field(default_factory=lambda: deque(maxlen=_CLICK_TRAIL_LIMIT))
    _page_visits: dict[str, list[int]] = field(default_factory=dict)
    _recent_note_tokens: deque[frozenset[str]] = field(default_factory=lambda: deque(maxlen=_NOTE_HISTORY_LIMIT))
    _last_page_key: tuple[str, str] = ("", "")
    _ring_step_seq: int = 0

    def seed_initial_state(
        self,
        jpeg: bytes | None,
        *,
        frame_luma: bytes | None = None,
        frame_rgb: bytes | None = None,
        page_key: tuple[str, str] | None = None,
    ) -> None:
        """Record the starting screen state so an immediate A -> B -> A return is caught."""
        if self._state_ring:
            return
        luma = _resolve_luma(jpeg, frame_luma)
        pkey = _normalize_page_key(page_key)
        fhash = _fine_frame_hash(jpeg)
        self._last_page_key = pkey
        if luma is None and not pkey[0]:
            return
        self._state_ring.append(
            StateFingerprint(
                step_id=0,
                luma=luma,
                page_key=pkey,
                artifact_rev=self.artifact_rev,
                rgb=frame_rgb,
                fine_hash=fhash,
            )
        )
        sig = self._visit_signature(frame_rgb or luma, pkey)
        if sig:
            self._page_visits[sig] = [self.artifact_rev]

    def _visit_signature(
        self,
        grid: bytes | None,
        page_key: tuple[str, str],
        *,
        fine_hash: str = "",
        small_local_change: bool = False,
    ) -> str:
        fingerprint = ""
        if grid:
            # Mask the clock corners but retain the rest of both edge rows:
            # keyboard navigation can make progress entirely within one row.
            stride = 3 if len(grid) == TILE_GRID_RGB_BYTES else 1
            row = TILE_GRID_COLS * stride
            corner = 4 * stride
            body = grid[corner : row - corner] + grid[row:-row] + grid[-row + corner : -corner]
            fingerprint = hashlib.sha256(body.translate(_VISIT_QUANTIZATION)).hexdigest()[:16]
        if small_local_change and fine_hash:
            fingerprint = f"{fingerprint}:{fine_hash}" if fingerprint else fine_hash
        if page_key[0] or page_key[1]:
            return f"{page_key[0]}|{page_key[1]}|{fingerprint}"
        return fingerprint

    def record_artifact_progress(self) -> None:
        """Record verified durable output (e.g. verified field write or completed milestone)."""
        self.artifact_rev += 1

    def record_note_output(self, text: str) -> bool:
        """Record a model `note` and return True iff it adds genuinely novel information.

        Prevents self-talk pseudo-progress loops where a model repeatedly writes
        near-identical notes to keep its stall budget reset.
        """
        tokens = _note_tokens(text)
        if not tokens:
            return False
        for prev in self._recent_note_tokens:
            if tokens == prev:
                return False
            inter = len(tokens & prev)
            union = len(tokens | prev)
            if union > 0 and (inter / union) >= _NOTE_DUP_JACCARD:
                return False
            if len(tokens) >= 4 and tokens <= prev:
                return False
        self._recent_note_tokens.append(tokens)
        self.artifact_rev += 1
        return True

    def _matches_earlier_cycle(
        self,
        luma: bytes | None,
        rgb: bytes | None,
        page_key: tuple[str, str],
        *,
        fine_hash: str = "",
        small_local_change: bool = False,
    ) -> bool:
        """True when returning to a state >= 2 steps back with ZERO new artifact output."""
        if len(self._state_ring) < 2:
            return False
        # Exclude the immediate predecessor (caught by unchanged-frame stall check).
        earlier = list(self._state_ring)[:-1]
        for prev in reversed(earlier):
            if prev.artifact_rev != self.artifact_rev:
                # Returning to a hub page after recording new research/output is legitimate!
                continue
            if luma is not None and prev.luma is not None:
                if page_key[0] and prev.page_key[0] and page_key != prev.page_key:
                    continue
                # A difference that counted as progress must also distinguish states here.
                if not _screen_changed(
                    None, None, before_luma=prev.luma, after_luma=luma, before_rgb=prev.rgb, after_rgb=rgb
                ):
                    if small_local_change and fine_hash and prev.fine_hash and fine_hash != prev.fine_hash:
                        # Small verified UI update (e.g. Calculator digit progression) keeps
                        # coarse 32x32 tiles similar while changing the exact frame digest.
                        continue
                    return True
            elif page_key[0] and page_key[1] and page_key == prev.page_key:
                if small_local_change and fine_hash and prev.fine_hash and fine_hash != prev.fine_hash:
                    continue
                return True
        return False

    def _record_visit_and_check_revisit_loop(
        self,
        grid: bytes | None,
        page_key: tuple[str, str],
        *,
        fine_hash: str = "",
        small_local_change: bool = False,
    ) -> bool:
        sig = self._visit_signature(grid, page_key, fine_hash=fine_hash, small_local_change=small_local_change)
        if not sig:
            return False
        visits = self._page_visits.get(sig)
        if visits is None:
            if len(self._page_visits) >= _PAGE_VISIT_LIMIT:
                self._page_visits.pop(next(iter(self._page_visits)))
            self._page_visits[sig] = [self.artifact_rev]
            return False
        visits.append(self.artifact_rev)
        if len(visits) > 12:
            del visits[:-12]
        same_rev_count = sum(1 for rev in visits if rev == self.artifact_rev)
        return same_rev_count >= self.max_revisits_without_artifact

    def _record_small_click_and_check_cycle(self, click_points: Sequence[tuple[int, int]]) -> bool:
        """Detect short repeating click coordinate loops (k=2..4) across small local UI updates.

        Full-screen JPEG hashes vary on every live desktop frame due to cursor position,
        clock ticks, or overlay animations; tracking the normalized click trajectory catches
        misclick-and-clear loops (e.g. Calculator 1 -> 2 -> C -> 1 -> 2 -> C) directly.
        """
        if not click_points:
            return False
        for pt in click_points:
            self._small_click_trail.append((int(pt[0]), int(pt[1])))
        trail = list(self._small_click_trail)
        n = len(trail)
        # Period k=2..4: a multi-button sequence repeated twice back-to-back.
        for period in (2, 3, 4):
            if n < period * 2:
                continue
            head = trail[n - period * 2 : n - period]
            tail = trail[n - period : n]
            if all(_click_pts_near(a, b) for a, b in zip(head, tail, strict=True)):
                if not all(_click_pts_near(tail[0], pt) for pt in tail[1:]):
                    return True
        return False

    def evaluate_step(
        self,
        *,
        verbs: Sequence[str],
        receipts: Sequence[str] = (),
        before_jpeg: bytes | None = None,
        after_jpeg: bytes | None = None,
        before_luma: bytes | None = None,
        after_luma: bytes | None = None,
        before_rgb: bytes | None = None,
        after_rgb: bytes | None = None,
        page_key: tuple[str, str] | None = None,
        novel_note_written: bool = False,
        verified_write: bool = False,
        verified_pixel_change: bool = False,
        click_points: Sequence[tuple[int, int]] = (),
        click_frame_size: tuple[int, int] | None = None,
        had_failure: bool = False,
        is_pure_observe: bool = False,
    ) -> StepOutcomeVerdict:
        """Assess one completed step and update progress-driven stall budget."""
        norm_verbs = tuple(v for v in verbs if v)
        pkey = _normalize_page_key(page_key)
        self._ring_step_seq += 1

        # Replanning a zero-delivery veto consumes the observation budget,
        # but it is not a model-initiated inspect loop.
        statuses = tuple(_receipt_status(r) for r in receipts)
        replan = (
            not had_failure
            and bool(statuses)
            and all(s in ("stale_target", "stale_context") or s.startswith("skipped_roi_mutated(") for s in statuses)
        )
        if replan or is_pure_observe or (norm_verbs and all(v in _PURE_OBSERVE_VERBS for v in norm_verbs)):
            self.observe_steps += 1
            self.consecutive_obs = 0 if replan else self.consecutive_obs + 1
            stall_delta = 0.0
            if self.consecutive_obs > self.max_consecutive_obs:
                stall_delta = 1.5
                self.stall_score += stall_delta
                self.stall_reason = "pure_observe_loop"
            return self._finalize_verdict(
                progressed=False,
                stall_delta=stall_delta,
                is_cycle=False,
                is_observe_only=True,
            )

        self.action_steps += 1
        self.consecutive_obs = 0

        # Case 1: Pure internal step (`note` / `task` only, no external desktop action).
        if norm_verbs and all(v in _INTERNAL_VERBS for v in norm_verbs):
            if novel_note_written and self.consecutive_internal == 0 and self.had_external_since_note:
                self.consecutive_internal = 1
                self.had_external_since_note = False
                self.stall_score = 0.0
                self.stall_reason = ""
                return self._finalize_verdict(progressed=True, stall_delta=0.0, is_cycle=False, is_observe_only=False)
            self.consecutive_internal += 1
            stall_delta = 1.5
            self.stall_score += stall_delta
            self.stall_reason = "internal_loop"
            return self._finalize_verdict(
                progressed=False, stall_delta=stall_delta, is_cycle=False, is_observe_only=False
            )

        # Case 2: Failed or empty step.
        if had_failure or not norm_verbs:
            stall_delta = 1.5
            self.stall_score += stall_delta
            self.stall_reason = "action_failed"
            return self._finalize_verdict(
                progressed=False, stall_delta=stall_delta, is_cycle=False, is_observe_only=False
            )

        no_visual_change = "dispatched_no_visual_change" in statuses

        # Case 3: Pure wait step.
        if all(v in (_INTERNAL_VERBS | {"wait"}) for v in norm_verbs):
            changed = _screen_changed(
                before_jpeg,
                after_jpeg,
                before_luma=before_luma,
                after_luma=after_luma,
                before_rgb=before_rgb,
                after_rgb=after_rgb,
            )
            page_changed = bool(pkey[0] and self._last_page_key[0] and pkey != self._last_page_key)
            if (changed and not no_visual_change) or page_changed:
                self.stall_score = 0.0
                self.stall_reason = ""
                self.consecutive_internal = 0
                self.had_external_since_note = True
                if pkey[0]:
                    self._last_page_key = pkey
                return self._finalize_verdict(progressed=True, stall_delta=0.0, is_cycle=False, is_observe_only=False)
            stall_delta = 1.0
            self.stall_score += stall_delta
            self.stall_reason = "wait_no_change"
            return self._finalize_verdict(
                progressed=False, stall_delta=stall_delta, is_cycle=False, is_observe_only=False
            )

        # Case 4: External acting step (click/type/key/scroll/drag/open/move/overlay).
        self.consecutive_internal = 0
        self.had_external_since_note = True
        previous_click = self._last_click_point
        self._last_click_point = click_points[-1] if click_points else None
        zone = self._find_zone(self._last_click_point, click_frame_size) if self._last_click_point else None
        resolved_after_luma = _resolve_luma(after_jpeg, after_luma)
        if verified_write:
            self.record_artifact_progress()

        progressed = False
        stall_delta = 0.0
        is_cycle = False

        if verified_write:
            self._small_click_trail.clear()
            self.stall_score = 0.0
            self.stall_reason = ""
            progressed = True
        else:
            # A duplicate note before the wheel action is not another desktop operation.
            if not novel_note_written and norm_verbs[-1] == "scroll" and all(v == "note" for v in norm_verbs[:-1]):
                norm_verbs = ("scroll",)
            check_scroll = (
                self.scrolls > _SCROLLS_WITHOUT_MOTION_PROOF and norm_verbs == ("scroll",) and not novel_note_written
            )
            if check_scroll:
                before_luma = _resolve_luma(before_jpeg, before_luma)
            coarse_changed = _screen_changed(
                before_jpeg,
                after_jpeg,
                before_luma=before_luma,
                after_luma=resolved_after_luma,
                before_rgb=before_rgb,
                after_rgb=after_rgb,
            )
            # An unrelated repaint can precede dispatch. Only independent evidence can
            # establish progress when the client acknowledged delivery without an effect.
            background_animation = coarse_changed and no_visual_change
            changed = verified_pixel_change or (coarse_changed and not no_visual_change)
            small_local_change = bool(verified_pixel_change and not coarse_changed)
            fine_hash = _fine_frame_hash(after_jpeg)
            page_changed = bool(pkey[0] and self._last_page_key[0] and pkey != self._last_page_key)
            no_progress = not changed and not page_changed and not novel_note_written
            if coarse_changed or page_changed or novel_note_written or not any(v in _CLICK_VERBS for v in norm_verbs):
                self._small_click_trail.clear()
            if norm_verbs == ("scroll",) and no_progress:
                # Zero-displacement scrolling (bottom of page or wheel-ignoring control):
                # fail fast instead of burning full scroll budget.
                stall_delta = 1.5
                self.stall_score += stall_delta
                self.stall_reason = "scroll_no_displacement"
            elif not novel_note_written and (
                self.scrolls > self.max_productive_scrolls
                or (
                    check_scroll
                    and not page_changed
                    and not _scroll_displaced(before_luma, resolved_after_luma, self.last_delta)
                )
            ):
                # Anti-pseudo-progress Defense A: bounded cap on monotonic infinite scrolling.
                stall_delta = 1.0
                self.stall_score += stall_delta
                self.stall_reason = "scroll_no_progress"
            elif no_progress and zone is not None and zone.hits >= 2:
                # observe_click already requested a full-screen inspection for this button.
                self.stall_reason = "same_zone_click"
                self.stall_score = 0.0
            elif (
                no_progress
                and background_animation
                and click_points
                and (previous_click is None or _within_click_radius(previous_click, click_points[-1], click_frame_size))
            ):
                # Ignore animation on an initial or nearby click, but charge distant clicks below.
                self.stall_reason = ""
            elif no_progress:
                stall_delta = 1.0
                self.stall_score += stall_delta
                self.stall_reason = "no_progress"
            else:
                if small_local_change and self._record_small_click_and_check_cycle(click_points):
                    stall_delta = 2.0
                    self.stall_score += stall_delta
                    self.stall_reason = "click_cycle"
                    is_cycle = True
                elif self._matches_earlier_cycle(
                    resolved_after_luma,
                    after_rgb,
                    pkey,
                    fine_hash=fine_hash,
                    small_local_change=small_local_change,
                ):
                    stall_delta = 2.0
                    self.stall_score += stall_delta
                    self.stall_reason = "oscillation"
                    is_cycle = True
                elif self._record_visit_and_check_revisit_loop(
                    after_rgb or resolved_after_luma,
                    pkey,
                    fine_hash=fine_hash,
                    small_local_change=small_local_change,
                ):
                    stall_delta = 2.0
                    self.stall_score += stall_delta
                    self.stall_reason = "page_revisit"
                    is_cycle = True
                else:
                    self.stall_score = 0.0
                    self.stall_reason = ""
                    progressed = True
                if resolved_after_luma is not None or pkey[0]:
                    self._state_ring.append(
                        StateFingerprint(
                            step_id=self._ring_step_seq,
                            luma=resolved_after_luma,
                            rgb=after_rgb,
                            page_key=pkey,
                            artifact_rev=self.artifact_rev,
                            fine_hash=fine_hash,
                        )
                    )
        if pkey[0]:
            self._last_page_key = pkey

        return self._finalize_verdict(
            progressed=progressed,
            stall_delta=stall_delta,
            is_cycle=is_cycle,
            is_observe_only=False,
        )

    def _finalize_verdict(
        self,
        *,
        progressed: bool,
        stall_delta: float,
        is_cycle: bool,
        is_observe_only: bool,
    ) -> StepOutcomeVerdict:
        should_halt = False
        halt_reason = ""
        watchdog_hint = ""

        if progressed:
            self._watchdog_fired = False
            # Animated zones lack a static anchor for next_hint to invalidate.
            self.click_zones = [zone for zone in self.click_zones if zone.anchor_jpeg is not None]
        if is_cycle:
            # A click can open a different page even if most tiles are unchanged.
            self._pending_inspect = None
        if self.stall_limit > 0:
            if self.stall_score >= self.stall_limit:
                should_halt = True
                halt_reason = self.stall_reason or "stalled"
            else:
                # Cycles trigger Watchdog reflection immediately on the 1st cycle;
                # linear stalls fire at `watchdog_threshold` (default 3.0).
                trigger_score = 2.0 if is_cycle else self.watchdog_threshold
                if self.stall_score >= trigger_score and not self._watchdog_fired:
                    msg = _watchdog_message(
                        self.stall_reason,
                        scrolls=self.scrolls,
                        waits=self.waits,
                        stall_score=self.stall_score,
                    )
                    if msg:
                        self.watchdog_fires += 1
                        self._watchdog_fired = True
                        if self._pending_inspect is None:
                            self._pending_inspect = ("watchdog", None)
                        self._pending_watchdog_hint = msg
                        watchdog_hint = msg

        return StepOutcomeVerdict(
            progressed=progressed,
            stall_delta=stall_delta,
            stall_score=self.stall_score,
            stall_reason=self.stall_reason,
            watchdog_hint=watchdog_hint,
            should_halt=should_halt,
            halt_reason=halt_reason,
            is_cycle=is_cycle,
            is_observe_only=is_observe_only,
        )

    def _find_zone(self, point: tuple[int, int], frame_size: tuple[int, int] | None) -> ClickZoneState | None:
        for zone in self.click_zones:
            size = (zone.frame_w, zone.frame_h)
            if frame_size is not None and frame_size != size:
                # Cruise frames are tile-aligned. Allow 10% aspect drift and
                # compare both normalized points on the smaller shared surface.
                w, h = frame_size
                if min(w, h, zone.frame_w, zone.frame_h) <= 0:
                    continue
                aspect_ratio = (w * zone.frame_h) / (h * zone.frame_w)
                if not 1 / 1.1 <= aspect_ratio <= 1.1:
                    continue
                size = (min(w, zone.frame_w), min(h, zone.frame_h))
            if _within_click_radius((zone.x_norm, zone.y_norm), point, size):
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
        verified_pixel_change: bool = False,
    ) -> ClickZoneState | None:
        """Track click/double_click/right_click outcomes inside a 16px pixel radius."""
        if action.verb not in _CLICK_VERBS:
            return None

        x_norm = int(action.args["x"])
        y_norm = int(action.args["y"])

        receipt = _receipt_status(receipt)
        if not failed and verified_pixel_change:
            self.click_zones.clear()
            return None

        frame_changed = (
            not failed
            and after_jpeg is not None
            and not _frame_stalled(frame_jpeg, after_jpeg, before_luma=frame_luma, after_luma=after_luma)
        )
        if frame_changed and receipt != "dispatched_no_visual_change":
            self.click_zones.clear()
            return None

        # A moving background cannot serve as a stable reference for this button.
        anchor_jpeg = None if frame_changed else frame_jpeg
        anchor_luma = None if frame_changed else frame_luma

        zone = self._find_zone((x_norm, y_norm), (frame_w, frame_h))
        if zone is not None:
            if frame_changed:
                zone.anchor_jpeg = zone.anchor_luma = None
            elif zone.anchor_jpeg is not None and not _frame_stalled(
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
                zone.anchor_jpeg = anchor_jpeg
                zone.anchor_hash = hashlib.sha256(frame_jpeg).hexdigest()[:16]
                zone.anchor_luma = anchor_luma
                return zone
            zone.hits += 1
            if failed:
                zone.failed_hits += 1
            zone.last_reason = receipt or zone.last_reason
            if zone.hits >= 2:
                self._pending_inspect = ("click_loop", None)
                zone.prompted = False
            return zone

        x_px, y_px = _norm_to_px(x_norm, y_norm, frame_w, frame_h)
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
            anchor_jpeg=anchor_jpeg,
            anchor_luma=anchor_luma,
            anchor_hash=hashlib.sha256(frame_jpeg).hexdigest()[:16],
        )
        self.click_zones.append(new_zone)
        if len(self.click_zones) > 8:
            del self.click_zones[:-8]
        return new_zone

    def consume_inspect_flag(self) -> tuple[str, tuple[int, int] | None] | None:
        request, self._pending_inspect = self._pending_inspect, None
        return request

    def limit_message(
        self,
        pause_reason: str = "max_steps",
        *,
        action_steps: int = 0,
        elapsed_s: float = 0.0,
        total_tokens: int = 0,
    ) -> str:
        """Honest user-facing checkpoint suspend or stall-halt summary."""
        reason = pause_reason or "max_steps"
        steps_note = f"（已执行 {action_steps} 步）" if action_steps > 0 else ""

        if reason.startswith("stall:"):
            sub = reason.split(":", 1)[1]
            cause_map = {
                "oscillation": "界面在历史状态间来回循环且无新产出",
                "click_cycle": "反复点击同一组按键/区域循环未推进目标",
                "page_revisit": "重复访问同一页面且无新产出",
                "scroll_no_displacement": "连续滚动但画面未产生位移（可能已触底或当前控件不响应滚轮）",
                "scroll_no_progress": f"连续同向滚动 {self.scrolls} 次未产生新进展",
                "wait_no_change": "连续等待画面仍无变化",
                "internal_loop": "连续仅记录笔记未推进外部操作",
                "pure_observe_loop": "连续仅观察画面未执行操作",
                "same_zone_click": "连续点击同一区域未见进展",
                "action_failed": "连续操作未生效或被拒",
            }
            cause = cause_map.get(sub, "连续多步未见实质进展")
            return f"检测到任务停滞（{cause}），已自动暂停{steps_note}，尚未确认任务完成。当前进度与笔记已保存，请指示下一步或说「继续」。"

        if reason == "time_budget":
            mins = max(1, round(elapsed_s / 60.0)) if elapsed_s >= 60 else 0
            dur = f"{mins} 分钟" if mins else f"{round(elapsed_s)} 秒"
            return f"本阶段已持续运行 {dur}{steps_note}，为避免超时失控已先保存阶段检查点并暂停，尚未确认任务完成。说「继续」即可从断点接着执行。"

        if reason == "token_budget":
            tok_note = f"（本阶段约 {total_tokens:,} tokens）" if total_tokens > 0 else ""
            return f"本阶段已达到资源护栏{tok_note}{steps_note}，已保存当前进度与笔记并暂停，尚未确认任务完成。说「继续」即可从断点接着执行。"

        detail = ""
        if self.wait_source is not None:
            detail = "，最后在等待画面更新"
        elif self.scrolls:
            detail = f"，最后连续滚动了 {self.scrolls} 次"
        elif self.stall_reason == "same_zone_click":
            detail = "，最后连续点击同一区域未见进展"
        return f"本轮已到步数上限{detail}{steps_note}，尚未确认任务完成。当前进度与笔记已保存，说「继续」或告诉我接下来要做哪一步。"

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
                reason = f"（原因：{zone.last_reason}）" if zone.last_reason else ""
                hints.append(
                    f"连续 {zone.hits} 次在整屏坐标 ({zone.x_norm}, {zone.y_norm}) 同一区域点击，未见明显变化{reason}。"
                    "请在全屏高清图上核对目标和状态。若任务需要可继续点击，否则重新定位或换用快捷键。"
                )
        if self._pending_watchdog_hint:
            hints.append(self._pending_watchdog_hint)
            self._pending_watchdog_hint = ""
        return "\n".join(hints)
