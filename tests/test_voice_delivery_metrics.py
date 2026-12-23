"""Time delivery through the first successful emit_media call, independent of speaker playback."""

import asyncio
import time
from types import SimpleNamespace

import pytest

from freefall.live.base import LiveEvent
from test_hosted_tasks import hosted


@pytest.mark.parametrize("delivery", ["sent", "failed", "cancelled"])
def test_voice_latency_needs_a_successful_first_packet(monkeypatch, delivery):
    async def run():
        async with hosted(monkeypatch) as (s, _, _):
            agent = s.live
            agent.speak = True
            now = time.monotonic()
            monkeypatch.setattr("freefall.live.seed_agent.time", SimpleNamespace(monotonic=lambda: now))
            attempts = 0

            async def media(kind, data):
                nonlocal now, attempts
                assert kind == 3 and data
                attempts += 1
                now += 0.25
                if delivery == "failed":
                    raise OSError("test transport")
                if delivery == "cancelled":
                    raise asyncio.CancelledError

            monkeypatch.setattr(s, "emit_media", media)
            await agent._on_event(LiveEvent("transcript_in", text="请介绍一下", final=True))
            await agent._on_event(LiveEvent("response_started", args={"from_speech": True}))
            await agent._on_event(LiveEvent("audio_out", audio=bytes(48000)))
            now += 0.5
            finish = LiveEvent("turn_complete")
            if delivery == "sent":
                await agent._on_event(finish)
            else:
                with pytest.raises(OSError if delivery == "failed" else asyncio.CancelledError):
                    await agent._on_event(finish)
            timing = agent.diagnostics()["client_seconds"]
            if delivery == "sent":
                assert attempts > 1
                assert timing["asr_to_playback"] == {"n": 1, "p50": 0.75, "p95": 0.75}
            else:
                assert attempts == 1
                assert "asr_to_playback" not in timing

    asyncio.run(run())
