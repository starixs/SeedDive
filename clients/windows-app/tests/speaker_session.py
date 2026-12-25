"""Real models, public samples, isolated profile and offline gateway/desktop doubles."""

import asyncio
import base64
import os
import statistics
import sys
import tempfile
import time
import wave
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import numpy as np

from freefall.audio import windows_speaker as ws
from freefall.config import RAIXIS_SEED
from freefall.server.session import LiveStartError, Session

ROOT = Path(__file__).resolve().parents[3]
DATA = ROOT / ".scratch/voice-tests"
sys.path.insert(0, str(Path(sys.executable).parents[2]))
import bridge  # noqa: E402


def sample(name):
    with wave.open(str(DATA / (name + ".wav"))) as f:
        assert (f.getframerate(), f.getnchannels(), f.getsampwidth()) == (16000, 1, 2)
        x = np.frombuffer(f.readframes(f.getnframes()), "<i2")
        return np.interp(np.arange(len(x) * 3 // 2) * 2 / 3, np.arange(len(x)), x).astype("<i2").tobytes()


def compare():
    engine = ws.Speaker()
    names = ["fangjun", "leijun", "liudehua"]
    references = {n: engine.extract(sample(n + "-sr-1"), minimum=0.85) for n in names}
    times, hits, rejects = [], 0, 0
    for name in names:
        for p in sorted(DATA.glob(name + "-test-sr-*.wav")):
            pcm = sample(p.stem)
            start = time.perf_counter()
            embedding = engine.extract(pcm, minimum=0.32)
            times.append((time.perf_counter() - start) * 1000)
            for owner, reference in references.items():
                engine.reference = reference
                assert engine.accepts(embedding) == (name == owner), (p.name, owner)
                hits += name == owner
                rejects += name != owner
    assert (hits, rejects) == (7, 14)
    print(f"same={hits}, different={rejects}, embedding median={statistics.median(times):.1f}ms max={max(times):.1f}ms")
    assert engine.extract(bytes(48000), minimum=0.32) is None
    assert engine.extract(sample("fangjun-sr-1")[:9600], minimum=0.32) is None


def settings(path):
    def op(action, pcm=b""):
        return bridge.run(dict(op="speaker", action=action, pcm=base64.b64encode(pcm).decode()))["saved"]

    assert not op("read")
    try:
        op("enroll", bytes(6 * 48000))
    except bridge.Failure:
        pass
    else:
        raise AssertionError("accepted silence")
    assert op("enroll", sample("fangjun-test-sr-1"))
    speaker = ws.Speaker(saved=True)
    assert speaker.reference.tobytes() not in path.read_bytes()
    assert speaker.accepts(speaker.extract(sample("fangjun-sr-2"), minimum=0.32))
    assert not speaker.accepts(speaker.extract(sample("leijun-sr-2"), minimum=0.32))
    assert not op("remove")
    assert not path.exists()
    print("profile: silence rejected, local DPAPI roundtrip, verify and remove")


async def conversation():
    s = NS(
        platform="windows",
        _mode_change=asyncio.Lock(),
        live=None,
        guard_tripped=lambda: False,
        live_starts=0,
        owner=True,
        cfg=NS(provider=RAIXIS_SEED, live_silence_ms=700),
        transcription=None,
        desktop=Mock(),
        label=AsyncMock(),
        emit=AsyncMock(),
        drop_audio=Mock(),
        turn_busy=lambda: bool(s.job and not s.job.done()),
        stopping=False,
        acting=False,
        mode="drive",
        target_app=None,
        capture_mode="screen",
        display=1,
        planning=None,
        clock=NS(now=lambda: 1),
        job=None,
        current=None,
        fresh=AsyncMock(),
        ring=NS(wait_for=AsyncMock(return_value=True)),
    )
    tasks = []

    async def start(text, **kwargs):
        tasks.append(text)
        s.job = asyncio.create_task(asyncio.Event().wait())

    s.start = start
    asr = AsyncMock(side_effect=["", "打开计算器", "打开记事本", "停止", "打开设置"])

    def feed(name):
        pcm = bytes(19200) + sample(name) + bytes(67200)
        prev = s.live.turn
        for i in range(0, len(pcm), 2048):
            s.live.feed_audio(pcm[i : i + 2048])
        assert s.live.turn is not prev, name
        if s.job and not s.job.done():
            assert s.live.holding_input() and not s.job.cancelling()

    async def play(name):
        feed(name)
        await asyncio.wait_for(s.live.turn, 5)
        assert not s.live.holding_input()
        print(name, s.desktop.send.call_args, asr.await_count, len(tasks))

    with (
        patch.dict(os.environ, STARDIVE_LIVE="1", STARDIVE_SPEAKER="session"),
        patch("freefall.raixis_auth.is_logged_in", return_value=True),
        patch("freefall.live.ark.RaixisProvider", return_value=NS(name="offline")),
        patch("freefall.server.session.voice_stays_local", return_value=False),
        patch("freefall.live.ark.recognize", asr),
        patch("freefall.live.windows_speaker.timeline_mark") as timing,
    ):
        await Session.live_start(s, RAIXIS_SEED)
        assert s.live, s.emit.await_args
        s.live.captioner = NS(transcribe=AsyncMock(return_value="预览文本"))
        await play("liudehua-sr-1")
        assert s.live.speaker.reference is None and not tasks
        s.live.captioner.transcribe.assert_not_awaited()
        await play("fangjun-sr-1")
        assert tasks == ["打开计算器"]
        assert not any(c.kwargs.get("interrupted") for c in s.emit.await_args_list)
        first = s.job
        reference = s.live.speaker.reference
        assert [event.args[0] for event in timing.call_args_list if not event.args[0].startswith("voice_")][-6:] == [
            "filter_start",
            "filter_end",
            "speech_accepted",
            "fresh_requested",
            "fresh_ready",
            "planner_submit",
        ]
        assert not await s.live._preview_audio(sample("leijun-sr-1"))
        assert await s.live._preview_audio(sample("fangjun-sr-2"))
        assert tasks == ["打开计算器"] and asr.await_count == 2
        await play("leijun-sr-1")
        await play("liudehua-sr-2")
        assert not first.cancelling() and asr.await_count == 2 and s.job is first
        assert not any(c.kwargs.get("interrupted") for c in s.emit.await_args_list)
        await play("fangjun-sr-2")
        assert tasks[-1] == "打开记事本" and first.cancelled()
        assert sum(bool(c.kwargs.get("interrupted")) for c in s.emit.await_args_list) == 1
        checks = [c.kwargs["voice"] for c in timing.call_args_list if c.args[0] == "voice_check"]
        # VAD can split one recording into several clips in the same batch.
        assert len(checks) >= 5 and [r["clip"] for r in checks] == list(range(1, len(checks) + 1))
        assert checks[1]["reference"] == "pending" and checks[1]["score"] is None
        assert checks[2]["reference"] == "session" and checks[2]["score"] < ws.THRESHOLD
        assert checks[-1]["score"] >= ws.THRESHOLD and checks[-1]["ms"] > 0
        assert all(c["reason"] == "other" for c in checks[2:-1])
        actions = [c.kwargs["voice"]["reason"] for c in timing.call_args_list if c.args[0] == "voice_action"]
        assert actions.count("replaced") == 1 and "locked" in actions and "empty" in actions
        await play("fangjun-sr-3")
        assert s.job.cancelled() and len(tasks) == 2
        cancelled = [
            c.kwargs["voice"]["reason"] for c in timing.call_args_list if c.kwargs.get("voice", {}).get("cancelled")
        ]
        assert cancelled == ["replaced", "stop"]
        await s.live.close()
        assert s.live.speaker.reference is None and not reference.any()
        s.live = None
        await Session.live_start(s, RAIXIS_SEED)
        await play("leijun-sr-1")
        await play("fangjun-sr-1")
        assert tasks[-1] == "打开设置" and asr.await_count == 5 and not s.job.cancelling()
        started, resume = asyncio.Event(), asyncio.Event()

        async def slow(*args):
            if not started.is_set():
                started.set()
                await resume.wait()
                return "打开计算器"
            return "算一下三加六"

        asr.side_effect = slow
        feed("leijun-sr-1")
        await asyncio.wait_for(started.wait(), 3)
        feed("fangjun-sr-1")
        feed("leijun-sr-2")
        feed("fangjun-sr-1")
        assert s.live.holding_input() and not s.job.cancelling()
        resume.set()
        await asyncio.wait_for(s.live.turn, 6)
        assert tasks[-1] == "打开计算器 算一下三加六" and asr.await_count == 7 and len(tasks) == 4
        replacement = [
            c.kwargs["voice"] for c in timing.call_args_list if c.kwargs.get("voice", {}).get("reason") == "replaced"
        ][-1]
        assert replacement["clip"] == s.live.ready - 1
        started.clear()
        resume.clear()
        feed("leijun-sr-1")
        await asyncio.wait_for(started.wait(), 3)
        await s.live.close()
        resume.set()
        assert not s.live.holding_input() and len(tasks) == 4
        print("delayed ASR: kept both owner fragments, skipped different speaker, no delayed action after close")
        s.live = None
        os.environ["STARDIVE_SPEAKER"] = "saved"
        try:
            await Session.live_start(s, RAIXIS_SEED)
        except LiveStartError:
            pass
        assert s.live is None
        os.environ["STARDIVE_SPEAKER"] = "off"
        await Session.live_start(s, RAIXIS_SEED)
        assert s.live and not hasattr(s.live, "speaker")
        await s.live.close()
        print("offline turns: lock, ignore, interrupt, stop, reset, new speaker, fail closed")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=DATA) as tmp, patch.dict(os.environ, USERPROFILE=tmp, HOME=tmp):
        path = Path(tmp) / "test.bin"
        with patch.object(ws, "profile_path", return_value=path):
            compare()
            settings(path)
            asyncio.run(conversation())
