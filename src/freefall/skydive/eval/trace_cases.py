"""Extract privacy-safe benchmark case summaries from local PrivateReplay event lists."""

from __future__ import annotations

import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path

from ..dsl import VERBS

STATUSES = frozenset(
    "no_turn done asked blocked failed error cancelled max_steps stuck timeout incomplete unknown".split()
)
_TURN_END_STATUSES = STATUSES - {"no_turn"}
ISSUES = frozenset(
    "none no_turn filler superseded paused no_ack rejected unknown cancelled wait_loop scroll_loop repeat_loop no_evidence".split()
)
_SKIP_ISSUES = {
    "filler": "filler",
    "superseded": "superseded",
    "cancelled": "cancelled",
    "paused": "paused",
    "frame_held": "paused",
    "sharing_disabled": "paused",
    "scope_changed": "rejected",
}
_LOOP_VERBS = frozenset({"wait", "scroll"})
_REJECTED_RECEIPTS = frozenset({"invalid_line", "open_unavailable", "not_dispatched"})
_REJECTED_PREFIXES = ("blocked_mode:", "rejected:", "skipped_roi_mutated")
_LINE_VERBS = {"double": "double_click", "press": "key", "box": "draw_box", "label": "draw_label"}
_ISSUE_ORDER = ("paused", "no_ack", "rejected", "unknown", "cancelled", "error")
_DONE_MAP = {"paused": "error", "no_ack": "unknown", "rejected": "failed", "unknown": "unknown"}
_CASE_KEYS = ("speech", "turn", "steps", "status", "issue", "commands", "ack_ok", "evidence", "sent", "actions")


def _pos_int(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _line_verb(line: object) -> str | None:
    parts = _str(line).strip().split()
    if not parts:
        return None
    head = parts[0].lower()
    if head == "click" and len(parts) >= 4 and parts[3].lower() == "right":
        return "right_click"
    verb = _LINE_VERBS.get(head, head)
    return verb if verb in VERBS else None


def _step_actions(rows: list[dict]) -> list[str]:
    for kind, phase in (("action", ""), ("parsed", "ready")):
        if verbs := [
            v
            for e in rows
            if e.get("kind") == kind and (not phase or e.get("phase") == phase) and (v := _str(e.get("verb"))) in VERBS
        ]:
            return verbs
    return [v for e in rows if e.get("kind") == "command" and (v := _line_verb(e.get("line"))) is not None]


def _repeat_loop_issue(steps: list[int], step_rows: dict[int, list[dict]]) -> str | None:
    prev: tuple[str, ...] = ()
    run = 0
    for step in steps:
        chain = tuple(_step_actions(step_rows.get(step, [])))
        if chain and set(chain) <= _LOOP_VERBS:
            run, prev = (run + 1 if chain == prev else 1), chain
            if run >= 3:
                return f"{prev[0]}_loop" if len(set(prev)) == 1 else "repeat_loop"
        else:
            prev, run = (), 0
    return None


def _pair_acks(commands: list[dict], turn_acks: list[dict], unassigned: dict[str, list[dict]]) -> tuple[int, set[str]]:
    by_id: dict[str, list[dict]] = defaultdict(list)
    for ack in turn_acks:
        if cid := _str(ack.get("cmd_id")):
            by_id[cid].append(ack)
    ack_ok, flags, seen = 0, set(), set()
    for cmd in commands:
        if not (cid := _str(cmd.get("cmd_id"))):
            flags.add("no_ack")
            continue
        seen.add(cid)
        matched = by_id.get(cid) or unassigned.get(cid) or []
        if any(a.get("ok") is False for a in matched):
            flags.add("rejected")
        elif not matched or any(a.get("status") == "no_ack" or a.get("ok") is not True for a in matched):
            flags.add("no_ack")
        else:
            ack_ok += 1
    for ack in turn_acks:
        if _str(ack.get("cmd_id")) not in seen:
            if ack.get("ok") is False:
                flags.add("rejected")
            elif ack.get("status") == "no_ack":
                flags.add("no_ack")
    return ack_ok, flags


def _scan_flags(rows: list[dict]) -> set[str]:
    flags: set[str] = set()
    for e in rows:
        kind = _str(e.get("kind"))
        if kind == "interruption" and (reason := _str(e.get("reason"))):
            flags.add("paused" if reason in ("frame_held", "paused") else "error")
        elif kind == "ack" and (st := _str(e.get("status"))) in ("unknown", "failed"):
            flags.add("no_ack" if st == "unknown" else "rejected")
        elif kind == "decision":
            rcpt, ctrl = _str(e.get("receipt")), _str(e.get("control"))
            if rcpt in ("no_ack", "rejected:no_ack"):
                flags.add("no_ack")
            elif rcpt == "effect_unknown":
                flags.add("unknown")
            elif ctrl == "cancelled" or rcpt == "skipped_stale_context":
                flags.add("cancelled")
            elif ctrl in ("blocked", "failed") or rcpt in _REJECTED_RECEIPTS or rcpt.startswith(_REJECTED_PREFIXES):
                flags.add("rejected")
        elif kind == "receipt" and (st := _str(e.get("status"))) in ("unknown", "blocked", "failed", "cancelled"):
            flags.add("rejected" if st in ("blocked", "failed") else st)
        elif kind == "parsed" and e.get("phase") == "cancelled" and e.get("verb") == "open":
            flags.add("rejected")
        elif kind == "model_end":
            err = _str(e.get("error"))
            if e.get("cancelled") is True or err == "response_cancelled":
                flags.add("cancelled")
            elif err:
                flags.add("error")
    return flags


def _classify_turn(
    speech: int,
    turn: int,
    rows: list[dict],
    steps: list[int],
    step_rows: dict[int, list[dict]],
    unassigned: dict,
    sent: bool,
) -> dict:
    commands = [e for e in rows if e.get("kind") == "command"]
    ack_ok, ack_flags = _pair_acks(commands, [e for e in rows if e.get("kind") == "client_ack"], unassigned)
    flags = _scan_flags(rows) | ack_flags
    turn_ends = [e for e in rows if e.get("kind") == "turn_end"]
    raw = _str(turn_ends[-1].get("status")) if turn_ends else ""
    status = "incomplete" if not turn_ends else (raw if raw in _TURN_END_STATUSES else "unknown")
    if status in ("blocked", "cancelled", "unknown"):
        flags.add("rejected" if status == "blocked" else status)
    if status == "done":
        status = next((_DONE_MAP.get(k, k) for k in _ISSUE_ORDER if k in flags), "done")
    evidence = sum(1 for e in rows if e.get("kind") == "evidence")
    actions = [v for s in steps for v in _step_actions(step_rows.get(s, []))] if steps else _step_actions(rows)
    issue = next(("unknown" if k == "error" else k for k in _ISSUE_ORDER if k in flags), None) or _repeat_loop_issue(
        steps, step_rows
    )
    if issue is None:
        if not turn_ends or "error" in flags or status in ("error", "incomplete", "failed", "max_steps", "unknown"):
            issue = "unknown"
        else:
            issue = "no_evidence" if commands and evidence == 0 else "none"
    vals = (speech, turn, list(steps), status, issue, len(commands), ack_ok, evidence, sent, actions)
    return dict(zip(_CASE_KEYS, vals, strict=True))


def extract_cases(events: list[dict]) -> list[dict]:
    """Build one sanitized bench summary per PrivateReplay voice event without guessing ownership."""
    valid = [e for e in events if isinstance(e, dict)]
    voices, seen, speech_turn, speech_skip, step_turn = [], set(), {}, {}, {}
    turn_steps: dict[int, list[int]] = defaultdict(list)
    for e in valid:
        kind = _str(e.get("kind"))
        if kind == "voice" and (sid := _pos_int(e.get("speech"))) is not None and sid not in seen:
            seen.add(sid)
            voices.append(sid)
        elif kind == "utterance" and (sid := _pos_int(e.get("speech"))) and (tid := _pos_int(e.get("turn"))):
            speech_turn.setdefault(sid, tid)
        elif (
            kind == "speech_skip"
            and (sid := _pos_int(e.get("speech"))) is not None
            and (issue := _SKIP_ISSUES.get(_str(e.get("reason")))) is not None
        ):
            speech_skip.setdefault(sid, issue)
        elif kind == "model_start" and (tid := _pos_int(e.get("turn"))) and (step := _pos_int(e.get("step"))):
            step_turn.setdefault(step, tid)
            if step_turn[step] == tid and step not in turn_steps[tid]:
                turn_steps[tid].append(step)

    turn_rows, step_rows, unassigned = defaultdict(list), defaultdict(list), defaultdict(list)
    # A volume can close before VAD produces a turn. Only the next commit on
    # that same socket owns the saved fragments, and a clear discards them.
    fragments: set[int] = set()
    sent: set[int] = set()
    for e in valid:
        if (kind := _str(e.get("kind"))) in ("voice", "speech_skip", "local_text", "screen_wake"):
            continue
        step = _pos_int(e.get("step"))
        tid = step_turn[step] if step is not None and step in step_turn else _pos_int(e.get("turn"))
        if kind == "audio_fragment" or (kind == "wire" and e.get("direction") == "send"):
            socket = _pos_int(e.get("socket"))
            audible = e.get("silence") is False and _pos_int(e.get("bytes")) is not None
            if kind == "audio_fragment":
                if audible and socket is not None:
                    fragments.add(socket)
            elif e.get("type") in ("input_audio_buffer.clear", "input_audio_buffer.commit"):
                if socket is not None:
                    audible = audible or socket in fragments
                    fragments.discard(socket)
                if audible and tid is not None and e["type"] == "input_audio_buffer.commit":
                    sent.add(tid)
            continue
        if tid is not None:
            turn_rows[tid].append(e)
            if step is not None and step_turn.get(step) == tid:
                step_rows[step].append(e)
        elif kind == "client_ack" and (cid := _str(e.get("cmd_id"))):
            unassigned[cid].append(e)

    return [
        dict(
            zip(
                _CASE_KEYS,
                (sid, None, [], "no_turn", speech_skip.get(sid, "no_turn"), 0, 0, 0, False, []),
                strict=True,
            )
        )
        if (tid := speech_turn.get(sid)) is None
        else _classify_turn(
            sid, tid, turn_rows.get(tid, []), turn_steps.get(tid, []), step_rows, unassigned, tid in sent
        )
        for sid in voices
    ]


_TRACE = '<script id="trace" type="application/json">'


def _read(path: Path) -> str:
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
        raise ValueError
    return path.read_text(encoding="utf-8").strip()


def _wrapped(path: Path, prefix: str, suffix: str) -> dict:
    """Only accept the writer's literal JSON envelope. Never execute the page."""
    page = _read(path)
    if not page.startswith(prefix) or not page.endswith(suffix):
        raise ValueError
    return json.loads(page[len(prefix) : -len(suffix)])


def _episodes(root: Path) -> list[Path]:
    if not (root / "manifest.js").exists():
        return [root]
    manifest = _wrapped(root / "manifest.js", "window.STARDIVE_RUN=", ";")
    if manifest.get("state") != "closed" or manifest.get("issue"):
        raise ValueError
    names: dict[str, None] = {}
    for i, name in enumerate(manifest["segments"], 1):
        if name != f"part-{i:04d}.js":
            raise ValueError
        part = _wrapped(root / name, "window.STARDIVE_PART(", ");")
        for event in part["events"]:
            if event.get("kind") == "episode":
                episode = event["detail"]
                if not re.fullmatch(r"ep-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{32}", episode):
                    raise ValueError
                names[episode] = None
    if not names:
        raise ValueError
    return [root.parent / name for name in names]


def _read_cases(root: Path) -> list[dict]:
    page = _read(root / "index.html")
    expected = set()
    if _TRACE in page:
        count = 1
    else:
        links = re.findall(r'href="([^"]+)"', page)
        count = len(links)
        if count < 2 or links != ["part-0001.html", *(f"part-{i:04d}/index.html" for i in range(2, count + 1))]:
            raise ValueError
        expected = {link.split("/")[0] for link in links}
    # A crash between creating a new volume and publishing its first snapshot
    # can leave the previous, perfectly closed index visible.
    if {p.name for p in root.iterdir() if p.name.startswith("part-")} != expected:
        raise ValueError
    rows = []
    for i in range(1, count + 1):
        if count > 1:
            page = _read(root / ("part-0001.html" if i == 1 else f"part-{i:04d}/index.html"))
        _, marker, tail = page.partition(_TRACE)
        payload, end, _ = tail.partition("</script>")
        if not marker or not end:
            raise ValueError
        data = json.loads(payload)
        if (
            data.get("schema") != "skydive-local-v1"
            or data.get("id") != root.name
            or data.get("state") != "closed"
            or data.get("issue")
            or not isinstance(data.get("events"), list)
        ):
            raise ValueError
        # The turn can span several volumes. Discard large payloads as we read.
        for row in data["events"]:
            if row["kind"] == "wire" and row.get("type") not in (
                "input_audio_buffer.commit",
                "input_audio_buffer.clear",
            ):
                continue
            if row["kind"] not in {"mic", "to_client", "local_text", "view", "context"}:
                row.pop("output", None)
                row.pop("delta", None)
                rows.append(row)
    return extract_cases(rows)


def print_index(root: Path) -> int:
    """Use local ordinal IDs across reconnects. Never print a partial report or input data."""
    try:
        root = Path(os.path.abspath(root))  # Collapse "." and ".." without following a symlink.
        episodes = [{"ordinal": i, "cases": _read_cases(p)} for i, p in enumerate(_episodes(root), 1)]
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        print("replay: expected a complete, closed Skydive run or episode", file=sys.stderr)
        return 1
    print(json.dumps({"episodes": episodes}, separators=(",", ":")))
    return 0
