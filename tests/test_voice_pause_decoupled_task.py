"""Tests for pausing/discarding live audio input without interrupting a running task."""

from __future__ import annotations

import asyncio
import io
import json
import math
import struct
from typing import AsyncIterator

from PIL import Image

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER, Session
from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry


def _jpeg(w: int = 1280, h: int = 800, color: tuple[int, int, int] = (240, 240, 240)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def _pcm24k_tone(ms: int = 180, amp: int = 6000) -> bytes:
    n = int(24000 * ms / 1000)
    return struct.pack(f"<{n}h", *[int(amp * math.sin(2 * math.pi * 440 * i / 24000)) for i in range(n)])


class _SlowMultiStepAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:qwen-direct"

    def __init__(self, replies: list[str], step_gate: asyncio.Event, step1_started: asyncio.Event) -> None:
        super().__init__()
        self._replies = list(replies)
        self._step_gate = step_gate
        self._step1_started = step1_started
        self.calls = 0

    async def stream_turn(
        self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None
    ) -> AsyncIterator[str]:
        self.calls += 1
        if self.calls == 1:
            self._step1_started.set()
            await self._step_gate.wait()
        txt = self._replies.pop(0) if self._replies else "done 已完成\n"
        self.last_telemetry = TurnTelemetry(
            model=self.model, arch=self.arch, audio_mode="pcm_stream", ttft_ms=8.0, raw_text=txt
        )
        yield txt


class _FakeWS:
    def __init__(self, holder: list[Session | None]) -> None:
        self.messages: list[dict] = []
        self._holder = holder

    async def send(self, raw) -> None:
        msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
        self.messages.append(msg)
        if msg.get("type") == "computer.commands":
            s = self._holder[0]
            if s is not None:
                for item in (msg.get("data") or {}).get("cmds") or []:
                    s.resolve(item["cmd_id"], {"ok": True})
                    seq = s.ring.seq + 1
                    image = _jpeg(color=((seq * 35) % 250, 90, 180))
                    asyncio.get_running_loop().call_soon(s.media, HEADER.pack(1, float(seq), seq) + image)


def test_discard_audio_unblocks_in_flight_noise_and_keeps_running_task_alive(monkeypatch):
    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        cfg = Config(stt="none", live_silence_ms=650)
        session = Session(cfg, ws)
        holder[0] = session
        session.mode = "drive"
        session.modes.add("drive")
        session.consent = True

        # Ensure bundled local transcription path is active so ambient noise clears _speech_ready.
        from freefall.audio import local_speech

        monkeypatch.setattr(local_speech, "is_bundled", lambda *_args, **_kw: True)

        step_gate = asyncio.Event()
        step1_started = asyncio.Event()
        adapter = _SlowMultiStepAdapter(
            ["click 500 500\n", "done 任务未被静音打断，顺利完成\n"],
            step_gate=step_gate,
            step1_started=step1_started,
        )
        agent = QwenDirectLiveAgent(
            session,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=4,
            db_path=":memory:",
        )
        session.live = agent
        await agent.start()
        try:
            session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
            # Start a voice task via normal utterance.
            turn_task = asyncio.create_task(agent._run_utterance(b"\x01\x00" * 1600, user_note=""))
            await asyncio.wait_for(step1_started.wait(), timeout=2.0)

            # While the task is running, office ambient noise crosses SpeechOnsetGate (180ms tone),
            # entering _barge_recording and clearing _speech_ready (holding input).
            noise = _pcm24k_tone(180)
            for i in range(0, len(noise), 960):
                session.media(HEADER.pack(2, 0.5 + i / 48000.0, i // 960 + 1) + noise[i : i + 960])
            assert agent._barge_recording is True
            assert agent.holding_input() is True

            # User clicks Pause voice input -> client sends input.audio.end(discard=True).
            await session.receive(json.dumps({"type": "input.audio.end", "data": {"discard": True}}))

            # Buffered ambient noise must be discarded immediately and wait_for_speech unblocked,
            # while the running task stays completely alive and uncancelled.
            assert agent._barge_recording is False
            assert agent.holding_input() is False
            assert agent.vad.is_speaking is False
            assert agent.onset_gate.speaking is False
            assert agent.stats["barge_ins"] == 0
            assert not turn_task.done()

            # Let step 1 emit click and step 2 emit done -> task completes cleanly without interruption!
            step_gate.set()
            await asyncio.wait_for(turn_task, timeout=3.0)

            dispatched = [
                c["line"]
                for m in ws.messages
                if m.get("type") == "computer.commands"
                for c in (m.get("data") or {}).get("cmds", [])
            ]
            assert dispatched == ["click 640 400"]
            assert any(
                m.get("type") == "live.transcript"
                and (m.get("data") or {}).get("role") == "agent"
                and "顺利完成" in str((m.get("data") or {}).get("text", ""))
                for m in ws.messages
            )
            assert session.live is agent
        finally:
            await agent.close()

    asyncio.run(run())


def test_idle_manual_live_stop_preserves_unfinished_speech_as_draft_without_submitting(monkeypatch):
    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        cfg = Config(stt="none", live_silence_ms=650)
        session = Session(cfg, ws)
        holder[0] = session
        session.mode = "drive"
        session.modes.add("drive")
        session.consent = True

        from freefall.audio import local_speech

        monkeypatch.setattr(local_speech, "is_bundled", lambda *_args, **_kw: True)

        class _FakeTranscriber:
            def __init__(self, *_args, **_kw):
                pass

            async def transcribe(self, pcm: bytes, rate: int) -> str:
                assert pcm and rate == 16000
                return "帮我打开飞书给"

        monkeypatch.setattr(local_speech, "LocalTranscription", _FakeTranscriber)

        step_gate = asyncio.Event()
        step1_started = asyncio.Event()
        adapter = _SlowMultiStepAdapter(
            ["done 不应执行\n"],
            step_gate=step_gate,
            step1_started=step1_started,
        )
        agent = QwenDirectLiveAgent(
            session,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=4,
            db_path=":memory:",
        )
        session.live = agent
        await agent.start()
        try:
            session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
            # User starts speaking while idle, hasn't finished the sentence yet.
            speech = _pcm24k_tone(240)
            for i in range(0, len(speech), 960):
                session.media(HEADER.pack(2, 0.2 + i / 48000.0, i // 960 + 1) + speech[i : i + 960])
            assert agent.vad.is_speaking is True

            # User manually mutes mic while idle -> client sends live.stop (no discard beforehand).
            await session.receive(json.dumps({"type": "live.stop", "data": {}}))

            # Must NOT submit to the model adapter!
            assert adapter.calls == 0
            # Must emit a non-final user transcript draft BEFORE live.state(on=False).
            draft_events = [
                m
                for m in ws.messages
                if m.get("type") == "live.transcript"
                and (m.get("data") or {}).get("role") == "user"
                and (m.get("data") or {}).get("final") is False
            ]
            assert len(draft_events) == 1
            assert draft_events[0]["data"]["text"] == "帮我打开飞书给"
        finally:
            await agent.close()

    asyncio.run(run())


def test_idle_live_stop_after_discard_or_filler_emits_no_draft(monkeypatch):
    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        cfg = Config(stt="none", live_silence_ms=650)
        session = Session(cfg, ws)
        holder[0] = session
        session.mode = "drive"
        session.modes.add("drive")
        session.consent = True

        from freefall.audio import local_speech

        monkeypatch.setattr(local_speech, "is_bundled", lambda *_args, **_kw: True)

        class _FillerTranscriber:
            def __init__(self, *_args, **_kw):
                pass

            async def transcribe(self, pcm: bytes, rate: int) -> str:
                return "嗯"

        monkeypatch.setattr(local_speech, "LocalTranscription", _FillerTranscriber)

        step_gate = asyncio.Event()
        step1_started = asyncio.Event()
        adapter = _SlowMultiStepAdapter([], step_gate=step_gate, step1_started=step1_started)
        agent = QwenDirectLiveAgent(
            session,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=4,
            db_path=":memory:",
        )
        session.live = agent
        await agent.start()
        try:
            session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
            speech = _pcm24k_tone(240)
            for i in range(0, len(speech), 960):
                session.media(HEADER.pack(2, 0.2 + i / 48000.0, i // 960 + 1) + speech[i : i + 960])
            # Filler-only half utterance must NOT produce a draft.
            await session.receive(json.dumps({"type": "live.stop", "data": {}}))
            assert adapter.calls == 0
            draft_events = [
                m
                for m in ws.messages
                if m.get("type") == "live.transcript"
                and (m.get("data") or {}).get("role") == "user"
                and (m.get("data") or {}).get("final") is False
            ]
            assert draft_events == []
        finally:
            await agent.close()

    asyncio.run(run())


def test_stop_stream_closes_agent_before_slow_draft_asr_and_drops_stale_draft_on_restart(monkeypatch):
    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        cfg = Config(stt="none", live_silence_ms=650)
        session = Session(cfg, ws)
        holder[0] = session
        session.mode = "drive"
        session.modes.add("drive")
        session.consent = True

        from freefall.audio import local_speech

        monkeypatch.setattr(local_speech, "is_bundled", lambda *_args, **_kw: True)
        asr_started = asyncio.Event()
        asr_release = asyncio.Event()
        closed_when_asr_started: list[bool] = []

        step_gate = asyncio.Event()
        step1_started = asyncio.Event()
        adapter = _SlowMultiStepAdapter([], step_gate=step_gate, step1_started=step1_started)
        agent = QwenDirectLiveAgent(
            session,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=4,
            db_path=":memory:",
        )

        class _SlowTranscriber:
            def __init__(self, *_args, **_kw):
                pass

            async def transcribe(self, pcm: bytes, rate: int) -> str:
                closed_when_asr_started.append(agent._closed)
                asr_started.set()
                await asr_release.wait()
                return "不应泄露给新会话的旧草稿"

        monkeypatch.setattr(local_speech, "LocalTranscription", _SlowTranscriber)

        session.live = agent
        await agent.start()
        try:
            session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
            speech = _pcm24k_tone(240)
            for i in range(0, len(speech), 960):
                session.media(HEADER.pack(2, 0.2 + i / 48000.0, i // 960 + 1) + speech[i : i + 960])
            assert agent.vad.is_speaking is True

            stop_task = asyncio.create_task(session.receive(json.dumps({"type": "live.stop", "data": {}})))
            await asyncio.wait_for(asr_started.wait(), timeout=2.0)

            # Agent MUST already be closed BEFORE slow local ASR runs so no queued work can start!
            assert closed_when_asr_started == [True]

            # Simulate user rapidly unmuting before slow ASR finishes (live_starts advances).
            session.live_starts += 1
            asr_release.set()
            await asyncio.wait_for(stop_task, timeout=2.0)

            draft_events = [
                m
                for m in ws.messages
                if m.get("type") == "live.transcript"
                and (m.get("data") or {}).get("role") == "user"
                and (m.get("data") or {}).get("final") is False
            ]
            assert draft_events == []
        finally:
            await agent.close()

    asyncio.run(run())


def test_discard_audio_during_active_turn_does_not_cancel_in_flight_ws_send():
    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        cfg = Config(stt="none", live_silence_ms=650)
        session = Session(cfg, ws)
        holder[0] = session
        session.mode = "drive"
        session.modes.add("drive")
        session.consent = True

        step_gate = asyncio.Event()
        step1_started = asyncio.Event()
        adapter = _SlowMultiStepAdapter(["done ok\n"], step_gate=step_gate, step1_started=step1_started)
        agent = QwenDirectLiveAgent(
            session,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=4,
            db_path=":memory:",
        )
        session.live = agent
        await agent.start()
        try:
            session.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
            turn_task = asyncio.create_task(agent._run_utterance(b"\x01\x00" * 1600, user_note=""))
            await asyncio.wait_for(step1_started.wait(), timeout=2.0)

            # Simulate an in-flight audio send task on the active turn.
            in_flight_cancelled = False

            async def _fake_send():
                nonlocal in_flight_cancelled
                try:
                    await asyncio.sleep(5)
                except asyncio.CancelledError:
                    in_flight_cancelled = True
                    raise

            agent._audio_send = asyncio.create_task(_fake_send())
            await asyncio.sleep(0)
            agent.discard_audio()
            await asyncio.sleep(0)

            assert in_flight_cancelled is False
            agent._audio_send.cancel()
            step_gate.set()
            await asyncio.wait_for(turn_task, timeout=2.0)
        finally:
            await agent.close()

    asyncio.run(run())
