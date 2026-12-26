"""Content-free Seed trace. Neither LiveAgent.trace nor wire payloads are safe to serialize."""

from __future__ import annotations

import os
import re
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from ..commands import GRID
from .trace_store import TraceStore

TRACE_DIRECTORY = "seed-traces"

VERBS = frozenset("move click double scroll drag open press type wait".split())
TOOLS = frozenset("cua_run_code act draw task inspect find say check".split())
ERRORS = frozenset(
    """
    app_not_in_front opened_app_not_at_target invalid_app_name open_not_found open_needs_location
    ambiguous_app unsupported_app off_target_app open_timeout
    open_failed open_invalid_url stale_view stale_target superseded_by_user invalid_action_or_missing_view
    invalid_grid_or_outside_shared_pixels type_target_mismatch focus_unverified insertion_unverified
    target_changed target_not_front no_target_app off_target_window no_frame_mapping mode_unavailable
    selection_unverified replacement_unverified press_unverified element_disabled ax_focus_failed
    post_permission_denied event_creation_failed bad_command off_target_element invalid_arguments invalid_cua_program invalid_pixel_target
    target_unverified read_only_display display_answer_changed local_ax_guard_cancelled local_ax_guard_timeout
    local_ax_guard_confirm readonly_mode stale_context
""".split()
)
CHANNELS = frozenset(
    """
    ax-confirm ax-focus ax-insert ax-press ax-read ax-select-all ax-value clipboard hid-events
    none noop workspace pid-events overlay
""".split()
)

# Both the live snapshot and the journal use this projection. Unrecognised fields are never text logs.
EVENTS = frozenset(
    """
    voice_task voice_wake local_standby voice_reply_timeout voice_context_reset
    session_start connected session_end stream_error speech_started speech_failed speech_completed
    ignored_no_input playback_interrupted interrupted response_started turn_complete error audio_started
    takeover correction views_reset view_sent tool_call program stale lookup target_rejected
    jev_speech jev_effect jev_point text_target_check dispatch ack failed no_ack result tool_delivery
""".split()
)
_NUMBERS = frozenset(
    "task_id stream view latest serial age_ms elapsed_ms count candidates rows attempts steps dropped".split()
)
_FLAGS = frozenset(
    """
    direct jev ax context memory app_only had_click playing waiting stop speak text_present send_claim_hint audio
    continuation contact return_key clarify found described targeted needs_replan output_suppressed
""".split()
)
_VALUES = {
    "phase": set("created frames planning dispatch ack rejected no_ack verify feedback published terminal".split()),
    "cause": ERRORS
    | set(
        "stop cancelled done asked error timeout refused stopped input escape spoken_stop scope_changed closed supplement replace unverified interrupted".split()
    ),
    "tool": TOOLS,
    "verb": VERBS,
    "via": CHANNELS,
    "mode": {"drive", "background"},
    "effect": {"observed", "unknown", "not_checked"},
    "stage": {"frames", "events", "audio"},
    "state": {"sent", "skipped", "send_unknown", "abandoned"},
    "outcome": ERRORS
    | {"ok", "failed", "repeated", "denied", "ambiguous", "not_found", "awaiting_caret", "busy", "no acknowledgement"},
    "reason": ERRORS
    | set(
        """
        connect_failed closed stopped disconnected input escape incomplete spoken_stop view_not_retained scope_changed
        display_changed view_expired stream_stalled frame_gap frame_incomplete surface_changed frame_evicted
        target_pixels focus_changed action_invalid pending_speech
    """.split()
    ),
    "decision": set(
        """
        accept background incomplete unavailable observed unknown changed no_frame located unverified
        ambiguous disabled ax contact_miss ax_choice no_grounder visual_miss visual_error text_field visual
    """.split()
    ),
}


def click_coordinates(fields: dict) -> dict:
    """Local journal only. Do not put coordinates in the status exposed to MCP."""
    safe: dict[str, int | float] = {}
    gx, gy = fields.get("grid_x"), fields.get("grid_y")
    if type(gx) is int and type(gy) is int and 0 <= gx <= GRID and 0 <= gy <= GRID:
        safe.update(grid_x=gx, grid_y=gy)
    sx, sy, w, h = (fields.get(k, -1) for k in ("source_x", "source_y", "source_w", "source_h"))
    if all(type(n) is int for n in (sx, sy, w, h)) and 0 <= sx < w and 0 <= sy < h and w * h <= 16_000_000:
        safe.update(source_x=sx, source_y=sy, source_w=w, source_h=h)

    # The native client sends Quartz points as decimal strings. Other displays
    # can have negative origins. Reject text, NaN, and partial coordinate pairs.
    def screen_point(v: object) -> float | None:
        if type(v) is float and abs(v) < 10_000_000:
            return v
        if isinstance(v, str) and re.fullmatch(r"-?[0-9]{1,7}(?:[.][0-9]{1,6})?", v):
            return float(v)
        return None

    x, y = screen_point(fields.get("screen_x")), screen_point(fields.get("screen_y"))
    if x is not None and y is not None:
        safe.update(screen_x=x, screen_y=y)
    return safe


def safe_fields(fields: dict) -> dict:
    safe: dict[str, object] = {}
    for key, value in fields.items():
        if key in _NUMBERS and (type(value) is int or value is None):
            safe[key] = value
        elif key in _FLAGS and type(value) is bool:
            safe[key] = value
        elif key in _VALUES and isinstance(value, str):
            safe[key] = value if value in _VALUES[key] else "other"
        elif key == "requested":
            if isinstance(value, list):
                safe[key] = [v if isinstance(v, str) and v in VERBS else "other" for v in value[:12]]
            elif value is None or type(value) is int:
                safe[key] = value
        elif key == "version" and isinstance(value, str) and re.fullmatch(r"[0-9]+(?:[.][0-9]+){2}", value):
            safe[key] = value
        elif key == "desktop_session" and isinstance(value, str) and re.fullmatch(r"s_[0-9a-f]{32}", value):
            safe[key] = value
    return safe


# Only a hint for human review. Never used to decide whether to post or repeat an action.
_SEND_CLAIM = re.compile(
    r"已(?:经)?(?:成功)?(?:发送|发给|发出|发过去|发好)|发送成功|\b(?:message sent|i(?:'ve| have) sent)\b", re.I
)


def error_code(error: object) -> str:
    if isinstance(error, str):
        if error == "no permission to post events (Accessibility)":
            return "post_permission_denied"
        if error.startswith("could not create ") and error.endswith(" event"):
            return "event_creation_failed"
        # Legacy Windows clients returned `skipped:readonly_mode` before aligning
        # with the canonical `readonly_mode` wire error code.
        if error == "skipped:readonly_mode":
            return "readonly_mode"
        code = error.partition(":")[0]
        if code in ERRORS:
            return code
    return "other"


def reply_hint(text: str) -> bool:
    return bool(_SEND_CLAIM.search(text))


class SeedTrace:
    def __init__(self, session, start: float):
        self.clock = session.clock
        self.start = start
        self.store = None
        if session.owner and session.cfg.seed_trace and os.name == "posix":
            self.store = TraceStore(Path(os.path.expanduser(session.cfg.data_dir)) / TRACE_DIRECTORY)
        self.flow: deque[dict] = deque(maxlen=192)
        self.turn = self.response = self.call = 0
        # A task created for a tool inherits its own origin even when a new response interrupts it.
        self.origin: ContextVar[tuple[int, int, int] | None] = ContextVar("seed_call", default=None)
        self.pending: dict[str, tuple[int, int, int]] = {}

    def record(self, event: str, **fields) -> None:
        if event not in EVENTS:
            return
        turn, response, call = self.origin.get() or (self.turn, self.response, 0)
        row = dict(ms=round((self.clock.now() - self.start) * 1000), event=event, turn=turn, response=response)
        if call:
            row["call"] = call
        row.update(safe_fields(fields))
        if self.store:
            self.store.record(
                {**row, **click_coordinates(fields)} if fields.get("verb") in ("click", "double") else row
            )
        # Keep an idle display from evicting the last action in the live status snapshot.
        if event == "view_sent" and self.flow and self.flow[-1]["event"] == event:
            self.flow.pop()
        self.flow.append(row)

    @contextmanager
    def tool(self, call_id: str, name: str):
        self.call += 1
        origin = (self.turn, self.response, self.call)
        self.pending[call_id] = origin
        token = self.origin.set(origin)
        try:
            self.record("tool_call", tool=name if name in TOOLS else "other")
            yield
        finally:
            self.origin.reset(token)

    def delivery(self, call_id: str, state: str) -> None:
        origin = self.pending.pop(call_id, None)
        if origin:
            token = self.origin.set(origin)
            try:
                self.record("tool_delivery", state=state)
            finally:
                self.origin.reset(token)

    async def close(self, reason: str) -> None:
        for cid in list(self.pending):
            self.delivery(cid, "abandoned")
        self.record("session_end", reason=reason, dropped=self.store.status()["dropped"] if self.store else 0)
        if self.store:
            await self.store.close()
