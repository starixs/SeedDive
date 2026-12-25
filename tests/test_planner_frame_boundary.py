"""A Private planner must recheck every image after a capture hold or Stop."""

import asyncio
import json
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from freefall.commands import parse_line
from freefall.config import Config
from freefall.providers.fake import FakeProvider
from freefall.server.session import HEADER, Session

HELD = "frame held: focused password field has no bounds"


def push(session, seq):
    data = BytesIO()
    Image.new("RGB", (64, 48), (seq, 0, 0)).save(data, "JPEG")
    session.media(HEADER.pack(1, 0.5, seq) + data.getvalue())


async def setup():
    s = Session(Config(provider="fake", decider="fake", frames_per_turn=4, log_sessions=False), ws=AsyncMock())
    await s.create(dict(mode="drive", modes=["drive"], capture="app", target_app="Fixture", capabilities=["draw"]))
    s.request = AsyncMock(return_value={"ok": True})
    received = []
    model = FakeProvider()

    async def stream(messages, *, images, **kw):
        received.append(["zoom" if f.label else f.seq for f in images])
        yield 'answer "A heading"\ndone "ok"\n'

    model.stream = stream
    b = s.brain(planning=True, model=model)
    b.cfg.max_turns = 1
    b.cfg.verify_done = False
    b.cfg.frames_held_max_s = 0
    return s, b, received


@pytest.mark.parametrize("recover", [False, True])
def test_hold_arrives_while_the_planner_waits_for_elements(recover):
    async def run():
        s, b, received = await setup()
        try:
            push(s, 1)

            async def read(seq, width, height, **_kw):
                if seq == 1:
                    s.note_frames_held(HELD)
                    if recover:
                        s.note_frames_held(None)
                        push(s, 2)

            b.elements.wait_for = read
            result = await b.run("Read the heading")
            if recover:
                assert received == [[2]] and result.status == "done"
            else:
                assert not received and result.status != "done"
                assert HELD in (result.error or result.summary)
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("boundary", ["hold", "stop", "none"])
def test_history_and_inspect_keep_only_images_from_the_current_capture(boundary):
    async def run():
        s, b, received = await setup()
        try:
            push(s, 1)
            command = parse_line("inspect 0 0 8 8", width=64, height=48)
            b._inspect(command, s.ring.newest())
            if boundary == "hold":
                s.note_frames_held(HELD)
                push(s, 2)
                s.note_frames_held(None)
            elif boundary == "stop":
                await s.stop()
                after = s.clock.now() + 1
                s.clock.now = lambda: after
            push(s, 3)
            await s.fresh()
            b._inspect(command, s.ring.newest())
            push(s, 4)
            result = await b.run("Read the heading")
            assert result.status == "done"
            expected = [1, 3, 4, "zoom", "zoom"] if boundary == "none" else [3, 4, "zoom"]
            assert received == [expected]
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "scenario, usable",
    [
        ("before", False),
        ("during", False),
        ("old_update", False),
        ("early_update", False),
        ("confirmed", True),
        ("new", True),
        ("evicted", True),
    ],
)
def test_only_use_tables_confirmed_in_the_current_capture(scenario, usable):
    async def run():
        s, b, _ = await setup()

        async def table(seq, unchanged=False):
            payload = dict(table="t", frame_seq=seq, frame=[64, 48])
            if unchanged:
                payload["unchanged"] = True
            else:
                payload["elements"] = [dict(n=1, role="AXButton", title="FixtureLabel", x=1, y=2, w=12, h=8)]
            await s.receive(json.dumps(dict(type="ax.elements", data=payload)))

        try:
            push(s, 1)
            await table(1)
            s.note_frames_held(HELD)
            push(s, 2)
            if scenario == "during":
                await table(2)
            if scenario == "early_update":
                await table(3, unchanged=True)
            s.note_frames_held(None)
            push(s, 3)
            if scenario == "old_update":
                await table(2, unchanged=True)
            if scenario in ("confirmed", "new", "evicted"):
                await table(3, unchanged=scenario == "confirmed")
            if scenario == "evicted":
                for seq in range(4, 5 + s.cfg.ring_size):
                    push(s, seq)
            wait = b.elements.wait_for
            b.elements.wait_for = lambda *args, **_kw: wait(*args, timeout=0)
            b.provider = model = FakeProvider(script='answer "A heading"\n')
            await b.run("Read the heading")
            prompt = model.calls[0]["messages"][-1].content
            assert ("FixtureLabel" in prompt) == usable
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("boundary", ["first", "normal", "hold", "stop", "before_hold", "first_hold"])
def test_an_early_table_cannot_cross_a_pause_or_stop(boundary):
    async def run():
        s, b, _ = await setup()
        try:
            if boundary not in ("first", "first_hold"):
                push(s, 1)
            if boundary in ("hold", "first_hold"):
                s.note_frames_held(HELD)
            elif boundary == "stop":
                await s.stop()
                after = s.clock.now() + 1
                s.clock.now = lambda: after
            data = dict(table="ahead", frame_seq=2, frame=[64, 48])

            async def receive(elements):
                await s.receive(json.dumps(dict(type="ax.elements", data=dict(data, elements=elements))))

            with pytest.raises(ValueError):
                await receive(None)
            await receive([dict(n=1, role="AXButton", title="EarlyLabel", x=1, y=2, w=12, h=8)])
            if boundary == "before_hold":
                s.note_frames_held(HELD)
            s.note_frames_held(None)
            push(s, 2)
            await s.fresh()
            wait = b.elements.wait_for
            b.elements.wait_for = lambda *args, **_kw: wait(*args, timeout=0)
            b.provider = model = FakeProvider(script='answer "A heading"\n')
            await b.run("Read the heading")
            prompt = model.calls[0]["messages"][-1].content
            assert ("EarlyLabel" in prompt) == (boundary in ("first", "normal"))
        finally:
            await s.close()

    asyncio.run(run())
