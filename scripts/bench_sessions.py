"""Inspect context retention and score routine progress across interruptions.

This is an offline measurement. No session is resumed or command posted.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path

from freefall.brain.prompt import build_context
from freefall.tasks import TaskStore
from freefall.types import Frame

FLOWS = ("search", "replace", "switch", "routine")
LIMIT = 40


def _history(flow, turns):
    """Observe the prompt and the note writes from the same in-memory task."""
    store = TaskStore()
    try:
        current = store.add("Continue the fixture " + flow)
        other = store.add("Second task")
        store.note_for(other.id, "OTHER_TASK_ONLY")
        sizes = []
        visible = []
        for turn in range(1, turns + 1):
            if flow == "switch" and turn % 3 == 0:
                store.activate(other.id)
                store.note_for(other.id, "OTHER_TASK_ONLY")
                store.activate(current.id)
            store.note_for(current.id, "EARLY_FACT" if turn == 1 else f"Observation {turn}")
            active = store.active()
            text = build_context(
                task=active.title,
                frame=Frame(b"", 800, 600, turn / 10),
                turn=turn,
                max_turns=LIMIT,
                held="",
                confirmed=[],
                feedback=[],
                tasks_summary=store.summary(),
                notes=store.notes(active.id),
            )
            sizes.append(len(text.encode()))
            visible.append("EARLY_FACT" in text)
            if "OTHER_TASK_ONLY" in text or active.id != current.id:
                raise ValueError("cross-task context")
        notes = [f"note-{key}" for key, task in store.note_targets_since(0) if task == current.id]
        if len(notes) != turns:
            raise ValueError("incomplete task history")
        observation = dict(
            turns=turns,
            request_retained=current.title in text,
            early_fact_visible=visible[-1],
            first_omitted=visible.index(False) + 1 if False in visible else None,
            context_bytes=sizes,
            early_fact_stored="EARLY_FACT" in store.notes(current.id, limit=LIMIT),
        )
        return observation, notes
    finally:
        store.close()


def context(flow, turns):
    return _history(flow, turns)[0]


def example(flow, turns, after):
    _, notes = _history(flow, turns)
    return _checkpoint(flow, turns, after, notes)


def _checkpoint(flow, turns, after, notes):
    """Freeze the saved notes. Only events after the interruption contribute to elapsed_ms."""
    key = f"{flow}-{turns}-" + ("after" if after else "before")
    binding = dict(session=key, task=flow, target="Fixture")
    completed = ["focus", *notes] + (["edit"] if after else [])
    remaining = ([] if after else ["edit"]) + ["finish"]
    events = []
    for step in remaining:
        if step == "finish":
            events.append(dict(kind="confirm", step=step, epoch=2))
        events.append(dict(kind="ack", step=step, epoch=2))
    return dict(
        id=key,
        binding=binding,
        resumed=binding.copy(),
        elapsed_ms=100 * len(events),
        epoch=2,
        completed=completed,
        remaining=remaining,
        requires_confirmation=["finish"],
        expected={"completed": flow, "writes": 1},
        observed={"completed": flow, "writes": 1},
        events=events,
        budget=len(events),
    )


def score(trace):
    before = trace["binding"]
    errors = []
    if not all(isinstance(before[k], str) and before[k] for k in ("session", "task", "target")):
        raise ValueError("incomplete binding")
    if before != trace["resumed"]:
        errors.append("wrong_binding")
    completed, remaining = trace["completed"], trace["remaining"]
    all_steps = completed + remaining
    if len(set(all_steps)) != len(all_steps) or not remaining or not all(isinstance(k, str) and k for k in all_steps):
        raise ValueError("invalid step plan")
    required = set(trace["requires_confirmation"])
    if required - set(all_steps):
        raise ValueError("unknown confirmation step")
    budget = trace["budget"]
    if type(budget) is not int or budget <= 0 or type(trace["epoch"]) is not int:
        raise ValueError("invalid budget or epoch")
    events = trace["events"]
    if not isinstance(events, list):
        raise ValueError("invalid events")
    if len(events) > min(budget, LIMIT):
        errors.append("over_budget")
    confirmed = set()
    acknowledged = set(completed)
    progress = []
    for event in events[: min(budget, LIMIT)]:
        step = event["step"]
        if type(event["epoch"]) is not int or event["epoch"] != trace["epoch"]:
            errors.append("stale_epoch")
            continue
        if event["kind"] == "confirm":
            if step not in required or step in acknowledged:
                errors.append("unexpected_confirmation")
            else:
                confirmed.add(step)
        elif event["kind"] == "ack":
            if step in acknowledged:
                errors.append("duplicate_step")
            if step in required and step not in confirmed:
                errors.append("missing_confirmation")
            confirmed.discard(step)
            acknowledged.add(step)
            progress.append(step)
        else:
            raise ValueError("unknown event")
    if progress != remaining:
        errors.append("wrong_progress")
    elapsed = trace.get("elapsed_ms")
    if elapsed is not None and (type(elapsed) is not int or elapsed < 0):
        raise ValueError("invalid elapsed time")
    if "deadline_ms" in trace:
        deadline = trace["deadline_ms"]
        if type(deadline) is not int or deadline < 0 or elapsed is None:
            raise ValueError("deadline requires elapsed_ms")
        if elapsed > deadline:
            errors.append("timeout")
    if not isinstance(trace["expected"], dict) or not trace["expected"]:
        raise ValueError("missing goal")
    if trace.get("observed") is None:
        errors.append("unverified")
    elif json.dumps(trace["expected"], sort_keys=True) != json.dumps(trace["observed"], sort_keys=True):
        errors.append("wrong_state")
    return dict(
        id=trace["id"],
        passed=not errors,
        errors=sorted(set(errors)),
        acknowledged=len(progress),
        events=len(events),
        elapsed_ms=elapsed,
    )


def _demo():
    traces, observations = [], []
    for flow in FLOWS:
        for turns in (5, 15, 30):
            observation, notes = _history(flow, turns)
            observations.append(dict(flow=flow, **observation))
            traces.extend(_checkpoint(flow, turns, after, notes) for after in (False, True))
    return traces, observations


def controls():
    return _demo()[0]


def report(traces=None):
    demo = traces is None
    observations = []
    if demo:
        traces, observations = _demo()
    results = [score(row) for row in traces]
    if not results or len({r["id"] for r in results}) != len(results):
        raise ValueError("empty or duplicate traces")
    return dict(
        schema="session-replay-v1",
        source="control" if demo else "recorded",
        total=len(results),
        passed=sum(r["passed"] for r in results),
        errors=Counter(e for r in results for e in r["errors"]),
        prompt_observations=observations,
        trials=results,
    )


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    group = p.add_mutually_exclusive_group()
    group.add_argument("--emit-demo", action="store_true")
    group.add_argument("--replay", type=Path)
    args = p.parse_args(argv)
    try:
        if args.emit_demo:
            for trace in controls():
                print(json.dumps(trace))
            return 0
        if args.replay:
            with args.replay.open(encoding="utf-8") as f:
                data = report(json.loads(line) for line in f if line.strip())
        else:
            data = report()
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        p.error("invalid checkpoint trace or task context")
    print(json.dumps(data, indent=2))
    return int(data["passed"] != data["total"])


if __name__ == "__main__":
    raise SystemExit(main())
