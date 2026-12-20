"""Live Stop must reach the tool even when the last command has finished."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from test_live import local_session

from freefall.brain import loop
from freefall.live.base import LiveEvent
from freefall.server.dispatch import SessionBrain


@pytest.mark.parametrize("during", ["dispatch", "move_back", "release_send"])
def test_stop_during_direct_command(monkeypatch, during):
    async def run():
        session, _ = local_session()
        entered = asyncio.Event()

        async def pause(*args):
            entered.set()
            await asyncio.Future()

        async def move_back(brain, why):
            brain._moving_back = True
            if during == "move_back":
                await pause()

        release = AsyncMock(side_effect=pause if during == "release_send" else None)
        monkeypatch.setattr(SessionBrain, "_release_after_stalled_move", release)
        if during == "dispatch":
            monkeypatch.setattr(SessionBrain, "_dispatch", pause)
        else:
            monkeypatch.setattr(SessionBrain, "_let_go_before_exit", move_back)

        await session.live_start()
        agent = session.live
        event = LiveEvent("tool_call", name="act", call_id="stop", args={"lines": ["press tab"]})
        call = asyncio.create_task(agent._tool(event))
        agent.tasks.add(call)
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await asyncio.wait_for(session.stop(), 2)
            assert agent._answered[event.call_id] == {"ok": False, "error": "stopped by the user"}
            assert call.cancelled()
            if during != "dispatch":
                release.assert_awaited_once()
        finally:
            call.cancel()
            await asyncio.gather(call, return_exceptions=True)
            await session.close()

    asyncio.run(run())


def test_cleanup_timeout_and_a_previously_handled_cancel_are_not_a_new_stop(monkeypatch):
    async def stalled_move(brain, why):
        brain._moving_back = True
        await asyncio.Future()

    async def run():
        session, _ = local_session()
        monkeypatch.setattr(loop, "LET_GO_TIMEOUT_S", 0)
        monkeypatch.setattr(SessionBrain, "_let_go_before_exit", stalled_move)
        release = AsyncMock()
        monkeypatch.setattr(SessionBrain, "_release_after_stalled_move", release)
        try:
            task = asyncio.current_task()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.sleep(0)
            assert await session.live_act(["press tab"]) == ["press tab (ok, simulated)"]
            release.assert_awaited_once()
        finally:
            await session.close()

    asyncio.run(run())
