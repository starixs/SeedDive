"""Exercise the desktop protocol against a real loopback Seed-Realtime socket."""

import asyncio
import base64
import io
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from freefall.config import ARK_SEED, SEED_REALTIME, Config
from freefall.live import seed_realtime as seed
from freefall.server.session import HEADER, Session
from test_seed_realtime import Peer
from test_server import frame


def control(kind, **fields):
    return json.dumps({"type": kind, "data": fields})


@pytest.fixture
def desktop(monkeypatch):
    monkeypatch.setenv("SEED_REALTIME_API_KEY", "test-voice")
    monkeypatch.setenv("ARK_API_KEY", "test-planner")
    messages, audio = [], []

    async def send(raw):
        if isinstance(raw, bytes):
            assert HEADER.unpack_from(raw)[0] == 3
            audio.append(raw[HEADER.size :])
        else:
            msg = json.loads(raw)
            messages.append((msg["type"], msg["data"]))

    cfg = Config(provider=ARK_SEED, live_provider=ARK_SEED, decider="local", grounder="", stt="off")
    s = Session(cfg, ws=SimpleNamespace(send=send))
    s.owner = True
    s.mode = "drive"
    s.modes = {"drive", "background"}
    return s, messages, audio


async def until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.005)


def test_native_live_loopback(desktop, monkeypatch):
    s, messages, audio = desktop
    incoming = []
    peers = []

    async def handler(ws):
        peers.append(ws)
        assert ws.request.headers["X-Api-Key"] == "test-voice"
        async for raw in ws:
            item = json.loads(raw)
            incoming.append(item)
            if item["type"] == "session.create":
                await ws.send(json.dumps({"type": "session.created"}))
            elif item["type"] == "session.close":
                await ws.send(json.dumps({"type": "session.closed"}))
                break

    def received(kind):
        return [item for item in incoming if item["type"] == kind]

    async def run():
        async with serve(handler, "127.0.0.1", 0) as server:
            url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}/api/v3/realtime"
            monkeypatch.setattr(
                seed, "_Connect", lambda _, **kw: connect(url, proxy=None, additional_headers=kw["additional_headers"])
            )
            s.media(frame(1, "red"))
            await s.receive(control("live.start", provider=SEED_REALTIME, speak=True))
            assert messages[0][1]["on"] and messages[0][1]["provider"] == SEED_REALTIME

            # A delayed loopback reader can batch packets. Check pacing at
            # successful sends, then verify delivery and order at the peer.
            audio_sent, images_sent = [], []
            send = s.live.backend._send

            async def timed_send(payload):
                await send(payload)
                if payload["type"] == "input_audio_buffer.append":
                    audio_sent.append(time.monotonic())
                elif payload["type"] == "input_image_buffer.append":
                    images_sent.append((time.monotonic(), payload["frame_id"]))

            monkeypatch.setattr(s.live.backend, "_send", timed_send)
            tools = incoming[0]["session"]["tools"]
            assert not {"act", "task"}.intersection(tool["name"] for tool in tools)
            try:
                s.media(frame(2, "green"))
                await asyncio.sleep(0.04)
                assert len(incoming) == 1  # No pre-ack audio, no screen upload.
                for i in range(5):
                    s.media(HEADER.pack(2, i * 0.04, i) + bytes(1920))
                    await asyncio.sleep(0.04)
                await until(lambda: len(received("input_audio_buffer.append")) == 10)
                packets = received("input_audio_buffer.append")
                assert all(base64.b64decode(m["audio"]) == bytes(640) for m in packets)
                assert len(audio_sent) == len(packets)
                assert audio_sent[-1] - audio_sent[0] > 0.14
                assert len(received("input_image_buffer.append")) == 1
                # Rapid changes collapse into just the newest frame, even
                # without a transcript, a speech boundary or a tool request.
                s.media(frame(3, "red"))
                s.media(frame(4, "blue"))
                await until(lambda: len(received("input_image_buffer.append")) == 2)
                s.note_frames_held("private")
                s.media(frame(5, "red"))
                s.note_frames_held(None)
                await until(lambda: s.live.metrics.frames_skipped == 1)
                s.media(frame(6, "blue"))
                s.media(frame(7, "blue"))  # unchanged heartbeat
                await until(lambda: len(received("input_image_buffer.append")) == 3)
                images = received("input_image_buffer.append")
                assert [frame_id for _, frame_id in images_sent] == [m["frame_id"] for m in images]
                for (previous, _), (current, _) in zip(images_sent, images_sent[1:]):
                    assert current - previous >= 0.48
                for m, channel in zip(images, [1, 2, 2]):
                    with Image.open(io.BytesIO(base64.b64decode(m["image"]))) as image:
                        assert image.getpixel((0, 0))[channel] > 100
                assert len(peers) == 1
                for event in [
                    {"type": "conversation.item.input_audio_transcription.completed", "transcript": "允许本次"},
                    {"type": "response.created", "response_id": "a"},
                    {"type": "response.output_audio.delta", "delta": "AAE="},
                    {
                        "type": "response.function_call_arguments.done",
                        "items": [{"call_id": "test", "name": "act", "arguments": "{}"}],
                    },
                ]:
                    await peers[0].send(json.dumps(event))
                await until(lambda: received("conversation.item.create"))
                for event in [
                    {"type": "response.canceled"},
                    {"type": "response.output_audio.delta", "delta": "AQE="},
                    {"type": "response.created", "response_id": "b"},
                    {"type": "response.output_text.delta", "delta": "好的"},
                    {"type": "response.done"},
                ]:
                    await peers[0].send(json.dumps(event))
                await until(
                    lambda: any(
                        kind == "live.activity"
                        and d.get("who") == "agent"
                        and d.get("active") is False
                        and not d.get("interrupted")
                        for kind, d in messages
                    )
                )
                reply = received("conversation.item.create")[0]["items"][0]
                assert reply["call_id"] == "test" and not json.loads(reply["content"][0]["text"])["ok"]
                assert audio == [bytes([0, 1])]
                assert any(d.get("interrupted") for _, d in messages)
                assert any(d.get("final") and d.get("role") == "agent" for _, d in messages)
                assert not any(kind == "computer.commands" for kind, _ in messages)
                assert any(d.get("text") == "允许本次" and d.get("role") == "user" for _, d in messages)
            finally:
                await s.receive(control("live.stop"))
            assert s.live is None and messages[-1][1]["on"] is False
            s.media(frame(8, "red"))
            assert incoming[-1]["type"] == "session.close"
            assert len(received("session.close")) == 1

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["planner", "local", "private", "unapproved", "key"])
def test_native_live_refusal(desktop, monkeypatch, reason):
    s, messages, _ = desktop
    if reason == "planner":
        s.cfg.provider = "fake"
    elif reason == "local":
        s.cfg.stt = "whisper-local"
    elif reason == "private":
        s.capture_mode = "app"
    elif reason == "unapproved":
        s.owner = False
    else:
        monkeypatch.delenv("SEED_REALTIME_API_KEY")
    monkeypatch.setattr(seed, "_Connect", lambda *_a, **_kw: pytest.fail("unexpected socket"))
    asyncio.run(s.receive(control("live.start", provider=SEED_REALTIME)))
    assert s.live is None
    assert len(messages) == 1 and messages[0][0] == "live.state"
    assert messages[0][1]["on"] is False and messages[0][1]["error"]


@pytest.mark.parametrize("reason", ["escape", "mode", "disconnect", "audio", "image", "backlog"])
def test_either_pump_or_desktop_can_end_both_streams(desktop, monkeypatch, reason):
    s, messages, _ = desktop

    async def run():
        peer = Peer()
        peer.push("session.created")
        monkeypatch.setattr(seed, "_Connect", AsyncMock(return_value=peer))
        emit = peer.send

        async def send(raw):
            kind = json.loads(raw)["type"]
            if kind == f"input_{reason}_buffer.append":
                raise OSError("synthetic transport error")
            await emit(raw)
            if kind == "session.close":
                peer.push("session.closed")

        peer.send = send
        await s.receive(control("live.start", provider=SEED_REALTIME))
        agent = s.live
        s.media(frame(1))
        s.media(HEADER.pack(2, 0, 1) + bytes(24_002 if reason == "backlog" else 1920))
        if reason == "escape":
            await s.receive(control("computer.input.nack", scope="escape"))
        elif reason == "mode":
            await s.call("set_mode", mode="background")
        elif reason == "disconnect":
            peer.push("error")
        await until(lambda: any(k == "live.state" and not d["on"] for k, d in messages))
        await asyncio.gather(*agent.loops, return_exceptions=True)
        assert agent.closed and s.live is None and peer.closed
        sent = list(peer.sent)
        s.media(frame(2))
        agent.feed_audio(bytes(1920))
        await asyncio.sleep(0)
        assert peer.sent == sent
        if reason == "backlog":
            assert [msg["type"] for msg in sent] == ["session.create", "session.close"]

    asyncio.run(run())


def test_interrupt_flush_precedes_tool_cleanup(desktop, monkeypatch):
    s, messages, _ = desktop

    async def run():
        peer = Peer()
        monkeypatch.setattr(seed, "_Connect", AsyncMock(return_value=peer))
        peer.push("session.created")
        await s.receive(control("live.start", provider=SEED_REALTIME))
        cleanup, release = asyncio.Event(), asyncio.Event()

        async def tool():
            try:
                await asyncio.Future()
            finally:
                cleanup.set()
                await release.wait()

        pending = asyncio.create_task(tool())
        s.live.tasks.add(pending)
        await asyncio.sleep(0)
        peer.push("response.created")
        peer.push("response.canceled")
        try:
            await asyncio.wait_for(cleanup.wait(), 1)
            assert any(d.get("interrupted") for _, d in messages)
        finally:
            release.set()
            peer.push("session.closed")
            await until(lambda: s.live is None)

    asyncio.run(run())


def test_capture_gap_is_not_a_send_timeout(desktop, monkeypatch):
    s, messages, _ = desktop

    async def run():
        peer = Peer()
        peer.push("session.created")
        monkeypatch.setattr(seed, "_Connect", AsyncMock(return_value=peer))
        await s.receive(control("live.start", provider=SEED_REALTIME))
        agent = s.live
        try:
            await asyncio.sleep(3.1)  # Cross the old three-second queue deadline.
            assert s.live is agent and not agent.closed
            s.media(HEADER.pack(2, 0, 1) + bytes(960))
            await until(lambda: any(m["type"] == "input_audio_buffer.append" for m in peer.sent))
            assert not any(k == "live.state" and not d["on"] for k, d in messages)
        finally:
            peer.push("session.closed")
            await s.live_stop()

    asyncio.run(run())
