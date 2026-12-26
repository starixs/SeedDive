"""Screen annotations (point/circle/arrow/highlight/clear), held-frame replies, and audio discard.

Extracted from the legacy guide test files after guide mode was removed so
non-guide annotation grammar and frame-hold invariants stay covered.
"""

import asyncio
from functools import partial
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from brain_host import as_brain_host
from freefall.act.events import HeldState
from freefall.act.executor import ExecResult
from freefall.brain import Brain, BrainConfig
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.commands import MUTATING, NORM1000, Command, LineParser, Rejected, parse_all, parse_line
from freefall.config import Config
from freefall.modes import ExecutionMode
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.server.session import HEADER, Session
from freefall.types import Frame
from test_draw import answer_all, client as draw_client
from test_elements import FIELD, SEARCH, SEND, W, H, table
from test_server import frame, send, until


@pytest.fixture(autouse=True)
def _mac_brain(monkeypatch):
    as_brain_host(monkeypatch, "macos")


def test_point_lines_parse():
    p = parse_line('point 40 18 "Search box"', width=W, height=H)
    assert isinstance(p, Command) and p.verb == "point_at" and p.args == {"x": 40, "y": 18, "label": "Search box"}
    assert parse_line("point 40 18", width=W, height=H).args["label"] == ""
    assert parse_line("point(40, 18)", width=W, height=H).verb == "point_at"
    assert parse_line("- point 40, 18: 'Here'", width=W, height=H).args["label"] == "Here"
    lane = parse_line('point "Click the Apply button"')
    assert lane.verb == "point" and lane.args["text"] == "Click the Apply button"
    for line, why in [
        ('point 500 18 "x"', "outside screenshot"),
        ("point 40 18 Search box", "optional quoted label"),
        ('point 40 18 "' + "x" * 121 + '"', "optional quoted label"),
        ("point 40", "point needs X Y"),
    ]:
        r = parse_line(line, width=W, height=H)
        assert isinstance(r, Rejected) and why in r.reason, (line, r)


def test_point_element_lines_parse_against_the_table():
    t = table(FIELD, SEARCH, dict(SEND, enabled=False))
    p = parse_line('point #1 "Type here"', elements=t)
    assert p.verb == "el_point" and p.args["el"] == 1 and p.args["table"] == "t1" and p.args["label"] == "Type here"
    assert p.raw == 'point #1 "Type here"'
    assert parse_line("point #2", elements=t).args["label"] == "Search"
    assert parse_line("point #3", elements=t).verb == "el_point"
    assert isinstance(parse_line("point #9", elements=t), Rejected)
    assert isinstance(parse_line("point #1", elements=None), Rejected)
    assert isinstance(parse_line("point #1 Type here", elements=t), Rejected)


def test_ink_lines_parse():
    assert parse_line("circle 40 18 12", width=W, height=H).args == {"x": 40, "y": 18, "r": 12}
    assert parse_line("arrow 10 80 40 18", width=W, height=H).args == {"x1": 10, "y1": 80, "x2": 40, "y2": 18}
    assert parse_line("highlight 4 10 80 16", width=W, height=H).args == {"x": 4, "y": 10, "w": 80, "h": 16}
    assert parse_line("clear").verb == "clear"
    for line in ("ink circle 40 18 12", "ink arrow 10 80 40 18", "ink highlight 4 10 80 16", "ink clear"):
        assert parse_line(line, width=W, height=H).verb == line.split()[1]
    for prose in ("Circle the total in red", "clear the field first", "Highlight what matters", "Arrow keys move it"):
        assert parse_line(prose, width=W, height=H) is None, prose
    for line, why in [
        ("circle 400 18 12", "outside screenshot"),
        ("circle 40 18 0", "positive R"),
        ("circle 40 18", "circle needs X Y R"),
        ("arrow 10 10 10 10", "two different points"),
        ("arrow 10 10 900 10", "outside screenshot"),
        ("highlight 4 10 0 16", "positive W H"),
        ("highlight 4 10 80", "highlight needs X Y W H"),
        ("ink wiggle 1 2", "ink needs"),
    ]:
        r = parse_line(line, width=W, height=H)
        assert isinstance(r, Rejected) and why in r.reason, (line, r)


def test_point_and_ink_use_the_same_grid_scaling_as_other_lines():
    p = LineParser(width=1000, height=500, space=NORM1000)
    out = p.feed(
        'point 500 500 "Middle"\ncircle 500 500 100\narrow 0 0 999 999\nhighlight 100 100 200 200\nclick 500 500\n'
    )
    point, circle, arrow, hl, click = out
    assert (point.args["x"], point.args["y"]) == (click.args["x"], click.args["y"]) == (500, 250)
    assert point.raw == 'point 500 250 "Middle"' and point.as_written == 'point 500 500 "Middle"'
    assert circle.args == {"x": 500, "y": 250, "r": 75}
    assert arrow.args == {"x1": 0, "y1": 0, "x2": 999, "y2": 499}
    assert hl.args == {"x": 100, "y": 50, "w": 200, "h": 100}
    assert hl.raw == "highlight 100 50 200 100"


@pytest.mark.parametrize("lines", [parse_all('say "x"\npoint 1 1\ncircle 1 1 1\nclear\n', width=W, height=H)])
def test_showing_lines_are_not_mutating(lines):
    assert all(c.verb not in MUTATING for c in lines)


class Recorder:
    """A command sink that records what would reach the client."""

    def __init__(self):
        self.held = HeldState()
        self.killswitch = KillSwitch()
        self.seen = []

    async def execute(self, cmd, frame):
        self.seen.append(cmd.raw)
        return ExecResult(cmd, posted_t=0.0)

    def release_all(self):
        return []


def recording_brain(script, elements=None):
    ring = FrameRing(4)
    ring.push(Frame(frame()[13:], W, H, 0.1), seq=17)
    rec = Recorder()

    class Elements:
        async def wait_for(self, seq, w, h):
            return elements

        def for_frame(self, w, h):
            return elements

    brain = Brain(
        provider=FakeProvider(script=script),
        decider=None,
        ring=ring,
        executor=rec,
        gate=SafetyGate(None, platform="macos"),
        clock=SessionClock(),
        printer=lambda _: None,
        elements=Elements() if elements else None,
        config=BrainConfig(mode=ExecutionMode.DRIVE, max_turns=3, app_response_timeout_s=0.01, verify_done=False),
    )
    return brain, rec


def test_point_snaps_to_the_smallest_element_under_it():
    t = table(FIELD, SEARCH, dict(n=5, role="AXGroup", title="Toolbar", x=0, y=0, w=128, h=40))
    brain, rec = recording_brain('point 100 18 "Go"\npoint 60 70\ndone "shown"\n', elements=t)
    try:
        asyncio.run(brain.run("where is the button"))
    finally:
        brain.tasks.close()
    assert rec.seen == ['point #2 "Go"', "point 60 70", 'done "shown"']


HELD = "frame held: Accessibility is off, so password fields cannot be hidden"


@pytest.mark.parametrize("edge", ["stream", "resumed", "label", "spoken"])
def test_reply_on_an_invalidated_frame_does_not_complete(monkeypatch, edge):
    async def run():
        s = Session(Config(provider="fake", decider="fake", log_sessions=False), ws=AsyncMock())
        try:
            await s.create(
                dict(mode="drive", modes=["drive"], target_app="Fixture", capture="app", capabilities=["draw"])
            )
            s.ring.push(Frame(b"synthetic", 64, 48, 0))
            s.request = AsyncMock(return_value={"ok": True})
            s.emit = AsyncMock()
            model = FakeProvider()

            async def stream(*args, **kwargs):
                if edge != "label":
                    s.note_frames_held(HELD)
                    if edge == "resumed":
                        s.note_frames_held(None)
                        data = BytesIO()
                        Image.new("RGB", (64, 48), "green").save(data, "JPEG")
                        s.media(HEADER.pack(1, 0.5, 2) + data.getvalue())
                yield 'say "A heading"\n' if edge == "spoken" else 'answer "A heading"\n'

            async def label(value):
                if edge == "label" and value == "Working":
                    s.note_frames_held(HELD)

            s.label = label
            model.stream = stream
            monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: model)
            # Patch the constructor used by Session. A dataclass initializer
            # already captured its defaults, so changing the class attribute
            # leaves the full 30-second hold in every scenario.
            monkeypatch.setattr("freefall.server.session.BrainConfig", partial(BrainConfig, frames_held_max_s=0.05))
            task = await s.start("Read the heading", user=True)
            await s.job
            status = await s.call("task_status", id=task["task_id"])
            assert status["outcome"] == status["state"] == "stopped"
            assert await s.call("tasks") == [status]
            s.request.assert_not_awaited()
            assert not any(call.args[0] == "say" for call in s.emit.await_args_list)
        finally:
            await s.close()

    asyncio.run(run())


def test_discard_at_approval_drops_only_that_utterance(monkeypatch):
    class Planner(FakeProvider):
        async def stream(self, messages, *, images, **kwargs):
            self.calls.append((messages[-1].content, [(f.seq, f.jpeg) for f in images]))
            yield 'done "Shown"\n'

    planner = Planner()
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
    audio = HEADER.pack(2, 0, 1) + b"\x00\x10\x00\xf0" * 40

    async def run():
        async with draw_client(target=None) as (ws, s):
            recordings = []

            async def transcribe(pcm):
                recordings.append(pcm)
                return "这两个差在哪"

            s.transcribe = transcribe
            await ws.send(audio)
            await send(ws, "input.audio.end", discard=True)
            second = HEADER.pack(2, 1, 2) + b"\x00\x20\x00\xe0" * 40
            await ws.send(second)
            await send(ws, "input.audio.end")
            await answer_all(ws, 1)
            await until(ws, "task.updated", state="done")
            assert recordings == [second[HEADER.size :]]
            assert len(planner.calls) == 1

    asyncio.run(run())
