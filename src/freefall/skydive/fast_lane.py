"""1ms deterministic local grammar fast-lane for fast-brain entry (Lane C / G12).

Matches unambiguous high-frequency commands (`instant.py`) locally before any
cloud WebSocket dial or model turn, converting them into ordinary StarDive
command lines that still pass through `SafetyGate`, mode guards, and the
client `FinalReviewGate`.
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .. import instant
from ..commands import Command, parse_line
from .intent import is_readonly_intent
from .vision import logical_to_norm

# High-ambiguity phrases that must route to the cloud vision model rather than
# firing a blind OS shortcut (e.g. "撤回" in WeChat/Feishu means recall a sent
# message via context menu, NOT Cmd+Z undo).
_FAST_LANE_AMBIGUOUS_PHRASES = frozenset({"撤回"})
_FAST_LANE_BROWSER_PAGINATION = frozenset({"下一页", "上一页"})


@dataclass(frozen=True)
class FastLanePlan:
    """Planned local fast-lane execution routed strictly through `SafetyGate`."""

    intent: instant.Intent
    lines: list[str]
    commands: list[Command]
    match_ms: float
    target_norm: tuple[int, int] | None = None


def _matches_pending_option(text: str, options: Sequence[str]) -> bool:
    cleaned = " ".join(str(text or "").split()).strip()
    if not cleaned or not options:
        return False
    low = cleaned.casefold()
    for opt in options:
        opt_low = str(opt).casefold()
        if low == opt_low or (len(cleaned) <= 24 and opt_low in low):
            return True
    ordinal_map = {
        "1": 1,
        "一": 1,
        "第一个": 1,
        "第1个": 1,
        "选第一个": 1,
        "选第1个": 1,
        "first": 1,
        "2": 2,
        "二": 2,
        "第二个": 2,
        "第2个": 2,
        "选第二个": 2,
        "选第2个": 2,
        "second": 2,
        "3": 3,
        "三": 3,
        "第三个": 3,
        "第3个": 3,
        "选第三个": 3,
        "选第3个": 3,
        "third": 3,
        "4": 4,
        "四": 4,
        "第四个": 4,
        "第4个": 4,
        "选第四个": 4,
        "选第4个": 4,
        "fourth": 4,
    }
    stripped = low.strip("。！？,.!? ")
    idx = ordinal_map.get(stripped)
    return idx is not None and 1 <= idx <= len(options)


def match_fast_lane(
    text: str,
    *,
    mode: str,
    capture_mode: str,
    platform: str | None,
    app: str | None,
    last_scroll: tuple[float, int, int] | None,
    now: float | None = None,
    pending_ask_options: Sequence[str] = (),
    has_selection: bool = False,
    readonly: bool = False,
    allow_open: bool = True,
) -> tuple[instant.Intent | None, float]:
    """Match a deterministic high-frequency command locally in <1 ms.

    Returns `(intent, elapsed_ms)`. Returns `(None, elapsed_ms)` for anything
    ambiguous, multi-step, read-only, guide-only, selection-bound, or answering
    a pending disambiguation choice so it falls through to the cloud model.
    """
    t0 = time.perf_counter()
    cleaned = text.strip() if isinstance(text, str) else ""
    norm_phrase = cleaned.rstrip(" .!。！").strip()
    if (
        not cleaned
        or has_selection
        or mode in ("guide", "dry-run")
        or readonly
        or norm_phrase in _FAST_LANE_AMBIGUOUS_PHRASES
        or (norm_phrase in _FAST_LANE_BROWSER_PAGINATION and not instant.is_browser(app))
        or is_readonly_intent(cleaned)
        or _matches_pending_option(cleaned, pending_ask_options)
    ):
        return None, (time.perf_counter() - t0) * 1000.0

    t_now = time.monotonic() if now is None else float(now)
    intent = instant.match(
        cleaned,
        last_scroll=last_scroll,
        now=t_now,
        platform=platform,
        app=app,
    )
    if intent is None:
        return None, (time.perf_counter() - t0) * 1000.0

    if intent.kind == "open":
        if not allow_open or capture_mode != "screen":
            return None, (time.perf_counter() - t0) * 1000.0
        # Enforce fast-brain `open APP_NAME` contract: reject URLs, paths, and folders.
        target = intent.text.strip()
        if "://" in target or "/" in target or "\\" in target or target.startswith("~"):
            return None, (time.perf_counter() - t0) * 1000.0

    return intent, (time.perf_counter() - t0) * 1000.0


def plan_fast_lane(
    intent: instant.Intent,
    *,
    frame: Any,
    pointer_px: tuple[int, int] | None = None,
    match_ms: float = 0.0,
) -> FastLanePlan | None:
    """Turn a matched `Intent` into validated StarDive command lines on `frame`.

    Returns None if the intent cannot run safely on `frame` (e.g. a bare `click`
    with no verified human pointer over the shared screen), letting the caller
    fall back to the cloud model instead of clicking blindly.
    """
    width = int(getattr(frame, "width", 0) or 0)
    height = int(getattr(frame, "height", 0) or 0)
    if width <= 0 or height <= 0:
        return None
    if intent.kind == "click" and pointer_px is None:
        return None
    try:
        lines = instant.plan(intent, width, height, pointer=pointer_px)
    except instant.InstantError:
        return None

    commands: list[Command] = []
    for line in lines:
        parsed = parse_line(line, width=width, height=height)
        if not isinstance(parsed, Command):
            return None
        commands.append(parsed)

    target_norm: tuple[int, int] | None = None
    if pointer_px is not None:
        target_norm = logical_to_norm(pointer_px[0], pointer_px[1], width, height)

    return FastLanePlan(
        intent=intent,
        lines=lines,
        commands=commands,
        match_ms=match_ms,
        target_norm=target_norm,
    )
