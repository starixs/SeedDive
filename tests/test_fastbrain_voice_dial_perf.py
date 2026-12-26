"""Offline regressions for the voice path from confirmed onset through reconnect."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from freefall import raixis_auth as auth
from freefall.skydive.adapters import qwen_realtime as wire
from test_fastbrain_full_duplex_e2e import SILENCE, live, make_lock, until, uploaded
from test_skydive_ws_window import _Peer
from test_skydive_hosted import MODEL

pytest_plugins = ["test_hosted_dial"]


@pytest.mark.parametrize("status", [401, 403])
def test_account_reuse_and_upgrade_denial(dial, monkeypatch, status):
    clients = Mock(wraps=auth._http_client)
    monkeypatch.setattr(auth, "_http_client", clients)

    async def run():
        adapter = dial.adapter
        for _ in range(2):
            await adapter.open("prompt")
            await adapter.disconnect_idle()
        assert dial.accounts == ["Bearer saved"]
        dial.ws.append(status)
        if status == 401:
            await adapter.open("prompt")
            dial.refresh.assert_called_once()
            assert dial.accounts == ["Bearer saved", "Bearer new"]
        else:
            with pytest.raises(wire.HostedError, match="开通"):
                await adapter.open("prompt")
            await adapter.open("prompt")
            assert dial.accounts == ["Bearer saved"] * 2
        await adapter.close()
        assert clients.call_count == 1

    asyncio.run(run())


def test_account_cache_scope_and_expiry(dial, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(wire, "time", Mock(monotonic=lambda: now[0]))

    async def reconnect():
        await dial.adapter.open("prompt")
        await dial.adapter.disconnect_idle()

    async def run():
        await reconnect()
        await reconnect()
        now[0] += 301
        await reconnect()
        monkeypatch.setenv("RAIXIS_ACCESS_TOKEN", "other")
        await reconnect()
        monkeypatch.delenv("RAIXIS_ACCESS_TOKEN")
        await reconnect()
        monkeypatch.setattr(auth, "api_base", lambda *args: "https://other.invalid")
        await reconnect()
        assert dial.accounts == ["Bearer saved"] * 2 + ["Bearer other"] + ["Bearer saved"] * 2
        fetch = Mock(return_value={"realtime_models": [MODEL]})
        monkeypatch.setattr(auth, "fetch_account", fetch)
        await reconnect()
        await reconnect()
        fetch.assert_called_once()
        dial.adapter.model = "unavailable"
        with pytest.raises(wire.HostedError, match="开通"):
            await reconnect()
        assert fetch.call_count == 2
        await dial.adapter.close()

    asyncio.run(run())


@pytest.mark.parametrize("clear", [False, True])
def test_epoch_change_before_pump_wakes(monkeypatch, caplog, clear):
    async def run():
        peer = _Peer()
        async with live(monkeypatch, [peer]) as (agent, _, mic, dial):
            await mic.feed(5)
            await until(lambda: uploaded(peer))
            duplex = agent.duplex
            transport = duplex.transport
            turn = transport._turn
            duplex.active = duplex.current
            # Wake the pump only after the epoch changes, while async cleanup is waiting for the lock.
            if clear:
                cleanup = asyncio.create_task(duplex.clear_active_audio())
            await duplex.send(duplex.active, b"xx")
            async with transport._lock:
                if not clear:
                    cleanup = duplex.retire("takeover")
                await asyncio.gather(turn.task, return_exceptions=True)
            await cleanup
            assert "lazy_transport_pump_failed" not in caplog.text
            assert turn.task.cancelled()
            assert not uploaded(peer).endswith(b"xx")
            if clear:
                assert agent.adapter._ws is peer and not peer.transport.abort.called
                assert peer.sent[-1]["type"] == "input_audio_buffer.clear"
                await duplex.send(duplex.active, b"yy")
                await until(lambda: uploaded(peer).endswith(b"yy"))
                assert dial.call_count == 1
            else:
                assert agent.adapter._ws is None and peer.transport.abort.called

    asyncio.run(run())


@pytest.mark.parametrize("trailing_silence", [False, True])
def test_short_noise_never_starts_unavailable_probe(monkeypatch, trailing_silence):
    async def run():
        lock = make_lock(lambda _: pytest.fail("too short for inference"))
        async with live(monkeypatch, [], lock) as (agent, _, mic, dial):
            duplex = agent.duplex
            duplex.recognizer = None
            monkeypatch.setattr(duplex, "has_bundled_speech", lambda: False)
            transcribe = AsyncMock(return_value=None)
            monkeypatch.setattr(duplex, "transcribe", transcribe)
            await mic.feed(22)
            if trailing_silence:
                await mic.feed(30, SILENCE)
            else:
                agent.flush_audio()
            await duplex.events.join()
            assert lock.state.reason == "too_short"
            assert not transcribe.called
            dial.assert_not_called()

    asyncio.run(run())


def test_short_local_stop_still_precedes_too_short(monkeypatch):
    async def run():
        lock = make_lock(lambda _: pytest.fail("stop must stay local"))
        async with live(monkeypatch, [], lock) as (agent, _, mic, dial):
            await mic.say("停", n=10)
            assert lock.state.status == "fast_stop"
            dial.assert_not_called()

    asyncio.run(run())
