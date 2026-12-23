"""Offline socket boundaries for the independent realtime evaluator."""

import asyncio
import json

import httpx
import pytest
from test_skydive_core import _FakeAdapter, _FakeEnv

from freefall.skydive.adapters import ArkSeedAdapter, DeepSeekVLMAdapter, QwenOmniHttpAdapter, doubao_realtime
from freefall.skydive.context import ContextManager
from freefall.skydive.runtime import SkydiveEventLoop, SkydiveRuntime

DONE = {"type": "response.done"}
PCM = bytes(320)


def tool(dsl):
    return {"type": "response.function_call_arguments.done", "items": [{"call_id": "c1", "arguments": {"dsl": dsl}}]}


class Socket:
    def __init__(self, *events):
        self.events = iter(({"type": "session.created"}, *events))
        self.sent = []
        self.closed = False
        self.reading = asyncio.Event()

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def recv(self):
        event = next(self.events)
        if isinstance(event, Exception):
            raise event
        if event is None:
            self.reading.set()
            await asyncio.Future()
        return json.dumps(event)

    async def close(self):
        self.closed = True


def connect_to(monkeypatch, *sockets):
    pending = iter(sockets)

    async def connect(*args, **kwargs):
        return next(pending)

    monkeypatch.setattr(doubao_realtime, "ws_connect", connect)
    return doubao_realtime.DoubaoSeedRealtimeAdapter("offline")


@pytest.mark.parametrize("cancel", [False, True], ids=["disconnect", "cancel"])
def test_next_turn_uses_fresh_socket(monkeypatch, cancel):
    async def run():
        first = Socket(None if cancel else ConnectionResetError(), tool("click 9 9"), DONE)
        second = Socket(tool("done fresh"), DONE)
        adapter = connect_to(monkeypatch, first, second)
        context = ContextManager()

        async def turn():
            return [s async for s in adapter.stream_turn(context=context, frame=None, user_text="", audio_pcm=PCM)]

        try:
            if cancel:
                async with asyncio.timeout(2):
                    task = asyncio.create_task(turn())
                    await first.reading.wait()
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
            else:
                with pytest.raises(ConnectionResetError):
                    await turn()
            assert await turn() == ["done fresh\n"]
            assert first.closed
            for socket in (first, second):
                assert sum(e["type"] == "input_audio_buffer.append" for e in socket.sent) == 1
        finally:
            await adapter.close()
            context.store.close()

    asyncio.run(run())


def test_tool_tail_does_not_end_continuation(monkeypatch):
    async def run():
        socket = Socket(tool("click 9 9"), DONE, tool("done fresh"), DONE)
        adapter = connect_to(monkeypatch, socket)
        env = _FakeEnv()
        runtime = SkydiveRuntime(adapter, env, enable_roi_guard=False, settle_delay_s=0)
        try:
            result = await runtime.run_episode(audio_pcm=PCM)
            assert result.final_text == "fresh"
            assert [cmd[0] for cmd in env.executed] == ["click"]
            receipts = [e["items"][0]["call_id"] for e in socket.sent if e["type"] == "conversation.item.create"]
            assert receipts == ["c1"]
        finally:
            await adapter.close()
            runtime.context.store.close()

    asyncio.run(run())


def test_injection_leaves_environment_method_unshadowed():
    async def run():
        env = _FakeEnv()
        runtime = SkydiveRuntime(_FakeAdapter(["click 9 9\n", "done fresh\n"]), env, settle_delay_s=0)
        try:
            first, second = await SkydiveEventLoop(runtime).run_with_injected_barge_in(
                initial_pcm=PCM, barge_in_pcm=PCM, barge_after_step=0
            )
            assert (first.final_status, second.final_status) == ("cancelled", "done")
            assert not env.executed
            assert "on_stream_event" not in vars(env)
        finally:
            runtime.context.store.close()

    asyncio.run(run())


def test_owner_cancel_during_receipt_drops_suspended_stream(monkeypatch):
    async def run():
        pending = asyncio.Event()

        class Env(_FakeEnv):
            async def execute(self, cmd, **kwargs):
                await super().execute(cmd, **kwargs)
                pending.set()
                await asyncio.Future()

        first = Socket(tool("click 9 9"), DONE)
        adapter = connect_to(monkeypatch, first, Socket(tool("done fresh"), DONE))
        env = Env()
        runtime = SkydiveRuntime(adapter, env, enable_roi_guard=False, settle_delay_s=0)
        try:
            async with asyncio.timeout(2):
                task = asyncio.create_task(runtime.run_episode(audio_pcm=PCM))
                await pending.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert first.closed
            result = await runtime.run_episode(audio_pcm=PCM)
            assert result.final_text == "fresh"
            assert [cmd[0] for cmd in env.executed] == ["click"]
        finally:
            await adapter.close()
            runtime.context.store.close()

    asyncio.run(run())


@pytest.mark.parametrize("reply", ["", "嗯，", "请停一下", "takeover", "shutdown"])
def test_pending_voice_holds_only_unsent_input_and_never_replays(reply):
    from freefall.skydive.dsl import ActionCommand

    async def run():
        env = _FakeEnv()
        rt = SkydiveRuntime(_FakeAdapter([]), env, enable_roi_guard=False)
        loop = SkydiveEventLoop(rt)
        loop._busy = True
        try:
            frame = await env.capture_frame()
            click = ActionCommand("click", {"x": 500, "y": 500})
            await rt._execute_command(click, frame)
            tone = b"\x00\x08" * 320
            for _ in range(5):
                loop.feed_audio_chunk(tone)
            assert not rt._cancel_event.is_set() and loop.barge_in_count == 0
            waiting = asyncio.create_task(rt._execute_command(click, frame))
            await asyncio.sleep(0)
            assert not waiting.done() and len(env.executed) == 1
            assert loop.flush_audio()
            clip = loop.pending_interruption
            assert clip is not None and clip.pcm == tone * 5
            assert not rt._cancel_event.is_set()
            if reply == "takeover":
                loop.notify_physical_takeover()
            elif reply == "shutdown":
                loop.request_shutdown()
            else:
                loop.resolve_interruption(clip, reply)
            # A duplicate/late final transcript must never resurrect a turn.
            loop.resolve_interruption(clip, "继续")
            _, action = await asyncio.wait_for(waiting, 1)
            if reply in ("", "嗯，"):
                assert action == "continue" and len(env.executed) == 2
                assert loop.queue.empty() and loop.barge_in_count == 0
            else:
                assert action == "cancelled" and len(env.executed) == 1
                assert loop.barge_in_count == int(reply == "请停一下")
                if reply == "请停一下":
                    assert loop.queue.get_nowait().kind == "voice_onset"
                    assert loop.queue.get_nowait().payload == tone * 5
                    assert loop.queue.empty()
        finally:
            rt.context.store.close()

    asyncio.run(run())


def test_stale_filler_cannot_release_a_second_interruption():
    from freefall.skydive.dsl import ActionCommand

    async def run():
        env = _FakeEnv()
        rt = SkydiveRuntime(_FakeAdapter([]), env)
        loop = SkydiveEventLoop(rt)
        loop._busy = True
        try:
            frame = await env.capture_frame()
            for _ in range(5):
                loop.feed_audio_chunk(b"\x00\x08" * 320)
            assert loop.flush_audio()
            first = loop.pending_interruption
            assert first is not None
            waiting = asyncio.create_task(rt._execute_command(ActionCommand("type", {"text": "once"}), frame))
            await asyncio.sleep(0)
            for _ in range(5):
                loop.feed_audio_chunk(b"\x00\x0a" * 320)
            loop.resolve_interruption(first, "嗯")
            await asyncio.sleep(0)
            assert not waiting.done() and not env.executed
            assert loop.flush_audio()
            second = loop.pending_interruption
            assert second is not None
            loop.resolve_interruption(second, "暂停")
            _, action = await asyncio.wait_for(waiting, 1)
            assert action == "cancelled" and not env.executed and loop.barge_in_count == 1
        finally:
            rt.context.store.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "adapter_cls,ending",
    [(ArkSeedAdapter, end) for end in ("completed", "failed", "incomplete", "eof")]
    + [(cls, end) for cls in (DeepSeekVLMAdapter, QwenOmniHttpAdapter) for end in ("stop", "length", "eof")],
)
def test_sse_unterminated_click(adapter_cls, ending):
    async def run():
        if adapter_cls is ArkSeedAdapter:
            events = [{"type": "response.output_text.delta", "delta": "click 500 5"}]
            if ending != "eof":
                events.append({"type": f"response.{ending}"})
        else:
            events = [
                {"choices": [{"delta": {"content": "click 500 5"}}]},
                {"choices": [{"finish_reason": "stop" if ending == "eof" else ending}]},
            ]
        body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
        if adapter_cls is not ArkSeedAdapter and ending != "eof":
            body += "data: [DONE]\n\n"
        adapter = adapter_cls("offline")
        adapter._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=body)))
        env = _FakeEnv()
        runtime = SkydiveRuntime(adapter, env, max_steps=1, enable_roi_guard=False, settle_delay_s=0)
        try:
            result = await runtime.run_episode(user_text="offline")
            if ending in ("completed", "stop"):
                assert [cmd[0] for cmd in env.executed] == ["click"]
                assert not adapter.last_telemetry.error
            else:
                assert not env.executed
                assert result.final_status == "error" and adapter.last_telemetry.error
        finally:
            await adapter.close()
            runtime.context.store.close()

    asyncio.run(run())


@pytest.mark.parametrize("opening", [True, False])
def test_doubao_cancel_aborts_stalled_socket(monkeypatch, opening):
    released = asyncio.Event()

    class Stalled(Socket):
        def abort(self):
            self.closed = True

        async def send(self, raw):
            if json.loads(raw)["type"] == "session.close":
                await released.wait()
            await super().send(raw)

        async def close(self):
            await released.wait()

    async def run():
        socket = Stalled(None)
        socket.transport = socket
        if opening:
            socket.events = iter([None])
        adapter = connect_to(monkeypatch, socket)
        context = ContextManager()
        try:
            stream = adapter.stream_turn(context=context, frame=None, user_text="", audio_pcm=PCM)
            task = asyncio.create_task(adapter.open("") if opening else anext(stream))
            await asyncio.wait_for(socket.reading.wait(), 1)
            task.cancel()
            done, _ = await asyncio.wait({task}, timeout=0.5)
            released.set()
            assert done
            with pytest.raises(asyncio.CancelledError):
                await task
            assert socket.closed and adapter._ws is None
        finally:
            context.store.close()

    asyncio.run(run())


def test_doubao_history_before_current_image(monkeypatch):
    async def run():
        socket = Socket(tool("inspect"), DONE, tool("load_history 1"), DONE, tool("done fresh"), DONE)
        adapter = connect_to(monkeypatch, socket)
        env = _FakeEnv()
        env.mutate_on_second_capture = True
        runtime = SkydiveRuntime(adapter, env, settle_delay_s=0)
        try:
            result = await runtime.run_episode(audio_pcm=PCM)
            assert result.final_text == "fresh"
            images = [e["image"] for e in socket.sent if e["type"] == "input_image_buffer.append"]
            assert len(images) == 4 and images[0] == images[2] != images[3]
        finally:
            await adapter.close()
            runtime.context.store.close()

    asyncio.run(run())
