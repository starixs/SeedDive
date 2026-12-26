"""Offline regressions for the voice path from confirmed onset through reconnect."""

import asyncio
import threading
from unittest.mock import AsyncMock, Mock

import pytest
from websockets.exceptions import ConnectionClosed
from websockets.frames import Close

from freefall import raixis_auth as auth
from freefall.live import qwen_duplex
from freefall.live.base import resample_pcm16
from freefall.skydive.adapters import qwen_realtime as wire
from test_fastbrain_full_duplex_e2e import OWNER, SILENCE, VOICE, live, make_lock, until, uploaded
from test_mac_speaker_lock import SECOND
from test_skydive_hosted import MODEL, Socket
from test_skydive_ws_window import _Peer, _Turn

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


@pytest.mark.parametrize("code", [4401, 4403])
def test_handshake_denial_forces_account_recheck(dial, monkeypatch, code):
    denied = Socket()
    denied.events[-1] = ConnectionClosed(Close(code, "denied"), None)
    monkeypatch.setattr(wire, "hosted_connect", AsyncMock(side_effect=[Socket(), denied, Socket()]))

    async def run():
        await dial.adapter.open("prompt")
        await dial.adapter.disconnect_idle()
        with pytest.raises(wire.HostedError):
            await dial.adapter.open("prompt")
        assert dial.accounts == ["Bearer saved"]
        await dial.adapter.open("prompt")
        await dial.adapter.close()
        assert dial.accounts == ["Bearer saved"] * 2
        dial.refresh.assert_not_called()

    asyncio.run(run())


def test_logout_closes_idle_account_client(dial, monkeypatch, tmp_path):
    client = auth._http_client(auth.api_base())
    monkeypatch.setattr(auth, "_http_client", Mock(return_value=client))
    auth.fetch_account(access_token="saved")
    assert not client.is_closed
    auth.logout(store=auth.FileCredentialStore(tmp_path / "session.json"))
    assert client.is_closed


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
        authorize = Mock(wraps=wire._authorize)
        monkeypatch.setattr(wire, "_authorize", authorize)
        await reconnect()
        await reconnect()
        authorize.assert_called_once_with("https://other.invalid", MODEL, "saved")
        dial.adapter.model = "unavailable"
        with pytest.raises(wire.HostedError, match="开通"):
            await reconnect()
        assert fetch.call_count == 3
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


def test_slow_speaker_verification_does_not_drop_ingress(monkeypatch):
    async def run():
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()

        def extract(samples):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(3)
            return OWNER

        peer = _Peer([_Turn("done ok")])
        lock = make_lock(extract)
        async with live(monkeypatch, [peer], lock) as (agent, _, mic, dial):

            async def packets(count):
                for _ in range(count):
                    mic.now += 0.02
                    agent.feed_audio_packet(VOICE, round(mic.now * 50), mic.now)
                    await asyncio.sleep(0)

            try:
                await packets(50)
                await asyncio.wait_for(entered.wait(), 2)
                candidate = agent.duplex.current
                # Advance the injected microphone clock 600 ms while inference is still blocked.
                await packets(30)
                assert agent.duplex.current is candidate
                assert candidate.eou.voiced_ms == 1600
                assert agent.duplex.events.empty()
                dial.assert_not_called()
                agent.flush_audio()
                await asyncio.sleep(0)
                dial.assert_not_called()
            finally:
                release.set()
            await agent.duplex.events.join()
            await until(lambda: agent.turn and agent.turn.done())
            assert uploaded(peer) == resample_pcm16(VOICE, 24000, 16000) * 80
            assert dial.call_count == 1
            assert sum(event["type"] == "input_audio_buffer.commit" for event in peer.sent) == 1

    asyncio.run(run())


def test_profile_validation_cached_until_revocation(monkeypatch):
    lock = make_lock(lambda _: OWNER)
    profile = lock._profile
    valid = Mock(wraps=profile.valid)
    monkeypatch.setattr(type(profile), "valid", valid)
    key = (1, "1")
    lock.begin_utterance(*key)
    assert asyncio.run(lock.feed_16k(*key, SECOND, voiced=True)) == "verified"
    for _ in range(50):
        assert lock.can_upload(*key)
    assert valid.call_count <= 1
    profile.vector.fill(0)
    assert not lock.can_upload(*key)
    assert not lock.can_dispatch_action(*key)


@pytest.mark.parametrize("locked, frames", [(False, 5), (True, 30), (True, 50)])
def test_empty_handshake_only_after_onset_and_authorization(monkeypatch, locked, frames):
    async def run():
        lock = make_lock(lambda _: OWNER) if locked else None
        peer = _Peer([_Turn("done ok")])
        async with live(monkeypatch, [peer], lock) as (agent, _, mic, dial):
            agent.stream_audio_live = False
            await mic.feed(frames - 1)
            dial.assert_not_called()
            await mic.feed(1)
            short = locked and frames < 50
            if short:
                dial.assert_not_called()
                # A short command verifies at final=True. Hold frame preparation until the WS is ready.
                prepare = agent.duplex.prepare_preview
                release = asyncio.Event()

                async def wait_for_frame():
                    await release.wait()
                    await prepare()

                monkeypatch.setattr(agent.duplex, "prepare_preview", wait_for_frame)
                agent.flush_audio()
            await until(lambda: peer.sent)
            assert not locked or lock.state.verified
            assert [event["type"] for event in peer.sent] == ["session.update"]
            assert not uploaded(peer)
            if short:
                release.set()
            else:
                agent.flush_audio()
            await until(lambda: agent.turn and agent.turn.done())
            assert dial.call_count == 1
            assert uploaded(peer) == resample_pcm16(VOICE, 24000, 16000) * frames

    asyncio.run(run())


@pytest.mark.parametrize("frames, busy", [(10, True), (40, False)])
def test_collecting_probe_wait_is_bounded_by_stop_eligibility(monkeypatch, frames, busy):
    async def run():
        lock = make_lock(lambda _: OWNER)
        peer = _Peer([_Turn("done ok")])
        async with live(monkeypatch, [peer], lock) as (agent, _, mic, dial):
            agent._busy = busy
            await mic.feed(frames)
            candidate = agent.duplex.current
            candidate.probe = asyncio.create_task(asyncio.Event().wait())

            wait = AsyncMock(return_value=None)
            monkeypatch.setattr(qwen_duplex, "_await_probe_bounded", wait)
            agent.flush_audio()
            await agent.duplex.events.join()
            if busy:
                wait.assert_awaited_once_with(candidate.probe, qwen_duplex.IDLE_PROBE_WAIT_S)
                assert lock.state.reason == "too_short"
                dial.assert_not_called()
            else:
                wait.assert_not_awaited()
                assert lock.state.verified
                await until(lambda: agent.turn and agent.turn.done())

    asyncio.run(run())
