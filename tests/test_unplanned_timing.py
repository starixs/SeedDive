"""A line no model request produced (an instant command, MCP or Live act,
Insert, a routine replay, a pointer sub-line, a release) reports transport,
inference and line as not measured: None in its clocks and null in
clock.report, as the protocol says, never a measured-looking 0 ms.
Synthetic only: no capture, input, model service or network."""

import asyncio

from freefall.clock import ActionTiming
from freefall.providers.fake import FakeProvider
from brain_host import as_brain_host
from test_pointer import ScriptedPointer, brain_with
from test_routines import app
from test_routine_steps import BUTTON, FIELD

NOT_MEASURED = ("transport", "inference", "line")


def test_an_unplanned_timing_measures_only_what_happened():
    c = ActionTiming.unplanned(1, 0, "scroll 64 48 0 360", 10.0, 10.25)
    c.dispatched_t = 10.5
    clocks = c.clocks()
    assert all(clocks[k] is None for k in NOT_MEASURED)
    assert clocks["observation"] == 250.0 and clocks["dispatch"] == 250.0 and clocks["total"] == 500.0
    assert "net=- inf=- line=-" in c.format()
    # Control: a model that answered at once is a measured zero, still distinct.
    measured = ActionTiming(1, 0, "click 1 1", 10.0, 10.25, 10.25, 10.25, 10.25).clocks()
    assert measured["transport"] == measured["inference"] == measured["line"] == 0.0


def test_pointer_sub_lines_report_no_model_time_and_the_planned_line_still_does(monkeypatch):
    from freefall.types import Frame
    from test_pointer import H, W, masked_jpeg

    as_brain_host(monkeypatch, "macos")
    pointer = ScriptedPointer(["move 150 100", "click 200 150"])
    brain, _, _ = brain_with(pointer, 'point "Click the Search button"\ndone "ok"\n')
    orig = brain.executor.execute

    async def execute(cmd, frame):
        res = await orig(cmd, frame)
        if cmd.verb == "click":
            brain.ring.push(Frame(masked_jpeg(outside=True), W, H, brain.clock.now()))
        return res

    brain.executor.execute = execute
    result = asyncio.run(brain.run("search"))
    subs = [t for t in result.timings if "  [point " in t.command]
    assert len(subs) == 2
    for t in subs:
        clocks = t.clocks()
        assert all(clocks[k] is None for k in NOT_MEASURED), (t.command, clocks)
        assert clocks["observation"] is not None
    planned = [t for t in brain.timings if t.command.startswith("point ")]
    assert planned and all(t.clocks()["inference"] is not None for t in planned)


def test_a_routine_replay_reports_no_model_time(tmp_path, monkeypatch):
    async def run():
        async with app(tmp_path, monkeypatch) as first:
            planner = FakeProvider(script=['type #1 "Jev"\npress #2\ndone "searched"\n'])
            monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
            done = await first.ask("search for Jev")
            planned = first.data("clock.report")
        async with app(tmp_path, monkeypatch) as second:
            await second.register(done["routine"])
            second.frame(dict(FIELD, n=9), dict(BUTTON, n=7))
            second.after = lambda client: client.frame(dict(BUTTON, n=8))
            replay = await second.ask("run weekly report")
            assert replay["state"] == "done" and len(planner.calls) == 1  # no planner request for the replay
            return planned, second.data("clock.report")

    planned, replayed = asyncio.run(run())
    assert len(replayed) == 2
    assert all(r["net"] is None and r["inf"] is None and r["line"] is None for r in replayed)
    assert all(r["obs"] is not None and r["disp"] is not None for r in replayed)
    # Control: the run that saved it was planned, and its inference was measured.
    assert planned and all(r["inf"] is not None for r in planned)
