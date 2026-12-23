"""A stopped Skydive upgrade must not publish state into the next run."""

import asyncio
from types import SimpleNamespace

import pytest

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent

from test_skydive_hosted import DIRECT, SPEC, wire
from test_skydive_hosted import gateway as gateway


@pytest.fixture(params=[SPEC, DIRECT])
def provider(request, gateway, monkeypatch):
    if request.param == DIRECT:
        gateway.official = False
        monkeypatch.setattr(Config, "api_key", lambda *a: "byok")
        monkeypatch.setenv("STARDIVE_SKYDIVE_DB", ":memory:")
        monkeypatch.setattr(wire, "ws_connect", gateway.connect)
    return request.param


@pytest.mark.parametrize("late_failure", [False, True])
def test_cold_stop_ack_before_restart(gateway, monkeypatch, late_failure, provider):
    s = gateway.s
    states = gateway.client.states
    off = {"on": False, "provider": provider}

    async def run():
        started = asyncio.Event()
        release = asyncio.Event()

        async def connect(*args, **kwargs):
            started.set()
            await release.wait()
            if late_failure:
                raise OSError("stale upgrade")
            return await gateway.connect(*args, **kwargs)

        monkeypatch.setattr(wire, "hosted_connect" if provider == SPEC else "ws_connect", connect)
        opening = asyncio.create_task(s.live_start(provider))
        await asyncio.wait_for(started.wait(), 2)
        await s.live_stop()
        await s.live_stop()
        assert states == [off]

        monkeypatch.setattr(wire, "hosted_connect" if provider == SPEC else "ws_connect", gateway.connect)
        await s.live_start(provider)
        current = s.live
        assert current is not None
        assert states[1]["on"] and states[1]["provider"] == provider
        release.set()
        await opening
        assert s.live is current and len(states) == 2
        assert not gateway.client.commands
        if not late_failure:
            assert gateway.calls[-1][2].closed
        await s.live_stop()
        await s.live_stop()
        assert states[2:] == [off]

    asyncio.run(run())


@pytest.mark.parametrize("end", ["close", "guard", "cancel", "stop"])
def test_unpublished_agent_released(gateway, monkeypatch, provider, end):
    s = gateway.s
    start = QwenDirectLiveAgent.start
    agents = []

    async def run():
        ready = asyncio.Event()
        release = asyncio.Event()

        async def paused(agent):
            agents.append(agent)
            await start(agent)
            ready.set()
            await release.wait()

        monkeypatch.setattr(QwenDirectLiveAgent, "start", paused)
        opening = asyncio.create_task(s.live_start(provider))
        await asyncio.wait_for(ready.wait(), 2)
        if end == "close":
            await s.close()
        elif end == "guard":
            s.frame_guard = SimpleNamespace(tripped=True)
        elif end == "cancel":
            opening.cancel()
        else:
            await s.live_stop()
        release.set()
        if end == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await opening
        else:
            await opening
        assert s.live is None
        (agent,) = agents
        assert gateway.calls[0][2].closed
        assert agent._worker.done() and agent._write_worker.done()
        if provider == DIRECT:
            assert agent.flywheel._worker.done()
        await s.live_stop()
        assert gateway.client.states == ([] if end == "close" else [{"on": False, "provider": provider}])

    asyncio.run(run())


def test_cancel_during_live_ack(gateway, monkeypatch, provider):
    s = gateway.s
    emit = s.emit

    async def run():
        sending = asyncio.Event()

        async def pause(kind, **data):
            if kind == "live.state" and data["on"]:
                sending.set()
                await asyncio.Future()
            await emit(kind, **data)

        monkeypatch.setattr(s, "emit", pause)
        opening = asyncio.create_task(s.live_start(provider))
        await asyncio.wait_for(sending.wait(), 2)
        agent = s.live
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await opening
        assert s.live is None and gateway.calls[0][2].closed
        assert agent._worker.done()
        assert gateway.client.states == [{"on": False, "provider": provider}]

    asyncio.run(run())
