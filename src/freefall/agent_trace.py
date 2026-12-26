"""Content-free, strictly allowlisted Agent invocation traces for diagnostic reports.

Lines formatted here go to the brain's stderr (macOS ``brain.log``, Windows
``desktop-service.log``) and are surfaced when a user copies a diagnostic report.
They MUST NEVER carry API keys, user speech/prompts, typed text, window or file
names, URLs, paths, screen pixels/text, or free-form model replies.
"""

from __future__ import annotations

import re
import sys
from datetime import datetime, timezone
from typing import Callable, Iterable, Sequence

from freefall.modes import VALID_MODES
from freefall.redact import batch_redactor, redact

PREFIX = "agent.trace"
MAX_LINE_LEN = 400
DEFAULT_LOG_LIMIT = 300
DEFAULT_LINE_LIMIT = 400

AGENTS = frozenset({"skydive", "planner", "seed"})
EVENTS = frozenset({"session_start", "step", "tool", "turn_end", "session_end", "speaker_rejected"})
SPEAKER_REASONS = frozenset(
    {
        "too_short",
        "mismatch",
        "insufficient_speech",
        "model_error",
        "profile_revoked",
        "invalid_embedding",
        "borderline_deferred",
        "local_stop",
        "cancelled",
        "buffer_limit",
        "invalid_pcm",
        "other",
    }
)
INPUT_KINDS = frozenset({"voice", "text", "wake", "routine", "other"})
MODES = VALID_MODES | {"other"}
CAPTURES = frozenset({"screen", "app", "other"})
TIERS = frozenset({"cruise", "inspect", "recalled", "other"})
INSPECT_SOURCES = frozenset({"none", "model", "wait_loop", "scroll_loop", "click_loop", "prev_turn", "other"})
HIRES_STATUSES = frozenset({"none", "ok", "same_res", "timeout", "no_cap", "blocked", "cancelled", "other"})
CONTROLS = frozenset(
    {"continue", "observe", "inspect", "recall", "done", "asked", "failed", "blocked", "cancelled", "other"}
)
EFFECTS = frozenset({"observed", "unknown", "not_checked"})
OUTCOMES = frozenset(
    {
        "done",
        "asked",
        "failed",
        "cancelled",
        "blocked",
        "max_steps",
        "max_turns",
        "error",
        "incomplete",
        "stopped",
        "stuck",
        "timeout",
        "unverified",
        "ok",
        "other",
    }
)
TOOLS = frozenset({"cua_run_code", "act", "draw", "task", "inspect", "find", "say", "check", "submit_task", "other"})
CAPS = frozenset({"frame_inspect", "tile_grid", "ax", "direct", "jev", "none"})
VERBS = frozenset(
    {
        "click",
        "double",
        "double_click",
        "right_click",
        "move",
        "drag",
        "scroll",
        "type",
        "key",
        "press",
        "open",
        "wait",
        "inspect",
        "ask",
        "note",
        "task",
        "say",
        "load_history",
        "draw_box",
        "draw_circle",
        "draw_arrow",
        "draw_line",
        "draw_label",
        "draw_ink",
        "highlight",
        "copy",
        "clear",
        "done",
        "none",
        "other",
    }
)
RECEIPTS = frozenset(
    {
        "ok",
        "dispatched",
        "dispatched_no_visual_change",
        "verified",
        "waited",
        "scheduled_inspect",
        "recalled",
        "history_unavailable",
        "note_saved",
        "done",
        "asked",
        "answer",
        "no_command",
        "no_command_retry",
        "loop_blocked_same_zone",
        "skipped_roi_mutated",
        "skipped_stale_context",
        "stale_target",
        "stale_view",
        "not_dispatched",
        "no_ack",
        "effect_unknown",
        "local_ax_guard_confirm",
        "local_ax_guard_cancelled",
        "local_ax_guard_timeout",
        "confirm_target_changed",
        "rejected",
        "blocked_readonly",
        "open_not_found",
        "open_unavailable",
        "open_needs_location",
        "draw_failed",
        "frame_held",
        "no_frame",
        "cancelled",
        "authority_blocked",
        "denied",
        "error",
        "none",
        "other",
    }
)
ERROR_CODES = frozenset(
    {
        "realtime_timeout",
        "response_cancelled",
        "response_incomplete",
        "response_failed",
        "provider_error",
        "frame_held",
        "no_frame",
        "cancelled",
        "stale_target",
        "stale_view",
        "not_dispatched",
        "no_ack",
        "effect_unknown",
        "local_ax_guard_confirm",
        "local_ax_guard_cancelled",
        "local_ax_guard_timeout",
        "confirm_target_changed",
        "loop_blocked_same_zone",
        "skipped_roi_mutated",
        "open_not_found",
        "open_unavailable",
        "open_needs_location",
        "draw_failed",
        "authority_blocked",
        "start_failed",
        "scope_changed",
        "sharing_disabled",
        "window_lost",
        "app_not_in_front",
        "off_target_app",
        "off_target_window",
        "post_permission_denied",
        "timeout",
        "stuck",
        "stopped",
        "unverified",
        "other",
    }
)

_KEY_ORDER: tuple[str, ...] = (
    "ts",
    "agent",
    "sid",
    "task",
    "turn",
    "step",
    "idx",
    "ev",
    "in",
    "mode",
    "capture",
    "caps",
    "model",
    "tier",
    "inspect_src",
    "hires",
    "src",
    "sent",
    "tiles",
    "roi",
    "downgraded",
    "wire_b",
    "zooms",
    "tool",
    "verbs",
    "ctrl",
    "rcpt",
    "err",
    "code",
    "voiced_ms",
    "speaker_reason",
    "speaker_similarity",
    "effect",
    "outcome",
    "steps",
    "turns",
    "cruise",
    "inspect",
    "model_inspect",
    "auto_inspect",
    "hires_ok",
    "hires_miss",
    "cmds",
    "roi_blk",
    "barge",
    "ws_roll",
    "compactions",
    "ttft_ms",
    "dur_ms",
    "in_tok",
    "out_tok",
    "img_tok",
    "cache_tok",
    "jpeg_q",
    "jpeg_sub",
)
ALLOWED_KEYS = frozenset(_KEY_ORDER)

_INT_KEYS = frozenset(
    {
        "turn",
        "step",
        "idx",
        "tiles",
        "zooms",
        "steps",
        "turns",
        "cruise",
        "inspect",
        "model_inspect",
        "auto_inspect",
        "hires_ok",
        "hires_miss",
        "cmds",
        "roi_blk",
        "barge",
        "ws_roll",
        "compactions",
        "ttft_ms",
        "dur_ms",
        "in_tok",
        "out_tok",
        "img_tok",
        "cache_tok",
        "wire_b",
        "jpeg_q",
        "jpeg_sub",
        "downgraded",
        "roi",
        "code",
        "voiced_ms",
    }
)
_ENUM_KEYS: dict[str, frozenset[str]] = {
    "agent": AGENTS,
    "ev": EVENTS,
    "in": INPUT_KINDS,
    "mode": MODES,
    "capture": CAPTURES,
    "tier": TIERS,
    "inspect_src": INSPECT_SOURCES,
    "hires": HIRES_STATUSES,
    "ctrl": CONTROLS,
    "effect": EFFECTS,
    "outcome": OUTCOMES,
    "tool": TOOLS,
    "speaker_reason": SPEAKER_REASONS,
}

_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
_SID_RE = re.compile(r"^[0-9a-f]{4,16}$")
_TASK_RE = re.compile(r"^[A-Za-z0-9_-]{1,24}$")
_DIM_RE = re.compile(r"^[1-9]\d{0,4}x[1-9]\d{0,4}$")
_SIM_RE = re.compile(r"^-?(?:0(?:\.\d{1,3})?|1(?:\.0{1,3})?)$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/+-]{0,63}$")
_EXC_NAME_RE = re.compile(r"^[A-Z][A-Za-z0-9]{1,39}(?:Error|Exception|Warning|Timeout|Cancelled)$")
_SAFE_TOKEN_VAL_RE = re.compile(r"^[A-Za-z0-9_.:/+,-]{1,80}$")
_SECRET_VALUE_RE = re.compile(r"(?i)(?:^sk-[a-z0-9_-]{8,}|bearer|api[_-]?key|token|secret|password)")
_TASK_LINE_RE = re.compile(r"^task (\S+) (\w+)(?:: (.*))?$")
_EXC_LINE_RE = re.compile(r"^[A-Za-z_][\w.]*(Error|Exception|Warning|Exit|Interrupt)\b")
_RUN_LOG_WARN_PREFIXES = (
    "run log stopped: cannot write ",
    "run log may be incomplete: cannot close ",
)
_LOG_ALLOW_PREFIXES = (
    "brain listening",
    "stardive ",
    "freefall ",
    "provider ",
    "push to talk:",
    "refused ",
    "Could not ",
    "WARNING",
    "ERROR",
    "error:",
    "warning:",
)
_DOUBLE_QUOTE_RE = re.compile(r'"(?:[^"\\]|\\.?)*(?:"|$)')
_CN_QUOTE_RE = re.compile(r"“[^”]*(?:”|$)")
_SINGLE_QUOTE_RE = re.compile(r"(^|[\s(\[=:])'(?:[^'\\]|\\.?)*(?:'|$)")
_GENERIC_SECRET_RE = re.compile(
    r"(?i)\b(?:sk-[a-z0-9_-]{12,}|bearer\s+[\w./+=-]{8,}|(?:api[_-]?key|access_token)\s*[:=]\s*[\w./+=-]{8,})"
)

_RECEIPT_ALIASES: dict[str, str] = {
    "dispatched_check_new_frame": "dispatched",
    "field_value_verified": "verified",
    "clipboard_copied": "verified",
    "note_in_session": "note_saved",
    "note_duplicate": "note_saved",
}


def utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def format_dim(width: object, height: object) -> str | None:
    if isinstance(width, bool) or isinstance(height, bool):
        return None
    if isinstance(width, (int, float)) and isinstance(height, (int, float)):
        w, h = int(width), int(height)
        if 1 <= w <= 32768 and 1 <= h <= 32768:
            return f"{w}x{h}"
    return None


def normalize_model(raw: object) -> str:
    if not isinstance(raw, str):
        return "other"
    s = raw.strip()
    if (
        not s
        or "://" in s
        or ".." in s
        or "@" in s
        or "\\" in s
        or s.startswith(("/", "~"))
        or not _MODEL_RE.fullmatch(s)
        or _SECRET_VALUE_RE.search(s)
    ):
        return "other"
    return s


def normalize_verb(raw: object) -> str:
    if not isinstance(raw, str):
        return "other"
    v = raw.strip().lower()
    return v if v in VERBS else "other"


def normalize_receipt(raw: object) -> str:
    if not isinstance(raw, str):
        return "other"
    s = raw.strip()
    if not s:
        return "none"
    if "->" in s:
        _, _, s = s.partition("->")
        s = s.strip()
    if "(" in s:
        s = s.partition("(")[0].strip()
    if s.startswith("error:"):
        return "error"
    s = _RECEIPT_ALIASES.get(s, s)
    return s if s in RECEIPTS else "other"


def normalize_error(raw: object) -> str:
    if not isinstance(raw, str):
        return "other"
    s = raw.strip()
    if not s:
        return "other"
    head = s.partition(":")[0].partition("(")[0].strip()
    if head in ERROR_CODES:
        return head
    if _EXC_NAME_RE.fullmatch(head):
        return head
    return "other"


def _normalize_list(raw: object, allow: frozenset[str], normalizer, *, max_items: int = 8) -> str:
    if isinstance(raw, str):
        items: list[object] = [part for part in raw.split(",") if part.strip()]
    elif isinstance(raw, Iterable):
        items = list(raw)
    else:
        items = []
    out: list[str] = []
    for item in items[:max_items]:
        norm = normalizer(item)
        if norm in allow:
            out.append(norm)
    return ",".join(out) if out else "none"


def _sanitize_field(key: str, value: object) -> str | None:
    if value is None or key not in ALLOWED_KEYS:
        return None
    if key == "ts":
        if isinstance(value, str) and _TS_RE.fullmatch(value.strip()):
            return value.strip()
        return utc_stamp()
    if key == "sid":
        s = str(value).strip().lower()
        return s if _SID_RE.fullmatch(s) else None
    if key == "task":
        s = str(value).strip()
        return s if _TASK_RE.fullmatch(s) else "other"
    if key in _ENUM_KEYS:
        s = str(value).strip().lower() if isinstance(value, str) else ""
        allow = _ENUM_KEYS[key]
        return s if s in allow else ("other" if "other" in allow else None)
    if key in _INT_KEYS:
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            n = int(round(value))
            return str(max(0, min(n, 999_999_999)))
        return None
    if key in ("src", "sent"):
        if isinstance(value, tuple) and len(value) == 2:
            return format_dim(value[0], value[1])
        if isinstance(value, str) and _DIM_RE.fullmatch(value.strip()):
            return value.strip()
        return None
    if key == "model":
        return normalize_model(value)
    if key == "verbs":
        return _normalize_list(value, VERBS, normalize_verb, max_items=8)
    if key == "rcpt":
        return _normalize_list(value, RECEIPTS, normalize_receipt, max_items=6)
    if key == "caps":
        return _normalize_list(value, CAPS, lambda x: str(x).strip().lower(), max_items=6)
    if key == "err":
        return normalize_error(value)
    if key == "speaker_similarity":
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            clamped = max(-1.0, min(1.0, float(value)))
            return f"{clamped:.3f}"
        if isinstance(value, str) and _SIM_RE.fullmatch(value.strip()):
            return value.strip()
        return None
    return None


def format_agent_trace(**fields: object) -> str:
    """Build one strictly allowlisted, single-line ``agent.trace ...`` record."""
    if "ts" not in fields or not fields["ts"]:
        fields["ts"] = utc_stamp()
    parts: list[str] = [PREFIX]
    total_len = len(PREFIX)
    for key in _KEY_ORDER:
        if key not in fields:
            continue
        val = _sanitize_field(key, fields[key])
        if val is None:
            continue
        token = f"{key}={val}"
        if total_len + 1 + len(token) > MAX_LINE_LEN:
            continue
        parts.append(token)
        total_len += 1 + len(token)
    return " ".join(parts)


def emit_agent_trace(sink=None, **fields: object) -> str:
    """Format and write one sanitized ``agent.trace`` line to ``sink`` (default stderr)."""
    line = format_agent_trace(**fields)
    if sink is None:
        print(line, file=sys.stderr, flush=True)
    else:
        sink(line)
    return line


def sanitize_agent_trace_line(line: str) -> str | None:
    """Validate an ``agent.trace`` line from an untrusted log file.

    Rejects any line containing unknown keys, malformed/quoted values, URLs,
    paths, emails, or credential-like patterns.
    """
    if not line.startswith(PREFIX + " "):
        return None
    tokens = line.split(" ")
    if len(tokens) < 3 or tokens[0] != PREFIX:
        return None
    seen_keys: set[str] = set()
    clean_tokens: list[str] = [PREFIX]
    for tok in tokens[1:]:
        if "=" not in tok:
            return None
        key, _, val = tok.partition("=")
        if key not in ALLOWED_KEYS or key in seen_keys:
            return None
        if (
            not val
            or not _SAFE_TOKEN_VAL_RE.fullmatch(val)
            or "://" in val
            or ".." in val
            or "@" in val
            or "\\" in val
            or val.startswith(("/", "~"))
            or _SECRET_VALUE_RE.search(val)
        ):
            return None
        # Re-validate structured field types so tampered log lines cannot smuggle prose.
        if key in _ENUM_KEYS and val not in _ENUM_KEYS[key]:
            return None
        if key in _INT_KEYS and not val.isdigit():
            return None
        if key in ("src", "sent") and not _DIM_RE.fullmatch(val):
            return None
        if key == "ts" and not _TS_RE.fullmatch(val):
            return None
        if key == "sid" and not _SID_RE.fullmatch(val):
            return None
        if key == "task" and not _TASK_RE.fullmatch(val):
            return None
        if key == "verbs" and not all(v in VERBS for v in val.split(",")):
            return None
        if key == "rcpt" and not all(r in RECEIPTS for r in val.split(",")):
            return None
        if key == "caps" and not all(c in CAPS for c in val.split(",")):
            return None
        if key == "err" and val not in ERROR_CODES and not _EXC_NAME_RE.fullmatch(val):
            return None
        if key == "speaker_similarity" and not _SIM_RE.fullmatch(val):
            return None
        seen_keys.add(key)
        clean_tokens.append(f"{key}={val}")
    if "agent" not in seen_keys or "ev" not in seen_keys:
        return None
    return " ".join(clean_tokens)


def _scrub_diagnostic_line(
    line: str,
    *,
    secrets: Sequence[str] = (),
    home: str = "",
    line_limit: int = DEFAULT_LINE_LIMIT,
    redactor: Callable[[str], str] | None = None,
) -> str:
    t = line
    for secret in secrets:
        if secret and len(secret) >= 4:
            t = t.replace(secret, "[redacted]")
    t = (redactor or redact)(t)
    t = _GENERIC_SECRET_RE.sub("[redacted]", t)
    if home and home not in ("/", "\\"):
        t = t.replace(home, "~")
    if not t.lstrip().startswith('File "'):
        t = _DOUBLE_QUOTE_RE.sub('"…"', t)
        t = _CN_QUOTE_RE.sub("“…”", t)
        t = _SINGLE_QUOTE_RE.sub(r"\1'…'", t)
    if len(t) > line_limit:
        return t[: line_limit - 1] + "…"
    return t


def _allowed_diagnostic_line(line: str) -> str | None:
    trace = sanitize_agent_trace_line(line)
    if trace is not None:
        return trace
    m = _TASK_LINE_RE.match(line)
    if m:
        head = f"task {m.group(1)} {m.group(2)}"
        if m.group(2) == "done" or not m.group(3):
            return head
        first = m.group(3).partition(": ")[0].strip()
        return f"{head}: {first}" if first else head
    if line.startswith(_LOG_ALLOW_PREFIXES):
        return line
    if _EXC_LINE_RE.match(line):
        return line
    return None


def _is_run_log_warning(line: str, *, in_traceback: bool) -> bool:
    for idx, part in enumerate(line.split("\r")):
        msg = part.lstrip(" \t") if (in_traceback or idx > 0) else part
        if msg.startswith(_RUN_LOG_WARN_PREFIXES):
            return True
    return False


def filter_diagnostic_log_lines(
    text: str,
    *,
    secrets: Sequence[str] = (),
    home: str = "",
    limit: int = DEFAULT_LOG_LIMIT,
    line_limit: int = DEFAULT_LINE_LIMIT,
) -> tuple[list[str], int]:
    """Filter a brain/service log with the same strict allowlist as macOS DiagnosticReport."""
    hint = "Run log may be incomplete. Check free disk space and write permissions for the log folder."
    kept: list[str] = []
    left = 0
    in_traceback = False
    redactor = batch_redactor()
    for raw in text.replace("\r\n", "\n").split("\n"):
        if not raw:
            continue
        line = raw.strip("\r")
        if _is_run_log_warning(line, in_traceback=in_traceback):
            in_traceback = False
            kept.append(hint)
            continue
        if line.startswith("Traceback (most recent call last)"):
            in_traceback = True
            kept.append(line)
            continue
        if in_traceback:
            if line.startswith((" ", "\t")):
                kept.append(
                    _scrub_diagnostic_line(
                        line, secrets=secrets, home=home, line_limit=line_limit, redactor=redactor
                    )
                )
                continue
            in_traceback = False
            kept.append(
                _scrub_diagnostic_line(line, secrets=secrets, home=home, line_limit=line_limit, redactor=redactor)
            )
            continue
        safe = _allowed_diagnostic_line(line)
        if safe is not None:
            kept.append(
                _scrub_diagnostic_line(safe, secrets=secrets, home=home, line_limit=line_limit, redactor=redactor)
            )
        else:
            left += 1
    if len(kept) > limit:
        left += len(kept) - limit
        kept = kept[-limit:]
    return kept, left
