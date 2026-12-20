"""A planner whose every line is rejected by the parser, or that writes only
prose, runs nothing, like the refused lines of public #1226. Such a turn was
never counted: the run used up every turn and ended as max_turns. Now it
counts toward the same streak as a refused turn, in every mode, and the run
stops as stuck after REFUSED_TURNS_LIMIT turns in a row with a reason that
names the cause. A turn of only say or wait lines stays neutral, and Guide
refusals stay uncounted.

No TCP, model or OS input: the real local Brain with a fake planner and the
dry-run backend.
"""

import asyncio
import json
from dataclasses import replace

import pytest
from brain_host import as_brain_host
from test_background_recovery import planner, refuse
from test_brain import make
from test_server import ack, client, send, until

from freefall.brain import RunResult
from freefall.brain.loop import MIXED_STUCK, RAN_BEFORE, REFUSED_STUCK, REFUSED_TURNS_LIMIT, UNREAD_STUCK
from freefall.server.session import failure_message

REJECTED = "Scroll down to see more results.\n"  # a scroll line with no amount: rejected
PROSE = "The page is still loading, so I will look again.\n"  # no command at all
REFUSED = "press win+r\n"  # a system shortcut: Background mode refuses it
DONE = 'done "ok"\n'


def run(script, max_turns=8, **cfg):
    brain, provider, backend, _ = make(script, max_turns=max_turns, **cfg)
    result = asyncio.run(brain.run("search for shoes"))
    return result, len(provider.calls), backend


def background(monkeypatch, script, max_turns=8, **cfg):
    as_brain_host(monkeypatch, "windows")
    return run(script, max_turns, background=True, platform="windows", **cfg)


def clicks(backend):
    return [e.kind for e in backend.posted].count("mouse_down")


def test_rejected_only_turns_stop_early():
    result, turns, backend = run([REJECTED] * 8)
    assert backend.posted == []  # nothing ran
    assert turns == REFUSED_TURNS_LIMIT < 8
    assert result.status == "stuck"
    assert result.error == f"{UNREAD_STUCK} in {REFUSED_TURNS_LIMIT} turns in a row, so nothing ran on the desktop"
    assert "scroll" not in result.error.lower()  # no model text in the reason


def test_prose_only_turns_stop_early():
    result, turns, backend = run([PROSE] * 8)
    assert backend.posted == []
    assert turns == REFUSED_TURNS_LIMIT
    assert result.status == "stuck"
    assert result.error == f"{UNREAD_STUCK} in {REFUSED_TURNS_LIMIT} turns in a row, so nothing ran on the desktop"


def test_rejected_lines_with_skipped_lines_after_them_count_too():
    # The click after the rejected line is skipped, so nothing of the turn ran.
    result, turns, backend = run([REJECTED + "click 10 10\n"] * 8)
    assert backend.posted == []
    assert turns == REFUSED_TURNS_LIMIT and result.status == "stuck"


def test_rejected_then_done_finishes():
    result, turns, _ = run([REJECTED, DONE])
    assert result.status == "done" and turns == 2


def test_a_valid_click_resets_the_count():
    script = [REJECTED, REJECTED, "click 10 10\n", PROSE, REJECTED, DONE]
    result, turns, backend = run(script)
    assert result.status == "done" and turns == 6
    assert clicks(backend) == 1


def test_say_and_wait_only_turns_stay_neutral():
    # wait-only turns neither count nor reset: two rejected turns, then waits,
    # then a third rejected turn is the limit.
    result, turns, _ = run([REJECTED, REJECTED, "wait 0.01\n", "wait 0.01\n", REJECTED, DONE])
    assert result.status == "stuck" and turns == 5
    # A say-only turn is a question to the user: the run ends as asked, not stuck.
    result, turns, _ = run([REJECTED, REJECTED, 'say "Which size?"\n', DONE])
    assert result.status == "asked" and turns == 3


def test_refused_only_turns_still_stop_with_the_refusal_reason(monkeypatch):
    result, turns, backend = background(monkeypatch, [REFUSED] * 8)
    assert backend.posted == []
    assert turns == REFUSED_TURNS_LIMIT and result.status == "stuck"
    assert result.error == f"{REFUSED_STUCK} in {REFUSED_TURNS_LIMIT} turns in a row, so nothing ran on the desktop"


def test_refused_and_rejected_turns_share_one_streak(monkeypatch):
    result, turns, backend = background(monkeypatch, [REFUSED, REJECTED, PROSE, DONE])
    assert backend.posted == []
    assert turns == REFUSED_TURNS_LIMIT and result.status == "stuck"
    assert result.error == f"{MIXED_STUCK} in 3 turns in a row, so nothing ran on the desktop"


@pytest.mark.parametrize("line", ['task add "review the draft"\n', 'note "checked the draft"\n'])
def test_a_task_list_change_is_not_called_nothing_ran(monkeypatch, line):
    """A task add or note changes the task list, not the desktop. Three
    turns of one and a refused shortcut stop as before, and the reason says
    every desktop line was refused and nothing ran on the desktop, not that
    nothing ran at all: a retry that took it literally would add the to-do
    again (#2030 review)."""
    as_brain_host(monkeypatch, "windows")
    brain, provider, backend, _ = make([line + REFUSED] * 8, max_turns=8, background=True, platform="windows")
    result = asyncio.run(brain.run("search for shoes"))
    assert backend.posted == [] and len(provider.calls) == REFUSED_TURNS_LIMIT
    assert result.status == "stuck"
    assert result.error == f"{REFUSED_STUCK} in {REFUSED_TURNS_LIMIT} turns in a row, so nothing ran on the desktop"
    if line.startswith("task"):
        assert [t.title for t in brain.tasks.list()].count("review the draft") == REFUSED_TURNS_LIMIT
    # Not "every line was refused": the task add ran. Every desktop line was.
    assert failure_message(result).startswith(
        "Stopped: every planned desktop line was refused for several turns, so nothing ran on the desktop "
    )


def test_guide_refusals_are_still_not_counted():
    # Guide mode refuses every action line; the run gets every turn, as before.
    result, turns, backend = run(["click 10 10\n"] * 5, max_turns=5, guide=True)
    assert backend.posted == []
    assert turns == 5 and result.status == "max_turns"


def test_guide_rejected_only_turns_stop_early():
    result, turns, _ = run([REJECTED] * 8, guide=True)
    assert turns == REFUSED_TURNS_LIMIT and result.status == "stuck"
    assert result.error.startswith(UNREAD_STUCK)


def test_the_app_says_why_nothing_ran():
    """The overlay, History and brain.log text: never the repeat guard's
    'kept repeating', since no action ran, and no model text."""
    told = {
        cause: failure_message(RunResult("stuck", error=f"{cause} in 3 turns in a row, so nothing ran on the desktop"))
        for cause in (UNREAD_STUCK, MIXED_STUCK, REFUSED_STUCK)
    }
    assert told[UNREAD_STUCK] == (
        "Stopped: for several turns the model wrote no line StarDive could run, so nothing ran on the desktop "
        "(only text, or lines it does not accept)"
    )
    assert told[MIXED_STUCK] == (
        "Stopped: for several turns every planned desktop line was refused or could not be read, so nothing ran on the desktop"
    )
    assert told[REFUSED_STUCK].startswith("Stopped: every planned desktop line was refused for several turns")
    assert not any("repeating" in text for text in told.values())
    # A real stuck run says what the app now tells the user.
    result, _, _ = run([PROSE] * 8)
    assert failure_message(result) == told[UNREAD_STUCK]
    # The repeat guard keeps its own text.
    repeat = RunResult("stuck", error="the same actions ran 3 turns in a row without finishing: click 1 1")
    assert failure_message(repeat) == "Stopped: the same actions kept repeating without progress"


CLICK = "click 10 10\n"
# The click runs: not dry-run, and no early done check on the stand-in decider.
LIVE = dict(dry_run=False, early_done_threshold=None)


def test_after_an_earlier_action_the_reason_says_only_the_last_turns_ran_nothing():
    """A caller deciding whether to retry must not read "nothing ran" as the
    whole run doing nothing: the reason, which the CLI prints in its result
    line, and the app's task note both say the earlier turn did act."""
    result, turns, backend = run([CLICK] + [PROSE] * 7, **LIVE)
    assert clicks(backend) == 1
    assert turns == 1 + REFUSED_TURNS_LIMIT and result.status == "stuck"
    assert (
        result.error
        == f"{UNREAD_STUCK} in the last 3 turns, so nothing ran on the desktop in them; 1 desktop action {RAN_BEFORE}"
    )
    assert failure_message(result) == (
        "Stopped: for several turns the model wrote no line StarDive could run, so nothing ran on the desktop in them, "
        "after earlier desktop actions ran (only text, or lines it does not accept)"
    )


def test_with_no_earlier_action_the_reason_still_says_nothing_ran():
    result, _, _ = run([PROSE] * 8)
    assert result.error == f"{UNREAD_STUCK} in 3 turns in a row, so nothing ran on the desktop"
    assert RAN_BEFORE not in result.error
    assert failure_message(result).endswith("so nothing ran on the desktop (only text, or lines it does not accept)")


def test_earlier_actions_are_counted_and_refused_lines_are_not(monkeypatch):
    # Two clicks ran; the refused lines after them were handed to the
    # dispatcher (result.commands counts them) but never sent.
    result, turns, backend = background(monkeypatch, [CLICK, CLICK, REFUSED, REFUSED, REFUSED, DONE], **LIVE)
    assert clicks(backend) == 2
    assert turns == 5 and result.status == "stuck"
    assert result.commands > 2
    assert (
        result.error
        == f"{REFUSED_STUCK} in the last 3 turns, so nothing ran on the desktop in them; 2 desktop actions {RAN_BEFORE}"
    )
    assert failure_message(result).startswith(
        "Stopped: every planned desktop line was refused for several turns, so nothing ran on the desktop in them, after earlier desktop actions ran"
    )


def test_mixed_stop_after_an_action_says_so_too(monkeypatch):
    result, _, _ = background(monkeypatch, [CLICK, REFUSED, REJECTED, PROSE, DONE], **LIVE)
    assert (
        result.error
        == f"{MIXED_STUCK} in the last 3 turns, so nothing ran on the desktop in them; 1 desktop action {RAN_BEFORE}"
    )
    assert failure_message(result) == (
        "Stopped: for several turns every planned desktop line was refused or could not be read, "
        "so nothing ran on the desktop in them, after earlier desktop actions ran"
    )


def test_a_dry_run_click_did_not_run():
    """Dry-run: the click is replayed and answered ok, but nothing reaches the
    desktop, so the stop after three prose turns says nothing ran."""
    result, turns, backend = run([CLICK] + [PROSE] * 7, early_done_threshold=None)
    assert clicks(backend) == 1  # the recording backend took it; dry-run posts no input
    assert turns == 1 + REFUSED_TURNS_LIMIT and result.status == "stuck"
    assert result.error == f"{UNREAD_STUCK} in 3 turns in a row, so nothing ran on the desktop"
    assert failure_message(result).endswith("so nothing ran on the desktop (only text, or lines it does not accept)")


def test_dry_run_clicks_before_refused_turns_did_not_run(monkeypatch):
    result, _, _ = background(monkeypatch, [CLICK, CLICK, REFUSED, REFUSED, REFUSED, DONE], early_done_threshold=None)
    assert result.status == "stuck"
    assert result.error == f"{REFUSED_STUCK} in 3 turns in a row, so nothing ran on the desktop"
    assert "after earlier desktop actions ran" not in failure_message(result)


def test_an_action_the_client_refused_did_not_run():
    """The app's brain goes on after a line the client refused (Background or
    Dry-run: no_target_app, nothing posted). That click did not run, so the
    stop after it still says nothing ran."""
    brain, provider, backend, _ = make([CLICK] + [PROSE] * 7, max_turns=8)
    brain.stops_on_refused_line = False  # as SessionBrain: it recovers on each line
    real = brain.executor.execute

    async def refused(cmd, frame):
        res = await real(cmd, frame)
        return replace(res, events=[], error="no_target_app") if cmd.verb == "click" else res

    brain.executor.execute = refused
    result = asyncio.run(brain.run("search for shoes"))
    assert len(provider.calls) == 1 + REFUSED_TURNS_LIMIT and result.status == "stuck"
    assert result.error == f"{UNREAD_STUCK} in 3 turns in a row, so nothing ran on the desktop"
    assert failure_message(result).endswith("so nothing ran on the desktop (only text, or lines it does not accept)")


def app_run(monkeypatch, clicks, answer, mode="background"):
    """The app's brain over real WebSocket frames: one turn of `clicks` click
    lines, then prose turns. The client answers the first click with
    `answer(ws, cmd)`; the others in that turn never reach it after a refusal."""
    as_brain_host(monkeypatch, "macos")
    seen = []
    first = [f"click {10 * (n + 1)} 10" for n in range(clicks)]
    planner(monkeypatch, [first] + [[PROSE.strip()]] * 6, seen)

    async def run():
        async with client(mode, platform="macos") as (ws, s):
            s.cfg.provider = "openrouter:test/planner"
            s.cfg.max_turns = 8
            await send(ws, "input.text.append", text="search for shoes")
            cmd = (await until(ws, "computer.commands"))["cmds"][0]
            assert cmd["line"] == first[0]
            await answer(ws, cmd)
            while True:
                msg = json.loads(await asyncio.wait_for(ws.recv(), 20))
                if msg["type"] == "computer.commands":
                    for c in msg["data"]["cmds"]:
                        await ack(ws, c)
                if msg["type"] == "error":
                    return msg["data"], len(seen)

    return asyncio.run(run())


@pytest.mark.parametrize("clicks", [1, 2, 3])
def test_lines_after_a_click_the_client_refused_did_not_run(monkeypatch, clicks):
    """The client refuses the first click (no_target_app, nothing posted) and
    the app's brain drops the turn's other clicks unsent: none of them ran, so
    the stop after three prose turns says nothing ran."""
    error, turns = app_run(monkeypatch, clicks, lambda ws, c: refuse(ws, c, "no_target_app"))
    assert error["code"] == "stuck" and turns == 1 + REFUSED_TURNS_LIMIT
    assert "after earlier desktop actions ran" not in error["message"]
    assert error["message"].endswith("so nothing ran on the desktop (only text, or lines it does not accept)")


def test_a_click_the_client_took_did_run(monkeypatch):
    error, turns = app_run(monkeypatch, 1, ack)
    assert error["code"] == "stuck" and turns == 1 + REFUSED_TURNS_LIMIT
    assert "so nothing ran on the desktop in them, after earlier desktop actions ran" in error["message"]


def test_a_click_the_dry_run_client_answered_did_not_run(monkeypatch):
    """Dry-run mode: the client answers the click ok without posting input
    (observed via dry-run), so the stop says nothing ran on the desktop."""

    async def dry_run_ok(ws, cmd):
        observed = {"via": "dry-run", "planned": [cmd["line"]]}  # as the Rust client answers in Dry-run
        await send(
            ws, "computer.command.results", results=[dict(cmd_id=cmd["cmd_id"], at=1, ok=True, observed=observed)]
        )

    error, turns = app_run(monkeypatch, 1, dry_run_ok, mode="dry-run")
    assert error["code"] == "stuck" and turns == 1 + REFUSED_TURNS_LIMIT
    assert "after earlier desktop actions ran" not in error["message"]
    assert error["message"].endswith("so nothing ran on the desktop (only text, or lines it does not accept)")
