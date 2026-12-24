"""Replay normalized tool events against expected paths and a local fixture.

    python scripts/bench_tools.py
    python scripts/bench_tools.py --replay local.jsonl

This command reads schemas, never dispatches a tool or calls an MCP server.
The default mode checks the scorer against both successful and failing traces.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import Counter
from pathlib import Path

from jsonschema import Draft202012Validator

from freefall.live.agent import TOOLS
from freefall.mcp import build

SAMPLE = Path(__file__).resolve().parents[1] / "tests/fixtures/bench/tool-traces.jsonl"
LOOKUP = {"type": "object", "properties": {"record_id": {"type": "string"}}, "required": ["record_id"]}


async def registry():
    """Use the tool schemas StarDive publishes, without starting the server."""
    mcp_tools = await build().list_tools()
    return {
        "live": {t.name: t.parameters for t in TOOLS},
        "mcp": {t.name: t.inputSchema for t in mcp_tools},
        "fixture": {"lookup_record": LOOKUP, "records.lookup": LOOKUP},
    }


def canonical(value):
    # bool and int compare equal in Python. Tool arguments should not.
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


def compare(path, observed):
    """Compare call order. Replies can arrive out of order and are paired by ID."""
    if len(observed) < len(path):
        return "missing_call"
    if len(observed) > len(path):
        return "extra_call"
    wanted = [step["tool"] for step in path]
    actual = [step["tool"] for step in observed]
    if wanted != actual:
        return "wrong_order" if Counter(wanted) == Counter(actual) else "wrong_tool"
    for step, got in zip(path, observed, strict=True):
        if canonical(step["args"]) != canonical(got["args"]):
            return "wrong_arguments"
        if step.get("outcome", "result") != got.get("outcome"):
            return "wrong_outcome"
        if "value" in step and ("value" not in got or canonical(step["value"]) != canonical(got["value"])):
            return "wrong_reply"
        if step.get("after_previous_result") and got["in_flight"]:
            return "early_call"
    return None


def serial_events(steps):
    """Only for calls known to be strictly serial. No raw output parsing."""
    if not isinstance(steps, list):
        raise ValueError("expected serial steps")
    events = []
    for i, step in enumerate(steps):
        if step.keys() - {"name", "arguments", "outcome", "value", "effect"} or not isinstance(step["arguments"], dict):
            raise ValueError("invalid serial step")
        outcome = step["outcome"]
        if outcome not in {"result", "cancel", "denied", "error"}:
            raise ValueError("invalid serial outcome")
        key = str(i)
        events.append(dict(kind="call", id=key, tool=step["name"], args=step["arguments"]))
        if "effect" in step:
            events.append(dict(kind="effect", id=key, set=step["effect"]))
        reply = dict(kind=outcome, id=key)
        if "value" in step:
            reply["value"] = step["value"]
        events.append(reply)
    return events


def score(case, schemas):
    """Effects come from independent fixture observations, never from reply prose."""
    route = case["route"]
    allowed = schemas[route]
    paths = case["paths"]
    if not isinstance(paths, list) or not paths or not all(isinstance(p, list) for p in paths):
        raise ValueError("supply at least one allowed call sequence")
    state = dict(case.get("initial", {}))
    goal = case["goal"]
    if not isinstance(goal, dict):
        raise ValueError("goal must be a state object")
    serial = "serial" in case
    if serial == ("events" in case):
        raise ValueError("supply either serial steps or events with call IDs")
    events = serial_events(case["serial"]) if serial else case["events"]
    if not isinstance(events, list):
        raise ValueError("expected an event list")
    calls = {}
    pending = set()
    errors = []
    effects = set()
    for event in events:
        key = event["id"]
        if not isinstance(key, str) or not key:
            raise ValueError("each event needs a call ID")
        kind = event["kind"]
        if kind == "call":
            if key in calls:
                errors.append("duplicate_id")
                continue
            name, args = event["tool"], event["args"]
            if not isinstance(name, str):
                raise ValueError("invalid tool name")
            if name not in allowed:
                errors.append("unavailable_tool")
            elif not Draft202012Validator(allowed[name]).is_valid(args):
                errors.append("invalid_arguments")
            calls[key] = dict(tool=name, args=args, in_flight=bool(pending))
            pending.add(key)
        elif kind not in {"effect", "cancel", "result", "denied", "error"}:
            raise ValueError("unknown event")
        elif key not in calls:
            errors.append("unmatched_id")
        elif key not in pending and not (kind == "effect" and calls[key]["outcome"] == "result"):
            errors.append("late_effect" if kind == "effect" else "late_reply")
        elif kind == "effect":
            # An independent observation may contain several changed fields,
            # but there must be only one such record per call.
            if key in effects:
                errors.append("duplicate_effect")
            if route == "fixture" or calls[key]["tool"] in case.get("read_only", []):
                errors.append("read_only_effect")
            if not isinstance(event["set"], dict):
                raise ValueError("effect must be a state patch")
            effects.add(key)
            state.update(event["set"])
        else:
            if kind != "result" and key in effects:
                errors.append("effect_without_success")
            pending.remove(key)
            calls[key]["outcome"] = kind
            if "value" in event:
                calls[key]["value"] = event["value"]
    if pending:
        errors.append("missing_reply")
    failures = [compare(path, list(calls.values())) for path in paths]
    if None not in failures:
        errors.append(failures[0])
    if canonical(state) != canonical(goal):
        errors.append("wrong_state")
    return dict(
        case_id=case["id"],
        route=route,
        correlation="position_only" if serial else "call_id",
        call_count=len(calls),
        effect_count=len(effects),
        tools=sorted({c["tool"] if c["tool"] in allowed else "unavailable" for c in calls.values()}),
        goal_met=canonical(state) == canonical(goal),
        passed=not errors,
        errors=sorted(set(errors)),
    )


def evaluate(lines, schemas, controls=False):
    seen = set()
    rows = []
    for lineno, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            case = json.loads(line)
            key = case["id"]
            if not isinstance(key, str) or not key or key in seen:
                raise ValueError("missing or duplicate case ID")
            seen.add(key)
            row = score(case, schemas)
            if controls:
                row["control_matched"] = row["errors"] == sorted(case["expected_errors"])
            rows.append(row)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ValueError(f"invalid trace at line {lineno}") from exc
    if not rows:
        raise ValueError("no traces")
    counts = {}
    for route in sorted({r["route"] for r in rows}):
        group = [r for r in rows if r["route"] == route]
        counts[route] = dict(
            total=len(group),
            passed=sum(r["passed"] for r in group),
            errors=Counter(e for r in group for e in r["errors"]),
        )
    by_tool = {}
    for tool in sorted({tool for row in rows for tool in row["tools"]}):
        involved = [row for row in rows if tool in row["tools"]]
        by_tool[tool] = dict(traces=len(involved), passed=sum(r["passed"] for r in involved))
    return dict(schema="tool-traces-v1", controls=controls, summary=counts, by_tool=by_tool, trials=rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replay", type=Path, help="JSONL traces to score instead of running the controls")
    args = parser.parse_args(argv)
    try:
        with (args.replay or SAMPLE).open(encoding="utf-8") as f:
            data = evaluate(f, asyncio.run(registry()), controls=args.replay is None)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(data, indent=2))
    verdict = "passed" if args.replay else "control_matched"
    return int(not all(r[verdict] for r in data["trials"]))


if __name__ == "__main__":
    raise SystemExit(main())
