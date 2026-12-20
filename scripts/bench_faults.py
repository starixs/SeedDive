"""Replay planner transport failures through the real stream guard and parser.

The fixture asks for a single click. No recovery policy, provider connection
or input backend is installed. A retry in a trace is an observation to test.
"""

from __future__ import annotations

import argparse
import json
import math
from collections import Counter
from pathlib import Path

from freefall.brain.stream_guard import StreamGuard
from freefall.commands import MUTATING, LineParser, Rejected
from freefall.providers.base import Delta

FAULTS = ("timeout", "rate_limit", "service_error", "protocol_error", "disconnect", "cancel")
STAGES = ("before_output", "mid_line", "after_action")
LINE = "click 24 32\n"
MAX_ATTEMPTS = 3
ORIGINS = ("provider", "adapter", "fixture", "user", "unknown")


def demo():
    for fault in FAULTS:
        origin = {"cancel": "user", "protocol_error": "adapter", "disconnect": "fixture"}.get(fault, "provider")
        for stage, prefix in zip(STAGES, ("", LINE[:-1], LINE), strict=True):
            for recover in (False, True):
                first = [] if not prefix else [{"offset": 0, "text": prefix}]
                attempts = [dict(provider="primary", end=fault, origin=origin, at_ms=100, chunks=first)]
                if fault != "cancel":
                    retry = [{"offset": 0, "text": LINE}] if recover else []
                    attempts.append(
                        dict(
                            provider="secondary" if stage == "before_output" else "primary",
                            end="complete" if recover else fault,
                            at_ms=350,
                            chunks=retry,
                        )
                    )
                else:
                    # A late delta from the cancelled attempt is not a new request.
                    if recover:
                        attempts[0]["late"] = [{"offset": 0, "text": LINE}]
                yield dict(
                    id=f"{fault}-{stage}-{int(recover)}",
                    attempts=attempts,
                    deadline_ms=500,
                    expected="cancelled" if fault == "cancel" else "recovered" if recover else "exhausted",
                )


def replay(trace):
    attempts = trace["attempts"]
    deadline = trace.get("deadline_ms")
    if deadline is not None and (type(deadline) not in (int, float) or not math.isfinite(deadline) or deadline <= 0):
        raise ValueError("invalid trial deadline")
    if not isinstance(attempts, list) or not 1 <= len(attempts) <= MAX_ATTEMPTS:
        raise ValueError("invalid attempt count")
    guard = StreamGuard()
    parser = LineParser(width=128, height=96)
    effects = []
    errors = []
    first_fault = None
    first_origin = None
    phase = None
    first_time = None
    previous = -1
    dropped = 0
    terminal = None
    active = None

    def accept(commands, provider):
        for cmd in commands:
            if isinstance(cmd, Rejected):
                errors.append("invalid_line")
            elif cmd.verb in MUTATING | {"release", "point"}:
                effects.append(provider)
                if cmd.verb != "click" or cmd.args != {"x": 24, "y": 32, "button": "left", "count": 1}:
                    errors.append("unexpected_effect")
                if len(effects) > 1:
                    errors.append("duplicate_effect")

    for count, attempt in enumerate(attempts, 1):
        at = attempt["at_ms"]
        if type(at) not in (int, float) or not math.isfinite(at) or at < max(0, previous):
            raise ValueError("invalid timing")
        previous = at
        # Keep any recorded effect visible, even when completion came too late.
        if deadline is not None and at > deadline:
            errors.append("deadline_exceeded")
        provider = attempt["provider"]
        end = attempt["end"]
        origin = attempt.get("origin", "unknown")
        if origin not in ORIGINS or (end == "complete" and "origin" in attempt):
            raise ValueError("invalid fault origin")
        if end not in (*FAULTS, "complete") or not isinstance(provider, str) or not provider:
            raise ValueError("invalid provider or terminal event")
        if active and provider != active and guard.text:
            errors.append("switch_after_output")
        active = provider
        extent = 0
        for item in attempt["chunks"]:
            text, offset = item["text"], item["offset"]
            if not isinstance(text, str) or type(offset) is not int or offset < 0:
                raise ValueError("invalid positioned chunk")
            # An empty delta can start a retry without confirming any text.
            if text:
                extent = max(extent, offset + len(text))
            ready = guard.feed(Delta(text, offset, count - 1))
            if guard.diverged:
                errors.append("diverged")
                break
            if ready:
                accept(parser.feed(ready), provider)
        terminal = end
        if guard.diverged:
            break
        if end == "complete":
            if guard.missing:
                errors.append("stream_gap")
            elif extent < len(guard.text):
                errors.append("incomplete_restart")
            else:
                accept(parser.flush(), provider)
        elif first_fault is None:
            first_fault = end
            first_origin = origin
            phase = "after_action" if effects else "mid_line" if guard.text else "before_output"
            first_time = at
        if "late" in attempt:
            if terminal != "cancel" or not isinstance(attempt["late"], list):
                raise ValueError("late data is only allowed after cancellation")
            dropped += len(attempt["late"])
        # Reject a retry without charging its time or its effects to the closed stream.
        if end in ("cancel", "complete") and count < len(attempts):
            errors.append("retry_after_terminal")
            break
    if terminal == "complete" and len(effects) != 1:
        errors.append("expected_one_effect")
    if errors:
        outcome = "invalid"
    elif terminal == "cancel":
        outcome = "cancelled"
    elif terminal == "complete":
        outcome = "recovered" if first_fault else "completed"
    else:
        outcome = "exhausted"
    return dict(
        id=trace["id"],
        fault=first_fault,
        fault_origin=first_origin,
        elapsed_ms=previous,
        deadline_ms=deadline,
        phase=phase,
        attempts=count,
        outcome=outcome,
        errors=sorted(set(errors)),
        effects=len(effects),
        acting_provider=effects[0] if effects else None,
        finishing_provider=active if outcome in ("completed", "recovered") else None,
        recovery_ms=previous - first_time if outcome == "recovered" else None,
        repeated_chunks=guard.repeats,
        buffered_chunks=guard.reordered,
        restarts=guard.restarts,
        dropped_after_cancel=dropped,
    )


def report(traces, controls=False):
    seen = set()
    rows = []
    for i, trace in enumerate(traces, 1):
        try:
            key = trace["id"]
            if not isinstance(key, str) or not key or key in seen:
                raise ValueError("bad id")
            seen.add(key)
            row = replay(trace)
            if controls:
                row["matched"] = row["outcome"] == trace["expected"]
            rows.append(row)
        except (TypeError, KeyError, ValueError) as exc:
            raise ValueError(f"invalid trace {i}") from exc
    if not rows:
        raise ValueError("no trials")
    return dict(
        schema="faults-v1",
        by_fault={name: Counter(r["outcome"] for r in rows if r["fault"] == name) for name in FAULTS},
        by_origin=Counter(r["fault_origin"] for r in rows if r["fault_origin"] is not None),
        by_phase={stage: Counter(r["outcome"] for r in rows if r["phase"] == stage) for stage in STAGES},
        controls=controls,
        outcomes=Counter(r["outcome"] for r in rows),
        duplicate_trials=sum("duplicate_effect" in r["errors"] for r in rows),
        trials=rows,
    )


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    group = p.add_mutually_exclusive_group()
    group.add_argument("--replay", type=Path)
    group.add_argument("--emit-demo", action="store_true")
    args = p.parse_args(argv)
    if args.emit_demo:
        for d in demo():
            print(json.dumps(d))
        return 0
    try:
        if args.replay:
            with args.replay.open(encoding="utf-8") as f:
                data = report(json.loads(line) for line in f if line.strip())
        else:
            data = report(demo(), controls=True)
    except (ValueError, OSError):
        p.error("invalid fault replay input")
    print(json.dumps(data, indent=2))
    return int(any(not r.get("matched", not r["errors"]) for r in data["trials"]))


if __name__ == "__main__":
    raise SystemExit(main())
