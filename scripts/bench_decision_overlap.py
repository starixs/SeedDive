"""Measure how much delaying an early completion check changes end-to-end time.

Run with the StarDive development environment. Only the planner's second
prefill and the first step_done answer have scripted delays. The brain,
decision thresholds and safety gate are the normal ones. All events go
to an in-memory menu. See bench_decision_overlap.md for the controls.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
from collections import Counter
from dataclasses import dataclass
from functools import cache
from io import BytesIO
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch

from PIL import Image, ImageDraw

from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate
from freefall.types import Frame


@dataclass(frozen=True)
class Case:
    goal: str
    score: float | None
    expected: str
    turn2: str

    def matches(self, row: dict) -> bool:
        # An exception or a click outside the menu cannot stand in for the
        # deliberately incorrect verdict. A cancellation must hold the click.
        used = self.turn2 == "used"
        return (
            row["status"] == ("cancelled" if self.expected == "cancelled" else "done")
            and row["outcome"] == self.expected
            and row["early_probability"] == self.score
            and row["turn2"] == self.turn2
            and row["app_state"] == ("archived" if used else "menu_open")
            and row["clicks"] == (2 if used else 1)
        )


CASES = {
    "continue": Case("archived", 0.6, "completed", "used"),
    "early_finish": Case("menu_open", 0.95, "completed", "discarded"),
    "false_early_finish": Case("archived", 0.95, "incorrect", "discarded"),
    "cancel": Case("archived", None, "cancelled", "cancelled"),
}


@cache
def picture(state: str) -> bytes:
    image = Image.new("RGB", (128, 96), "white")
    draw = ImageDraw.Draw(image)
    draw.text((10, 10), "Actions", fill="black")
    if state in ("menu_open", "archived"):
        draw.text((10, 40), "Archive" if state == "menu_open" else "Archived", fill="black")
    out = BytesIO()
    image.save(out, "JPEG")
    return out.getvalue()


class Menu(Executor):
    """Score the state reached by recorded pointer releases, independent of the judge."""

    def __init__(self, clock: SessionClock):
        super().__init__(DryRunBackend(), clock, live=False)
        self.state = "closed"
        self.clicks = 0
        self.ring = FrameRing()
        self.ring.push(Frame(picture(self.state), 128, 96, clock.now()))

    async def execute(self, cmd, frame):
        offset = len(self.backend.posted)
        result = await super().execute(cmd, frame)
        if result.error or result.posted_t is None:
            return result
        for event in self.backend.posted[offset:]:
            if event.kind != "mouse_up":
                continue
            self.clicks += 1
            if self.state == "closed" and 8 <= event.x < 80 and 8 <= event.y < 28:
                self.state = "menu_open"
            elif self.state == "menu_open" and 8 <= event.x < 80 and 38 <= event.y < 58:
                self.state = "archived"
            else:
                self.state = "unexpected"
            # A changed frame after the post, even when the system clock ties.
            t = max(self.clock.now(), math.nextafter(result.posted_t, math.inf))
            self.ring.push(Frame(picture(self.state), 128, 96, t))
        return result


class Planner(FakeProvider):
    def __init__(self, prefill_ms: int):
        super().__init__(script=["click 20 15\n", 'click 20 45\ndone "Archived"\n'])
        self.prefill_ms = prefill_ms
        self.started = asyncio.Event()
        self.start: int | None = None
        self.token: int | None = None
        self.end: int | None = None
        self.exhausted = False

    async def stream(self, *args, **kwargs):
        second = len(self.calls) == 1
        if second:
            self.first_token_s = self.prefill_ms / 1000
            self.start = perf_counter_ns()
            self.started.set()
        try:
            async for chunk in super().stream(*args, **kwargs):
                if second and chunk and self.token is None:
                    self.token = perf_counter_ns()
                yield chunk
            if second:
                self.exhausted = True
        finally:
            if second:
                self.end = perf_counter_ns()


class Judge(FakeDecider):
    def __init__(self, score: float | None, delay_ms: int):
        super().__init__({"risk": 0, "step_done": 0.95, "needs_replan": 0})
        self.score = score
        self.answer: float | None = None
        self.delay_ms = delay_ms
        self.started = asyncio.Event()
        self.start: int | None = None
        self.end: int | None = None

    async def decide(self, questions, **kwargs):
        if self.started.is_set() or [q.name for q in questions] != ["step_done"]:
            return await super().decide(questions, **kwargs)
        self.start = perf_counter_ns()
        self.started.set()
        try:
            if self.score is None:
                await asyncio.Event().wait()  # The caller cancels while both operations are pending.
            await asyncio.sleep(self.delay_ms / 1000)
            answers = await super().decide(questions, **kwargs)
            answers[0].probability = self.score
            self.answer = answers[0].probability
            return answers
        finally:
            self.end = perf_counter_ns()


async def trial(case: str, prefill_ms: int, delay_ms: int) -> dict:
    spec = CASES[case]
    planner, judge = Planner(prefill_ms), Judge(spec.score, delay_ms)
    clock = SessionClock()
    menu = Menu(clock)
    # The dry-run scheduling path never starts the overlapping check. The
    # executor is unconditionally a recorder, without a live input backend.
    brain = Brain(
        provider=planner,
        decider=judge,
        ring=menu.ring,
        executor=menu,
        gate=SafetyGate(judge, live=True),
        clock=clock,
        config=BrainConfig(dry_run=False, max_turns=2),
        printer=lambda _: None,
    )
    request = "Open the actions menu" if spec.goal == "menu_open" else "Archive the item"
    requested_cancel = False
    start = perf_counter_ns()
    try:
        async with asyncio.timeout(15), asyncio.TaskGroup() as group:
            run = group.create_task(brain.run(request))
            if case == "cancel":
                await judge.started.wait()
                await planner.started.wait()
                requested_cancel = run.cancel()
        end = perf_counter_ns()
    finally:
        brain.tasks.close()
    if run.cancelled():
        if not requested_cancel:
            raise asyncio.CancelledError
        status, outcome, turn = "cancelled", "cancelled", "cancelled"
    else:
        result = run.result()
        status = result.status
        outcome = "completed" if status == "done" and menu.state == spec.goal else "incorrect"
        turn = "used" if result.turns == 2 else "discarded"
    if planner.start is None or judge.start is None or judge.end is None:
        raise RuntimeError("expected both the second planner call and an early check")
    prefill_end = planner.token or planner.end or end
    overlap = min(prefill_end, judge.end) - max(planner.start, judge.start)
    return dict(
        status=status,
        outcome=outcome,
        goal=spec.goal,
        early_probability=judge.answer,
        early_threshold=brain.cfg.early_done_threshold,
        app_state=menu.state,
        clicks=menu.clicks,
        turn2=turn,
        stream_exhausted=planner.exhausted,
        planner_start_ms=(planner.start - start) / 1e6,
        check_start_ms=(judge.start - start) / 1e6,
        first_token_ms=None if planner.token is None else (planner.token - planner.start) / 1e6,
        elapsed_ms=(end - start) / 1e6,
        check_ms=(judge.end - judge.start) / 1e6,
        prefill_overlap_ms=max(0, overlap) / 1e6,
    )


def validate(pairs: int, check_ms: int, prefill_ms: int) -> None:
    if pairs < 1 or not (0 < check_ms <= 5000 and 0 < prefill_ms <= 5000):
        raise ValueError("use at least one pair and delays between 1 and 5000 ms")


async def benchmark(pairs: int, check_ms: int, prefill_ms: int) -> dict:
    validate(pairs, check_ms, prefill_ms)
    trials, groups = [], []
    for state in ("closed", "menu_open", "archived"):
        picture(state)
    for case, spec in CASES.items():
        for prefill in (0, prefill_ms):
            counts: Counter[str] = Counter()
            deltas, checks, overlaps = [], [], []
            for pair in range(1, pairs + 1):
                arms = [("baseline", 0), ("delayed", check_ms)]
                if pair % 2 == 0:
                    arms.reverse()
                results = {}
                for arm, delay in arms:
                    row = await trial(case, prefill, delay)
                    record = dict(case=case, prefill_ms=prefill, pair=pair, arm=arm, matches=spec.matches(row), **row)
                    trials.append(record)
                    counts[row["outcome"]] += 1
                    results[arm] = record
                if spec.expected == "completed" and all(r["matches"] for r in results.values()):
                    deltas.append(results["delayed"]["elapsed_ms"] - results["baseline"]["elapsed_ms"])
                    checks.append(results["delayed"]["check_ms"])
                    overlaps.append(results["delayed"]["prefill_overlap_ms"])
            groups.append(
                dict(
                    case=case,
                    prefill_ms=prefill,
                    counts=dict(counts),
                    expected=spec.expected,
                    completed_pairs=len(deltas),
                    median_delta_ms=median(deltas) if deltas else None,
                    median_check_ms=median(checks) if checks else None,
                    median_overlap_ms=median(overlaps) if overlaps else None,
                )
            )
    ok = all(r["matches"] for r in trials)
    return dict(
        schema="decision-overlap-v1",
        pairs=pairs,
        check_ms=check_ms,
        prefill_ms=prefill_ms,
        groups=groups,
        trials=trials,
        ok=ok,
    )


def table(report: dict) -> str:
    lines = [
        f"Scripted early check +{report['check_ms']} ms. Medians in ms for correctly completed pairs only.",
        "Case                 prefill   completed  cancelled  incorrect  pairs    check  overlap    delta",
    ]
    for group in report["groups"]:
        counts = group["counts"]
        times = [group[f"median_{metric}_ms"] for metric in ("check", "overlap", "delta")]
        values = ["n/a" if t is None else f"{t:.2f}" for t in times]
        lines.append(
            f"{group['case']:<20} {group['prefill_ms']:>7} {counts.get('completed', 0):>11}"
            f" {counts.get('cancelled', 0):>10} {counts.get('incorrect', 0):>10} {group['completed_pairs']:>6}"
            + "".join(f" {value:>8}" for value in values)
        )
    lines.append(
        "Controls matched (including the expected false finish)."
        if report["ok"]
        else "Unexpected result. See --json for mismatched trials."
    )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__.splitlines()[0], formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    parser.add_argument("--pairs", type=int, default=4, help="pairs per case and prefill setting")
    parser.add_argument("--check-ms", type=int, default=100, help="extra delay before the first step_done answer")
    parser.add_argument("--prefill-ms", type=int, default=250, help="second turn prefill to test alongside zero delay")
    parser.add_argument("--json", action="store_true", help="print the groups and individual trials as JSON")
    args = parser.parse_args()
    try:
        validate(args.pairs, args.check_ms, args.prefill_ms)
    except ValueError as exc:
        parser.error(str(exc))
    # A real Brain takes its normal acting lock, in this fixture's disposable home.
    with TemporaryDirectory() as home, patch.dict(os.environ, HOME=home, USERPROFILE=home):
        report = asyncio.run(benchmark(args.pairs, args.check_ms, args.prefill_ms))
    print(json.dumps(report, indent=2, allow_nan=False) if args.json else table(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
