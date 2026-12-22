"""Offline packaged regression. Supply a 24 kHz mono synthetic WAV and its expected transcript."""

import asyncio
import os
import sys
import wave
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from freefall.audio import windows_asr as asr
from freefall.config import RAIXIS_SEED
from freefall.server.session import Session


async def conversation(spec, speaker, pcm, expected):
    session = NS(
        platform="windows",
        _mode_change=asyncio.Lock(),
        owner=True,
        live=None,
        live_starts=0,
        cfg=NS(provider=RAIXIS_SEED, live_silence_ms=700),
        transcription=None,
        guard_tripped=lambda: False,
        desktop=Mock(),
        label=AsyncMock(),
        emit=AsyncMock(),
        drop_audio=Mock(),
        turn_busy=lambda: False,
        stopping=False,
        acting=False,
        mode="guide",
        target_app=None,
        capture_mode="screen",
        display=1,
        planning=None,
        job=None,
        current=None,
        clock=NS(now=lambda: 1),
        fresh=AsyncMock(),
        ring=NS(wait_for=AsyncMock(return_value=True)),
    )
    tasks = []
    submitted = asyncio.Event()

    async def submit(text, **kwargs):
        tasks.append(text)
        submitted.set()

    session.start = submit
    with (
        patch.dict(
            os.environ,
            STARDIVE_LIVE="1",
            STARDIVE_FILTER_MIC="1",
            STARDIVE_GATEWAY_MIC="1",
            STARDIVE_WINDOWS_ASR=spec,
            STARDIVE_SPEAKER=speaker,
        ),
        patch("freefall.raixis_auth.is_logged_in", return_value=True),
        patch("freefall.live.ark.RaixisProvider", return_value=NS(name="offline")),
        patch("freefall.server.session.voice_stays_local", return_value=False),
        patch("freefall.live.ark.recognize", side_effect=AssertionError("cloud ASR called")) as cloud,
    ):
        await Session.live_start(session, RAIXIS_SEED)
        call = session.live
        try:
            assert call.local_asr is not None and call.captioner is not None
            for i in range(2):
                submitted.clear()
                audio = bytes(19200) + pcm + bytes(67200)
                for pos in range(0, len(audio), 2048):
                    call.feed_audio(audio[pos : pos + 2048])
                try:
                    await asyncio.wait_for(submitted.wait(), timeout=35)
                except TimeoutError:
                    print("events", session.emit.await_args_list[-4:], session.desktop.send.call_args_list[-5:])
                    raise
                assert tasks == [expected] * (i + 1), tasks
                assert session.live is call and session.fresh.await_count == i + 1
                cloud.assert_not_called()
                print("PASS", spec, speaker, i + 1, tasks[-1], flush=True)
            with patch.object(call.local_asr, "transcribe", side_effect=RuntimeError("offline failure")):
                try:
                    await call._recognize(pcm)
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("local failure must not switch routes")
                cloud.assert_not_called()
        finally:
            await call.close()


if __name__ == "__main__":
    assert asr.transcript_text("language Chinese<asr_text>测试") == "测试"
    assert asr.transcript_text("language None<asr_text>") == ""
    assert asr.transcript_text("plain text") == "plain text"
    with wave.open(sys.argv[1], "rb") as source:
        assert (source.getframerate(), source.getnchannels(), source.getsampwidth()) == (24000, 1, 2)
        data = source.readframes(source.getnframes())
    for model in (asr.SMALL, asr.LARGE):
        for policy in ("session", "off"):
            asyncio.run(conversation(model, policy, data, sys.argv[2]))
