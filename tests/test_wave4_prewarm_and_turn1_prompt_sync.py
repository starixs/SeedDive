"""Focused regression tests for residual gaps after #583 in QwenRealtimeAdapter and LazyTransport."""

from __future__ import annotations

import asyncio
import base64
from unittest.mock import AsyncMock

import pytest

from freefall.skydive.adapters import qwen_realtime as wire
from freefall.skydive.context import ContextManager
from freefall.skydive.lazy_transport import LazyTransport
from test_lazy_transport import run_virtual
from test_skydive_ws_window import _Peer, _Turn

SECOND = b"\x01\x00" * 16_000


def test_turn1_clears_prestream_before_session_update_and_replays_audio(monkeypatch):
    async def run():
        peer = _Peer([_Turn("done turn1"), _Turn("done turn2")])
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
                    audio_pcm=SECOND,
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
            assert replayed == SECOND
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


@pytest.mark.parametrize(
    "prior_exc",
    [ConnectionError("epoch 1 dial dropped"), TimeoutError("epoch 1 handshake expired")],
)
def test_in_flight_prior_epoch_prewarm_same_utterance_id_does_not_poison_new_epoch(monkeypatch, prior_exc):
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

            # New epoch 2 starts with the SAME utterance_id=1 while epoch 1's prewarm is still in flight.
            await transport.send(2, 1, 0, SECOND)
            commit_task = asyncio.create_task(transport.commit(2, 1, audio_pcm=SECOND))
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


def test_hung_prior_epoch_prewarm_respects_new_turn_deadline(monkeypatch):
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
        # Epoch 1 prewarm starts at t=0 with 5s timeout (simulated by changing handshake_timeout_s between turns).
        transport = LazyTransport(adapter, ctx, handshake_timeout_s=5.0)
        try:
            transport.prewarm(1, 1)
            await started.wait()
            transport._handshake_timeout_s = 1.0
            await transport.send(2, 1, 0, SECOND)
            commit_task = asyncio.create_task(transport.commit(2, 1, audio_pcm=SECOND))
            await asyncio.sleep(0)
            advance(1.0)
            with pytest.raises(TimeoutError, match="handshake expired"):
                await commit_task
            assert cancelled
        finally:
            await transport.close()
            ctx.store.close()

    run_virtual(run)
