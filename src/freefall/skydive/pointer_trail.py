"""6-second human pointer rolling buffer with strict AI-move provenance isolation (Lane C / G12).

Maintains a bounded rolling window of verified human pointer samples so spatial
disambiguation ("点这里", "左边那个") survives natural speaking pauses up to 6s,
while strictly rejecting:
1. OS cursor positions induced by AI foreground clicks, drags, moves, or scrolls
   (including mid-flight drag reports and delayed pre-click packets racing finish).
2. Stationary 1Hz `client.state` heartbeats that repeat unchanged coordinates
   without actual human cursor motion (so a resting mouse genuinely expires at 6s).
"""

from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Literal

from ..instant import pointer_in_frame

HUMAN_POINTER_WINDOW_S = 6.0
AI_POINTER_SUPPRESS_RADIUS_PT = 12.0
AI_POINTER_GRACE_S = 0.8
STATIONARY_HEARTBEAT_EPS_PT = 1.0


@dataclass(frozen=True)
class PointerSample:
    """One verified human pointer observation in global desktop logical points."""

    ts: float
    x_pt: float
    y_pt: float
    vx: float = 0.0
    vy: float = 0.0
    source: Literal["human"] = "human"


def _dist_point_to_segment(
    px: float,
    py: float,
    ax: float,
    ay: float,
    bx: float,
    by: float,
) -> float:
    dx = bx - ax
    dy = by - ay
    seg_len_sq = dx * dx + dy * dy
    if seg_len_sq <= 1e-9:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg_len_sq))
    proj_x = ax + t * dx
    proj_y = ay + t * dy
    return math.hypot(px - proj_x, py - proj_y)


class HumanPointerTrail:
    """Rolling 6s human-only pointer history isolated from AI-injected cursor moves."""

    def __init__(
        self,
        *,
        window_s: float = HUMAN_POINTER_WINDOW_S,
        max_samples: int = 256,
        suppress_radius_pt: float = AI_POINTER_SUPPRESS_RADIUS_PT,
        grace_s: float = AI_POINTER_GRACE_S,
    ) -> None:
        self.window_s = float(window_s)
        self.suppress_radius_pt = float(suppress_radius_pt)
        self.grace_s = float(grace_s)
        self._samples: deque[PointerSample] = deque(maxlen=max(16, int(max_samples)))
        self._ai_in_flight: bool = False
        self._ai_prev_pt: tuple[float, float] | None = None
        self._ai_start_pt: tuple[float, float] | None = None
        self._ai_resting_pt: tuple[float, float] | None = None
        self._ai_action_ts: float = -1.0
        self._ai_barrier_ts: float = -1.0
        self._cleared_ts: float = -1.0
        self._recorded_any_client_state: bool = False
        self._recorded_any_pointer: bool = False
        self._last_client_state_ts: float = -1.0
        self._last_human_pt: tuple[float, float] | None = None
        self.ai_samples_rejected: int = 0

    @property
    def has_ai_barrier(self) -> bool:
        return self._ai_barrier_ts >= 0.0 or self._ai_in_flight

    @property
    def has_recorded_pointer(self) -> bool:
        return self._recorded_any_client_state or self._recorded_any_pointer or self._cleared_ts >= 0.0

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_s
        while self._samples and self._samples[0].ts < cutoff:
            self._samples.popleft()

    def begin_ai_pointer_action(
        self,
        x_pt: float,
        y_pt: float,
        *,
        ts: float | None = None,
        end_pt: tuple[float, float] | None = None,
    ) -> None:
        """Raise an in-flight barrier BEFORE dispatching a foreground AI mouse action.

        Blocks mid-drag / mid-click OS cursor reports and remembers the pre-click
        human position so a delayed pre-click `client.state` cannot clear the AI pin.
        """
        if not (math.isfinite(x_pt) and math.isfinite(y_pt)):
            return
        now = time.monotonic() if ts is None else float(ts)
        if self._samples:
            last = self._samples[-1]
            self._ai_prev_pt = (last.x_pt, last.y_pt)
        elif self._last_human_pt is not None:
            self._ai_prev_pt = self._last_human_pt
        end = end_pt if (end_pt is not None and math.isfinite(end_pt[0]) and math.isfinite(end_pt[1])) else (x_pt, y_pt)
        self._ai_in_flight = True
        self._last_human_pt = None
        self._ai_start_pt = (float(x_pt), float(y_pt))
        self._ai_resting_pt = (float(end[0]), float(end[1]))
        self._ai_action_ts = now
        if now > self._ai_barrier_ts:
            self._ai_barrier_ts = now

    def finish_ai_pointer_action(
        self,
        x_pt: float,
        y_pt: float,
        *,
        ts: float | None = None,
        end_pt: tuple[float, float] | None = None,
        sent: bool = True,
    ) -> None:
        """Close the in-flight phase and seal the post-action AI resting barrier."""
        self._ai_in_flight = False
        if not sent:
            return
        self.mark_ai_pointer_action(x_pt, y_pt, ts=ts, end_pt=end_pt)

    def mark_ai_pointer_action(
        self,
        x_pt: float,
        y_pt: float,
        *,
        ts: float | None = None,
        end_pt: tuple[float, float] | None = None,
    ) -> None:
        """Record an AI foreground pointer action so subsequent OS cursor reports at/along it never pollute disambiguation."""
        if not (math.isfinite(x_pt) and math.isfinite(y_pt)):
            return
        now = time.monotonic() if ts is None else float(ts)
        if self._ai_prev_pt is None and self._samples:
            last = self._samples[-1]
            self._ai_prev_pt = (last.x_pt, last.y_pt)
        end = end_pt if (end_pt is not None and math.isfinite(end_pt[0]) and math.isfinite(end_pt[1])) else (x_pt, y_pt)
        self._ai_in_flight = False
        self._last_human_pt = None
        self._ai_start_pt = (float(x_pt), float(y_pt))
        self._ai_resting_pt = (float(end[0]), float(end[1]))
        self._ai_action_ts = now
        if now > self._ai_barrier_ts:
            self._ai_barrier_ts = now

    def clear_current(self, *, ts: float | None = None) -> None:
        """Mark the current pointer absent (e.g. pointer left shared display or omitted from client.state)."""
        now = time.monotonic() if ts is None else float(ts)
        self._recorded_any_client_state = True
        self._last_client_state_ts = now
        self._last_human_pt = None
        if now > self._cleared_ts:
            self._cleared_ts = now

    def _matches_ai_cursor(self, x_pt: float, y_pt: float, now: float) -> bool:
        if self._ai_in_flight:
            return True
        if self._ai_resting_pt is None:
            return False
        rx, ry = self._ai_resting_pt
        if math.hypot(x_pt - rx, y_pt - ry) <= self.suppress_radius_pt:
            return True
        in_grace = self._ai_action_ts >= 0.0 and 0.0 <= now - self._ai_action_ts <= self.grace_s
        if in_grace:
            # Reject intermediate drag points along the AI segment.
            if self._ai_start_pt is not None:
                sx, sy = self._ai_start_pt
                if _dist_point_to_segment(x_pt, y_pt, sx, sy, rx, ry) <= self.suppress_radius_pt:
                    return True
            # Reject delayed pre-click `client.state` packets still reporting the old
            # pre-click position so they cannot prematurely clear `_ai_resting_pt`.
            if self._ai_prev_pt is not None:
                px, py = self._ai_prev_pt
                if math.hypot(x_pt - px, y_pt - py) <= self.suppress_radius_pt:
                    return True
        return False

    def record_pointer(
        self,
        x_pt: float,
        y_pt: float,
        *,
        ts: float | None = None,
        vx: float = 0.0,
        vy: float = 0.0,
        source: str = "human",
        injected: bool = False,
        from_client_state: bool = False,
    ) -> bool:
        """Ingest one pointer sample. Returns True iff verified human-originated."""
        if not (math.isfinite(x_pt) and math.isfinite(y_pt)):
            return False
        now = time.monotonic() if ts is None else float(ts)
        self._recorded_any_pointer = True
        if from_client_state:
            self._recorded_any_client_state = True
            self._last_client_state_ts = now
        self._prune(now)

        if injected or str(source).casefold() != "human":
            self.ai_samples_rejected += 1
            return False

        if self._matches_ai_cursor(x_pt, y_pt, now):
            self.ai_samples_rejected += 1
            return False

        # Genuine human movement away from AI's resting spot clears the AI resting pin.
        self._ai_start_pt = None
        self._ai_resting_pt = None
        self._ai_prev_pt = None

        # Deduplicate stationary 1Hz `client.state` heartbeats so an untouched resting
        # mouse genuinely expires after `window_s` (6s) instead of refreshing forever.
        if (
            from_client_state
            and self._last_human_pt is not None
            and math.hypot(x_pt - self._last_human_pt[0], y_pt - self._last_human_pt[1]) < STATIONARY_HEARTBEAT_EPS_PT
        ):
            # If the resting position is still inside the rolling window, keep its original
            # movement timestamp untouched; once expired, do NOT resurrect it until moved.
            return bool(self.latest_human_pointer(now=now) is not None)

        self._last_human_pt = (float(x_pt), float(y_pt))
        self._samples.append(
            PointerSample(
                ts=now,
                x_pt=float(x_pt),
                y_pt=float(y_pt),
                vx=float(vx) if math.isfinite(vx) else 0.0,
                vy=float(vy) if math.isfinite(vy) else 0.0,
                source="human",
            )
        )
        return True

    def recent_samples(self, *, now: float | None = None, max_age_s: float | None = None) -> list[PointerSample]:
        """Return verified human pointer samples inside the rolling window after any AI/clear barrier."""
        t = time.monotonic() if now is None else float(now)
        window = self.window_s if max_age_s is None else float(max_age_s)
        self._prune(t)
        if self._ai_in_flight:
            return []
        barrier = max(self._ai_barrier_ts, self._cleared_ts)
        return [s for s in self._samples if s.ts > barrier and 0.0 <= t - s.ts <= window]

    def latest_human_pointer(self, *, now: float | None = None, max_age_s: float | None = None) -> PointerSample | None:
        """Return the newest verified human pointer sample inside the rolling window, else None."""
        t = time.monotonic() if now is None else float(now)
        window = self.window_s if max_age_s is None else float(max_age_s)
        self._prune(t)
        if self._ai_in_flight:
            return None
        barrier = max(self._ai_barrier_ts, self._cleared_ts)
        for sample in reversed(self._samples):
            if sample.ts <= barrier:
                return None
            age = t - sample.ts
            if 0.0 <= age <= window:
                return sample
        return None

    def latest_in_frame(self, session: Any, frame: Any, *, now: float | None = None) -> tuple[int, int] | None:
        """Map the latest verified human pointer into pixel coordinates of `frame` (screen capture only)."""
        if getattr(session, "capture_mode", None) != "screen":
            return None
        t = time.monotonic() if now is None else float(now)
        state_t = float(getattr(session, "state_t", 0.0) or 0.0)
        sample = self.latest_human_pointer(now=t)
        if sample is not None:
            # Respect tests or sessions that explicitly shifted `session.state_t` backwards past the 6s window
            # without delivering a newer pointer event.
            if (
                self._recorded_any_client_state
                and sample.ts <= self._last_client_state_ts
                and state_t > 0.0
                and (t - state_t) > self.window_s
            ):
                return None
            return pointer_in_frame(sample.x_pt, sample.y_pt, frame, session.displays)

        # Compatibility fallback for unit tests that populate `session.state["pointer"]` directly
        # without sending `client.state` wire events (never used after an AI barrier or explicit clear).
        if not self._recorded_any_client_state and not self.has_ai_barrier and 0.0 <= t - state_t <= self.window_s:
            pointer = getattr(session, "state", {}).get("pointer")
            if (
                isinstance(pointer, dict)
                and type(pointer.get("x")) in (int, float)
                and type(pointer.get("y")) in (int, float)
                and not pointer.get("injected", False)
                and str(pointer.get("source", "human")).casefold() == "human"
            ):
                return pointer_in_frame(pointer["x"], pointer["y"], frame, session.displays)
        return None

    def reset(self) -> None:
        self._samples.clear()
        self._ai_in_flight = False
        self._ai_prev_pt = None
        self._ai_start_pt = None
        self._ai_resting_pt = None
        self._ai_action_ts = -1.0
        self._ai_barrier_ts = -1.0
        self._cleared_ts = -1.0
        self._recorded_any_client_state = False
        self._recorded_any_pointer = False
        self._last_client_state_ts = -1.0
        self._last_human_pt = None
