"""Direct replies still pass through the gate and normal command receipts."""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from freefall.config import Config
from freefall.server.session import Session
from freefall.types import Frame


@asynccontextmanager
async def connected():
    s = Session(Config(provider="fake", decider="fake"), ws=object())
    events = []

    async def emit(kind, **data):
        events.append((kind, data))
        if kind == "computer.commands":
            for cmd in data["cmds"]:
                assert cmd["mode"] == "drive"
                s.resolve(cmd["cmd_id"], {"ok": True})

    s.emit = emit
    try:
        await s.create({"mode": "drive", "target_app": "fixture.editor"})
        s.ring.push(Frame(b"jpeg", 100, 100, s.clock.now()), seq=2)
        s.elements.receive({"table": "previous", "frame_seq": 1, "frame": [100, 100], "elements": []})
        events.clear()
        yield s, events
    finally:
        await s.close()


@pytest.mark.parametrize("lines", [['say "Which list?"'], [r'say "Use #1 and \"Next\""', 'say "Ready"']])
def test_spoken_batch_does_not_wait_for_another_table(lines):
    async def run():
        async with connected() as (s, events):
            s.elements.wait_for = AsyncMock(return_value=None)
            await s.call("act", lines=lines)
            s.elements.wait_for.assert_not_awaited()
            spoken = [data["text"] for kind, data in events if kind == "say"]
            assert spoken == (["Which list?"] if len(lines) == 1 else ['Use #1 and "Next"', "Ready"])
            kinds = [k for k, _ in events if k != "computer.label.updated"]
            assert kinds == [
                "computer.safety.started",
                "computer.safety.finished",
                "say",
                "computer.commands",
                "clock.report",
            ] * len(lines)

    asyncio.run(run())


def test_mixed_batch_still_reads_the_table_before_speaking_and_for_each_line():
    async def run():
        async with connected() as (s, events):
            button = dict(n=1, role="AXButton", title="Details", x=10, y=10, w=20, h=20)
            s.elements.receive(dict(table="current", frame_seq=2, frame=[100, 100], elements=[button]))
            s.elements.wait_for = AsyncMock(wraps=s.elements.wait_for)
            await s.call("act", lines=['say "Details"', "click #1"])
            assert s.elements.wait_for.await_count == 3
            commands = [data["cmds"][0] for kind, data in events if kind == "computer.commands"]
            assert commands[1]["element"] == {"table": "current", "n": 1}

    asyncio.run(run())


def test_invalid_line_blocks_the_whole_batch():
    async def run():
        async with connected() as (s, events):
            s.elements.wait_for = AsyncMock(return_value=None)
            with pytest.raises(ValueError, match="invalid command batch"):
                await s.call("act", lines=['say "First"', "bogus"])
            assert not any(kind in ("say", "computer.commands") for kind, _ in events)

    asyncio.run(run())


def test_queued_stop_wins_before_a_spoken_line_is_announced():
    async def run():
        async with connected() as (s, events):
            started = asyncio.Event()
            original = s.brain

            def brain(*args, **kwargs):
                started.set()
                return original(*args, **kwargs)

            s.brain = brain
            async with asyncio.timeout(2):
                pending = asyncio.create_task(s.call("act", lines=['say "First"']))
                await started.wait()
                await s.stop()
                with pytest.raises(ValueError, match="interrupted"):
                    await pending
            assert all(kind == "computer.label.updated" for kind, _ in events)

    asyncio.run(run())
