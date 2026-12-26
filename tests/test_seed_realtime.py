"""Offline Seed-Realtime wire tests with a scripted peer and synthetic media."""

import asyncio
import base64
import io
import json
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from freefall.capture.ring import FrameRing
from freefall.live import seed_agent, seed_realtime as seed
from freefall.providers.base import ProviderError
from freefall.types import Frame, ToolSpec


class Peer:
    def __init__(self):
        self.sent = []
        self.incoming = asyncio.Queue()
        self.closed = False

    def push(self, kind, **kw):
        self.incoming.put_nowait(json.dumps({"type": kind, **kw}))

    async def recv(self):
        return await self.incoming.get()

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def close(self):
        self.closed = True


@pytest.fixture
def peer(monkeypatch):
    peer = Peer()
    monkeypatch.setattr(seed, "_Connect", AsyncMock(return_value=peer))
    return peer


def backend():
    return seed.create("1.3.0.0", SimpleNamespace(api_key={"seed-realtime": "fixture-key"}.__getitem__), speak=True)


def test_credentials_and_redirect():
    with pytest.raises(ProviderError):
        seed.SeedRealtimeBackend(api_key="")
    with pytest.raises(ProviderError):
        seed.SeedRealtimeBackend("other", api_key="fixture-key")
    error = Exception("redirect")
    assert seed._Connect(seed._URL).process_redirect(error) is error


def test_handshake_and_stop(peer):
    async def run():
        b = backend()
        assert b.name == "seed-realtime:1.3.0.0"
        assert b.max_fps == 2 and not b.prefers_crops and not getattr(b, "full_duplex", False)
        assert b.cancel_on_interrupt and b.wait_for_delegate
        start = asyncio.create_task(b.connect("system", [ToolSpec("act", "perform", {"type": "object"})]))
        peer.push("session.updated")
        await asyncio.sleep(0)
        assert not start.done()
        peer.push("session.created")
        await start
        args, kw = seed._Connect.await_args
        assert args == ("wss://openspeech.bytedance.com/api/v3/realtime",)
        assert kw["additional_headers"] == {"X-Api-Key": "fixture-key"}
        (payload,) = peer.sent
        assert payload["type"] == "session.create"
        assert payload["extension"] == {"video": {"frame_format": "JPEG", "frame_rate": 2}}
        assert payload["session"] == {
            "model": "1.3.0.0",
            "instructions": "system",
            "audio": {
                "input": {"format": {"type": "pcm", "rate": 16000}},
                "output": {"format": {"type": "pcm_s16le", "rate": 24000}, "voice": "zh_female_vv_jupiter_bigtts"},
            },
            "tools": [{"type": "function", "name": "act", "description": "perform", "parameters": {"type": "object"}}],
        }
        with pytest.raises(ProviderError):
            await b.send_text("not a QA pair")
        stop = asyncio.create_task(b.close())
        peer.push("response.done")
        await asyncio.sleep(0)
        assert not stop.done() and peer.sent[-1] == {"type": "session.close"}
        peer.push("session.closed")
        await stop
        await b.close()
        assert peer.closed and len(peer.sent) == 2

    asyncio.run(run())


def test_active_turn_filters_short_noise_but_keeps_the_start_of_speech(peer):
    async def run():
        b = backend()
        b.require_user_turns()
        peer.push("session.created")
        await b.connect("", [])
        b._events({"type": seed._ASR + "completed", "transcript": "打开应用"})
        b._events({"type": "response.created", "response_id": "one"})
        quiet = bytes(960)
        tap = struct.pack("<480h", *([7000, -7000] * 240))
        voice = [struct.pack("<480h", *([k, -k] * 240)) for k in range(500, 1300, 100)]
        chunks = [tap, tap, quiet, quiet, quiet, quiet, quiet] + voice + [quiet] * 9
        for chunk in chunks:
            await b.send_audio(chunk, 24000)
        sent = [base64.b64decode(m["audio"]) for m in peer.sent if m["type"] == "input_audio_buffer.append"]
        assert len(sent) == len(chunks)
        assert [p for p in sent if any(p)] == [seed.resample_pcm16(p, 24000, 16000) for p in voice]
        peer.push("session.closed")
        await b.close()

    asyncio.run(run())


def test_media_and_pacing(peer, monkeypatch):
    async def run():
        b = backend()
        peer.push("session.created")
        await b.connect("", [])
        clock = SimpleNamespace(now=10.0)
        monkeypatch.setattr(seed, "time", SimpleNamespace(monotonic=lambda: clock.now))

        async def sleep(delay):
            clock.now += delay + 0.001

        monkeypatch.setattr(seed, "asyncio", SimpleNamespace(sleep=sleep, to_thread=asyncio.to_thread))
        pcm = struct.pack("<4800h", *range(4800))
        for i in range(0, len(pcm), 137):
            await b.send_audio(pcm[i : i + 137], 24000)
        assert clock.now == pytest.approx(10.181)
        packets = [base64.b64decode(m["audio"]) for m in peer.sent[1:] if m["type"] == "input_audio_buffer.append"]
        assert list(map(len, packets)) == [640] * 10
        assert struct.unpack("<3200h", b"".join(packets)) == tuple(i * 3 // 2 for i in range(3200))
        clock.now += 5
        await b.send_audio(bytes(1920), 24000)
        assert clock.now == pytest.approx(15.202)
        out = io.BytesIO()
        Image.new("RGB", (1600, 900)).save(out, "JPEG")
        frame = Frame(out.getvalue(), 1600, 900, 0)
        assert await b.send_frame(frame)
        assert peer.sent[-1]["type"] == "input_image_buffer.append"
        with Image.open(io.BytesIO(base64.b64decode(peer.sent[-1]["image"]))) as image:
            assert image.format == "JPEG" and image.size == (1280, 720)
        b.frame_allowed = lambda f: True
        encode = seed._jpeg

        def revoke(data):
            b.frame_allowed = lambda f: f is not frame
            return encode(data)

        monkeypatch.setattr(seed, "_jpeg", revoke)
        assert not await b.send_frame(frame)
        assert len(peer.sent) == 14

    asyncio.run(run())


@pytest.mark.parametrize(
    "size,expected",
    [
        ((2880, 1800), (1152, 720)),
        ((2881, 1801), (1152, 720)),
        ((900, 2400), (720, 1920)),
        ((900, 900), (720, 720)),
    ],
)
def test_frame_picture_is_bounded_by_its_short_edge(size, expected):
    out = io.BytesIO()
    Image.new("RGB", size, "#f0f4f7").save(out, "JPEG", quality=85)
    picture = base64.b64decode(seed._jpeg(out.getvalue()))
    with Image.open(io.BytesIO(picture), formats=["JPEG"]) as image:
        assert image.size == expected


def test_seed_frame_pacing_counts_a_blocking_send_from_its_start(monkeypatch):
    async def run():
        clock = {"now": 0.0}
        ring = FrameRing()
        writes: list[float] = []
        first = Frame(b"one", 64, 40, 0.0)
        second = Frame(b"two", 64, 40, 0.5)
        ring.push(first, seq=1)

        class FakeAsyncio:
            def __getattr__(self, name):
                return getattr(asyncio, name)

            async def sleep(self, delay):
                clock["now"] += max(0.0, delay)
                await asyncio.sleep(0)

        class View:
            def __init__(self, seq):
                self.seq = seq
                self.image = f"image-{seq}"
                self.frame_id = f"frame_{seq}"

            def matches(self, frame):
                return True

        class Encoder:
            def encode(self, frame, displays, **kwargs):
                return View(frame.seq)

        backend = SimpleNamespace(max_fps=2.0)
        agent = seed_agent.SeedRealtimeAgent.__new__(seed_agent.SeedRealtimeAgent)
        agent.backend = backend
        agent.s = SimpleNamespace(
            ring=ring,
            displays={},
            capture_mode="screen",
            clock=SimpleNamespace(now=lambda: clock["now"]),
        )
        agent._mic_ready = asyncio.Event()
        agent._mic_ready.set()
        agent._initial_seq = 0
        agent.closed = False
        agent.metrics = SimpleNamespace(frames_sent=0, frames_skipped=0)
        agent.timing = SimpleNamespace(sample=lambda *args: None)
        agent._encoder = Encoder()
        agent._native = False
        agent._views = []
        agent._ready = lambda frame: True
        agent._scope = lambda: None
        agent._shared_batch = lambda active, previous: [active]
        agent._record_evidence = lambda: None
        agent.current = lambda sent: True
        agent._age = lambda frame: 0.0
        agent._record = lambda *args, **kwargs: None
        agent._remember_view = lambda sent: None

        async def await_pending_meta():
            return None

        agent._await_pending_meta = await_pending_meta

        async def send_image(image, frame_id):
            writes.append(clock["now"])
            if len(writes) == 1:
                ring.push(second, seq=2)
                clock["now"] += 0.3  # a blocking write after the image reached the socket
            else:
                agent.closed = True

        backend.send_image = send_image
        monkeypatch.setattr(seed_agent, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
        monkeypatch.setattr(seed_agent, "asyncio", FakeAsyncio())
        monkeypatch.setattr(seed_agent, "_focus", lambda session: None)
        monkeypatch.setattr(seed_agent, "shared_cursor", lambda session, frame: None)
        monkeypatch.setattr(seed_agent, "timeline_mark", lambda *args: None)
        await asyncio.wait_for(agent._frames(), timeout=1.0)
        assert writes == pytest.approx([0.0, 0.5])

    asyncio.run(run())


def test_cancel_flushes_queued_audio_even_after_generation_ends():
    b = backend()
    b._events({"type": "response.created", "response_id": "one"})
    b._events({"type": "response.done", "response_id": "one"})
    assert b._events({"type": "response.canceled", "response_id": "one"})[0].kind == "interrupted"
    b._events({"type": "response.created", "response_id": "two"})
    assert not b._events({"type": "response.canceled", "response_id": "one"})
    assert b._events({"type": "response.output_audio.delta", "response_id": "two", "delta": "AAE="})[0].audio


def test_events_and_batched_tools(peer):
    async def run():
        b = backend()
        peer.push("session.created")
        await b.connect("", [])
        asr = "conversation.item.input_audio_transcription."
        peer.push(asr + "started")
        peer.push(asr + "delta", delta="停")
        peer.push(asr + "completed", transcript="停止")
        peer.push("response.created", response={"id": "r"})
        peer.push("response.output_text.delta", delta="好")
        peer.push("response.output_text.done", text="好的")
        peer.push("response.output_audio.delta", delta="AAE=")
        items = [{"name": "act", "call_id": cid, "arguments": '{"x": 1}'} for cid in ("a", "b")]
        peer.push("response.function_call_arguments.done", items=items)
        peer.push("response.function_call_arguments.done", items=[dict(items[0], call_id="c")])
        peer.push("response.canceled")
        peer.push("response.done")
        peer.push("response.output_audio.delta", delta="AAE=")
        peer.push("response.created", response_id="new")
        peer.push("response.output_audio.delta", response_id="r", delta="AAE=")
        peer.push("response.function_call_arguments.done", response_id="r", items=items)
        peer.push("response.done")
        peer.push("session.closed")
        events = []
        async for e in b.events():
            events.append(e)
            if e.call_id == "b":
                await b.send_tool_result("b", "act", {"ok": False})
                assert len(peer.sent) == 1
                await b.send_tool_result("a", "act", {"ok": True})
            if e.kind == "interrupted":
                await b.send_tool_result("c", "act", {"ok": False})
        assert [e.kind for e in events] == [
            "transcript_in",
            "transcript_in",
            "response_started",
            "transcript_out",
            "transcript_out",
            "audio_out",
            "tool_call",
            "tool_call",
            "tool_call",
            "interrupted",
            "response_started",
            "turn_complete",
            "closed",
        ]
        assert events[1].final and events[1].text == "停止"
        assert events[4].replace and events[5].audio == bytes([0, 1])
        assert events[6].args == {"x": 1}
        assert peer.closed and len(peer.sent) == 2
        assert peer.sent[1] == {
            "type": "conversation.item.create",
            "items": [
                {
                    "type": "message",
                    "role": "tool",
                    "call_id": cid,
                    "content": [{"type": "input_text", "text": json.dumps({"ok": cid == "a"})}],
                }
                for cid in ("a", "b")
            ],
        }

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["connect", "server", "bad_batch", "transport"])
def test_fail_closed(peer, failure):
    async def run():
        b = backend()
        if failure == "connect":
            peer.push("error", error="fixture-key")
            with pytest.raises(ProviderError) as exc:
                await b.connect("", [])
            assert "fixture-key" not in str(exc.value)
        else:
            peer.push("session.created")
            await b.connect("", [])
            if failure == "server":
                peer.push("error", error="fixture-key")
            elif failure == "transport":
                peer.recv = AsyncMock(side_effect=OSError("fixture-key"))
            else:
                peer.push("response.created")
                peer.push(
                    "response.function_call_arguments.done",
                    items=[
                        {"call_id": "x", "name": "act", "arguments": "{}"},
                        {"call_id": "y", "name": "act", "arguments": "fixture-key"},
                    ],
                )
            events = [e async for e in b.events()]
            assert [e.kind for e in events if e.kind != "response_started"] == ["error", "closed"]
            assert "fixture-key" not in repr(events)
        assert peer.closed

    asyncio.run(run())


FC = "response.function_call_arguments.done"
ASR = "conversation.item.input_audio_transcription."


def items(*ids):
    return [{"name": "act", "call_id": cid, "arguments": "{}"} for cid in ids]


def test_replayed_response_and_call_do_not_run_again(peer):
    async def run():
        b = backend()
        peer.push("session.created")
        await b.connect("", [])
        peer.push("response.created", response_id="old")
        peer.push(FC, items=items("a"))
        peer.push(FC, items=items("a"))
        peer.push("response.canceled")
        peer.push("response.created", response_id="new")
        peer.push("response.created", response_id="old")
        peer.push(FC, response_id="old", items=items("late"))
        peer.push(FC, response_id="new", items=items("b"))
        peer.push("session.closed")
        calls = []
        async for event in b.events():
            if event.kind == "tool_call":
                calls.append(event.call_id)
                await b.send_tool_result(event.call_id, "act", {})
        assert calls == ["a", "b"]

    asyncio.run(run())


def test_takeover_mid_batch_and_fresh_anonymous_turn(peer):
    async def run():
        b = backend()
        peer.push("session.created")
        await b.connect("", [])
        peer.push("response.created", event_id="start")
        peer.push("response.output_text.delta", response_id="old", delta="hi")
        peer.push(FC, items=items("a", "b", "c"))
        peer.push("response.canceled")
        peer.push("response.created", event_id="late")
        peer.push(FC, items=items("late"))
        peer.push(ASR + "started")
        peer.push(ASR + "completed", transcript="下一轮")
        peer.push("response.created", event_id="start")
        peer.push("response.created", event_id="next")
        peer.push("response.canceled", response_id="old")
        peer.push(FC, items=items("b"))
        peer.push(FC, items=items("late"))
        peer.push(FC, items=items("fresh"))
        peer.push("session.closed")
        ids, calls = [], []
        async for event in b.events():
            if event.kind == "response_started":
                ids.append(b.response_id)
            if event.kind == "tool_call":
                calls.append(event.call_id)
                await b.send_tool_result(event.call_id, "act", {})
                if event.call_id == "a":
                    assert b.invalidate()
                    assert not b.invalidate()
                    assert len(peer.sent) == 1
                    await b.cancel_response()
                    await b.send_tool_result("b", "act", {})
                    await b.send_tool_result("c", "act", {})
        assert calls == ["a", "fresh"]
        assert len(ids) == len(set(ids)) == 2 and all(ids)
        assert len(peer.sent) == 3 and peer.sent[1] == {"type": "response.cancel"}
        assert peer.sent[2]["items"][0]["call_id"] == "fresh"

    asyncio.run(run())


def test_observation_frame_and_usage(peer):
    async def run():
        b = backend()
        seen = []

        def observe(kind):
            seen.append(kind)
            raise RuntimeError

        b.observe = observe
        peer.push("session.created")
        await b.connect("", [])
        await b.send_image("AAE=", "frame_1")
        assert peer.sent[-1] == {"type": "input_image_buffer.append", "image": "AAE=", "frame_id": "frame_1"}
        await b.send_audio(bytes(1920), 24000)
        peer.push("response.created", question_id="q")
        peer.push(FC, items=items("a"))
        usage = {
            "input_token_details": {"text_tokens": 1, "audio_tokens": 2, "image_tokens": 3},
            "output_token_details": {"text_tokens": 4, "audio_tokens": 5},
        }
        peer.push("response.done", response={"usage": usage})
        peer.push("response.done", response={"usage": usage})
        peer.push("response.canceled", question_id="q")
        peer.push("session.closed")
        counts = []
        async for event in b.events():
            if event.kind == "tool_call":
                await b.send_tool_result("a", "act", {})
            if event.kind == "usage":
                counts.append(event.usage)
        assert counts == [seed.Usage(1, 2, 3, 4, 5)]
        assert seen == [
            "session.created",
            "input_image_buffer.append",
            "input_audio_buffer.append",
            "input_audio_buffer.append",
            "response.created",
            FC,
            "conversation.item.create",
            "response.done",
            "response.canceled",
            "session.closed",
        ]

    asyncio.run(run())


@pytest.mark.parametrize(
    "bad",
    [
        {"type": "response.created", "response_id": "x", "response": {"id": "y"}},
        {"type": FC, "items": items("a", "a")},
        {"type": FC, "items": items(*map(str, range(65)))},
        {"type": FC, "items": items("a"), "response_id": []},
        {"type": "response.output_audio.delta", "delta": "AA=="},
    ],
)
def test_invalid_response_closes_without_dispatch(peer, bad):
    async def run():
        b = backend()
        peer.push("session.created")
        await b.connect("", [])
        peer.push("response.created")
        peer.incoming.put_nowait(json.dumps(bad))
        peer.push("session.closed")
        assert [e.kind async for e in b.events()] == ["response_started", "error", "closed"]

    asyncio.run(run())


def test_close_with_active_reader_waits_for_server(monkeypatch):
    from websockets.asyncio.client import connect
    from websockets.asyncio.server import serve

    async def run():
        received = []
        observed = []

        async def handler(ws):
            received.append(json.loads(await ws.recv())["type"])
            await ws.send(json.dumps({"type": "session.created"}))
            received.append(json.loads(await ws.recv())["type"])
            await ws.send(json.dumps({"type": "response.created"}))
            await ws.send(json.dumps({"type": "session.closed"}))

        async with asyncio.timeout(3), serve(handler, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            monkeypatch.setattr(seed, "_Connect", lambda *a, **kw: connect(f"ws://127.0.0.1:{port}", proxy=None))
            b = backend()
            b.observe = observed.append
            await b.connect("", [])
            reader = asyncio.create_task(anext(b.events()))
            await asyncio.sleep(0)
            await b.close()
            assert (await reader).kind == "closed"
        assert received == ["session.create", "session.close"]
        assert observed == ["session.created", "session.closed"]

    asyncio.run(run())


def test_old_question_and_transcription_replays(peer):
    async def run():
        b = backend()
        peer.push("session.created")
        await b.connect("", [])
        peer.push(ASR + "completed", transcript="旧", item_id="i")
        peer.push("response.created", question_id="q")
        peer.push(FC, items=items("old"))
        peer.push("response.done")
        peer.push(ASR + "completed", transcript="旧", item_id="i")
        peer.push("response.created")
        peer.push(FC, items=items("late"))
        peer.push(ASR + "started")
        peer.push("response.created", question_id="q")
        peer.push(FC, items=items("stale"))
        peer.push("response.created", question_id="new")
        peer.push(FC, items=items("new"))
        peer.push("session.closed")
        calls = []
        async for event in b.events():
            if event.kind == "tool_call":
                calls.append(event.call_id)
            if event.kind == "turn_complete":
                assert not b.invalidate()
                await b.send_tool_result("old", "act", {})
        assert calls == ["old", "new"]
        assert len(peer.sent) == 1

    asyncio.run(run())


def test_old_asr_completion_cannot_release_takeover(peer):
    async def run():
        b = backend()
        peer.push("session.created")
        await b.connect("", [])
        peer.push("response.created")
        peer.push(ASR + "started")
        peer.push(ASR + "delta", delta="旧")
        peer.push(ASR + "completed", transcript="旧")
        peer.push("response.created")
        peer.push(FC, items=items("late"))
        peer.push(ASR + "started")
        peer.push("response.created")
        peer.push(FC, items=items("new"))
        peer.push("session.closed")
        calls = []
        async for event in b.events():
            if event.kind == "transcript_in" and not event.final:
                assert b.invalidate()
                await b.cancel_response()
                await b.cancel_response()
            if event.kind == "tool_call":
                calls.append(event.call_id)
        assert calls == ["new"]
        assert peer.sent[1:] == [{"type": "response.cancel"}]

    asyncio.run(run())


def test_pending_limit_across_batches(peer):
    async def run():
        b = backend()
        peer.push("session.created")
        await b.connect("", [])
        peer.push("response.created")
        peer.push(FC, items=items(*map(str, range(64))))
        peer.push(FC, items=items("overflow"))
        peer.push("session.closed")
        events = [e async for e in b.events()]
        assert [e.kind for e in events] == ["response_started"] + ["tool_call"] * 64 + ["error", "closed"]
        await b.send_tool_result("0", "act", {})
        assert len(peer.sent) == 1

    asyncio.run(run())


def test_post_takeover_transcript_can_begin_with_a_delta(peer):
    async def run():
        b = backend()
        peer.push("session.created")
        await b.connect("", [])
        peer.push("response.created", response_id="old")
        peer.push(ASR + "delta", delta="下一句")
        peer.push("response.created", response_id="premature")
        peer.push(FC, response_id="premature", items=items("too-early"))
        peer.push(ASR + "completed", transcript="下一句", item_id="next")
        peer.push("response.created", response_id="old")
        peer.push(FC, response_id="old", items=items("stale"))
        peer.push("response.created", response_id="new")
        peer.push(FC, response_id="new", items=items("fresh"))
        peer.push("session.closed")
        calls = []
        async for event in b.events():
            if event.kind == "response_started" and b.response_id == "old":
                assert b.invalidate()
            if event.kind == "tool_call":
                calls.append(event.call_id)
        assert calls == ["fresh"]

    asyncio.run(run())


def test_speech_onset_drains_ambient_noise_after_protection_ends(peer):
    async def run():
        b = backend()
        b.require_user_turns()
        peer.push("session.created")
        await b.connect("", [])
        b._events({"type": seed._ASR + "completed", "transcript": "开始"})
        b._events({"type": "response.created", "response_id": "one"})
        # Non-zero low-level ambient mic floor (-65 dBFS) fills the 5-packet onset buffer.
        ambient = struct.pack("<480h", *([15, -15] * 240))
        for _ in range(6):
            await b.send_audio(ambient, 24000)
        assert len(b._onset.pending) == 5
        # Once generation finishes and playback is idle, ambient noise must not keep a 100 ms queue.
        b._events({"type": "response.done", "response_id": "one"})
        speech = struct.pack("<480h", *([3000, -3000] * 240))
        await b.send_audio(speech, 24000)
        assert not b._onset.pending
        last_sent = base64.b64decode(peer.sent[-1]["audio"])
        assert last_sent == seed.resample_pcm16(speech, 24000, 16000)
        peer.push("session.closed")
        await b.close()

    asyncio.run(run())


def test_early_audio_deltas_above_64_do_not_crash_before_asr_completed(peer):
    async def run():
        b = backend()
        b.require_user_turns()
        peer.push("session.created")
        await b.connect("", [])
        peer.push(ASR + "started")
        peer.push("response.created", response_id="early")
        for _ in range(80):
            peer.push("response.output_audio.delta", response_id="early", delta="AAE=")
        peer.push(ASR + "completed", transcript="继续")
        peer.push("response.done", response_id="early")
        peer.push("session.closed")
        events = [e async for e in b.events()]
        assert not any(e.kind == "error" for e in events)
        assert sum(e.kind == "audio_out" for e in events) == 80

    asyncio.run(run())


def test_repeated_scheduler_jitter_does_not_accumulate_a_half_second_backlog(peer, monkeypatch):
    async def run():
        b = backend()
        peer.push("session.created")
        await b.connect("", [])
        clock = SimpleNamespace(now=10.0, sleeps=0)
        monkeypatch.setattr(seed, "time", SimpleNamespace(monotonic=lambda: clock.now))

        async def sleep(delay):
            clock.sleeps += 1
            clock.now += delay + (0.008 if clock.sleeps % 10 == 0 else 0)

        with monkeypatch.context() as patch:
            patch.setattr(seed, "asyncio", SimpleNamespace(sleep=sleep))
            for _ in range(1001):
                await b.send_audio(bytes(960), 24000)
            assert clock.now == pytest.approx(30, abs=0.012)
        peer.push("session.closed")
        await b.close()

    asyncio.run(run())


def test_hosted_voice_uses_only_raixis_bearer(peer, monkeypatch):
    from freefall import raixis_auth
    from freefall.live import make_backend

    monkeypatch.setattr(raixis_auth, "api_base", lambda: "https://gateway.example")
    monkeypatch.setattr(raixis_auth, "get_access_token", lambda: "local-bearer")

    async def run():
        b = make_backend("raixis-realtime:1.3.0.0", SimpleNamespace(), session_id="s_localvoice")
        peer.push("session.created")
        await b.connect("system", [])
        args, kw = seed._Connect.await_args
        assert args == ("wss://gateway.example/api/seeddive/v1/realtime",)
        assert kw["additional_headers"] == {
            **raixis_auth.client_headers(),
            "Authorization": "Bearer local-bearer",
            "X-SeedDive-Session-Id": "s_localvoice",
        }
        assert b.name == "raixis-realtime:1.3.0.0"
        peer.push("session.closed")
        await b.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("status", "notice"),
    [
        (401, "请检查锐识账号登录和实时语音权限"),
        (403, "请检查锐识账号登录和实时语音权限"),
        (402, "锐识积分不足，请充值后恢复监听"),
        (404, "锐识实时语音服务拒绝了请求"),
        (429, "锐识实时请求过于频繁，请稍后重试。"),
        (502, "锐识实时服务暂不可用，请稍后重试。"),
    ],
)
def test_hosted_seed_handshake_retains_only_a_fixed_notice(peer, monkeypatch, status, notice):
    from websockets.datastructures import Headers
    from websockets.http11 import Response

    from freefall import raixis_auth

    monkeypatch.setattr(raixis_auth, "get_access_token", lambda: "fixture")
    refused = Response(status, "private reason", Headers(), body=b"private response")
    seed._Connect.side_effect = [seed.InvalidStatus(refused), peer]

    async def run():
        b = seed.SeedRealtimeBackend(api_key=None, hosted_session="fixture")
        with pytest.raises(ProviderError) as err:
            await b.connect("system", [])
        assert "private" not in str(err.value)
        assert b.terminal_error == notice
        assert seed._Connect.await_count == 1 and not peer.sent

        # A later attempt with the same backend must not inherit the refusal.
        peer.push("session.created")
        await b.connect("system", [])
        assert b.terminal_error is None
        peer.push("session.closed")
        await b.close()

    asyncio.run(run())


def test_hosted_seed_login_error_precedes_any_connection(peer, monkeypatch):
    from freefall import raixis_auth

    async def run():
        b = seed.SeedRealtimeBackend(api_key=None, hosted_session="fixture")
        monkeypatch.setattr(raixis_auth, "get_access_token", lambda: None)
        with pytest.raises(ProviderError):
            await b.connect("system", [])
        assert b.terminal_error == "请先登录锐识账号"

        def expired():
            raise raixis_auth.RaixisAuthError("private refresh failure", status_code=401)

        monkeypatch.setattr(raixis_auth, "get_access_token", expired)
        with pytest.raises(ProviderError) as err:
            await b.connect("system", [])
        assert "private" not in str(err.value)
        assert b.terminal_error == "请检查锐识账号登录和实时语音权限"
        seed._Connect.assert_not_awaited()
        assert not peer.sent

    asyncio.run(run())


def test_hosted_reconnect_rejects_replayed_replies():
    b = seed.SeedRealtimeBackend(api_key=None, hosted_session="s_reconnect")
    assert [e.kind for e in b._events({"type": "response.created", "response_id": "old"})] == ["unprompted"]


@pytest.mark.parametrize("code,terminal", [(4401, False), (4402, True), (4503, False), (4403, True)])
def test_hosted_expired_token_refreshes_on_next_start_but_quota_stops(peer, code, terminal):
    from websockets.frames import Close

    async def run():
        b = seed.SeedRealtimeBackend(api_key=None, hosted_session="s_reconnect")
        b._ws = peer
        peer.recv = AsyncMock(side_effect=seed.ConnectionClosed(Close(code, ""), None))
        with pytest.raises(seed.ConnectionClosed):
            await b._receive(peer)
        assert bool(b.terminal_error) is terminal

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["drive", "background"])
def test_raixis_live_session_stays_on_hosted_transport(peer, monkeypatch, mode):
    from freefall import raixis_auth
    from freefall.config import RAIXIS_REALTIME, RAIXIS_SEED, Config
    from freefall.live.seed_agent import SeedRealtimeAgent
    from freefall.server.session import Session

    monkeypatch.setattr(raixis_auth, "get_access_token", lambda: "fixture")
    monkeypatch.setattr(raixis_auth, "api_base", lambda: "https://gateway.example")

    async def run():
        emitted = []

        async def send(raw):
            emitted.append(json.loads(raw))

        s = Session(
            Config(provider=RAIXIS_SEED, live_provider=RAIXIS_REALTIME, stt="off", decider="fake"),
            ws=SimpleNamespace(send=send),
        )
        s.mode = mode
        s.modes.add(mode)
        s.owner = True
        try:
            peer.push("session.created")
            await s.live_start(RAIXIS_REALTIME)
            assert isinstance(s.live, SeedRealtimeAgent)
            assert s.live.backend.name == RAIXIS_REALTIME
            s.live.feed_audio(bytes(4800))
            await asyncio.sleep(0)
            seed._Connect.assert_not_awaited()
            s.live.feed_audio(struct.pack("<h", 4000) * 1920)
            async with asyncio.timeout(2):
                while not peer.sent:
                    await asyncio.sleep(0)
            tools = {tool["name"] for tool in peer.sent[0]["session"]["tools"]}
            assert tools == {"submit_task"}
            assert s.live.backend.playing is not None
            assert seed._Connect.await_args.kwargs["additional_headers"]["X-SeedDive-Session-Id"] == s.id
            assert any(e["type"] == "live.state" and e["data"]["on"] for e in emitted)
            peer.push("session.closed")
            await s.live_stop()
            assert s.live is None and not s._closed
        finally:
            await s.close()

    asyncio.run(run())


def test_hosted_early_audio_before_created_does_not_block_sleep(peer):
    async def run():
        b = backend()
        b.require_user_turns()
        peer.push("session.created")
        await b.connect("", [])
        peer.push(ASR + "started")
        peer.push("response.output_audio.started", response_id="r", question_id="q")
        peer.push("response.output_audio.delta", delta="AAE=")
        peer.push("response.created", question_id="q")
        peer.push("response.output_text.done", response_id="r", question_id="q", text="好的")
        peer.push(ASR + "completed", text="请回答")
        peer.push("response.done", response={"id": "r"})
        peer.push("session.closed")
        kinds = [e.kind async for e in b.events()]
        assert kinds[:5] == ["transcript_in", "response_started", "audio_out", "transcript_out", "turn_complete"]

    asyncio.run(run())


def test_local_wake_keeps_first_packets_through_delayed_handshake(peer, monkeypatch):
    from freefall import raixis_auth
    from freefall.config import RAIXIS_REALTIME, RAIXIS_SEED, Config
    from freefall.server.session import Session

    monkeypatch.setattr(raixis_auth, "get_access_token", lambda: "fixture")
    monkeypatch.setattr(raixis_auth, "api_base", lambda: "https://gateway.example")

    async def run():
        s = Session(
            Config(provider=RAIXIS_SEED, live_provider=RAIXIS_REALTIME, stt="off", decider="fake"),
            ws=SimpleNamespace(send=AsyncMock()),
        )
        try:
            await s.live_start(RAIXIS_REALTIME)
            agent = s.live
            first = [struct.pack("<h", level) * 480 for level in [10, 25, 600, 1200, 1800]]
            prefix = b"".join(first)
            agent.feed_audio(prefix[:777])
            agent.feed_audio(prefix[777:])
            async with asyncio.timeout(2):
                while not peer.sent:
                    await asyncio.sleep(0)
            # More than the original half-second backlog while the peer is still opening.
            during = [struct.pack("<h", n) * 480 for n in range(2000, 2030)]
            for packet in during:
                agent.feed_audio(packet)
            peer.push("session.created")
            async with asyncio.timeout(2):
                while len(peer.sent) < 1 + len(first) + len(during):
                    await asyncio.sleep(0.01)
            sent = [base64.b64decode(e["audio"]) for e in peer.sent if e["type"] == "input_audio_buffer.append"]
            assert sent == [seed.resample_pcm16(packet, 24000, 16000) for packet in first + during]
            assert s.live is agent
        finally:
            peer.push("session.closed")
            await s.close()

    asyncio.run(run())


def test_rejected_resume_restores_text_before_any_audio(peer, monkeypatch):
    from freefall import raixis_auth
    from freefall.live.local_wake import VoiceContext

    monkeypatch.setattr(raixis_auth, "get_access_token", lambda: "fixture")
    monkeypatch.setattr(raixis_auth, "api_base", lambda: "https://gateway.example")

    async def run():
        b = seed.SeedRealtimeBackend(api_key=None, hosted_session="s_reconnect")
        b.voice_context = VoiceContext()
        b.voice_context.restore("owner", False)
        b.voice_context.remember("user", "蓝色风筝")
        peer.subprotocol = "raixis.context.v1"
        peer.push("raixis.context", owner="owner", resuming=True)
        peer.push("raixis.context", owner="owner", resuming=False)
        peer.push("session.created")
        await b.connect("system", [])
        assert [e["type"] for e in peer.sent] == ["session.create", "session.create"]
        assert peer.sent[0]["session"]["instructions"] == "system"
        assert "蓝色风筝" in peer.sent[1]["session"]["instructions"]
        peer.push("session.closed")
        await b.close()

    asyncio.run(run())
