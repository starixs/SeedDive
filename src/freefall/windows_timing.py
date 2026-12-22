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

_requests = itertools.count(1)
_COMMAND = re.compile(r"c_\d{1,20}", re.ASCII)
_NATIVE = {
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
_STAGES = {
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
    "dispatch",
    "no_ack",
    "via_uia",
    "via_postmessage",
    "via_sendinput",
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
} | {
    f"{kind}_{stage}"
    for kind in ("asr", "model", "assessment")
    for stage in ("request", "first_event", "first_text", "completed", "aborted")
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


def mark(stage, *, cmd_id=None, request=None, verb=None):
    """On the Python service pipe only. Nothing is added to model or controller protocols."""
    if os.environ.get("STARDIVE_TIMELINE") != "1" or stage not in _STAGES:
        return
    data = dict(event="timing", stage=stage, at_ns=time.monotonic_ns())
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
        self.writer = threading.Thread(target=self._write, daemon=True)
        self.writer.start()

    def add(self, stage, *, at=None, cmd_id=None, request=None, verb=None, legacy=None):
        # Only internal phase names reach this method. Both pipe readers allowlist separately.
        if not isinstance(stage, str) or not re.fullmatch("[a-zA-Z0-9_]{1,64}", stage):
            return
        now = time.monotonic_ns()
        if type(at) is not int or not self.start <= at <= now:
            at = now
        row = {"at_ms": (at - self.start) // 1_000_000, "event": stage}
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

    def service(self, msg):
        name = msg.get("stage")
        if isinstance(name, str) and name in _STAGES:
            self.add(
                name, at=msg.get("at_ns"), cmd_id=msg.get("cmd_id"), request=msg.get("request"), verb=msg.get("verb")
            )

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
        for _, row in rows:
            result.append(dict(row, delta_ms=row["at_ms"] - previous))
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
