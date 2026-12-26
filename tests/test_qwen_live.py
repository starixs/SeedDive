"""Offline Qwen wire tests. All sessions use generated audio, images and a fake WebSocket."""

import asyncio
import base64
import json
import random
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from websockets.exceptions import ConnectionClosedOK

from freefall.config import Config
from freefall.live import TOOLS, make_backend, qianwen as qwen
from freefall.live.agent import LiveAgent
from freefall.providers.base import ProviderError
from freefall.server.session import Session
from freefall.types import Frame

MODEL = "qwen3.8-omni-flash-realtime"
SPEC = "qwen:" + MODEL
FAKE_KEY = "test-only-never-a-real-credential"


class Socket:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.sent = []
        self.closed = 0

    def push(self, kind, **fields):
        self.incoming.put_nowait(json.dumps({"type": kind, **fields}))

    async def recv(self):
        result = await self.incoming.get()
        if isinstance(result, Exception):
            raise result
        return result

    async def send(self, text):
        self.sent.append(json.loads(text))

    async def close(self):
        self.closed += 1


@pytest.fixture
def socket(monkeypatch):
    ws = Socket()
    ws.dial = AsyncMock(return_value=ws)
    monkeypatch.setattr(qwen, "_PinnedConnect", ws.dial)
    monkeypatch.setattr(qwen.urllib.request, "proxy_bypass", lambda host: False)
    monkeypatch.setattr(qwen.urllib.request, "getproxies", lambda: {"socks": "socks://local", "https": "http://local"})
    monkeypatch.setenv("DASHSCOPE_API_KEY", FAKE_KEY)
    monkeypatch.setenv("FREEFALL_DASHSCOPE_BASE_URL", "https://wrong-endpoint.invalid")
    return ws


def config(**kw):
    return Config(bailian_platform="qianwen", live_provider=SPEC, grounder="", decider="local", **kw)


def handshake(ws):
    ws.push("session.created")
    ws.push("session.updated")


def frame(w=320, h=180, *, noise=False):
    image = Image.new("RGB", (w, h), "navy")
    if noise:
        image = Image.frombytes("RGB", (w, h), random.Random(7).randbytes(w * h * 3))
    buf = BytesIO()
    image.save(buf, "JPEG", quality=90)
    return Frame(buf.getvalue(), w, h, 0)


async def until(check):
    async with asyncio.timeout(2):
        while not check():
            await asyncio.sleep(0.002)


def test_trusted_hosts_only(socket, monkeypatch):
    for alias in ("qwen", "qwen-omni", "dashscope"):
        backend = make_backend(alias + ":" + MODEL, Config(bailian_workspace="ws-a1"))
        assert backend.name == SPEC
        assert backend.url() == "wss://ws-a1.cn-beijing.maas.aliyuncs.com/api-ws/v1/realtime?model=" + MODEL
    assert make_backend("qwen:", config()).url() == "wss://maas.qianwenaiapi.com/api-ws/v1/realtime?model=" + MODEL
    for cfg in (
        Config(provider="bailian:qwen3-vl-plus"),
        Config(bailian_workspace="a.invalid"),
        Config(bailian_platform="other"),
    ):
        with pytest.raises(ValueError):
            make_backend(SPEC, cfg)
    monkeypatch.delenv("DASHSCOPE_API_KEY")
    with pytest.raises(ProviderError, match="DASHSCOPE_API_KEY"):
        make_backend(SPEC, config())
    socket.dial.assert_not_called()


def test_proxy_selection(socket, monkeypatch):
    proxy = {"socks": "socks5://s"}
    monkeypatch.setattr(qwen.urllib.request, "getproxies", lambda: proxy)
    assert qwen._proxy("test") is True
    proxy["https"] = "http://secure"
    assert qwen._proxy("test") == "http://secure"
    proxy["wss"] = "http://explicit"
    assert qwen._proxy("test") == "http://explicit"
    monkeypatch.setattr(qwen.urllib.request, "proxy_bypass", lambda host: host == "test")
    assert qwen._proxy("test") is None


def test_handshake_and_streaming_order(socket):
    async def run():
        b = make_backend(SPEC, config())
        opening = asyncio.create_task(b.connect("instructions", TOOLS))
        await until(lambda: socket.dial.await_count)
        assert not socket.sent
        socket.push("session.created")
        await until(lambda: socket.sent)
        assert not opening.done()
        assert socket.dial.await_args.kwargs["additional_headers"] == {"Authorization": "Bearer " + FAKE_KEY}
        assert socket.dial.await_args.kwargs["proxy"] == "http://local"
        session = socket.sent[0]["session"]
        assert session["modalities"] == ["text", "audio"]
        assert session["input_audio_transcription"] == {"model": "qwen3-asr-flash-realtime"}
        assert session["audio"]["input"]["format"] == {"type": "pcm", "sample_rate": 16000}
        assert session["audio"]["output"]["format"]["sample_rate"] == 24000
        assert session["audio"]["output"]["voice"] == "Tina"
        assert session["turn_detection"]["type"] == "server_vad"
        assert {t["function"]["name"] for t in session["tools"]} == {t.name for t in TOOLS}
        socket.push("session.updated")
        await opening
        f = frame()
        await b.send_audio(b"", 24000)
        assert not await b.send_frame(f)
        await b.send_audio(b"\x00\x00" * 960, 24000)
        assert await b.send_frame(f)
        assert [m["type"] for m in socket.sent] == [
            "session.update",
            "input_audio_buffer.append",
            "input_image_buffer.append",
        ]
        assert len(base64.b64decode(socket.sent[1]["audio"])) == 640 * 2
        assert base64.b64decode(socket.sent[2]["image"]) == f.jpeg
        await b.close()
        await b.close()
        assert not await b.send_frame(f)
        assert socket.closed == 1

    asyncio.run(run())


def test_jpeg_limits_leave_original_mapping_untouched(socket):
    async def run():
        b = make_backend(SPEC, config())
        handshake(socket)
        await b.connect("", [])
        await b.send_audio(b"\x00\x00" * 320, 16000)
        f = frame(2200, 1320, noise=True)
        before = f.jpeg
        assert await b.send_frame(f)
        encoded = socket.sent[-1]["image"]
        assert len(encoded) <= 256_000
        with Image.open(BytesIO(base64.b64decode(encoded))) as compressed:
            assert compressed.format == "JPEG" and compressed.width <= 1920 and compressed.height <= 1080
            assert compressed.width / compressed.height == pytest.approx(f.width / f.height, rel=0.01)
        assert f.jpeg == before and (f.width, f.height) == (2200, 1320)
        f.meta["crop"] = [5, 5, 9, 9]
        assert not await b.send_frame(f)
        assert not await b.send_frame(Frame(b"bad frame", 1, 1, 0))
        await b.close()

    asyncio.run(run())


@pytest.mark.parametrize("ack", [False, True])
def test_session_error_before_media_is_redacted_and_closes(socket, ack):
    async def run():
        b = make_backend(SPEC, config())
        if ack:
            socket.push("session.created")
        socket.push("error", error={"code": "invalid_api_key", "message": FAKE_KEY})
        with pytest.raises(ProviderError) as err:
            await b.connect("", [])
        assert FAKE_KEY not in str(err.value)
        assert socket.closed == 1 and not b.first_audio.is_set()
        assert len(socket.sent) == int(ack)

    asyncio.run(run())


@pytest.mark.parametrize("closed", [False, True])
def test_live_disconnect_preserves_only_the_inspection_category(socket, closed):
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import Close

    async def run():
        b = make_backend(SPEC, config())
        handshake(socket)
        await b.connect("", [])
        if closed:
            socket.incoming.put_nowait(ConnectionClosedError(Close(4422, FAKE_KEY), None, None))
        else:
            socket.push("error", error={"code": "data_inspection_failed", "message": FAKE_KEY})
        events = [ev async for ev in b.events()]
        assert [ev.kind for ev in events] == ["error", "closed"]
        assert "safety filter" in events[0].text and FAKE_KEY not in events[0].text
        assert "安全审核" in b.terminal_error and FAKE_KEY not in b.terminal_error

    asyncio.run(run())


def test_audio_cumulative_asr_output_transcript_tools_and_disconnect(socket):
    async def run():
        handshake(socket)
        s = Session(config())
        s.emit = AsyncMock()
        s.emit_media = AsyncMock()
        f = s.ring.push(frame())
        await s.live_start(speak=True)
        agent = s.live
        try:
            await asyncio.sleep(0)
            assert [evt["type"] for evt in socket.sent] == ["session.update"]
            agent.feed_audio(b"\x00\x00" * 960)
            await until(lambda: len(socket.sent) >= 3)
            assert socket.sent[2] == {"type": "input_image_buffer.append", "image": f.b64()}
            socket.push("input_audio_buffer.speech_started")
            socket.push("conversation.item.input_audio_transcription.delta", text="打开", stash="浏览")
            socket.push("conversation.item.input_audio_transcription.delta", text="打开", stash="浏览器")
            socket.push("input_audio_buffer.speech_stopped")
            socket.push("conversation.item.input_audio_transcription.completed", transcript="打开浏览器。")
            socket.push("response.audio_transcript.delta", delta="好的")
            socket.push("response.audio_transcript.done", transcript="好的。")
            sound = b"\x01\x00" * 320
            socket.push("response.audio.delta", delta=base64.b64encode(sound).decode())
            socket.push(
                "response.done",
                response={
                    "status": "completed",
                    "usage": {
                        "input_tokens_details": {"audio_tokens": 7, "text_tokens": 2, "image_tokens": 1},
                        "output_tokens_details": {"audio_tokens": 5, "text_tokens": 3},
                    },
                },
            )
            socket.push("response.function_call_arguments.delta", call_id="one", delta="broken")
            for _ in range(2):
                socket.push(
                    "response.function_call_arguments.done", call_id="one", name="say", arguments='{"text":"安全测试"}'
                )
            socket.push("response.done", response={"status": "completed"})
            await until(lambda: socket.sent[-1]["type"] == "response.create")
            text = [c.kwargs for c in s.emit.await_args_list if c.args[0] == "live.transcript"]
            assert [m["text"] for m in text if m["role"] == "user"] == ["打开浏览", "打开浏览器", "打开浏览器。"]
            assert text[-1] == {"role": "agent", "text": "好的。", "final": True}
            s.emit_media.assert_awaited_once_with(3, sound)
            assert agent.metrics.usage.total() == 18
            assert [m["name"] for m in agent.metrics.tool_calls] == ["say"]
            item = socket.sent[-2]["item"]
            assert item["type"] == "function_call_output" and item["call_id"] == "one"
            assert json.loads(item["output"]) == {"ok": True}
            socket.push("response.done", response={"status": "cancelled"})
            socket.push("error", error={"message": FAKE_KEY, "code": "quota_exceeded"})
            await until(lambda: s.live is None and all(t.done() for t in agent.loops))
            assert agent.metrics.interrupts == 1 and agent.metrics.errors
            assert FAKE_KEY not in str(agent.metrics.errors)
            assert socket.closed == 1
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("arguments", ["[1]", "{", "null"])
def test_bad_function_arguments_never_execute(socket, arguments):
    async def run():
        b = make_backend(SPEC, config())
        handshake(socket)
        await b.connect("", TOOLS)
        socket.push("response.function_call_arguments.done", name="act", call_id="x", arguments=arguments)
        socket.push("response.done", response={"status": "completed"})
        socket.incoming.put_nowait("bad event")
        seen = [e.kind async for e in b.events()]
        assert "tool_call" not in seen and seen[-2:] == ["error", "closed"]
        assert json.loads(socket.sent[-2]["item"]["output"])["ok"] is False
        assert socket.closed == 1

    asyncio.run(run())


@pytest.mark.parametrize("failure", [False, True])
def test_closing_qwen_live_publishes_its_cancelled_delegate(socket, monkeypatch, failure):
    from freefall.providers.fake import FakeProvider

    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: FakeProvider(script="wait 100\n"))

    async def run():
        handshake(socket)
        s = Session(config(provider="fake:fixture"), ws=AsyncMock())
        sent = asyncio.Event()
        states, commands = [], []

        async def emit(kind, **data):
            if kind == "computer.commands":
                commands.extend(cmd["line"] for cmd in data["cmds"])
                sent.set()  # Leave this one command waiting for its acknowledgement.
            if kind == "task.updated":
                states.append(data["state"])

        s.emit = emit
        try:
            s.ring.push(frame())
            await s.live_start()
            old = s.live
            socket.push(
                "response.function_call_arguments.done",
                name="task",
                call_id="one",
                arguments=json.dumps({"op": "delegate", "text": "draft notes"}),
            )
            socket.push("response.done", response={"status": "completed"})
            await sent.wait()
            assert s.status == "Working" and states == ["active"]
            if failure:
                socket.push("error", error={"code": "quota_exceeded"})
                await old.loops[0]
            else:
                await s.live_stop()
            assert s.job.cancelled() and s.live is None and not s.turn_busy() and not s.pending
            assert commands == ["wait 100"]
            assert s.status == "Listening" and states == ["active", "stopped"]
        finally:
            await s.close()

    asyncio.run(asyncio.wait_for(run(), 3))


@pytest.mark.parametrize("outcome", ["completed", "needs_input", "stopped", None])
def test_delegate_reports_actual_task_result_without_unsolicited_user_text(socket, outcome):
    async def run():
        s = Session(config(provider="fake:demo"))

        async def plan(text, *, user):
            assert not user
            t = s.tasks.add(text, activate=True)

            async def complete():
                await asyncio.sleep(0)
                # The words alone do not distinguish a question from a summary.
                s.tasks.note("选择哪个文件夹？", t.id)
                if outcome == "needs_input":
                    s.asked.add(t.id)
                elif outcome == "stopped":
                    s.stopped.add(t.id)
                s.tasks.done(t.id)
                if outcome is None:
                    s.tasks.activate(t.id)  # A stale note must not reach the new run.

            s.job = asyncio.create_task(complete())
            return s.describe(t)

        s.start = plan
        b = make_backend(SPEC, s.cfg)
        agent = LiveAgent(s, b, None, None)
        result = await agent.tool_task("delegate", "验证本机测试")
        assert result["outcome"] == outcome and result["ok"] is (outcome == "completed")
        if outcome is None:
            assert result["state"] == "active" and result["note"] == ""
        else:
            assert result["state"] == ("stopped" if outcome == "stopped" else "done")
            assert result["note"] == "选择哪个文件夹？"
        assert not agent.tasks
        await s.close()

    asyncio.run(run())


def test_no_frame_after_commit_before_more_audio(socket):
    async def run():
        b = make_backend(SPEC, config())
        handshake(socket)
        await b.connect("", TOOLS)
        await b.send_audio(b"\x00\x00" * 960, 24000)
        socket.push("input_audio_buffer.committed")
        socket.push("response.text.delta", delta="收到")
        stream = b.events()
        text = await anext(stream)
        assert text.text == "收到" and not await b.send_frame(frame())
        await b.send_audio(b"\x00\x00" * 960, 24000)
        assert await b.send_frame(frame())
        await stream.aclose()
        assert socket.closed == 1

    asyncio.run(run())


@pytest.mark.parametrize("shutdown", ["client", "error", "socket"])
def test_closing_cancels_active_delegate_and_all_pumps(socket, shutdown):
    async def run():
        s = Session(config(provider="fake:demo"))
        started, released = asyncio.Event(), asyncio.Event()

        async def pending(brain, t, routine=None):
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                released.set()

        s.plan = pending
        handshake(socket)
        await s.live_start()
        agent = s.live
        try:
            socket.push(
                "response.function_call_arguments.done",
                name="task",
                call_id="job",
                arguments=json.dumps({"op": "delegate", "text": "等待演示"}),
            )
            await asyncio.wait_for(started.wait(), timeout=2)
            assert s.job and not s.job.done() and agent.tasks
            if shutdown == "client":
                await asyncio.wait_for(s.live_stop(), timeout=2)
            else:
                if shutdown == "socket":
                    socket.incoming.put_nowait(ConnectionClosedOK(None, None))
                else:
                    socket.push("error", error={"message": "socket lost"})
                await asyncio.wait_for(agent.loops[0], timeout=2)
            assert s.live is None and released.is_set() and s.current is None
            assert s.job.done() and not agent.tasks and all(t.done() for t in agent.loops)
            assert socket.closed == 1
            assert not [t for t in asyncio.all_tasks() if t != asyncio.current_task()]
        finally:
            await s.close()

    asyncio.run(run(), debug=True)


def test_handshake_cancel_closes_websocket(socket):
    async def run():
        socket.push("session.created")
        b = make_backend(SPEC, config())
        task = asyncio.create_task(b.connect("test", TOOLS))
        await until(lambda: socket.sent)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert socket.closed == 1 and not b.first_audio.is_set()

    asyncio.run(run(), debug=True)


@pytest.mark.parametrize("status", ["cancelled", "canceled", "failed", "incomplete"])
@pytest.mark.parametrize("previous", [False, True])
def test_late_output_after_an_unsuccessful_reply_without_created(socket, status, previous):
    from contextlib import aclosing

    async def run():
        backend = make_backend(SPEC, config())
        backend._ws = socket
        if previous:
            # An earlier completed response leaves its ID on the connection.
            socket.push("response.created", response={"id": "P"})
            socket.push("response.done", response={"id": "P", "status": "completed"})
        ended = {"id": "A", "status": status, "usage": {"input_tokens": 3}}
        socket.push("response.done", response=ended)
        socket.push("response.created", response={"id": "B"})
        socket.push("response.text.delta", response_id="B", delta="new ")
        socket.push("response.audio.delta", response_id="A", delta="CQA=")
        socket.push("response.text.done", response_id="A", text="late")
        socket.push("response.function_call_arguments.done", response_id="A", call_id="old", name="say", arguments="{}")
        socket.push("response.done", response=ended)
        socket.push("response.audio_transcript.delta", response_id="B", delta="reply")
        socket.push("response.audio.delta", response_id="B", delta="AgA=")
        socket.push("response.done", response={"id": "B", "status": "completed", "usage": {"input_tokens": 5}})
        socket.push("input_audio_buffer.speech_stopped")
        events = []
        async with aclosing(backend.events()) as stream, asyncio.timeout(2):
            async for event in stream:
                if event.kind == "activity":
                    break
                events.append(event)
        return events

    events = asyncio.run(run())
    assert [e.text for e in events if e.kind == "transcript_out"] == ["new ", "reply"]
    assert [e.audio for e in events if e.kind == "audio_out"] == [b"\x02\x00"]
    assert [e.usage.in_text for e in events if e.usage] == [3, 5]
    kinds = [e.kind for e in events]
    assert "tool_call" not in kinds
    assert kinds.count("interrupted") == 1 and kinds.count("turn_complete") == (3 if previous else 2)
    assert kinds.count("error") == (1 if status in ("failed", "incomplete") else 0)


def test_fresh_speech_retires_prior_call_and_keeps_session(socket):
    async def run():
        handshake(socket)
        s = Session(config())
        s.emit = AsyncMock()
        await s.live_start()
        agent = s.live
        pending, cancelled = asyncio.Event(), asyncio.Event()

        async def slow_act(lines):
            pending.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        agent.tool_act = slow_act
        try:
            socket.push("response.created", response={"id": "r1"})
            socket.push(
                "response.function_call_arguments.done",
                response_id="r1",
                name="act",
                call_id="first",
                arguments='{"lines":["click @t1"]}',
            )
            socket.push("response.done", response={"id": "r1", "status": "completed"})
            await asyncio.wait_for(pending.wait(), 2)
            socket.push("input_audio_buffer.speech_started")
            await asyncio.wait_for(cancelled.wait(), 2)
            await agent.backend.send_tool_result("first", "act", {"ok": True})
            socket.push("error", error={"message": "Unknown function call id: first"})
            socket.push("input_audio_buffer.speech_stopped")
            socket.push(
                "response.function_call_arguments.done",
                response_id="r1",
                name="say",
                call_id="late",
                arguments='{"text":"stale"}',
            )
            socket.push("response.created", response={"id": "r2"})
            socket.push(
                "response.function_call_arguments.done",
                response_id="r2",
                name="say",
                call_id="second",
                arguments='{"text":"ok"}',
            )
            socket.push("response.done", response={"id": "r2", "status": "completed"})
            await until(lambda: socket.sent[-1]["type"] == "response.create")
            assert [m["item"]["call_id"] for m in socket.sent if "item" in m] == ["second"]
            assert s.live is agent and agent.metrics.interrupts == 1
            assert not any(c.kwargs.get("text") == "stale" for c in s.emit.await_args_list)
        finally:
            await s.close()

    asyncio.run(run(), debug=True)


def test_reply_batch_waits_for_last_call_and_response_done(socket):
    async def run():
        handshake(socket)
        s = Session(config())
        s.emit = AsyncMock()
        await s.live_start()
        try:
            socket.push("response.created", response={"id": "r3"})
            for key in ("a", "b"):
                socket.push("response.function_call_arguments.done", name="say", call_id=key, arguments='{"text":"ok"}')
                await until(lambda key=key: len(s.live.metrics.tool_calls) == (1 if key == "a" else 2))
                assert not any(m["type"] == "response.create" for m in socket.sent)
            socket.push("response.done", response={"id": "r3", "status": "completed"})
            await until(lambda: socket.sent[-1]["type"] == "response.create")
            assert [m.get("item", {}).get("call_id") for m in socket.sent[1:]] == ["a", "b", None]
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("response_id", ["r1", None])
def test_speech_while_a_tool_output_drains_does_not_resume_that_turn(socket, response_id):
    async def run():
        backend = make_backend(SPEC, config())
        backend._ws = socket
        stream = backend.events()
        socket.push("response.created", response={"id": response_id})
        socket.push("response.function_call_arguments.done", name="say", call_id="a", arguments="{}")
        socket.push("response.done", response={"id": response_id, "status": "completed"})
        assert (await anext(stream)).kind == "tool_call"
        assert (await anext(stream)).kind == "turn_complete"
        writing, release = asyncio.Event(), asyncio.Event()
        send = socket.send

        async def paused(raw):
            await send(raw)
            if json.loads(raw)["type"] == "conversation.item.create":
                writing.set()
                await release.wait()

        socket.send = paused
        reply = asyncio.create_task(backend.send_tool_result("a", "say", {"ok": True}))
        try:
            await asyncio.wait_for(writing.wait(), 2)
            socket.push("input_audio_buffer.speech_started")
            socket.push("input_audio_buffer.speech_stopped")
            socket.push("response.text.delta", delta="next")
            async with asyncio.timeout(2):
                while (await anext(stream)).kind != "transcript_out":
                    pass
        finally:
            release.set()
            await reply
            await stream.aclose()
        assert [m["type"] for m in socket.sent] == ["conversation.item.create"]

    asyncio.run(run())


def test_a_commit_while_audio_drains_must_not_rearm_images(socket):
    async def run():
        backend = make_backend(SPEC, config())
        backend._ws = socket
        stream = backend.events()
        writing, release = asyncio.Event(), asyncio.Event()
        send = socket.send

        async def paused(raw):
            await send(raw)
            writing.set()
            await release.wait()

        socket.send = paused
        audio = b"\0\0" * 320
        pending = asyncio.create_task(backend.send_audio(audio, 16000))
        try:
            await asyncio.wait_for(writing.wait(), 2)
            socket.push("input_audio_buffer.committed")
            socket.push("response.text.delta", delta="next")
            assert (await anext(stream)).text == "next"
        finally:
            release.set()
            await pending
        try:
            assert not await backend.send_frame(frame())
            await backend.send_audio(audio, 16000)
            assert await backend.send_frame(frame())
        finally:
            await stream.aclose()

    asyncio.run(run())


def test_a_frame_being_encoded_cannot_cross_into_the_next_audio_buffer(socket, monkeypatch):
    import threading

    async def run():
        backend = make_backend(SPEC, config())
        backend._ws = socket
        stream = backend.events()
        loop = asyncio.get_running_loop()
        started, resume = asyncio.Event(), threading.Event()
        encode = qwen._jpeg

        def paused(image):
            loop.call_soon_threadsafe(started.set)
            assert resume.wait(3)
            return encode(image)

        monkeypatch.setattr(qwen, "_jpeg", paused)
        audio = b"\0\0" * 320
        await backend.send_audio(audio, 16000)
        old = asyncio.create_task(backend.send_frame(frame()))
        try:
            await asyncio.wait_for(started.wait(), 2)
            socket.push("input_audio_buffer.committed")
            socket.push("response.text.delta", delta="next")
            assert (await anext(stream)).text == "next"
            await backend.send_audio(audio, 16000)
        finally:
            resume.set()
        try:
            assert not await old
            assert backend.frames_sent == 0
            assert await backend.send_frame(frame())
        finally:
            await stream.aclose()

    asyncio.run(run())
