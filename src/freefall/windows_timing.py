"""Opt-in, local desktop timings. Never pass prompts, transcripts, or model payloads."""

import itertools
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time
from collections import deque
from contextvars import ContextVar

_requests = itertools.count(1)
planner_run = ContextVar("windows_planner_run", default=None)
_COMMAND = re.compile(r"c_\d{1,20}", re.ASCII)
_NATIVE = {
    "open_lookup",
    "open_existing",
    "open_ambiguous",
    "open_candidate_rejected",
    "open_no_visible_candidate",
    "open_spawned",
    "open_packaged",
    "open_restore_queued",
    "open_restore_failed",
    "open_focus_accepted",
    "open_timeout",
    "open_no_matching_window",
    "open_hidden",
    "open_hidden_main",
    "open_reacquired",
    "open_shell_invoke",
    "open_shell_checked",
    "open_needs_location",
    "open_scope_mismatch",
    "open_still_minimized",
    "open_front_at_snapshot",
    "open_not_foreground",
    "open_focus_requested",
    "open_focus_denied",
    "open_verified",
    "native_begin",
    "native_ok",
    "native_refused",
    "glide_start",
    "glide_end",
    "landing_ok",
    "landing_refused",
    "move_seen",
    "button_down_seen",
    "button_up_seen",
    "sendinput_partial",
    "button_down_posted",
    "button_up_posted",
}
_INK = {
    "ink_projection_failed",
    "ink_started",
    "ink_follow_elapsed",
    "ink_expired",
    "ink_replaced",
    "ink_late_ack",
    "ink_superseded",
    "ink_delivery_failed",
    "ink_rejected",
    "ink_off_target",
    "ink_no_sample",
    "ink_landed",
    "ink_ripple_drawn",
}
_VOICE = {"voice_check", "voice_preview", "voice_action"}
_VOICE_REASONS = {
    "matched",
    "other",
    "pending",
    "short",
    "locked",
    "empty",
    "filtered",
    "held",
    "replaced",
    "stop",
    "timeout",
    "batch_limit",
    "invalid",
    "too_long",
    "error",
    "no_frame",
    "gap",
    "aborted",
}
_STAGES = {
    "planner_rejected",
    "planner_after_rejected",
    "planner_after_done",
    "planner_repeat_skipped",
    "planner_turn_retry",
    "planner_decision_error",
    "planner_guide_refused",
    "planner_private_refused",
    "planner_background_refused",
    "planner_done_check",
    "safety_allow",
    "safety_deny",
    "safety_confirm",
    "confirmation_wait",
    "confirmation_end",
    "planner_pool_start",
    "planner_pool_ready",
    "planner_pool_failed",
    "mic_first_packet",
    "mic_first_voice",
    "seed_stream_audio",
    "seed_stream_listen_local",
    "seed_stream_frames",
    "seed_stream_events",
    "seed_send_wait",
    "seed_send_resume",
    "seed_audio_overflow",
    "mic_delayed",
    "mic_recovered",
    "mic_overflow",
    "seed_wake",
    "seed_connect",
    "seed_connected",
    "seed_connect_failed",
    "seed_tool_submit_task",
    "seed_reply_only",
    "task_plan",
    "task_frame",
    "task_result",
    "command_result",
    "command_clocks",
    "command_cancelled",
    "post_frame_start",
    "post_frame_ready",
    "post_frame_missing",
    "local_asr_warm_start",
    "local_asr_warm_failed",
    "local_asr_warm_ready",
    "local_asr_early",
    "local_asr_reused",
    "speaker_other_early",
    "local_asr_request",
    "local_asr_completed",
    "local_asr_failed",
    "instant_match",
    "open_visual_plan",
    "goal_relative",
    "goal_review_start",
    "goal_invalid_verdict",
    "goal_activation",
    "realtime_gateway",
    "goal_skipped",
    "goal_fresh",
    "goal_read",
    "goal_recheck",
    "goal_visual",
    "goal_confirmed",
    "goal_incomplete",
    "goal_unknown",
    "goal_pending",
    *_VOICE,
    "speech_start",
    "speech_end",
    "filter_start",
    "filter_end",
    "speech_rejected",
    "speech_accepted",
    "fresh_requested",
    "fresh_ready",
    "planner_submit",
    "command_ready",
    "click_revalidated",
    "click_changed",
    "speech_hold_begin",
    "speech_hold_end",
    "speech_hold_aborted",
    "speech_hold_stale",
    "dispatch",
    "no_ack",
    "via_uia",
    "via_postmessage",
    "via_sendinput",
    "via_native_open",
    "command_rejected",
    "command_ack",
    "seed_audio_sent",
    "seed_view_sent",
    "seed_speech_start",
    "seed_speech_end",
    "seed_asr_failed",
    "seed_response_started",
    "seed_response_done",
    "seed_interrupted",
    "seed_error",
    "seed_tool_act",
    "seed_tool_inspect",
    "seed_tool_run_code",
    "seed_tool_other",
    "seed_tool_draw",
    "seed_tool_say",
    "seed_tool_result",
    "voice_submit_start",
    "voice_submit_supplement",
    "voice_submit_replace",
    "voice_submit_invalid",
    "voice_submit_needs_clarification",
    "voice_submit_task_changed",
    "voice_submit_busy",
    "voice_submit_unconfirmed_input",
    "voice_submit_no_current_request",
    "voice_submit_submitted",
    "voice_submit_rejected",
} | {
    f"{kind}_{stage}"
    for kind in ("asr", "model", "assessment")
    for stage in ("request", "upload_complete", "headers", "first_event", "first_text", "completed", "aborted")
}
VERBS = {
    "click",
    "double",
    "move",
    "type",
    "press",
    "drag",
    "scroll",
    "inspect",
    "open",
    "wait",
    "done",
    "say",
    "answer",
    "el_press",
    "el_focus",
    "el_type",
    "release",
    "hold",
    "other",
}


def request_number():
    return next(_requests)


def _voice_fields(stage, details):
    # Never forward arbitrary strings, PCM, transcripts or embedding data.
    if stage not in _VOICE or not isinstance(details, dict):
        return {}
    fields = {}
    for key in ("clip", "batch", "ms"):
        v = details.get(key)
        if type(v) is int and 0 <= v < 1_000_000:
            fields[key] = v
    for key in ("score", "threshold", "vad"):
        v = details.get(key)
        if type(v) in (int, float) and -1 <= v <= 1:
            fields[key] = round(v, 4)
    for key, choices in (("reason", _VOICE_REASONS), ("reference", {"saved", "pending", "session"})):
        v = details.get(key)
        if isinstance(v, str) and v in choices:
            fields[key] = v
    if type(details.get("cancelled")) is bool:
        fields["cancelled"] = details["cancelled"]
    return {"voice": fields} if fields else {}


_REASONS = frozenset(
    """
    done asked answered stopped failed cancelled timeout error refused incomplete limit
    denied skipped repeated interrupted other aborted closed transport protocol upstream
    output_limit risk_timeout risk_unavailable risk_unknown risk_threshold risk_policy
    accepted key_not_sent typing_interrupted queue_full queue_expired filter_timeout sender_timeout
    invalid_text unexpected_eof model_refusal stream_error stream_busy no_ack stale_target off_target_window bad_command
    ambiguous_app unsupported_app app_not_foreground_on_display open_failed open_needs_location
    open_not_found focus_unverified off_target_app element_disabled no_target_app input
    stale_context readonly_mode local_ax_guard_timeout local_ax_guard_cancelled
    modifier_held no_frame_mapping strategy_frame_advanced folder_target_changed
    folder_target_mismatch selection_unverified no_frame missing_frame not_executed
    step_limit turn_limit time_limit budget blocked agent_acting acting_lock unverified stuck max_turns
    open_timeout type_target_mismatch insertion_unverified replacement_unverified target_changed
    target_not_front stale_view target_unverified read_only_display display_answer_changed press_unverified
""".split()
)


def _diagnostics(reason, status, clocks):
    values = {}
    if isinstance(reason, str):
        values["reason"] = reason if reason in _REASONS else "other"
    if type(status) is int and 100 <= status <= 599:
        values["status"] = status
    if isinstance(clocks, dict):
        times = {}
        for k in (
            "observation",
            "transport",
            "inference",
            "dispatch",
            "app_response",
            "feedback",
            "line",
            "total",
            "queue_age",
            "filter",
            "send_wait",
            "assessment",
        ):
            v = clocks.get(k)
            if type(v) in (int, float) and 0 <= v <= 3_600_000:
                times[k] = round(v, 2)
        if times:
            values["clocks_ms"] = times
    return values


def mark(stage, *, cmd_id=None, request=None, verb=None, voice=None, reason=None, status=None, clocks=None):
    """On the Python service pipe only. Nothing is added to model or controller protocols."""
    if os.environ.get("STARDIVE_TIMELINE") != "1" or stage not in _STAGES:
        return
    data = dict(event="timing", stage=stage, at_ns=time.monotonic_ns())
    if planner_run.get() is not None:
        data["run"] = planner_run.get()
    data.update(_voice_fields(stage, voice))
    data.update(_diagnostics(reason, status, clocks))
    if isinstance(cmd_id, str) and _COMMAND.fullmatch(cmd_id):
        data["cmd_id"] = cmd_id
    if type(request) is int:
        data["request"] = request
    if verb in VERBS:
        data["verb"] = verb
    try:
        print("SDUI " + json.dumps(data), flush=True)
    except (OSError, ValueError):
        pass


_PHASES = {
    "seed_send_resume": "seed_send_wait",
    "mic_recovered": "mic_delayed",
    "confirmation_end": "confirmation_wait",
    "planner_pool_ready": "planner_pool_start",
    "planner_pool_failed": "planner_pool_start",
    "mic_overflow": "mic_delayed",
    "account_ready": "account_start",
    "account_failed": "account_start",
    "seed_connected": "seed_connect",
    "seed_connect_failed": "seed_connect",
    "seed_speech_end": "seed_speech_start",
    "seed_asr_failed": "seed_speech_start",
    "seed_response_done": "seed_response_started",
    "seed_interrupted": "seed_response_started",
    "seed_tool_result": "seed_tool_submit_task",
    "speech_end": "speech_start",
    "filter_end": "filter_start",
    "transcript_ready": "recording_received",
    "fresh_ready": "fresh_requested",
    "task_frame": "task_plan",
    "task_result": "task_plan",
    "dispatch": "command_ready",
    "command_result": "command_ready",
    "command_cancelled": "command_ready",
    "post_frame_ready": "post_frame_start",
    "post_frame_missing": "post_frame_start",
    "native_ok": "native_begin",
    "native_refused": "native_begin",
    "no_ack": "dispatch",
    "command_ack": "dispatch",
    "command_rejected": "dispatch",
    "voice_received": "voice_requested",
    "voice_failed": "voice_requested",
    **{
        f"{route}_{end}": f"{route}_request"
        for route in ("model", "asr", "assessment", "local_asr")
        for end in ("upload_complete", "headers", "first_event", "first_text", "completed", "aborted", "failed")
    },
}
_BEGIN = frozenset(_PHASES.values())


def _duration(row, starts):
    # Reconstruct on the sorted copy. A delayed native receipt can precede
    # earlier pipe arrivals. Missing/truncated starts have no guessed duration.
    event = row["event"]
    key = row.get("cmd_id"), row.get("request")
    if event in _BEGIN:
        starts[event, key] = row["at_ms"]
    begin = _PHASES.get(event)
    if begin and (begin, key) in starts:
        row["since"] = begin
        row["duration_ms"] = row["at_ms"] - starts[begin, key]
        if begin in {"seed_speech_start", "seed_response_started", "seed_connect", "seed_tool_submit_task"}:
            del starts[begin, key]


class Timeline:
    """One bounded file per launch. Sort by source time, including buffered native receipts."""

    def __init__(self, mode):
        self.start = time.monotonic_ns()
        self.wall = time.time_ns() // 1000 * 1000  # Match the native timestamp precision.
        self.mode = mode
        self.rows = deque(maxlen=4096)
        self.folder = Path.home() / ".stardive" / "timelines"
        self.path = self.folder / f"{self.wall}-{secrets.token_hex(4)}.json"
        self.lock = threading.Lock()
        self.dirty = threading.Event()
        self.closed = False
        self.legacy = []
        self.command = None
        self.overlays = deque(maxlen=16)
        self.observer = None
        self.writer = threading.Thread(target=self._write, daemon=True)
        self.writer.start()

    def add(
        self,
        stage,
        *,
        at=None,
        cmd_id=None,
        request=None,
        verb=None,
        legacy=None,
        voice=None,
        reason=None,
        status=None,
        clocks=None,
        run=None,
    ):
        # Only internal phase names reach this method. Both pipe readers allowlist separately.
        if not isinstance(stage, str) or not re.fullmatch("[a-zA-Z0-9_]{1,64}", stage):
            return
        now = time.monotonic_ns()
        if type(at) is not int or not self.start <= at <= now:
            at = now
        row = {"at_ms": (at - self.start) // 1_000_000, "event": stage}
        if type(run) is int and 0 < run < 1_000_000:
            row["run"] = run
        row.update(_voice_fields(stage, voice))
        row.update(_diagnostics(reason, status, clocks))
        if isinstance(cmd_id, str) and _COMMAND.fullmatch(cmd_id):
            row["cmd_id"] = cmd_id
        if type(request) is int and 0 < request < 1_000_000:
            row["request"] = request
        if isinstance(verb, str) and verb in VERBS:
            row["verb"] = verb
        with self.lock:
            if not self.closed:
                self.rows.append((at, row))
                if legacy is not None:
                    self.legacy = legacy
                self.dirty.set()
        if self.observer:
            # Keep journal data out of the bounded anonymous timing files.
            self.observer({**row, "unix_ms": (self.wall + at - self.start) // 1_000_000})

    def service(self, msg):
        name = msg.get("stage")
        if isinstance(name, str) and name in _STAGES:
            self.add(
                name,
                at=msg.get("at_ns"),
                cmd_id=msg.get("cmd_id"),
                request=msg.get("request"),
                verb=msg.get("verb"),
                voice=msg.get("voice"),
                reason=msg.get("reason"),
                status=msg.get("status"),
                clocks=msg.get("clocks_ms"),
                run=msg.get("run"),
            )

    def ink(self, msg):
        # Only the native launcher binds a WebView serial to this session's command.
        serial = msg.get("serial")
        if type(serial) is not int or not 0 < serial < 2**64:
            return
        stage = msg.get("ink")
        if stage == "ink_bound":
            command = msg.get("cmd_id")
            if isinstance(command, str) and _COMMAND.fullmatch(command):
                self.overlays.append((serial, command))
            return
        if isinstance(stage, str) and stage in _INK:
            for token, command in reversed(self.overlays):
                if token == serial:
                    self.add(stage, cmd_id=command)
                    return

    def native(self, line):
        match = re.fullmatch(rb"SD timing (\d{1,20}) ([a-z_]{1,40})(?: (c_\d{1,20}))?", line.strip())
        if not match:
            return
        name = match[2].decode("ascii")
        if name not in _NATIVE:
            return
        if name == "native_begin":
            self.command = match[3].decode("ascii") if match[3] else None
        # Rust SystemTime in Unix microseconds. Map onto this launch's monotonic axis.
        self.add(name, at=self.start + int(match[1]) * 1000 - self.wall, cmd_id=self.command)
        if name in ("native_ok", "native_refused"):
            self.command = None

    def snapshot(self):
        with self.lock:
            rows = sorted(self.rows, key=lambda r: r[0])
        previous = 0
        result = []
        starts = {}
        for _, row in rows:
            result.append(dict(row, delta_ms=row["at_ms"] - previous))
            _duration(result[-1], starts)
            previous = row["at_ms"]
        return {"mode": self.mode, "started_unix_ms": self.wall // 1_000_000, "events": result}

    @staticmethod
    def replace(path, data):
        path.parent.mkdir(exist_ok=True, parents=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=True, indent=1), encoding="ascii")
        for delay in (0, 0.015, 0.04, 0.08, 0.16):
            if delay:
                time.sleep(delay)
            try:
                tmp.replace(path)
                return
            except PermissionError:
                continue

    def _write(self):
        while True:
            self.dirty.wait()
            self.dirty.clear()
            with self.lock:
                closing = self.closed
                legacy = self.legacy
            try:
                self.replace(self.path, self.snapshot())
                if legacy:
                    self.replace(self.folder.parent / "desktop-last.json", legacy)
            except OSError:
                pass
            if closing:
                break
            time.sleep(0.08)
        try:
            owned = sorted(p for p in self.folder.glob("*.json") if re.fullmatch(r"\d{19}-[0-9a-f]{8}\.json", p.name))
            for old in owned[:-12]:
                old.unlink(missing_ok=True)
        except OSError:
            pass

    def close(self):
        with self.lock:
            self.closed = True
            self.dirty.set()
        self.writer.join(timeout=1.5)
