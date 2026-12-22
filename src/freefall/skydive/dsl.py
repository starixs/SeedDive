"""Skydive-style autoregressive plain-text line DSL and incremental stream parser.

Design goals:
- Zero JSON tool-call overhead: each action is one compact plain-text line.
- Model outputs normalized 0-1000 coordinates; client converts to logical points.
- Incremental stream parser emits `begin`, `delta`, `ready`, and `cancelled`
  events so typing and screen drawing start on the first tokens instead of
  waiting for the entire response.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal

StreamEventKind = Literal["begin", "delta", "ready", "cancelled"]

VERBS = frozenset(
    {
        "click",
        "double_click",
        "right_click",
        "move",
        "drag",
        "scroll",
        "type",
        "key",
        "wait",
        "inspect",
        "ask",
        "note",
        "load_history",
        "draw_box",
        "draw_circle",
        "draw_arrow",
        "draw_line",
        "draw_label",
        "draw_ink",
        "clear",
        "done",
    }
)

# Verbs that can stream live text/ink deltas before the newline arrives.
STREAMABLE_TEXT_VERBS = frozenset({"type", "draw_label", "draw_ink", "ask", "note", "done"})

_VERB_ALIASES = {
    "dblclick": "double_click",
    "doubleclick": "double_click",
    "double-click": "double_click",
    "rclick": "right_click",
    "rightclick": "right_click",
    "right-click": "right_click",
    "press": "key",
    "hotkey": "key",
    "sleep": "wait",
    "box": "draw_box",
    "circle": "draw_circle",
    "arrow": "draw_arrow",
    "line": "draw_line",
    "label": "draw_label",
    "ink": "draw_ink",
    "say": "ask",
    # Bilingual verb fallbacks observed in Chinese VLMs (e.g. doubao-seed-2-1-lite)
    "点击": "click",
    "单击": "click",
    "双击": "double_click",
    "右击": "right_click",
    "移动": "move",
    "拖动": "drag",
    "输入": "type",
    "按键": "key",
    "等待": "wait",
    "询问": "ask",
    "完成": "done",
    "画框": "draw_box",
    "画圈": "draw_circle",
    "画箭头": "draw_arrow",
    "画线": "draw_line",
    "标注": "draw_label",
    "手绘": "draw_ink",
    "清除": "clear",
    "记录": "note",
}

_DEEPSEEK_POINT_RE = re.compile(
    r"<[|｜]{2}point[|｜]{2}>\s*\[\[\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\]\]\s*<[|｜]{2}/point[|｜]{2}>"
)
_SEED_XML_ACTION_RE = re.compile(
    r"(?:<seed:tool_call>|<function\s+name=|action=|^<)(?:[^a-zA-Z]*)(double_click|right_click|click|move|drag|type|key|wait|inspect|ask|done)\b",
    re.I,
)
_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")
_TRAILING_GRID_NOTE_RE = re.compile(r"\s+(?:on\s+0[-–]1000\s+grid\.?|in\s+normalized\s+coords\.?)$", re.I)


@dataclass(frozen=True)
class ActionCommand:
    verb: str
    args: dict[str, Any] = field(default_factory=dict)
    raw: str = ""


@dataclass(frozen=True)
class StreamActionEvent:
    kind: StreamEventKind
    action_id: int
    verb: str
    delta: str = ""
    command: ActionCommand | None = None
    reason: str = ""


def _clamp_norm(val: float) -> int:
    return max(0, min(1000, round(val)))


def _extract_nums(text: str, count: int) -> list[float] | None:
    found = _NUM_RE.findall(text)
    if len(found) < count:
        return None
    return [float(x) for x in found[:count]]


def _strip_quotes(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'", "「", "」"):
        return s[1:-1]
    return s


def parse_dsl_line(line: str) -> ActionCommand | None:
    """Parse one plain-text Skydive DSL line into a normalized ActionCommand.

    Returns None for blank lines, comments, markdown fences, or unparseable chatter.
    """
    raw = line.strip()
    if not raw or raw.startswith("#") or raw.startswith("```"):
        return None

    # Normalize native DeepSeek point tag if a model ignores the DSL verb wrapper.
    ds_match = _DEEPSEEK_POINT_RE.search(raw)
    if ds_match:
        x, y = _clamp_norm(float(ds_match.group(1))), _clamp_norm(float(ds_match.group(2)))
        return ActionCommand("click", {"x": x, "y": y}, raw=raw)

    # Normalize Seed XML wrapper leaks (e.g. `<seed:tool_call><function name="click">...<point>252 383</point>...`)
    if raw.startswith("<"):
        xml_m = _SEED_XML_ACTION_RE.search(raw)
        if xml_m:
            xverb = xml_m.group(1).lower()
            tail = raw[xml_m.end() :]
            if xverb in ("click", "double_click", "right_click", "move"):
                nums = _extract_nums(tail, 2)
                if nums is not None:
                    return ActionCommand(xverb, {"x": _clamp_norm(nums[0]), "y": _clamp_norm(nums[1])}, raw=raw)
            elif xverb == "drag":
                nums = _extract_nums(tail, 4)
                if nums is not None:
                    return ActionCommand(
                        "drag",
                        {"x1": _clamp_norm(nums[0]), "y1": _clamp_norm(nums[1]), "x2": _clamp_norm(nums[2]), "y2": _clamp_norm(nums[3])},
                        raw=raw,
                    )

    cleaned = raw.strip("`").strip()
    # Strip leading bullet or numbering like "1. click 500 500" or "- click 500 500".
    cleaned = re.sub(r"^(?:[-*•]\s+|\d+[.)]\s+)", "", cleaned)
    cleaned = _TRAILING_GRID_NOTE_RE.sub("", cleaned).strip()
    if not cleaned:
        return None

    parts = cleaned.split(None, 1)
    verb_raw = parts[0].lower().rstrip(":,")
    verb = _VERB_ALIASES.get(verb_raw, verb_raw)
    rest = parts[1].strip() if len(parts) > 1 else ""

    if verb not in VERBS:
        return None

    if verb in ("click", "double_click", "right_click", "move"):
        nums = _extract_nums(rest, 2)
        if nums is None:
            return None
        return ActionCommand(verb, {"x": _clamp_norm(nums[0]), "y": _clamp_norm(nums[1])}, raw=raw)

    if verb == "drag":
        nums = _extract_nums(rest, 4)
        if nums is None:
            return None
        return ActionCommand(
            "drag",
            {
                "x1": _clamp_norm(nums[0]),
                "y1": _clamp_norm(nums[1]),
                "x2": _clamp_norm(nums[2]),
                "y2": _clamp_norm(nums[3]),
            },
            raw=raw,
        )

    if verb == "scroll":
        nums = _extract_nums(rest, 4)
        if nums is not None:
            return ActionCommand(
                "scroll",
                {
                    "x": _clamp_norm(nums[0]),
                    "y": _clamp_norm(nums[1]),
                    "dx": round(nums[2]),
                    "dy": round(nums[3]),
                },
                raw=raw,
            )
        nums2 = _extract_nums(rest, 2)
        if nums2 is not None:
            return ActionCommand("scroll", {"x": 500, "y": 500, "dx": round(nums2[0]), "dy": round(nums2[1])}, raw=raw)
        return None

    if verb == "type":
        text = _strip_quotes(rest)
        if not text:
            return None
        return ActionCommand("type", {"text": text}, raw=raw)

    if verb == "key":
        combo = _strip_quotes(rest).rstrip(".")
        if not combo:
            return None
        return ActionCommand("key", {"combo": combo}, raw=raw)

    if verb == "wait":
        nums = _extract_nums(rest, 1)
        ms = max(0, min(10_000, round(nums[0]))) if nums is not None else 300
        return ActionCommand("wait", {"ms": ms}, raw=raw)

    if verb in ("inspect", "clear"):
        return ActionCommand(verb, {}, raw=raw)

    if verb == "load_history":
        nums = _extract_nums(rest, 1)
        if nums is None:
            return None
        return ActionCommand("load_history", {"step_id": int(nums[0])}, raw=raw)

    if verb == "draw_box":
        nums = _extract_nums(rest, 4)
        if nums is None:
            return None
        x, y, w, h = _clamp_norm(nums[0]), _clamp_norm(nums[1]), _clamp_norm(nums[2]), _clamp_norm(nums[3])
        # Some VLMs (e.g. doubao-seed-2-1-lite) emit (x1, y1, x2, y2) instead of (x, y, w, h).
        # If x + w > 1000 or y + h > 1000 while w > x and h > y, normalize from corners to size.
        if (x + w > 1000 or y + h > 1000) and w > x and h > y:
            w, h = w - x, h - y
        # Optional trailing label after the 4 numbers
        label = re.sub(r"^(?:\s*-?\d+(?:\.\d+)?[\s,]*){4}", "", rest).strip()
        return ActionCommand(
            "draw_box",
            {
                "x": x,
                "y": y,
                "w": w,
                "h": h,
                "label": _strip_quotes(label) if label else "",
            },
            raw=raw,
        )

    if verb == "draw_circle":
        nums = _extract_nums(rest, 3)
        if nums is None:
            return None
        label = re.sub(r"^(?:\s*-?\d+(?:\.\d+)?[\s,]*){3}", "", rest).strip()
        return ActionCommand(
            "draw_circle",
            {
                "x": _clamp_norm(nums[0]),
                "y": _clamp_norm(nums[1]),
                "r": max(4, min(500, round(nums[2]))),
                "label": _strip_quotes(label) if label else "",
            },
            raw=raw,
        )

    if verb in ("draw_arrow", "draw_line"):
        nums = _extract_nums(rest, 4)
        if nums is None:
            return None
        label = re.sub(r"^(?:\s*-?\d+(?:\.\d+)?[\s,]*){4}", "", rest).strip()
        args_d: dict[str, Any] = {
            "x1": _clamp_norm(nums[0]),
            "y1": _clamp_norm(nums[1]),
            "x2": _clamp_norm(nums[2]),
            "y2": _clamp_norm(nums[3]),
        }
        if verb == "draw_arrow" and label:
            args_d["label"] = _strip_quotes(label)
        return ActionCommand(verb, args_d, raw=raw)

    if verb == "draw_ink":
        found = [float(x) for x in _NUM_RE.findall(rest)]
        if len(found) < 4:
            return None
        pairs = [(_clamp_norm(found[i]), _clamp_norm(found[i + 1])) for i in range(0, len(found) - 1, 2)]
        return ActionCommand("draw_ink", {"points": pairs}, raw=raw)

    if verb == "draw_label":
        nums = _extract_nums(rest, 2)
        if nums is None:
            return None
        text = re.sub(r"^(?:\s*-?\d+(?:\.\d+)?[\s,]*){2}", "", rest).strip()
        return ActionCommand(
            "draw_label",
            {"x": _clamp_norm(nums[0]), "y": _clamp_norm(nums[1]), "text": _strip_quotes(text)},
            raw=raw,
        )

    if verb in ("ask", "note", "done"):
        return ActionCommand(verb, {"text": _strip_quotes(rest)}, raw=raw)

    return None


def parse_dsl_text(text: str) -> list[ActionCommand]:
    """Parse a multi-line DSL output block into ordered commands."""
    cmds: list[ActionCommand] = []
    for line in text.splitlines():
        cmd = parse_dsl_line(line)
        if cmd is not None:
            cmds.append(cmd)
    return cmds


class DSLStreamParser:
    """Token-level incremental parser emitting begin/delta/ready/cancelled events.

    For streamable verbs (`type`, `draw_label`, `ask`, `note`, `done`), emits
    `begin` as soon as the verb prefix is seen, then `delta` for every text
    fragment arriving before the newline, and `ready` once the line completes.
    Calling `cancel(reason)` emits `cancelled` for any in-flight line so the
    client can stop typing or erase partial screen marks immediately.
    """

    def __init__(self) -> None:
        self._buf = ""
        self._next_id = 1
        self._active_id: int | None = None
        self._active_verb: str | None = None
        self._emitted_len = 0

    def feed(self, chunk: str) -> list[StreamActionEvent]:
        events: list[StreamActionEvent] = []
        if not chunk:
            return events

        self._buf += chunk
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            events.extend(self._finish_line(line))

        # Check current incomplete line for early streaming prefix.
        events.extend(self._inspect_partial(self._buf))
        return events

    def finish(self) -> list[StreamActionEvent]:
        events: list[StreamActionEvent] = []
        if self._buf.strip():
            events.extend(self._finish_line(self._buf))
        elif self._active_id is not None:
            events.append(
                StreamActionEvent(
                    kind="cancelled",
                    action_id=self._active_id,
                    verb=self._active_verb or "",
                    reason="eof_incomplete",
                )
            )
            self._reset_active()
        self._buf = ""
        return events

    def cancel(self, reason: str = "nack") -> list[StreamActionEvent]:
        events: list[StreamActionEvent] = []
        if self._active_id is not None:
            events.append(
                StreamActionEvent(
                    kind="cancelled",
                    action_id=self._active_id,
                    verb=self._active_verb or "",
                    reason=reason,
                )
            )
        self._reset_active()
        self._buf = ""
        return events

    def _reset_active(self) -> None:
        self._active_id = None
        self._active_verb = None
        self._emitted_len = 0

    def _inspect_partial(self, partial: str) -> list[StreamActionEvent]:
        events: list[StreamActionEvent] = []
        stripped = partial.lstrip()
        if not stripped or stripped.startswith("#") or stripped.startswith("```"):
            return events

        if self._active_id is None:
            m = re.match(r"^([A-Za-z_-]+)\s+", stripped)
            if not m:
                return events
            verb = _VERB_ALIASES.get(m.group(1).lower(), m.group(1).lower())
            if verb not in STREAMABLE_TEXT_VERBS:
                return events
            self._active_id = self._next_id
            self._next_id += 1
            self._active_verb = verb
            self._emitted_len = len(m.group(0))
            events.append(StreamActionEvent(kind="begin", action_id=self._active_id, verb=verb))

        if self._active_id is not None and len(stripped) > self._emitted_len:
            delta = stripped[self._emitted_len :]
            self._emitted_len = len(stripped)
            events.append(
                StreamActionEvent(
                    kind="delta",
                    action_id=self._active_id,
                    verb=self._active_verb or "",
                    delta=delta,
                )
            )
        return events

    def _finish_line(self, line: str) -> list[StreamActionEvent]:
        events: list[StreamActionEvent] = []
        cmd = parse_dsl_line(line)
        if cmd is None:
            if self._active_id is not None:
                events.append(
                    StreamActionEvent(
                        kind="cancelled",
                        action_id=self._active_id,
                        verb=self._active_verb or "",
                        reason="parse_rejected",
                    )
                )
                self._reset_active()
            return events

        if self._active_id is not None and self._active_verb == cmd.verb:
            # Flush any trailing delta before ready.
            stripped = line.lstrip()
            if len(stripped) > self._emitted_len:
                events.append(
                    StreamActionEvent(
                        kind="delta",
                        action_id=self._active_id,
                        verb=cmd.verb,
                        delta=stripped[self._emitted_len :],
                    )
                )
            action_id = self._active_id
            self._reset_active()
        else:
            action_id = self._next_id
            self._next_id += 1
            events.append(StreamActionEvent(kind="begin", action_id=action_id, verb=cmd.verb))

        events.append(StreamActionEvent(kind="ready", action_id=action_id, verb=cmd.verb, command=cmd))
        return events
