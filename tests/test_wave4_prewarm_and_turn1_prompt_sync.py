"""Focused regression tests for QwenRealtimeAdapter Turn-1 prompt sync and LazyTransport prewarm handoff/isolation."""

from __future__ import annotations

import asyncio
import base64
from unittest.mock import AsyncMock

import pytest
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from freefall.skydive.adapters import qwen_realtime as wire
from freefall.skydive.context import ContextManager
from freefall.skydive.lazy_transport import LazyTransport
from test_lazy_transport import run_virtual
from test_skydive_ws_window import _Peer, _Turn

SECOND = b"\x01\x00" * 16_000
TAIL = b"\x02\x00" * 8_000


def test_turn1_clears_prestream_before_session_update_and_replays_full_audio(monkeypatch):
    async def run():
        peer = _Peer([_Turn("done turn1")])
        dial = AsyncMock(return_value=peer)
        monkeypatch.setattr(wire, "ws_connect", dial)
        ctx = ContextManager("prompt v1")
        adapter = wire.QwenRealtimeAdapter("offline")
        full_audio = SECOND + TAIL
        try:
            await adapter.open("prompt v1")
            assert await adapter.push_live_audio(SECOND)

            ctx.system_prompt = "prompt v2"
            await adapter.update_system_prompt("prompt v2")

            chunks = [
                delta
                async for delta in adapter.stream_turn(
                    context=ctx,
                    frame=None,
                    user_text="",
                    audio_pcm=full_audio,
                    prestreamed_audio=True,
                    required_prefix_bytes=len(SECOND),
                )
            ]
            assert "".join(chunks) == "done turn1"
            first_resp = next(i for i, e in enumerate(peer.sent) if e["type"] == "response.create")
            turn1_events = peer.sent[:first_resp]
            updates = [e["session"]["instructions"] for e in turn1_events if e["type"] == "session.update"]
            assert updates == ["prompt v1", "prompt v2"]

            clear_idx = next(i for i, e in enumerate(turn1_events) if e["type"] == "input_audio_buffer.clear")
            update2_idx = next(i for i, e in enumerate(turn1_events) if e["type"] == "session.update" and i > clear_idx)
            replayed = b"".join(
                base64.b64decode(e["audio"])
                for e in turn1_events[update2_idx + 1 :]
                if e["type"] == "input_audio_buffer.append"
            )
            assert replayed == full_audio
            assert adapter._acked_system_prompt == "prompt v2"
            dial.assert_awaited_once()
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


def test_turn1_pure_prestream_without_audio_pcm_replays_buffered_prefix_under_new_prompt(monkeypatch):
    async def run():
        peer = _Peer([_Turn("done turn1")])
        dial = AsyncMock(return_value=peer)
        monkeypatch.setattr(wire, "ws_connect", dial)
        ctx = ContextManager("prompt v1")
        adapter = wire.QwenRealtimeAdapter("offline")
        try:
            await adapter.open("prompt v1")
            assert await adapter.push_live_audio(SECOND)

            ctx.system_prompt = "prompt v2"
            await adapter.update_system_prompt("prompt v2")

            chunks = [
                delta
                async for delta in adapter.stream_turn(
                    context=ctx,
                    frame=None,
                    user_text="",
                    audio_pcm=None,
                    prestreamed_audio=True,
                    required_prefix_bytes=len(SECOND),
                )
            ]
            assert "".join(chunks) == "done turn1"
            first_resp = next(i for i, e in enumerate(peer.sent) if e["type"] == "response.create")
            turn1_events = peer.sent[:first_resp]
            clear_idx = next(i for i, e in enumerate(turn1_events) if e["type"] == "input_audio_buffer.clear")
            update2_idx = next(i for i, e in enumerate(turn1_events) if e["type"] == "session.update" and i > clear_idx)
            replayed = b"".join(
                base64.b64decode(e["audio"])
                for e in turn1_events[update2_idx + 1 :]
                if e["type"] == "input_audio_buffer.append"
            )
            assert replayed == SECOND
            assert adapter._acked_system_prompt == "prompt v2"
            dial.assert_awaited_once()
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


def test_turn1_prompt_sync_fails_closed_when_socket_retired_during_clear(monkeypatch):
    async def run():
        peer = _Peer([_Turn("done turn1")])
        dial = AsyncMock(return_value=peer)
        monkeypatch.setattr(wire, "ws_connect", dial)
        ctx = ContextManager("prompt v1")
        adapter = wire.QwenRealtimeAdapter("offline")
        try:
            await adapter.open("prompt v1")
            assert await adapter.push_live_audio(SECOND)

            ctx.system_prompt = "prompt v2"
            await adapter.update_system_prompt("prompt v2")

            orig_clear = adapter.clear_live_audio

            async def clear_and_detach():
                await orig_clear()
                # Simulate concurrent socket retirement right after clearing prestreamed audio.
                adapter.detach_socket(abort=True, preserve_goal=False)

            monkeypatch.setattr(adapter, "clear_live_audio", clear_and_detach)
            sent_before = len(peer.sent)

            with pytest.raises(ConnectionError, match="audio socket retired"):
                async for _ in adapter.stream_turn(
                    context=ctx,
                    frame=None,
                    user_text="",
                    audio_pcm=SECOND,
                    prestreamed_audio=True,
                    required_prefix_bytes=len(SECOND),
                ):
                    pass

            after_clear = peer.sent[sent_before:]
            assert [e["type"] for e in after_clear] == ["input_audio_buffer.clear"]
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


@pytest.mark.parametrize("settled", [False, True])
@pytest.mark.parametrize(
    "exc_factory,expected_type",
    [
        (lambda: wire.HostedError("锐识积分不足，请充值后恢复监听。"), wire.HostedError),
        (lambda: ConnectionError("dial reset"), ConnectionError),
        (lambda: TimeoutError("dial timed out"), wire.ProviderError),
        (lambda: ConnectionClosedError(Close(4422, ""), None, None), wire.ProviderError),
    ],
)
def test_same_utterance_wire_epoch_handoff_propagates_prewarm_failure_without_double_dial(
    monkeypatch, exc_factory, expected_type, settled
):
    async def run():
        started = asyncio.Event()
        release_fail = asyncio.Event()
        attempts = 0

        async def failing_connect(*_args, **_kwargs):
            nonlocal attempts
            attempts += 1
            started.set()
            await release_fail.wait()
            raise exc_factory()

        monkeypatch.setattr(wire, "ws_connect", failing_connect)
        ctx = ContextManager("sys")
        adapter = wire.QwenRealtimeAdapter("offline")
        transport = LazyTransport(adapter, ctx, handshake_timeout_s=2.0)
        try:
            # Matches QwenDuplex: _prewarm(wire_epoch=0, uid=1) followed by send(wire_epoch=1, uid=1).
            transport.prewarm(0, 1)
            await asyncio.wait_for(started.wait(), 2)

            if settled:
                release_fail.set()
                async with asyncio.timeout(2):
                    while transport._warmup is not None:
                        await asyncio.sleep(0)
                assert transport.can_prewarm

            await transport.send(1, 1, 0, SECOND)
            commit_task = asyncio.create_task(transport.commit(1, 1, audio_pcm=SECOND))
            await asyncio.sleep(0)

            release_fail.set()
            with pytest.raises(expected_type):
                await asyncio.wait_for(commit_task, 2)
            assert attempts == 1
        finally:
            await transport.close()
            ctx.store.close()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["cancelled_epoch", "skipped_epoch"])
@pytest.mark.parametrize(
    "prior_exc",
    [ConnectionError("epoch 1 dial dropped"), TimeoutError("epoch 1 handshake expired")],
)
def test_stale_prior_epoch_prewarm_same_utterance_id_does_not_poison_new_epoch(monkeypatch, mode, prior_exc):
    async def run():
        peer = _Peer([_Turn("done ok")])
        started = asyncio.Event()
        release_fail = asyncio.Event()
        attempts = 0

        async def flaky_connect(*_args, **_kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                started.set()
                await release_fail.wait()
                raise prior_exc
            return peer

        monkeypatch.setattr(wire, "ws_connect", flaky_connect)
        ctx = ContextManager("sys")
        adapter = wire.QwenRealtimeAdapter("offline")
        transport = LazyTransport(adapter, ctx, handshake_timeout_s=2.0)
        try:
            transport.prewarm(1, 1)
            await asyncio.wait_for(started.wait(), 2)

            if mode == "cancelled_epoch":
                transport.mark_cancelled(1)
                next_epoch = 2
            else:
                next_epoch = 3

            await transport.send(next_epoch, 1, 0, SECOND)
            commit_task = asyncio.create_task(transport.commit(next_epoch, 1, audio_pcm=SECOND))
            await asyncio.sleep(0)

            release_fail.set()
            await asyncio.wait_for(commit_task, 2)
            assert attempts == 2
            assert adapter._ws is peer
            assert any(e["type"] == "response.create" for e in peer.sent)
        finally:
            await transport.close()
            ctx.store.close()

    asyncio.run(run())


@pytest.mark.parametrize("prewarm_epoch", [0, 1])
@pytest.mark.parametrize("action", ["cancel", "close"])
def test_cancel_or_close_during_same_turn_prewarm_wait_cancels_warmup_without_leaking_ws(
    monkeypatch, prewarm_epoch, action
):
    async def run():
        peer = _Peer()
        dial_started = asyncio.Event()
        release_dial = asyncio.Event()
        warmup_cancelled = False

        async def slow_connect(*_args, **_kwargs):
            nonlocal warmup_cancelled
            dial_started.set()
            try:
                await release_dial.wait()
            except asyncio.CancelledError:
                warmup_cancelled = True
                raise
            return peer

        monkeypatch.setattr(wire, "ws_connect", slow_connect)
        ctx = ContextManager("sys")
        adapter = wire.QwenRealtimeAdapter("offline")
        transport = LazyTransport(adapter, ctx, handshake_timeout_s=5.0)
        try:
            # Cover both exact-key (1, 1)->(1, 1) and QwenDuplex handoff (0, 1)->(1, 1).
            transport.prewarm(prewarm_epoch, 1)
            await asyncio.wait_for(dial_started.wait(), 2)

            await transport.send(1, 1, 0, SECOND)
            # Let _pump pop self._warmup and suspend awaiting warmup.task.
            await asyncio.sleep(0)
            assert transport._warmup is None

            if action == "cancel":
                await transport.cancel(1, "abort")
            else:
                await transport.close()

            assert warmup_cancelled
            assert adapter._ws is None
            release_dial.set()
            await asyncio.sleep(0)
            assert adapter._ws is None
        finally:
            release_dial.set()
            await transport.close()
            ctx.store.close()

    asyncio.run(run())


@pytest.mark.parametrize("prewarm_key,turn_key", [((0, 1), (1, 1)), ((1, 1), (1, 1)), ((0, 1), (2, 2))])
def test_hung_prewarm_respects_turn_deadline(monkeypatch, prewarm_key, turn_key):
    async def run(advance):
        started = asyncio.Event()
        cancelled = False

        async def hung_connect(*_args, **_kwargs):
            nonlocal cancelled
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled = True
                raise

        monkeypatch.setattr(wire, "ws_connect", hung_connect)
        ctx = ContextManager("sys")
        adapter = wire.QwenRealtimeAdapter("offline")
        transport = LazyTransport(adapter, ctx, handshake_timeout_s=5.0)
        try:
            transport.prewarm(*prewarm_key)
            await started.wait()
            transport._handshake_timeout_s = 1.0
            await transport.send(turn_key[0], turn_key[1], 0, SECOND)
            commit_task = asyncio.create_task(transport.commit(turn_key[0], turn_key[1], audio_pcm=SECOND))
            await asyncio.sleep(0)
            advance(1.0)
            for _ in range(10):
                if commit_task.done():
                    break
                await asyncio.sleep(0)
            assert commit_task.done(), "commit did not time out at turn deadline"
            with pytest.raises(TimeoutError, match="handshake expired"):
                await commit_task
            assert cancelled
        finally:
            await transport.close()
            ctx.store.close()

    run_virtual(run)


def test_external_cancel_of_same_turn_prewarm_falls_back_to_turn_open(monkeypatch):
    async def run():
        peer = _Peer([_Turn("done ok")])
        started = asyncio.Event()
        attempts = 0

        async def connect(*_args, **_kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                started.set()
                await asyncio.Event().wait()
            return peer

        monkeypatch.setattr(wire, "ws_connect", connect)
        ctx = ContextManager("sys")
        adapter = wire.QwenRealtimeAdapter("offline")
        transport = LazyTransport(adapter, ctx, handshake_timeout_s=2.0)
        try:
            transport.prewarm(0, 1)
            warmup_task = transport._warmup.task
            await asyncio.wait_for(started.wait(), 2)

            await transport.send(1, 1, 0, SECOND)
            commit_task = asyncio.create_task(transport.commit(1, 1, audio_pcm=SECOND))
            await asyncio.sleep(0)
            assert transport._warmup is None

            # External cancellation of warmup.task must not abort the active turn.
            warmup_task.cancel("external")
            await asyncio.wait_for(commit_task, 2)
            assert attempts == 2
            assert adapter._ws is peer
            assert any(e["type"] == "response.create" for e in peer.sent)
        finally:
            await transport.close()
            ctx.store.close()

    asyncio.run(run())
