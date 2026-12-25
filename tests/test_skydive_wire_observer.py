"""Offline checks against the application messages exchanged with a fake peer."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from freefall.skydive.adapters import qwen_realtime
from freefall.skydive.audio import CHUNK_BYTES
from freefall.skydive.context import ContextManager
from freefall.skydive.vision import ScaledFrame

CREATED = b'{ "type": "session.created" }'
UPDATED = '{"type":"session.updated"}'


class Socket:
    def __init__(self, *incoming):
        self.incoming = iter(incoming)
        self.wire = []
        self.transport = Mock()
        self.close = AsyncMock()

    async def send(self, raw):
        self.wire.append(("send", raw))

    async def recv(self):
        raw = next(self.incoming)
        if isinstance(raw, BaseException):
            raise raw
        self.wire.append(("recv", raw))
        return raw


def test_observation_preserves_messages_and_stream_even_if_callback_fails(monkeypatch):
    async def exchange(mode):
        ws = Socket(
            CREATED,
            UPDATED,
            '{"type":"conversation.item.created","item":{"id":"sample"}}',
            b'{"type": "response.text.delta", "delta": "ok"}',
            '{"type":"response.done","response":{"status":"completed"}}',
        )
        monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=ws))
        adapter = qwen_realtime.QwenRealtimeAdapter("offline")
        assert adapter.wire_observer is None
        observed = []

        def observe(ordinal, direction, raw):
            observed.append((ordinal, direction, raw))
            if mode == "raise":
                raise RuntimeError

        if mode != "off":
            adapter.wire_observer = observe
        context = ContextManager("sample")
        try:
            await adapter.open(context.system_prompt)
            silence = bytes(CHUNK_BYTES)
            assert await adapter.push_live_audio(silence)
            await adapter.clear_live_audio()
            assert await adapter.push_live_audio(silence)
            frame = ScaledFrame(b"fixture", 1, 1, 1, 1, 0, 1, 1, "cruise")
            stream = adapter.stream_turn(
                context=context, frame=frame, user_text="sample", audio_pcm=silence, prestreamed_audio=True
            )
            assert [part async for part in stream] == ["ok"]
            cancel = asyncio.Event()
            cancel.set()
            stream = adapter.stream_turn(context=context, frame=None, user_text="sample", cancel_event=cancel)
            assert [part async for part in stream] == []
        finally:
            await adapter.close()
            context.store.close()
        ws.close.assert_awaited_once()
        if mode != "off":
            assert observed == [(1, direction, raw) for direction, raw in ws.wire]
        return ws.wire

    baseline = asyncio.run(exchange("off"))
    assert [json.loads(raw)["type"] for _, raw in baseline] == [
        "session.created",
        "session.update",
        "session.updated",
        "input_audio_buffer.append",
        "input_audio_buffer.clear",
        "input_audio_buffer.append",
        "input_image_buffer.append",
        "conversation.item.create",
        "input_audio_buffer.commit",
        "response.create",
        "conversation.item.created",
        "response.text.delta",
        "response.done",
        "input_audio_buffer.append",
        "conversation.item.create",
        "input_audio_buffer.commit",
        "response.create",
        "response.cancel",
    ]
    assert asyncio.run(exchange("on")) == baseline
    assert asyncio.run(exchange("raise")) == baseline


def test_failed_send_and_cancelled_handshake_then_reopen(monkeypatch):
    failed = Socket(CREATED)
    failed.send = AsyncMock(side_effect=OSError)
    cancelled = Socket(CREATED, asyncio.CancelledError())
    reopened = Socket(CREATED, UPDATED)
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[failed, cancelled, reopened]))
    observed = []

    async def run():
        adapter = qwen_realtime.QwenRealtimeAdapter("offline")
        adapter.wire_observer = lambda *event: observed.append(event)
        with pytest.raises(OSError):
            await adapter.open("sample")
        failed.send.assert_awaited_once()
        failed.transport.abort.assert_called_once_with()
        failed.close.assert_not_awaited()
        assert observed == [(1, "recv", CREATED)]
        with pytest.raises(asyncio.CancelledError):
            await adapter.open("sample")
        cancelled.transport.abort.assert_called_once_with()
        cancelled.close.assert_not_awaited()
        await adapter.open("sample")
        await adapter.close()
        reopened.close.assert_awaited_once()

    asyncio.run(run())
    assert observed == [
        (ordinal, direction, raw)
        for ordinal, ws in enumerate((failed, cancelled, reopened), 1)
        for direction, raw in ws.wire
    ]


@pytest.mark.parametrize("failure", ["read", "send", "timeout", "cancel", "abandoned"])
def test_interrupted_turn_retires_connection_without_replaying_input(monkeypatch, failure):
    first = Socket(
        CREATED,
        UPDATED,
        '{"type":"response.text.delta","delta":"old"}',
        TimeoutError() if failure == "timeout" else ConnectionResetError(),
    )
    second = Socket(
        CREATED,
        UPDATED,
        '{"type":"response.text.delta","delta":"new"}',
        '{"type":"response.done","response":{"status":"completed"}}',
    )
    connect = AsyncMock(side_effect=[first, second])
    monkeypatch.setattr(qwen_realtime, "ws_connect", connect)

    async def run():
        ctx = ContextManager("sample")
        a = qwen_realtime.QwenRealtimeAdapter("offline")
        cancel = asyncio.Event()
        try:
            await a.open(ctx.system_prompt)
            await a.push_live_audio(bytes([1]) * CHUNK_BYTES)
            if failure == "send":
                first.send = AsyncMock(side_effect=BrokenPipeError())
            stream = a.stream_turn(context=ctx, frame=None, user_text="first", cancel_event=cancel)
            if failure in ("read", "send"):
                with pytest.raises(OSError):
                    async for _ in stream:
                        pass
            else:
                assert await anext(stream) == "old"
                if failure == "abandoned":
                    await stream.aclose()
                else:
                    if failure == "cancel":
                        cancel.set()
                    assert [x async for x in stream] == []
            first.close.assert_awaited_once()
            assert connect.await_count == 1
            assert not a._prestreamed
            reply = a.stream_turn(context=ctx, frame=None, user_text="second")
            assert [x async for x in reply] == ["new"]
            assert connect.await_count == 2
            sent = [raw for direction, raw in second.wire if direction == "send"]
            assert "first" not in "".join(sent) and "second" in "".join(sent)
            assert sum(json.loads(x)["type"] == "response.create" for x in sent) == 1
        finally:
            await a.close()
            ctx.store.close()

    asyncio.run(run())


def test_cancelled_read_lets_the_next_utterance_connect_before_close_handshake(monkeypatch):
    async def run():
        stalled = Socket(CREATED, UPDATED)
        fresh = Socket(CREATED, UPDATED, '{"type":"response.done"}')
        reading = asyncio.Event()
        waiting = asyncio.Event()
        read = stalled.recv

        async def recv():
            if len(stalled.wire) < 3:
                return await read()
            reading.set()
            await waiting.wait()

        stalled.recv = recv
        stalled.close = AsyncMock(side_effect=waiting.wait)
        monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[stalled, fresh]))
        adapter = qwen_realtime.QwenRealtimeAdapter("offline")
        ctx = ContextManager("test")

        async def turn():
            return [d async for d in adapter.stream_turn(context=ctx, frame=None, user_text="test")]

        task = asyncio.create_task(turn())
        try:
            async with asyncio.timeout(2):
                await reading.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                stalled.transport.abort.assert_called_once_with()
                assert await turn() == []
        finally:
            waiting.set()
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())
