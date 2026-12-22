"""A memory reset retires the dialog while the desktop keeps listening."""

import asyncio
import base64
import json
import struct
from types import SimpleNamespace

import pytest

from test_hosted_tasks import ASR, hosted
from test_seed_stream import until


@pytest.mark.parametrize("expired", [False, True])
def test_memory_reset_flushes_queued_voice_after_response_done(monkeypatch, expired):
    async def run():
        async with hosted(monkeypatch) as (s, peer, events):
            now = 10.0
            monkeypatch.setattr(s, "clock", SimpleNamespace(now=lambda: now))
            s.set_memory("fixture")
            agent = s.live
            agent.speak = True
            job = s.job = asyncio.create_task(asyncio.Event().wait())
            peer.push(ASR + "completed", text="你好")
            peer.push("response.created", response_id="reply")
            audio = base64.b64encode(b"\x10\x00" * 2400).decode()
            peer.push("response.output_audio.delta", response_id="reply", delta=audio)
            peer.push("response.done", response_id="reply")
            await until(lambda: agent.playing_until > now and not agent.backend.reply_pending)
            if expired:
                now += 1
            s.set_memory("")
            agent.feed_audio(bytes(960))
            await until(lambda: any(e["type"] == "session.close" for e in peer.sent))
            peer.push("session.closed")
            flush = [d for k, d in events if k == "live.activity" and d.get("interrupted")]
            assert len(flush) == int(not expired)
            if flush:
                assert flush[0]["cancel_actions"] is False
            assert agent.playing_until <= now
            assert s.live is agent and not job.done()

    asyncio.run(run())


@pytest.mark.parametrize("takeover_before_capture", [False, True])
def test_memory_reset_keeps_only_audio_captured_after_takeover(monkeypatch, takeover_before_capture):
    async def run():
        async with hosted(monkeypatch) as (s, peer, _):
            s.set_memory("fixture")
            s.set_memory("")
            data = {"scope": "user-input", "cmd_ids": [], "released": []}
            stop = json.dumps({"type": "computer.input.nack", "data": data})
            if takeover_before_capture:
                await s.receive(stop)
            s.live.feed_audio(struct.pack("<h", -2400) * 960)  # One 40 ms desktop callback.
            await until(lambda: any(e["type"] == "session.close" for e in peer.sent))
            if not takeover_before_capture:
                await s.receive(stop)
            start = len(peer.sent)
            for _ in range(2):
                s.live.feed_audio(struct.pack("<h", 7200) * 960)
            peer.push("session.closed")
            peer.push("session.created")

            def packets():
                return [e for e in peer.sent[start:] if e["type"] == "input_audio_buffer.append"]

            await until(lambda: len(packets()) >= 4)
            values = [struct.unpack_from("<h", base64.b64decode(e["audio"]))[0] for e in packets()[:4]]
            assert values == ([-2400, -2400, 7200, 7200] if takeover_before_capture else [7200] * 4)

    asyncio.run(run())
