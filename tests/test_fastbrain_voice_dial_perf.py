"""Offline regressions for the voice path from confirmed onset through reconnect."""

import asyncio
import threading
from unittest.mock import AsyncMock, Mock

import pytest
from websockets.exceptions import ConnectionClosed
from websockets.frames import Close

from freefall import raixis_auth as auth
from freefall.live.base import resample_pcm16
from freefall.live.qwen_direct import _PendingConfirm
from freefall.skydive.adapters import qwen_realtime as wire
from freefall.skydive.context import ContextManager
from freefall.skydive.dsl import ActionCommand
from freefall.skydive.lazy_transport import LazyTransport
from test_fastbrain_full_duplex_e2e import OWNER, SILENCE, VOICE, live, make_lock, tone, until, uploaded
from test_lazy_transport import run_virtual
from test_mac_speaker_lock import SECOND, embedding_at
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


def test_account_client_discards_errored_and_proxy_changed_clients(monkeypatch):
    import httpx

    created = []
    fail_first = [True]

    def handler(_request):
        if fail_first[0]:
            fail_first[0] = False
            raise httpx.ConnectError("stale proxy")
        return httpx.Response(200, json={"realtime_models": [MODEL]})

    def make_client(base, *, timeout=auth.HTTP_TIMEOUT_S, transport=None):
        client = httpx.Client(transport=httpx.MockTransport(handler), timeout=timeout)
        created.append(client)
        return client

    monkeypatch.setattr(auth, "_http_client", make_client)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    auth._close_idle_account_client()
    try:
        with pytest.raises(auth.RaixisAuthError):
            auth.fetch_account(access_token="saved", api_base_url="https://example.invalid", timeout=0.2)
        assert len(created) == 1 and created[0].is_closed
        monkeypatch.delenv("HTTPS_PROXY", raising=False)
        account = auth.fetch_account(access_token="saved", api_base_url="https://example.invalid", timeout=0.2)
        assert account["realtime_models"] == [MODEL]
        assert len(created) == 2 and not created[1].is_closed
        monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:2")
        account2 = auth.fetch_account(access_token="saved", api_base_url="https://example.invalid", timeout=0.2)
        assert account2["realtime_models"] == [MODEL]
        assert len(created) == 3 and created[1].is_closed
    finally:
        auth._close_idle_account_client()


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
            await mic.feed(14)
            if trailing_silence:
                await mic.feed(30, SILENCE)
            else:
                agent.flush_audio()
            await duplex.events.join()
            assert lock.state.reason == "too_short"
            assert not transcribe.called
            dial.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize("score", [0.33, 0.42])
def test_short_command_with_soft_onset_uploads_only_after_verification(monkeypatch, score):
    monkeypatch.delenv("SKYDIVE_SPEAKER_THRESHOLD", raising=False)

    async def run():
        seen = []

        def extract(samples):
            seen.append(len(samples))
            return embedding_at(score)

        peer = _Peer([_Turn("done ok")])
        lock = make_lock(extract)
        async with live(monkeypatch, [peer], lock) as (agent, _, mic, dial):
            soft = tone(160)
            await mic.feed(8, soft)
            await mic.feed(17)
            assert agent.duplex.current.eou.voiced_ms == 340
            dial.assert_not_called()
            agent.flush_audio()
            await agent.duplex.events.join()
            # The 150 ms before confirmed onset reaches the encoder, minus edge trimming.
            assert len(seen) == 1 and 16 * 480 < seen[0] <= 16 * 490
            if score == 0.33:
                assert lock.state.reason == "mismatch" and not uploaded(peer)
                dial.assert_not_called()
            else:
                assert lock.state.verified
                await until(lambda: agent.turn and agent.turn.done())
                prefix = (resample_pcm16(soft, 24000, 16000) * 8)[-4800:]
                assert uploaded(peer) == prefix + resample_pcm16(VOICE, 24000, 16000) * 17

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


class HandshakePeer(_Peer):
    def __init__(self, pause_at="updated"):
        super().__init__([_Turn("done ok")])
        self.pause_at = pause_at
        self.waiting = asyncio.Event()
        self.release = asyncio.Event()
        self.concurrent_recv = False

    async def recv(self):
        if self.waiting.is_set() and not self.release.is_set():
            self.concurrent_recv = True
            raise RuntimeError("concurrent recv")
        if (self.pause_at == "created" and not self.sent) or (
            self.pause_at == "updated" and self.sent and self.sent[-1]["type"] == "session.update"
        ):
            self.waiting.set()
            await self.release.wait()
        return await super().recv()


@pytest.mark.parametrize("stage", ["dial", "created", "updated"])
def test_prewarm_syncs_latest_prompt_before_audio(monkeypatch, stage):
    async def run():
        peer = HandshakePeer(stage)
        async with live(monkeypatch, [peer], make_lock(lambda _: OWNER)) as (agent, client, mic, dial):
            if stage == "dial":

                async def slow_dial(*args, **kwargs):
                    peer.waiting.set()
                    await peer.release.wait()
                    return peer

                dial.side_effect = slow_dial
            agent._custom_system_prompt = f"{agent.context.system_prompt}\nNEW_SHARED_WINDOW"
            await mic.feed(30)
            agent.flush_audio()
            try:
                await asyncio.wait_for(peer.waiting.wait(), 2)
                await until(lambda: "NEW_SHARED_WINDOW" in agent.adapter._system_prompt)
                assert not uploaded(peer)
            finally:
                peer.release.set()
            await until(lambda: agent.turn and agent.turn.done())
            assert not peer.concurrent_recv and not agent.stats["last_error"]
            assert client.answers == ["ok"]
            first_audio = next(i for i, e in enumerate(peer.sent) if e["type"] == "input_audio_buffer.append")
            updates = [e["session"]["instructions"] for e in peer.sent[:first_audio] if e["type"] == "session.update"]
            assert len(updates) == (2 if stage == "updated" else 1)
            assert updates[-1] == agent.adapter._system_prompt
            assert "NEW_SHARED_WINDOW" in updates[-1]
            dial.assert_awaited_once()

    asyncio.run(run())


def test_warm_socket_waits_for_prompt_ack_before_audio(monkeypatch):
    async def run():
        peer = HandshakePeer(pause_at=None)
        dial = AsyncMock(return_value=peer)
        monkeypatch.setattr(wire, "ws_connect", dial)
        context = ContextManager()
        adapter = wire.QwenRealtimeAdapter("offline")
        transport = LazyTransport(adapter, context)
        try:
            await adapter.open("old")
            peer.pause_at = "updated"
            context.system_prompt = "new"
            refresh = asyncio.create_task(adapter.update_system_prompt(context.system_prompt))
            await asyncio.wait_for(peer.waiting.wait(), 2)
            await transport.send(1, 1, 0, SECOND)
            # Let the pump start while the idle session.update still owns recv().
            asyncio.get_running_loop().call_soon(peer.release.set)
            await transport.commit(1, 1, audio_pcm=SECOND)
            await refresh
            assert not peer.concurrent_recv and uploaded(peer) == SECOND
            dial.assert_awaited_once()
        finally:
            peer.release.set()
            await transport.close()
            context.store.close()

    asyncio.run(run())


@pytest.mark.parametrize("audio", [False, True])
def test_skipped_prewarm_still_dials_for_new_epoch(monkeypatch, audio):
    async def run():
        peer = _Peer([_Turn("done ok")])
        dial = AsyncMock(return_value=peer)
        monkeypatch.setattr(wire, "ws_connect", dial)
        context = ContextManager()
        epoch = 1
        transport = LazyTransport(wire.QwenRealtimeAdapter("offline"), context, allowed=lambda e, uid: e == epoch)

        async def next_turn():
            if audio:
                await transport.send(epoch, 1, 0, SECOND)
            await transport.commit(epoch, 1, audio_pcm=SECOND if audio else None, user_text="" if audio else "继续")

        try:
            transport.prewarm(epoch, 1)
            epoch += 1
            # Queue the new turn between warm() returning early and its done callback.
            await asyncio.create_task(next_turn())
            dial.assert_awaited_once()
            assert uploaded(peer) == (SECOND if audio else bytes(1280))
            assert sum(e["type"] == "response.create" for e in peer.sent) == 1
        finally:
            await transport.close()
            context.store.close()

    asyncio.run(run())


def test_cancel_before_prewarm_callback_expires_idle_socket(monkeypatch):
    async def run(advance):
        peer = _Peer()
        monkeypatch.setattr(wire, "ws_connect", AsyncMock(return_value=peer))
        context = ContextManager()
        adapter = wire.QwenRealtimeAdapter("offline")
        transport = LazyTransport(adapter, context, hot_tail_s=15)
        opened = asyncio.Event()
        original_open = adapter.open

        async def open_and_signal(prompt):
            await original_open(prompt)
            opened.set()  # Wake cancel before the warmup's done callback.

        monkeypatch.setattr(adapter, "open", open_and_signal)
        try:
            transport.prewarm(1, 1)
            await opened.wait()
            await transport.cancel(1, "abort")
            assert transport._warmup is None and not uploaded(peer)
            assert transport._idle is not None
            await asyncio.sleep(0)
            advance(15)
            await transport._idle
            assert adapter._ws is None and peer.closed == 1
        finally:
            await transport.close()
            context.store.close()

    run_virtual(run)


@pytest.mark.parametrize("locked, frames", [(False, 5), (True, 30), (True, 50)])
@pytest.mark.parametrize("live_audio", [False, True])
def test_empty_handshake_only_after_onset_and_authorization(monkeypatch, locked, frames, live_audio):
    async def run():
        lock = make_lock(lambda _: OWNER) if locked else None
        preparation = asyncio.Event()
        peer = HandshakePeer()
        async with live(monkeypatch, [peer], lock) as (agent, _, mic, dial):
            agent.stream_audio_live = live_audio
            await mic.feed(frames - 1)
            dial.assert_not_called()
            await mic.feed(1)
            short = locked and frames < 50
            if short or not live_audio:
                dial.assert_not_called()
                # Hold frame preparation so a regular turn cannot be mistaken for prewarming.
                prepare = agent.duplex.prepare_preview

                async def wait_for_frame():
                    preparation.set()
                    await peer.release.wait()
                    await prepare()

                monkeypatch.setattr(agent.duplex, "prepare_preview", wait_for_frame)
                agent.flush_audio()
                await asyncio.wait_for(preparation.wait(), 2)
            if live_audio:
                await asyncio.wait_for(peer.waiting.wait(), 2)
                assert [event["type"] for event in peer.sent] == ["session.update"]
            else:
                dial.assert_not_called()
            assert not locked or lock.state.verified
            assert not uploaded(peer)
            peer.release.set()
            if not short and live_audio:
                agent.flush_audio()
            await until(lambda: agent.turn and agent.turn.done())
            assert dial.call_count == 1
            assert uploaded(peer) == resample_pcm16(VOICE, 24000, 16000) * frames

    asyncio.run(run())


@pytest.mark.parametrize("next_step", ["audio", "text", "close"])
def test_new_generation_during_empty_handshake(monkeypatch, next_step):
    async def run():
        peer = HandshakePeer()
        dial = AsyncMock(return_value=peer)
        monkeypatch.setattr(wire, "ws_connect", dial)
        context = ContextManager()
        transport = LazyTransport(wire.QwenRealtimeAdapter("offline"), context)
        try:
            transport.prewarm(1, 1)
            await asyncio.wait_for(peer.waiting.wait(), 2)
            if next_step == "close":
                await transport.close()
                assert peer.transport.abort.called and not uploaded(peer)
                return
            if next_step == "audio":
                await transport.send(2, 2, 0, SECOND)
            assert not uploaded(peer)
            asyncio.get_running_loop().call_soon(peer.release.set)
            await transport.commit(2, 2, user_text="继续")
            assert uploaded(peer) == (SECOND if next_step == "audio" else bytes(1280))
            dial.assert_awaited_once()
        finally:
            await transport.close()
            context.store.close()

    asyncio.run(run())


def pending_click():
    return _PendingConfirm(
        token="tok",
        summary="点击删除",
        cmd=ActionCommand("click", {"x": 500, "y": 500}, raw="click 500 500"),
        line="click 320 200",
        mode="drive",
        sensitive_intent=True,
        goal_text="删除文件",
    )


@pytest.mark.parametrize("score", [0.33, 0.42])
@pytest.mark.parametrize("reply", ["确认", "取消"])
def test_short_confirmation_stays_local_through_speaker_verification(monkeypatch, score, reply):
    monkeypatch.delenv("SKYDIVE_SPEAKER_THRESHOLD", raising=False)

    async def run():
        peer = _Peer([_Turn("done 已完成")])
        lock = make_lock(lambda _: embedding_at(score))
        async with live(monkeypatch, [peer], lock) as (agent, client, mic, dial):
            agent._pending_confirm = pending_click()
            mic.text = reply
            await mic.feed(8, tone(160))
            await mic.feed(17)
            assert agent.duplex.current.eou.voiced_ms == 340
            assert not client.commands
            dial.assert_not_called()
            agent.flush_audio()
            await agent.duplex.events.join()
            # Stop remains local and unconditional. It must never depend
            # on an identity match or start a model turn.
            if reply == "取消":
                assert not lock.state.verified and lock.state.reason == "local_stop"
                assert lock.state.status == "fast_stop" and agent._pending_confirm is None
                assert client.answers == ["已取消该操作。"]
                assert not client.commands and not uploaded(peer)
                dial.assert_not_called()
                return
            if score == 0.33:
                assert not lock.state.verified and lock.state.reason == "mismatch"
                assert not client.commands and not uploaded(peer)
                dial.assert_not_called()
                return
            await until(lambda: agent.turn and agent.turn.done())
            assert lock.state.verified and agent._pending_confirm is None
            assert client.commands == ["click 320 200"]
            assert uploaded(peer) == bytes(1280)
            assert dial.call_count == 1

    asyncio.run(run())


@pytest.mark.parametrize("reply", ["好的", "确认"])
def test_verified_short_approval_resumes_without_uploading_reply(monkeypatch, reply):
    async def run():
        peer = _Peer([_Turn("done 已完成")])
        lock = make_lock(lambda _: OWNER)
        async with live(monkeypatch, [peer], lock) as (agent, client, mic, dial):
            agent._pending_confirm = pending_click()
            await mic.say(reply, n=30)
            await until(lambda: agent.turn and agent.turn.done())
            assert lock.state.verified and not agent.stats["last_error"]
            assert client.commands == ["click 320 200"]
            assert client.answers == ["已完成"]
            assert agent._pending_confirm is None
            assert uploaded(peer) == bytes(1280)  # Visual-only follow-up seeds 40 ms of silence.
            assert dial.call_count == 1

    asyncio.run(run())


@pytest.mark.parametrize("timing", ["before", "onset", "partial", "replaced", "after", "after_partial"])
def test_equal_clock_ticks_bind_approval_to_its_original_prompt(monkeypatch, timing):
    async def run():
        peer = _Peer([_Turn("done 已完成")])
        async with live(monkeypatch, [peer], make_lock(lambda _: OWNER)) as (agent, client, mic, _):
            mic.text = "确认"
            if timing in ("after", "after_partial", "replaced"):
                agent._pending_confirm = pending_click()
            if timing in ("partial", "after_partial"):
                agent.feed_audio(VOICE[:480])
                if timing == "partial":
                    agent._pending_confirm = pending_click()
                mic.now += 0.02
                agent.feed_audio_packet(VOICE[480:], 1, mic.now)
                await mic.feed(29)
            elif timing == "onset":
                # Speech starts before the prompt but the 100 ms detector
                # does not open until after the prompt is installed.
                await mic.feed(2)
                agent._pending_confirm = pending_click()
                await mic.feed(28)
            else:
                await mic.feed(30)
            if timing in ("before", "replaced"):
                # Replacement deliberately reuses the same token and payload.
                agent._pending_confirm = pending_click()
            current = agent._pending_confirm
            speech = agent.duplex.current
            assert speech is not None and current is not None
            # Coarse clocks can give both events exactly the same timestamp.
            speech.created_mono = current.created_at
            agent.flush_audio()
            await agent.duplex.events.join()
            await until(lambda: agent.turn and agent.turn.done())
            if timing not in ("after", "after_partial"):
                assert not client.commands and agent.stats["commands_dispatched"] == 0
                assert agent._pending_confirm is current and not client.answers
                assert not uploaded(peer)
                previous = agent.turn
                await mic.say("确认", n=30)
                await until(lambda: agent.turn and agent.turn is not previous and agent.turn.done())
            assert client.commands == ["click 320 200"]
            assert client.answers == ["已完成"] and agent._pending_confirm is None
            assert uploaded(peer) == bytes(1280)

    asyncio.run(run())


@pytest.mark.parametrize("queued_during_prompt", [False, True])
def test_queued_text_approval_cannot_confirm_a_replacement(monkeypatch, queued_during_prompt):
    async def run():
        peer = _Peer([_Turn("done 已完成")])
        async with live(monkeypatch, [peer]) as (agent, client, _mic, _):
            emitted = AsyncMock(wraps=client.session.emit)
            monkeypatch.setattr(client.session, "emit", emitted)
            if queued_during_prompt:
                agent._pending_confirm = pending_click()
            assert agent.submit_text("确认")
            current = agent._pending_confirm = pending_click()
            await until(lambda: agent.turn and agent.turn.done())
            assert agent._pending_confirm is current and not client.commands
            assert not uploaded(peer) and not client.answers
            assert not [c for c in emitted.await_args_list if c.args[0] == "say"]
            previous = agent.turn
            # A mixed microphone packet cannot authorize speech, but it must
            # never prevent an explicit text reply to the visible prompt.
            agent.feed_audio(VOICE[:240])
            agent._pending_confirm = pending_click()
            agent.feed_audio(VOICE[240:480])
            assert agent.submit_text("确认")
            await until(lambda: agent.turn and agent.turn is not previous and agent.turn.done())
            assert agent._pending_confirm is None and client.commands == ["click 320 200"]
            assert [c.kwargs["text"] for c in emitted.await_args_list if c.args[0] == "say"] == ["已完成"]

    asyncio.run(run())


def test_screen_wake_cannot_consume_a_confirmation(monkeypatch):
    async def run():
        async with live(monkeypatch, []) as (agent, client, _mic, dial):
            current = agent._pending_confirm = pending_click()
            await agent._run_utterance(None, "[SCREEN EVENT: change]")
            assert agent._pending_confirm is current
            assert not client.commands and not client.answers
            dial.assert_not_called()

    asyncio.run(run())


@pytest.mark.parametrize("reply", ["取消", "拒绝", "提前确认"])
def test_discarded_confirmation_does_not_block_next_command(monkeypatch, reply):
    async def run():
        peer = _Peer([_Turn("done 新指令完成")])
        lock = make_lock(lambda _: OWNER)
        async with live(monkeypatch, [peer], lock) as (agent, client, mic, dial):
            if reply == "提前确认":
                mic.text = "确认"
                await mic.feed(30)
                agent._pending_confirm = pending_click()
                agent.flush_audio()
                await agent.duplex.events.join()
                await until(lambda: agent.turn and agent.turn.done())
                assert agent._pending_confirm and not client.answers
            else:
                agent._pending_confirm = pending_click()
                await mic.say(reply, n=30)
                await until(lambda: client.answers and (not agent.turn or agent.turn.done()))
                assert agent._pending_confirm is None and client.answers == ["已取消该操作。"]
            assert not client.commands and not uploaded(peer)
            assert not agent.stats["last_error"]
            if reply != "取消":  # “取消” is handled by local fast stop before prewarming.
                assert [event["type"] for event in peer.sent] == ["session.update"]
            previous = agent.turn
            await mic.say("查看当前页面", n=30)
            await until(lambda: agent.turn and agent.turn is not previous and agent.turn.done())
            assert not agent.stats["last_error"] and not client.commands
            assert client.answers[-1] == "新指令完成"
            assert uploaded(peer) == resample_pcm16(VOICE, 24000, 16000) * 30
            assert dial.call_count == 1

    asyncio.run(run())


def test_short_and_fast_stop_eligibility_belong_to_the_current_utterance():
    lock = make_lock(lambda _: OWNER)
    lock.begin_utterance(2, "current")
    assert lock.too_short(2, "current")
    assert lock.can_fast_stop(2, "current", duration_s=0.2)
    for stale in [(1, "current"), (2, "previous")]:
        assert not lock.too_short(*stale)
        assert not lock.can_fast_stop(*stale, duration_s=0.2)


@pytest.mark.parametrize("frames, delayed", [(10, False), (10, True), (40, False)])
def test_collecting_probe_wait_is_bounded_by_stop_eligibility(monkeypatch, frames, delayed):
    async def run():
        started, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class Recognizer:
            async def transcribe(self, pcm, rate):
                started.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
                return "停"

        lock = make_lock(lambda _: OWNER)
        peer = _Peer([_Turn("done ok")])
        async with live(monkeypatch, [peer], lock) as (agent, client, mic, dial):
            agent.duplex.recognizer = Recognizer()
            agent._busy = frames == 10
            await mic.feed(frames)
            await mic.feed(10, SILENCE)  # A natural 200 ms pause starts the local probe.
            await asyncio.wait_for(started.wait(), 2)
            agent.flush_audio()
            loop = asyncio.get_running_loop()
            if delayed:
                # A short interruption gets the fast-stop window, never the 600 ms arbitration wait.
                loop.call_later(0.3, release.set)
            else:
                # Only the short interruption should accept a next-tick stop.
                loop.call_soon(release.set)
            await agent.duplex.events.join()
            if frames == 10:
                assert cancelled.is_set() == delayed
                assert lock.state.reason == ("too_short" if delayed else "local_stop")
                dial.assert_not_called()
            else:
                assert cancelled.is_set() and lock.state.verified
                await until(lambda: agent.turn and agent.turn.done())
                assert client.answers == ["ok"]

    asyncio.run(run())
