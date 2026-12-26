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

from ..act.keys import MODIFIERS, normalize_key, parse_combo
from ..commands import _SMART, _unquote
from ..draw import Bad, _quoted
from ..draw import tokens as _draw_tokens

StreamEventKind = Literal["begin", "delta", "ready", "cancelled"]

VERBS = frozenset(
    {
        "open",
        "click",
        "double_click",
        "right_click",
        "move",
        "drag",
        "scroll",
        "type",
        "key",
        "copy",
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
        "callout",
        "draw_ink",
        "clear",
        "done",
        "confirm_allow",
        "confirm_deny",
    }
)

# Verbs that can stream live text/ink deltas before the newline arrives.
STREAMABLE_TEXT_VERBS = frozenset({"type", "draw_label", "callout", "draw_ink", "ask", "note", "done"})
OVERLAY_VERBS = frozenset(
    {"draw_box", "draw_circle", "draw_arrow", "draw_line", "draw_label", "callout", "draw_ink", "clear"}
)
CALLOUT_TONE_COLORS: dict[str, str] = {
    "info": "#2563eb",
    "warn": "#d97706",
    "error": "#dc2626",
    "ok": "#16a34a",
    "note": "#475569",
}
CALLOUT_TONE_PREFIXES: dict[str, str] = {"warn": "⚠ ", "error": "✕ ", "ok": "✓ "}

_VERB_ALIASES = {
    "dblclick": "double_click",
    "doubleclick": "double_click",
    "double-click": "double_click",
    "rclick": "right_click",
    "rightclick": "right_click",
    "right-click": "right_click",
    "press": "key",
    "hotkey": "key",
    "screenshot": "copy",
    "crop": "copy",
    "sleep": "wait",
    "box": "draw_box",
    "circle": "draw_circle",
    "arrow": "draw_arrow",
    "line": "draw_line",
    "label": "draw_label",
    "draw_callout": "callout",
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
    "截图": "copy",
    "截屏": "copy",
    "复制区域": "copy",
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
    r"<[|｜]{2}point[|｜]{2}>\s*\[\[\s*([0-9]+)\s*,\s*([0-9]+)\s*\]\]\s*<[|｜]{2}/point[|｜]{2}>"
)
_SEED_POINT_RE = re.compile(
    r'<seed:tool_call>\s*<function\s+name="(click|double_click|right_click|move|drag)">\s*'
    r'<parameter\s+name="point">\s*<point>([^<>]+)</point>\s*</parameter>\s*</function>\s*</seed:tool_call>',
    re.I,
)
_XML_POINT_RE = re.compile(r'<(click|double_click|right_click|move)\s+x="(\d+)"\s+y="(\d+)"\s*/>', re.I)
_SEPARATOR = re.compile(r"\s*,\s*|\s+")
_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")
_KEY_COMBO_RE = re.compile(r"(?:\+|[^\s+]+(?:\s*\+\s*(?:\+|[^\s+]+))*)")
_OPTION_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
_TRAILING_GRID_NOTE_RE = re.compile(r"\s+(?:on\s+0[-–]1000\s+grid\.?|in\s+normalized\s+coords\.?)$", re.I)
_UNSUPPORTED_OVERLAY_FLAGS = frozenset({"keep", "straight"})
_TYPE_INSTRUCTION_TAIL = re.compile(
    r"^(?:(?:in|into|inside|on|onto|to|at|then|and|followed\s+by)\b|到|至|在|再按|然后|并且?)",
    re.I,
)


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


def _coordinates(fields: list[str], count: int) -> list[int] | None:
    if len(fields) != count or not all(re.fullmatch(r"[0-9]{1,4}", field) for field in fields):
        return None
    values = [int(field) for field in fields]
    return values if max(values) <= 1000 else None


def _parse_single_quoted(rest: str) -> str | None:
    q = rest.translate(_SMART).strip()
    toks = _draw_tokens(q)
    return _unquote(toks[0]) if not isinstance(toks, Bad) and len(toks) == 1 and _quoted(toks[0]) else None


def _strip_quotes(s: str) -> str:
    q = s.translate(_SMART).strip()
    return _unquote(q) if _quoted(q) else s.strip()


def parse_ask_payload(raw_text: str) -> tuple[str, list[str]]:
    """Split an optional pipe-delimited choice list from an `ask` question.

    Format: `Question text | Option A | Option B` (2-4 concise options).
    Falls back cleanly to plain question text with empty options when fewer
    than 2 distinct options are present.
    """
    cleaned = (raw_text or "").strip()
    if not cleaned:
        return "", []
    if "|" not in cleaned and "｜" not in cleaned:
        return cleaned, []
    parts = [p.strip() for p in re.split(r"[|｜]", cleaned)]
    question = parts[0]
    seen: set[str] = set()
    options: list[str] = []
    for item in parts[1:]:
        opt = _strip_quotes(item).strip()[:64]
        key = opt.casefold()
        if opt and key not in seen:
            seen.add(key)
            options.append(opt)
            if len(options) >= 4:
                break
    if not question or len(options) < 2:
        return cleaned, []
    return question, options


def resolve_overlay_color(cmd: ActionCommand) -> str | None:
    """Return wire #rrggbb color for a tone-tagged overlay or callout, else None."""
    if tone := cmd.args.get("tone"):
        return CALLOUT_TONE_COLORS.get(str(tone))
    return CALLOUT_TONE_COLORS["info"] if cmd.verb == "callout" else None


def format_callout_text(cmd: ActionCommand) -> str:
    """Attach a lightweight semantic marker for non-default callout tones."""
    text = str(cmd.args.get("text", ""))
    if cmd.verb != "callout":
        return text
    prefix = CALLOUT_TONE_PREFIXES.get(str(cmd.args.get("tone", "")), "")
    return f"{prefix}{text}" if prefix and not text.startswith(prefix.strip()) else text


def _parse_tone(tok: str) -> str | None:
    key, eq, val = tok.partition("=")
    return val.lower() if eq and key.lower() == "tone" and val.lower() in CALLOUT_TONE_COLORS else None


def _is_apostrophe(s: str, i: int, active: str | None) -> bool:
    prev = s[i - 1] if i > 0 else ""
    nxt = s[i + 1] if i + 1 < len(s) else ""
    if prev.isascii() and prev.isalnum() and nxt.isascii() and nxt.isalnum():
        return True
    return (
        active is None and prev.isascii() and prev.lower() == "s" and (not nxt or nxt.isspace() or nxt in ",.;:!?)]}")
    )


def _scan_quotes(line: str, active: str | None = None, *, type_payload: bool = False) -> tuple[str | None, int | None]:
    """Return the open quote and the end of the first complete quoted span."""
    s = line.translate(_SMART)
    literal_type = type_payload and s[:1] not in "\"'"
    first_end = None
    i = 0
    while i < len(s):
        ch = s[i]
        if active is not None:
            if ch == "\\":
                i += 2
                continue
            if ch == active and not (ch == "'" and _is_apostrophe(s, i, active)):
                if first_end is None:
                    first_end = i + 1
                active = None
        elif ch == '"' or (ch == "'" and not _is_apostrophe(s, i, active)):
            # In plain type text, apostrophes and inch marks are not opening
            # quotes. Once a quote is open the ordinary closing rules still apply.
            if (
                not literal_type
                or not i
                or not ((line[i] in "'’" and s[i - 1].isalnum()) or (line[i] in '"”' and s[i - 1].isdigit()))
            ):
                active = ch
        i += 1
    return active, first_end


def _scan_quote_state(line: str, active: str | None = None) -> str | None:
    return _scan_quotes(line, active)[0]


def _parse_overlay_tail(
    tail: str, *, require_text: bool, allow_unclosed: bool = False
) -> tuple[str | None, str] | None:
    s = tail.translate(_SMART).strip()
    tone: str | None = None

    while s and s[0] not in "\"'":
        parts = s.split(None, 1)
        tok, rem = parts[0], parts[1].strip() if len(parts) > 1 else ""
        if allow_unclosed and not rem and not tail.endswith((" ", "\t")):
            if tok.startswith("@") or "=" in tok or _OPTION_KEY_RE.fullmatch(tok):
                return None
        if "=" in tok:
            if (parsed_tone := _parse_tone(tok)) is None or tone is not None:
                return None
            tone, s = parsed_tone, rem
            continue
        if tok.startswith("@") or (
            tok.lower() in _UNSUPPORTED_OVERLAY_FLAGS and (not rem or rem[0] in "\"'" or "=" in rem.split(None, 1)[0])
        ):
            return None
        break

    if not s:
        return None if require_text else (tone, "")

    if s[0] in "\"'":
        toks = _draw_tokens(s)
        if isinstance(toks, Bad):
            if not allow_unclosed:
                return None
            body = s[:-1] if (len(s) - len(s.rstrip("\\"))) % 2 == 1 else s
            toks = _draw_tokens(body + s[0])
        if isinstance(toks, Bad) or not toks or not _quoted(toks[0]):
            return None
        for extra in toks[1:]:
            if (parsed_tone := _parse_tone(extra)) is None or tone is not None:
                return None
            tone = parsed_tone
        text = _unquote(toks[0])
    else:
        text = s

    if any(not (c.isprintable() or c in "\n\t") for c in text) or (require_text and not text.strip()):
        return None
    return tone, text


def _parse_overlay_command(verb: str, rest: str, raw: str, *, allow_unclosed: bool = False) -> ActionCommand | None:
    count = {"draw_box": 4, "draw_arrow": 4, "draw_circle": 3, "draw_label": 2, "callout": 2}[verb]
    fields = _SEPARATOR.split(rest, maxsplit=count)
    nums = _coordinates(fields[:count], count)
    if nums is None:
        return None
    tail = fields[count] if len(fields) > count else ""
    parsed = _parse_overlay_tail(tail, require_text=verb in ("draw_label", "callout"), allow_unclosed=allow_unclosed)
    if parsed is None:
        return None
    tone, text = parsed
    opt = {"tone": tone} if tone is not None else {}

    if verb == "callout":
        return ActionCommand(verb, {"x": nums[0], "y": nums[1], "tone": tone or "info", "text": text}, raw=raw)
    if verb == "draw_label":
        return ActionCommand(verb, {"x": nums[0], "y": nums[1], "text": text, **opt}, raw=raw)
    if verb == "draw_circle":
        return ActionCommand(
            verb, {"x": nums[0], "y": nums[1], "r": max(4, min(500, nums[2])), "label": text, **opt}, raw=raw
        )
    if verb == "draw_arrow":
        args: dict[str, Any] = dict(zip(("x1", "y1", "x2", "y2"), nums, strict=True))
        if text:
            args["label"] = text
        args.update(opt)
        return ActionCommand(verb, args, raw=raw)

    x, y, w, h = nums
    # Some VLMs (e.g. doubao-seed-2-1-lite) emit (x1, y1, x2, y2) instead of (x, y, w, h).
    # If x + w > 1000 or y + h > 1000 while w > x and h > y, normalize from corners to size.
    if (x + w > 1000 or y + h > 1000) and w > x and h > y:
        w, h = w - x, h - y
    return ActionCommand(verb, {"x": x, "y": y, "w": w, "h": h, "label": text, **opt}, raw=raw)


def parse_dsl_preview(line: str) -> ActionCommand | None:
    """Parse an in-flight streamable overlay line (allowing an unclosed quote)."""
    raw = line.strip()
    if not raw or "\n" in raw or "\r" in raw or raw.startswith(("#", "```")):
        return None
    verb, rest, _ = _command_parts(raw)
    if verb in ("callout", "draw_label"):
        return _parse_overlay_command(verb, rest, raw, allow_unclosed=True)
    return parse_dsl_line(line)


def _command_parts(raw: str) -> tuple[str, str, str]:
    cleaned = raw.strip("`").strip()
    # Strip leading bullet or numbering like "1. click 500 500" or "- click 500 500".
    cleaned = re.sub(r"^(?:[-*•]\s+|\d+[.)]\s+)", "", cleaned)
    cleaned = _TRAILING_GRID_NOTE_RE.sub("", cleaned).strip()
    if not cleaned:
        return "", "", ""

    parts = cleaned.split(None, 1)
    verb_word = parts[0].rstrip(":,")
    verb = _VERB_ALIASES.get(verb_word.lower(), verb_word.lower())
    rest = parts[1].strip() if len(parts) > 1 else ""
    return verb, rest, verb_word


def plain_reply(text: str) -> str:
    """Accept a text-only reply, never a fragment of an action or tool call."""
    for line in text.splitlines():
        raw = line.strip()
        if raw.startswith(("#", "```", "<", "{")) or _command_parts(raw)[0] in VERBS:
            return ""
    return text.strip()


def parse_dsl_line(line: str) -> ActionCommand | None:
    """Parse one plain-text Skydive DSL line into a normalized ActionCommand.

    Returns None for blank lines, comments, markdown fences, or unparseable chatter.
    """
    raw = line.strip()
    if not raw or "\n" in raw or "\r" in raw or raw.startswith(("#", "```")):
        return None

    # Normalize only complete model wrappers, then validate like ordinary DSL.
    verb_word = ""
    if point := _DEEPSEEK_POINT_RE.fullmatch(raw):
        verb, rest = "click", " ".join(point.groups())
    elif seed := _SEED_POINT_RE.fullmatch(raw):
        verb, rest = seed[1].lower(), seed[2].strip()
    elif xml := _XML_POINT_RE.fullmatch(raw):
        verb, rest = xml[1].lower(), f"{xml[2]} {xml[3]}"
    else:
        verb, rest, verb_word = _command_parts(raw)
    if verb not in VERBS:
        return None

    if verb in ("click", "double_click", "right_click", "move", "drag", "draw_line"):
        keys = ("x1", "y1", "x2", "y2") if verb in ("drag", "draw_line") else ("x", "y")
        nums = _coordinates(_SEPARATOR.split(rest), len(keys))
        if nums is None:
            return None
        return ActionCommand(verb, dict(zip(keys, nums, strict=True)), raw=raw)

    if verb == "scroll":
        fields = _SEPARATOR.split(rest)
        if len(fields) == 2:
            fields = ["500", "500", *fields]
        coords = _coordinates(fields[:-2], 2)
        if coords is None or not all(re.fullmatch(r"[+-]?[0-9]+", delta) for delta in fields[-2:]):
            return None
        try:
            dx, dy = map(int, fields[-2:])
        except ValueError:
            return None
        return ActionCommand(verb, {"x": coords[0], "y": coords[1], "dx": dx, "dy": dy}, raw=raw)

    if verb == "open":
        # Mac OpenTarget.resolve checks these home folders before installed apps.
        # Allow lowercase `open` even after list/backtick stripping (`1. open Foo`, `` `open Foo` ``)
        # or quoted `Open "Foo"`, while rejecting unquoted capitalized prose ("Open the window").
        if verb_word.lower() != "open" or (verb_word[:1].isupper() and rest[:1].translate(_SMART) not in "\"'"):
            return None
        name = ((_parse_single_quoted(rest) or "") if rest[:1].translate(_SMART) in "\"'" else rest).strip()
        # Tolerate a bare Windows `.exe` suffix (`open chrome.exe` -> `chrome`) without admitting
        # paths, URLs, or other extensions like `.org` / `.sh`.
        if name.lower().endswith(".exe") and len(name) > 4:
            name = name[:-4].strip()
        if not re.fullmatch(r"[^\W_][\w +()-]{0,199}", name) or " ".join(name.split()).casefold() in {
            "home",
            "home folder",
            "desktop",
            "documents",
            "downloads",
            "pictures",
            "music",
            "movies",
            "public",
            "applications",
        }:
            return None
        return ActionCommand(verb, {"text": name}, raw=raw)

    if verb == "copy":
        nums = _coordinates(_SEPARATOR.split(rest), 4)
        if nums is None:
            return None
        x, y, w, h = nums
        if (x + w > 1000 or y + h > 1000) and w > x and h > y:
            w, h = w - x, h - y
        if w <= 0 or h <= 0:
            return None
        return ActionCommand("copy", {"x": x, "y": y, "w": w, "h": h}, raw=raw)

    if verb == "type":
        if rest[:1].translate(_SMART) in "\"'":
            parsed_q = _parse_single_quoted(rest)
            if parsed_q is not None:
                text = parsed_q
            else:
                # Lowercase type accepts literal leading quotes and apostrophes.
                # A quoted payload followed by instructions about its target
                # is ambiguous: never type the instructions into the field.
                active, end = _scan_quotes(rest)
                if verb_word[:1].isupper() or active is not None or end is None:
                    return None
                if _TYPE_INSTRUCTION_TAIL.match(rest[end:].lstrip(" \t,，;；")):
                    return None
                text = rest
        elif _scan_quotes(rest, type_payload=True)[0] is not None:
            return None
        else:
            text = "" if verb_word[:1].isupper() else rest
        return ActionCommand("type", {"text": text}, raw=raw) if text else None

    if verb == "key":
        if rest[:1].translate(_SMART) in "\"'":
            combo = _parse_single_quoted(rest)
        else:
            raw_combo = rest.rstrip(".")
            if " " in raw_combo and "+" not in raw_combo:
                toks = raw_combo.split()
                if 2 <= len(toks) <= 4 and all(normalize_key(t) in MODIFIERS for t in toks[:-1]):
                    raw_combo = "+".join(toks)
            if verb_word[:1].isupper():
                combo = raw_combo if parse_combo(raw_combo) is not None else ""
            else:
                combo = raw_combo
        return ActionCommand("key", {"combo": combo}, raw=raw) if combo and _KEY_COMBO_RE.fullmatch(combo) else None

    if verb == "wait":
        nums = _NUM_RE.search(rest)
        ms = max(0, min(10_000, round(float(nums[0])))) if nums is not None else 300
        return ActionCommand("wait", {"ms": ms}, raw=raw)

    if verb in ("clear", "confirm_allow", "confirm_deny"):
        return ActionCommand(verb, {}, raw=raw) if not rest else None

    if verb == "inspect":
        if not rest:
            return ActionCommand("inspect", {}, raw=raw)
        fields = _SEPARATOR.split(rest)
        if len(fields) == 2 and (coords := _coordinates(fields, 2)) is not None:
            return ActionCommand("inspect", {"x": coords[0], "y": coords[1]}, raw=raw)
        return None

    if verb == "load_history":
        nums = _NUM_RE.search(rest)
        if nums is None:
            return None
        return ActionCommand("load_history", {"step_id": int(float(nums[0]))}, raw=raw)

    if verb == "draw_ink":
        fields = _SEPARATOR.split(rest)
        if len(fields) < 4 or len(fields) % 2:
            return None
        nums = _coordinates(fields, len(fields))
        if nums is None:
            return None
        return ActionCommand(verb, {"points": list(zip(nums[::2], nums[1::2], strict=True))}, raw=raw)

    if verb in ("draw_box", "draw_arrow", "draw_circle", "draw_label", "callout"):
        return _parse_overlay_command(verb, rest, raw)

    if verb == "ask":
        if rest[:1].translate(_SMART) in "\"'" and _scan_quote_state(rest) is not None:
            return None
        question, options = parse_ask_payload(_strip_quotes(rest))
        args: dict[str, Any] = {"text": question}
        if options:
            args["options"] = options
        return ActionCommand("ask", args, raw=raw)

    if verb in ("note", "done"):
        if rest[:1].translate(_SMART) in "\"'" and _scan_quote_state(rest) is not None:
            return None
        return ActionCommand(verb, {"text": _strip_quotes(rest)}, raw=raw)

    return None


def parse_dsl_text(text: str) -> list[ActionCommand]:
    """Parse a multi-line DSL output block into ordered commands."""
    parser = DSLStreamParser()
    events = parser.feed(text) + parser.finish()
    return [ev.command for ev in events if ev.kind == "ready" and ev.command is not None]


class DSLStreamParser:
    """Token-level incremental parser emitting begin/delta/ready/cancelled events.

    For streamable verbs (`type`, `draw_label`, `callout`, `draw_ink`, `ask`,
    `note`, `done`), emits `begin` as soon as the verb prefix is seen, then
    `delta` for every fragment arriving before the newline, and `ready` once
    the line completes. Calling `cancel(reason)` emits `cancelled` for any
    in-flight line so the client can stop typing or erase partial screen marks.
    """

    def __init__(self) -> None:
        self._buf = ""
        self._next_id = 1
        self._active_id: int | None = None
        self._active_verb: str | None = None
        self._emitted_len = 0
        self._unclosed_quote: str | None = None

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
        self._unclosed_quote = None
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
        self._unclosed_quote = None
        return events

    def _reset_active(self) -> None:
        self._active_id = None
        self._active_verb = None
        self._emitted_len = 0

    def _inspect_partial(self, partial: str) -> list[StreamActionEvent]:
        events: list[StreamActionEvent] = []
        if self._unclosed_quote is not None:
            return events
        stripped = partial.lstrip()
        if not stripped or stripped.startswith("#") or stripped.startswith("```"):
            return events

        if self._active_id is None:
            m = re.match(r"^([A-Za-z_\u4e00-\u9fff-]+)\s+", stripped)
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
        if self._unclosed_quote is not None:
            self._unclosed_quote = _scan_quote_state(line, self._unclosed_quote)
            return events

        cmd = parse_dsl_line(line)
        if cmd is None:
            raw = line.strip()
            verb, rest, _ = _command_parts(raw)
            if raw and not raw.startswith(("#", "```")):
                self._unclosed_quote = (
                    _scan_quotes(rest, type_payload=True)[0] if verb == "type" else _scan_quote_state(raw)
                )
            if verb == "open":
                events.append(StreamActionEvent("cancelled", self._next_id, "open", reason="invalid_app_name"))
                self._next_id += 1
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
