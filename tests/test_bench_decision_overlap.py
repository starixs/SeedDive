"""Decision overlap must preserve the simulated outcome and compare like-for-like trials."""

import asyncio
import importlib.util
import json
import sys
from collections import defaultdict
from itertools import product
from pathlib import Path

import pytest

from freefall.commands import parse_line

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "bench_decision_overlap.py"
CASES = {
    "continue": ("done", "completed", "archived", 2, "used"),
    "early_finish": ("done", "completed", "menu_open", 1, "discarded"),
    "false_early_finish": ("done", "incorrect", "menu_open", 1, "discarded"),
    "cancel": ("cancelled", "cancelled", "menu_open", 1, "cancelled"),
}


@pytest.fixture(scope="module")
def bench():
    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend(str(SCRIPT.parent))
        spec = importlib.util.spec_from_file_location(SCRIPT.stem, SCRIPT)
        mod = importlib.util.module_from_spec(spec)
        patch.setitem(sys.modules, SCRIPT.stem, mod)
        spec.loader.exec_module(mod)
        yield mod


@pytest.mark.parametrize("x, expected", [(20, "archived"), (100, "unexpected")])
def test_menu_advances_only_on_a_click_in_the_right_place(bench, x, expected):
    menu = bench.Menu(bench.SessionClock())
    assert not menu.live and isinstance(menu.backend, bench.RecordingBackend)
    for line, state, clicks in [
        ("move 20 15", "closed", 0),
        ("click 20 15", "menu_open", 1),
        ("move 20 45", "menu_open", 1),
        (f"click {x} 45", expected, 2),
    ]:
        result = asyncio.run(menu.execute(parse_line(line), menu.ring.newest()))
        assert result.error is None and not result.injected
        assert (menu.state, menu.clicks) == (state, clicks)
        assert menu.ring.newest().jpeg == bench.picture(state)


def test_changed_frame_follows_the_post_even_if_the_clock_does_not_tick(bench, monkeypatch):
    clock = bench.SessionClock()
    monkeypatch.setattr(clock, "now", lambda: 1.0)
    menu = bench.Menu(clock)
    result = asyncio.run(menu.execute(parse_line("click 20 15"), menu.ring.newest()))
    assert menu.ring.newest().t > result.posted_t == 1.0


@pytest.mark.parametrize("case", CASES)
def test_trial_scores_the_goal_independently_of_the_done_status(bench, case):
    row = asyncio.run(bench.trial(case, prefill_ms=3, delay_ms=2))
    assert (row["status"], row["outcome"], row["app_state"], row["clicks"], row["turn2"]) == CASES[case]
    assert 0 <= row["prefill_overlap_ms"] <= row["check_ms"] <= row["elapsed_ms"]
    if row["first_token_ms"] is not None:
        assert row["prefill_overlap_ms"] <= row["first_token_ms"] <= row["elapsed_ms"]
    else:
        assert not row["stream_exhausted"] and row["turn2"] != "used"


def test_timed_out_early_check_has_no_probability_even_when_the_final_check_succeeds(bench, monkeypatch):
    decide = bench.FakeDecider.decide
    checks = 0

    async def fail_once(self, questions, **kwargs):
        nonlocal checks
        if [q.name for q in questions] == ["step_done"]:
            checks += 1
            if checks == 1:
                raise TimeoutError
        return await decide(self, questions, **kwargs)

    monkeypatch.setattr(bench.FakeDecider, "decide", fail_once)
    row = asyncio.run(bench.trial("continue", prefill_ms=0, delay_ms=0))
    assert checks >= 2 and row["outcome"] == "completed" and row["app_state"] == "archived"
    assert row["early_probability"] is None


def test_external_cancellation_reaches_the_caller_and_drains_both_operations(bench, monkeypatch):
    # Hold the check on its event, but let the caller cancel this ordinary trial.
    planner, judge = bench.Planner(0), bench.Judge(None, 0)
    monkeypatch.setattr(bench, "Planner", lambda _: planner)
    monkeypatch.setattr(bench, "Judge", lambda *_: judge)

    async def run():
        before = asyncio.all_tasks()
        task = asyncio.create_task(bench.trial("continue", prefill_ms=0, delay_ms=0))
        async with asyncio.timeout(5):
            await judge.started.wait()
            await planner.started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not (asyncio.all_tasks() - before)

    asyncio.run(run())


@pytest.fixture
def samples(bench):
    return {case: asyncio.run(bench.trial(case, prefill_ms=0, delay_ms=0)) for case in CASES}


def test_alternates_arms_and_uses_only_complete_pairs(bench, samples, monkeypatch):
    # The three valid delayed-minus-baseline differences are 18, 5 and -1.
    # The two unmatched successful arms must not be paired with each other.
    times = [(10, 28), (100, 105), (40, 39), (1, 500), (800, 2)]
    order = defaultdict(list)

    async def trial(case, prefill_ms, delay_ms):
        calls = order[case, prefill_ms]
        i = len(calls) // 2
        calls.append(delay_ms)
        if case == "continue":
            case = {(3, 0): "false_early_finish", (4, 7): "cancel"}.get((i, delay_ms), case)
        return {**samples[case], "elapsed_ms": times[i][int(delay_ms != 0)]}

    monkeypatch.setattr(bench, "trial", trial)
    report = asyncio.run(bench.benchmark(pairs=5, check_ms=7, prefill_ms=3))
    assert not report["ok"] and set(order) == set(product(CASES, (0, 3)))
    for calls in order.values():
        assert calls == [0, 7, 7, 0, 0, 7, 7, 0, 0, 7]
    assert {(g["case"], g["prefill_ms"]) for g in report["groups"]} == set(order)
    for group in (g for g in report["groups"] if g["case"] == "continue"):
        assert group["counts"] == {"completed": 8, "incorrect": 1, "cancelled": 1}
        assert group["completed_pairs"] == 3
        assert group["median_delta_ms"] == 5


@pytest.mark.parametrize(
    "bad, change",
    [("false_early_finish", {"status": "error"}), ("cancel", {"clicks": 2}), ("continue", {"early_probability": None})],
)
def test_matching_outcome_counts_cannot_mask_a_failed_trial(bench, samples, monkeypatch, bad, change):
    async def trial(case, prefill_ms, delay_ms):
        row = samples[case].copy()
        if case == bad and delay_ms:
            row.update(change)
        return row

    monkeypatch.setattr(bench, "trial", trial)
    report = asyncio.run(bench.benchmark(pairs=1, check_ms=2, prefill_ms=3))
    assert not report["ok"]
    for group in (g for g in report["groups"] if g["case"] == bad):
        assert group["completed_pairs"] == 0 and group["median_delta_ms"] is None


def test_cli_json_reports_all_attempts_including_false_positives_and_cancellation(bench, capsys, monkeypatch):
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--pairs", "1", "--check-ms", "2", "--prefill-ms", "3", "--json"])
    assert bench.main() == 0
    report = json.loads(capsys.readouterr().out)
    assert report["schema"] == "decision-overlap-v1" and report["ok"]
    rows = report["trials"]
    assert len(rows) == 16 and len(report["groups"]) == 8 and {r["pair"] for r in rows} == {1}
    assert {(r["case"], r["prefill_ms"], r["arm"]) for r in rows} == set(
        product(CASES, (0, 3), ("baseline", "delayed"))
    )
    for group in report["groups"]:
        outcome = CASES[group["case"]][1]
        assert group["counts"][outcome] == 2 and sum(group["counts"].values()) == 2
        assert group["completed_pairs"] == int(outcome == "completed")
        assert (group["median_delta_ms"] is None) == (outcome != "completed")


@pytest.mark.parametrize("flag,value", [("--pairs", "0"), ("--check-ms", "5001"), ("--prefill-ms", "-1")])
def test_invalid_arguments_do_not_start_a_trial(bench, monkeypatch, flag, value):
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), flag, value])
    monkeypatch.setattr(bench, "trial", lambda *args: pytest.fail("unexpected trial"))
    with pytest.raises(SystemExit) as error:
        bench.main()
    assert error.value.code == 2
