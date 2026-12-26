"""Regression tests: decoupling mic/audio stop (live.stop keep_task=true) from NACK task cancellation."""

from __future__ import annotations

import asyncio
import json

import pytest

from freefall.config import Config
from freefall.live.agent import LiveAgent
from freefall.live.ark import ArkConversation
from freefall.live.base import LiveBackend, LiveEvent
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.live.resolve import Resolver
from freefall.live.seed_agent import SeedRealtimeAgent
from freefall.live.seed_realtime import SeedRealtimeBackend
from freefall.server import windows_ui
from freefall.server.session import Session
from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.types import Frame


class _CapturingWS:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def send(self, msg) -> None:
        if isinstance(msg, str):
            self.events.append(json.loads(msg))


def _frame(seq: int = 1) -> Frame:
    from io import BytesIO
    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (64, 64), (240, 240, 240)).save(buf, "JPEG")
    return Frame(buf.getvalue(), 64, 64, float(seq), seq=seq, changed=True, meta={"meta_received": True})


class _MultiStepQwenAdapter(ModelSessionAdapter):
    arch = "realtime_ws"

    def __init__(self, step_gate: asyncio.Event, step_started: asyncio.Event) -> None:
        super().__init__()
        self.step_gate = step_gate
        self.step_started = step_started
        self.calls: list[dict] = []
        self.closed = False

    async def open(self, system_prompt: str) -> None:
        self.closed = False

    async def stream_turn(self, *, context, frame, user_text="", audio_pcm=None, cancel_event=None, **kwargs):
        idx = len(self.calls)
        self.calls.append({"user_text": user_text, "has_audio": audio_pcm is not None})
        self.last_telemetry = TurnTelemetry(
            model="qwen3.8-omni-flash-realtime",
            arch="realtime_ws",
            audio_mode="pcm_stream",
            transcript="打开备忘录" if idx == 0 else "",
        )
        if idx == 0:
            self.step_started.set()
            await self.step_gate.wait()
            yield "wait 1\n"
            return
        yield "done 已完成全部步骤\n"

    async def close(self) -> None:
        self.closed = True


def _make_qwen_session(adapter: ModelSessionAdapter) -> tuple[Session, _CapturingWS, QwenDirectLiveAgent]:
    ws = _CapturingWS()
    s = Session(Config(provider="fake:demo", decider="fake", stt="fake:off"), ws)
    s.owner = True
    s.mode = "drive"
    s.modes = {"drive", "background"}
    s.ring.push(_frame(1), seq=1)
    agent = QwenDirectLiveAgent(s, spec="qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter)
    s.live = agent
    return s, ws, agent


def test_qwen_keep_task_pause_audio_keeps_multistep_turn_and_retires_after_completion():
    async def run():
        gate = asyncio.Event()
        started = asyncio.Event()
        adapter = _MultiStepQwenAdapter(gate, started)
        s, ws, agent = _make_qwen_session(adapter)
        await agent.start()
        try:
            # Start an active multi-step turn.
            agent._queue.put_nowait(("utterance", (bytes(640), False)))
            await asyncio.wait_for(started.wait(), 2)
            assert agent.is_running_task()

            # Simulate a noise barge-in hold right before user clicks Pause Listening.
            agent._barge_recording = True
            agent._speech_ready.clear()

            # Client sends live.stop with keep_task=true.
            await s.receive(json.dumps({"type": "live.stop", "data": {"keep_task": True}}))

            assert agent.audio_paused is True
            assert s.live is agent
            assert not agent._cancel_event.is_set()
            assert agent._speech_ready.is_set(), "pause_audio must release speech hold to avoid deadlock"
            assert not agent._barge_recording
            assert [e["data"] for e in ws.events if e["type"] == "live.state"] == [
                {
                    "on": False,
                    "audio_on": False,
                    "task_active": True,
                    "provider": agent.backend.name,
                }
            ]

            # Late PCM chunks after audio pause are ignored completely.
            agent.feed_audio_packet(bytes(1920), seq=99, client_ts=1.0)
            assert len(agent._pcm16_buf) == 0

            # Let the multi-step turn finish without any extra prompt sent to the model.
            gate.set()
            async with asyncio.timeout(3):
                while s.live is not None:
                    await asyncio.sleep(0.01)

            assert len(adapter.calls) == 2
            assert adapter.closed is True
            replies = [e["data"] for e in ws.events if e["type"] == "live.transcript" and e["data"]["role"] == "agent"]
            assert any("已完成全部步骤" in r["text"] for r in replies)
            # Explicit lifecycle: audio paused while task active, then task_active=False on retirement.
            assert [e["data"] for e in ws.events if e["type"] == "live.state"] == [
                {
                    "on": False,
                    "audio_on": False,
                    "task_active": True,
                    "provider": agent.backend.name,
                },
                {
                    "on": False,
                    "audio_on": False,
                    "task_active": False,
                    "provider": agent.backend.name,
                },
            ]
        finally:
            await s.close()

    asyncio.run(run())


def test_qwen_keep_task_idle_closes_immediately_and_hard_stop_still_cancels():
    async def run():
        # 1) Idle keep_task=true shuts down immediately.
        gate = asyncio.Event()
        started = asyncio.Event()
        adapter = _MultiStepQwenAdapter(gate, started)
        s, ws, agent = _make_qwen_session(adapter)
        await agent.start()
        try:
            await s.receive(json.dumps({"type": "live.stop", "data": {"keep_task": True}}))
            assert s.live is None
            assert adapter.closed is True
            assert [e["data"]["on"] for e in ws.events if e["type"] == "live.state"] == [False]
        finally:
            await s.close()

        # 2) Hard live.stop {} still cancels an in-flight turn immediately.
        gate2 = asyncio.Event()
        started2 = asyncio.Event()
        adapter2 = _MultiStepQwenAdapter(gate2, started2)
        s2, ws2, agent2 = _make_qwen_session(adapter2)
        await agent2.start()
        try:
            agent2._queue.put_nowait(("utterance", (bytes(640), False)))
            await asyncio.wait_for(started2.wait(), 2)
            await s2.receive(json.dumps({"type": "live.stop", "data": {}}))
            assert s2.live is None
            assert adapter2.closed is True
            assert agent2._cancel_event.is_set()
        finally:
            await s2.close()

    asyncio.run(run())


def test_qwen_resume_audio_mid_task_reuses_same_agent_without_interruption():
    async def run():
        gate = asyncio.Event()
        started = asyncio.Event()
        adapter = _MultiStepQwenAdapter(gate, started)
        s, ws, agent = _make_qwen_session(adapter)
        await agent.start()
        try:
            agent._queue.put_nowait(("utterance", (bytes(640), False)))
            await asyncio.wait_for(started.wait(), 2)

            await s.receive(json.dumps({"type": "live.stop", "data": {"keep_task": True}}))
            assert agent.audio_paused is True

            # User clicks mic again before the task finishes.
            await s.receive(json.dumps({"type": "live.start", "data": {"provider": agent.spec}}))
            assert s.live is agent
            assert agent.audio_paused is False
            assert [e["data"]["on"] for e in ws.events if e["type"] == "live.state"] == [False, True]

            # Complete the turn; since audio was resumed, the live agent stays open!
            gate.set()
            async with asyncio.timeout(3):
                while len(adapter.calls) < 2 or agent.is_running_task():
                    await asyncio.sleep(0)
            # Drain one event-loop turn to verify no retirement task was scheduled.
            await asyncio.sleep(0)
            assert s.live is agent
            assert not adapter.closed
            assert not agent._retiring
        finally:
            await s.close()

    asyncio.run(run())


def test_qwen_nack_while_audio_paused_cancels_task_and_retires_agent():
    async def run():
        gate = asyncio.Event()
        started = asyncio.Event()
        adapter = _MultiStepQwenAdapter(gate, started)
        s, ws, agent = _make_qwen_session(adapter)
        await agent.start()
        try:
            agent._queue.put_nowait(("utterance", (bytes(640), False)))
            await asyncio.wait_for(started.wait(), 2)

            await s.receive(json.dumps({"type": "live.stop", "data": {"keep_task": True}}))
            assert agent.audio_paused is True and s.live is agent

            # Explicit Stop Task sends computer.input.nack(user-input) -> cancels and retires!
            await s.receive(
                json.dumps(
                    {"type": "computer.input.nack", "data": {"scope": "user-input", "cmd_ids": [], "released": []}}
                )
            )
            assert s.live is None
            assert agent._cancel_event.is_set()
            assert adapter.closed is True
            assert any(e["type"] == "computer.label.updated" and e["data"]["label"] == "Paused" for e in ws.events)
        finally:
            await s.close()

    asyncio.run(run())


def test_live_stop_rejects_invalid_keep_task_payloads():
    async def run():
        s = Session(Config(provider="fake:demo", decider="fake", stt="fake:off"), _CapturingWS())
        try:
            with pytest.raises(ValueError, match="keep_task"):
                await s.receive(json.dumps({"type": "live.stop", "data": {"keep_task": "yes"}}))
            with pytest.raises(ValueError, match="unknown live.stop"):
                await s.receive(json.dumps({"type": "live.stop", "data": {"extra": True}}))
        finally:
            await s.close()

    asyncio.run(run())


def test_ark_keep_task_detaches_running_planner_job_while_hard_stop_cancels(monkeypatch):
    async def run():
        monkeypatch.setenv("ARK_API_KEY", "test-key")
        ws = _CapturingWS()
        cfg = Config(provider="ark:doubao-seed-2-0-pro", decider="fake", stt="fake:off")
        s = Session(cfg, ws)
        agent = ArkConversation(s, "ark:doubao-seed-2-0-pro")
        s.live = agent
        finished = asyncio.Event()
        release = asyncio.Event()

        async def long_job():
            await release.wait()
            finished.set()

        s.job = agent.job = asyncio.create_task(long_job())
        agent._listening.clear()  # Simulate speech hold active when user mutes.
        try:
            await s.live_stop(keep_task=True)
            assert s.live is None
            assert agent.detached_job is True
            assert agent._listening.is_set()
            assert not s.job.done() and not s.job.cancelled()
            release.set()
            await asyncio.wait_for(finished.wait(), 2)
            assert not s.job.cancelled()
        finally:
            await s.close()

        # Hard stop still cancels ArkConversation's job.
        s2 = Session(cfg, _CapturingWS())
        agent2 = ArkConversation(s2, "ark:doubao-seed-2-0-pro")
        s2.live = agent2
        s2.job = agent2.job = asyncio.create_task(asyncio.sleep(60))
        try:
            await s2.live_stop(keep_task=False)
            assert s2.job.cancelled()
        finally:
            await s2.close()

    asyncio.run(run())


class _DummyBackend(LiveBackend):
    name = "fake-live:test"
    model = "fake-live"
    max_fps = 1.0

    def __init__(self) -> None:
        self.closed = False
        self.sent_audio: list[bytes] = []
        self.response_id: str | None = None
        self._events: asyncio.Queue[LiveEvent] = asyncio.Queue()

    async def connect(self, instructions, tools) -> None:
        pass

    async def send_audio(self, pcm: bytes, rate: int) -> None:
        self.sent_audio.append(pcm)

    async def send_frame(self, frame: Frame, note: str = "") -> bool:
        return True

    async def send_text(self, text: str) -> None:
        pass

    async def send_tool_result(self, call_id: str, name: str, result: dict) -> None:
        pass

    async def events(self):
        while not self.closed:
            ev = await self._events.get()
            yield ev
            if ev.kind == "closed":
                return

    async def close(self) -> None:
        self.closed = True


def test_live_agent_keep_task_preserves_delegated_planner_job():
    async def run():
        ws = _CapturingWS()
        s = Session(Config(provider="fake:demo", decider="fake", stt="fake:off"), ws)
        backend = _DummyBackend()
        resolver = Resolver(None, None, s.ring.newest)
        agent = LiveAgent(s, backend, resolver, None)
        s.live = agent
        release = asyncio.Event()
        completed = asyncio.Event()

        async def delegated():
            await release.wait()
            completed.set()

        s.job = asyncio.create_task(delegated())
        watcher = asyncio.create_task(agent._watch_delegate(1))
        agent.delegates.add(watcher)
        try:
            await s.live_stop(keep_task=True)
            assert s.live is None
            assert backend.closed is True
            assert not s.job.done() and not s.job.cancelled()
            release.set()
            await asyncio.wait_for(completed.wait(), 2)
        finally:
            await s.close()

    asyncio.run(run())


def test_live_agent_keep_task_pauses_audio_during_direct_tool_then_retires():
    async def run():
        ws = _CapturingWS()
        s = Session(Config(provider="fake:demo", decider="fake", stt="fake:off"), ws)
        backend = _DummyBackend()
        resolver = Resolver(None, None, s.ring.newest)
        agent = LiveAgent(s, backend, resolver, None)
        s.live = agent
        tool_gate = asyncio.Event()

        async def pending_tool():
            await tool_gate.wait()

        tool_task = asyncio.create_task(pending_tool())
        agent._awaiting_model = True
        agent.tasks.add(tool_task)
        tool_task.add_done_callback(lambda t: (agent.tasks.discard(t), agent._maybe_retire_paused()))
        try:
            agent.feed_audio(bytes(960))
            assert not agent.audio_q.empty()

            await s.live_stop(keep_task=True)
            assert s.live is agent
            assert agent.audio_paused is True
            assert agent.audio_q.empty()
            assert not tool_task.cancelled()
            # Late audio dropped while paused.
            agent.feed_audio(bytes(960))
            assert agent.audio_q.empty()

            # Tool completes -> sends tool result and waits for turn_complete before retiring!
            tool_gate.set()
            await tool_task
            await asyncio.sleep(0)
            assert s.live is agent, "Must not retire before model's follow-up turn_complete"
            assert not backend.closed

            # Model emits turn_complete -> agent now retires cleanly.
            await agent._on_event(LiveEvent("turn_complete"))
            async with asyncio.timeout(2):
                while s.live is not None:
                    await asyncio.sleep(0)
            assert backend.closed is True
        finally:
            await s.close()

    asyncio.run(run())


def test_seed_realtime_direct_idle_and_active_pause_retire_and_drop_audio():
    async def run():
        ws = _CapturingWS()
        s = Session(Config(provider="ark:doubao-seed-2-0-pro", decider="fake", stt="fake:off"), ws)
        backend = SeedRealtimeBackend(api_key="test-key")
        backend.connect = lambda *a, **kw: asyncio.sleep(0)
        backend.close = lambda: asyncio.sleep(0)

        async def empty_events():
            if False:
                yield LiveEvent("closed")
            await asyncio.Future()

        backend.events = empty_events
        sent_audio: list[bytes] = []

        async def fake_send_audio(pcm: bytes, rate: int) -> None:
            sent_audio.append(pcm)

        backend.send_audio = fake_send_audio
        resolver = Resolver(None, None, s.ring.newest)
        agent = SeedRealtimeAgent(s, backend, resolver, None)
        s.live = agent
        await agent.start()
        try:
            # Complete one turn so backend._replies.identity (response_id) stays non-empty.
            backend._replies.response({"type": "response.created", "response_id": "r_1"})
            assert backend.active_task is True
            backend._replies.response({"type": "response.done", "response_id": "r_1"})
            assert backend.response_id == "r_1"
            assert backend.active_task is False
            assert agent.is_running_task() is False

            # Idle keep_task=True must close immediately (not stay alive forever leaking frames).
            await s.live_stop(keep_task=True)
            assert s.live is None

            # Now test mid-response pause_audio: clears buffered backend PCM, clamps pending bytes,
            # ignores dequeued chunks in _audio, and retires on response.done!
            backend2 = SeedRealtimeBackend(api_key="test-key")
            closed = asyncio.Event()

            async def mark_close():
                closed.set()

            backend2.connect = lambda *a, **kw: asyncio.sleep(0)
            backend2.close = mark_close
            backend2.events = empty_events
            backend2.send_audio = fake_send_audio
            agent2 = SeedRealtimeAgent(s, backend2, resolver, None)
            s.live = agent2
            await agent2.start()
            backend2._replies.response({"type": "response.created", "response_id": "r_2"})
            backend2._pcm.extend(b"\x01\x02" * 40)
            agent2.feed_audio(bytes(960))
            assert agent2.is_running_task() is True

            await s.live_stop(keep_task=True)
            assert s.live is agent2
            assert agent2.audio_paused is True
            assert len(backend2._pcm) == 0
            assert agent2._pending_bytes == 0

            # Finish response -> turn_complete retires cleanly.
            evs = backend2._replies.response({"type": "response.done", "response_id": "r_2"})
            for ev in evs:
                await agent2._on_event(ev)
            await asyncio.wait_for(closed.wait(), 2)
            assert s.live is None
        finally:
            await s.close()

    asyncio.run(run())


def test_speaker_conversation_close_accepts_keep_task_and_clears_speaker(monkeypatch):
    import sys
    from types import ModuleType

    stub_audio = ModuleType("freefall.audio.windows_speaker")
    stub_audio.THRESHOLD = 0.5
    stub_audio.VAD_THRESHOLD = 0.5
    stub_audio.Speaker = object
    stub_audio.SpeechGate = object
    monkeypatch.setitem(sys.modules, "freefall.audio.windows_speaker", stub_audio)
    monkeypatch.delitem(sys.modules, "freefall.live.windows_speaker", raising=False)
    from freefall.live.windows_speaker import SpeakerConversation

    async def run():
        monkeypatch.setenv("ARK_API_KEY", "test-key")
        cfg = Config(provider="ark:doubao-seed-2-0-pro", decider="fake", stt="fake:off")
        s = Session(cfg, _CapturingWS())
        cleared = []

        class _FakeSpeaker:
            def clear(self):
                cleared.append(True)

        agent = SpeakerConversation.__new__(SpeakerConversation)
        ArkConversation.__init__(agent, s, "ark:doubao-seed-2-0-pro")
        agent.speaker = _FakeSpeaker()
        s.live = agent
        release = asyncio.Event()
        s.job = agent.job = asyncio.create_task(release.wait())
        agent._listening.clear()
        try:
            await s.live_stop(keep_task=True)
            assert s.live is None
            assert cleared == [True]
            assert agent._listening.is_set()
            assert not s.job.cancelled()
            release.set()
            await s.job
        finally:
            await s.close()

    asyncio.run(run())


def test_ark_resume_mid_task_adopts_detached_voice_job(monkeypatch):
    async def run():
        monkeypatch.setenv("ARK_API_KEY", "test-key")
        cfg = Config(provider="ark:doubao-seed-2-0-pro", decider="fake", stt="fake:off")
        s = Session(cfg, _CapturingWS())
        first = ArkConversation(s, "ark:doubao-seed-2-0-pro")
        s.live = first
        release = asyncio.Event()
        s.current = 7
        s.job = first.job = asyncio.create_task(release.wait())
        first.task_id = 7
        try:
            await s.live_stop(keep_task=True)
            assert s.live is None and not s.job.cancelled()
            resumed = ArkConversation(s, "ark:doubao-seed-2-0-pro")
            s.live = resumed
            assert resumed.job is s.job and resumed.task_id == 7
            # Speaking on resumed ArkConversation can interrupt its adopted job (not blocked as other_job).
            resumed._begin()
            assert resumed.job.cancelling() or resumed.job.cancelled()
            await asyncio.gather(s.job, return_exceptions=True)
        finally:
            await s.close()

    asyncio.run(run())


def test_qwen_pause_preserves_queued_text_and_retiring_submit_text_falls_back():
    async def run():
        gate = asyncio.Event()
        started = asyncio.Event()
        adapter = _MultiStepQwenAdapter(gate, started)
        s, ws, agent = _make_qwen_session(adapter)
        await agent.start()
        try:
            agent._queue.put_nowait(("utterance", (bytes(640), False)))
            await asyncio.wait_for(started.wait(), 2)
            # Queue a typed text turn behind active turn, then pause audio -> text turn stays queued!
            agent._queue.put_nowait(("text", ("继续下一步", None, agent._capture_authority())))
            assert agent.pause_audio() is True
            assert agent._has_queued_task() is True

            # Retiring agent refuses submit_text -> Session falls back to start_qwen_text instead of dropping!
            agent._retiring = True
            assert agent.submit_text("微信") is False
            started_fallback: list[str] = []

            async def fake_start_qwen_text(text, spec, **kwargs):
                started_fallback.append(text)

            s.start_qwen_text = fake_start_qwen_text
            await s.receive(
                json.dumps(
                    {
                        "type": "input.text.append",
                        "data": {"text": "微信", "live_provider": "qwen-direct:qwen3.8-omni-flash-realtime"},
                    }
                )
            )
            assert started_fallback == ["微信"]
            gate.set()
        finally:
            await s.close()

    asyncio.run(run())


def test_windows_ui_live_audio_toggles_pause_without_dropping_live_state(monkeypatch):
    async def run():
        gate = asyncio.Event()
        started = asyncio.Event()
        adapter = _MultiStepQwenAdapter(gate, started)
        s, ws, agent = _make_qwen_session(adapter)
        s.desktop = windows_ui
        await agent.start()
        emitted: list[tuple[str, dict]] = []
        monkeypatch.setattr(windows_ui, "send", lambda ev, **data: emitted.append((ev, data)))
        monkeypatch.setattr(windows_ui, "_session", s)
        monkeypatch.setenv("STARDIVE_LIVE", "1")
        try:
            agent._queue.put_nowait(("utterance", (bytes(640), False)))
            await asyncio.wait_for(started.wait(), 2)

            await windows_ui._set_live_audio(s, False)
            assert agent.audio_paused is True
            assert s.live is agent
            assert ("live", {"kind": "audio_paused", "paused": True}) in emitted
            # Must NOT emit live.state(on=False) on Windows bridge (which would close client.stdin).
            assert not any(e["type"] == "live.state" for e in ws.events)

            # Fast resume then mute again -> task completes while muted -> cleanly emits ended(muted).
            await windows_ui._set_live_audio(s, True)
            assert agent.audio_paused is False
            assert ("live", {"kind": "audio_paused", "paused": False}) in emitted

            await windows_ui._set_live_audio(s, False)
            gate.set()
            async with asyncio.timeout(3):
                while s.live is not None:
                    await asyncio.sleep(0)
            assert ("live", {"kind": "ended", "reason": "muted"}) in emitted
        finally:
            monkeypatch.setattr(windows_ui, "_session", None)
            monkeypatch.setattr(windows_ui, "_paused_live_spec", None)
            monkeypatch.setattr(windows_ui, "_windows_muted_with_task", False)
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("route", ["voice", "text", "retiring", "nack"])
def test_windows_mic_resume_supersedes_retired_qwen_input(monkeypatch, route):
    import brain_host

    from freefall import raixis_auth

    brain_host.as_brain_host(monkeypatch, "windows")
    monkeypatch.setattr(raixis_auth, "is_official_build", lambda: False)
    monkeypatch.delenv("STARDIVE_FILTER_MIC", raising=False)
    monkeypatch.setattr(windows_ui, "send", lambda event, **data: None)
    monkeypatch.setattr(windows_ui, "_paused_live_spec", None)
    monkeypatch.setattr(windows_ui, "_paused_live_speak", False)
    monkeypatch.setattr(windows_ui, "_windows_muted_with_task", False)

    async def run():
        def adapter():
            return _MultiStepQwenAdapter(asyncio.Event(), asyncio.Event())

        s, ws, old = _make_qwen_session(adapter())
        s.desktop = windows_ui
        s.platform = "windows"
        original = QwenDirectLiveAgent.__init__

        def init(self, session, spec, **kwargs):
            original(self, session, spec, adapter=adapter(), **kwargs)

        async def no_start(self):
            pass

        async def pending(self, text, **kwargs):
            await asyncio.Event().wait()

        monkeypatch.setattr(QwenDirectLiveAgent, "__init__", init)
        monkeypatch.setattr(QwenDirectLiveAgent, "start", no_start)
        monkeypatch.setattr(QwenDirectLiveAgent, "run_text_once", pending)
        try:
            old.cancel_tools()
            old.cancel_tools()
            old_epoch = old._interrupt_seq
            assert old_epoch == 2
            old._active_turn = asyncio.create_task(asyncio.sleep(0))
            await windows_ui._set_live_audio(s, False)
            assert old.audio_paused
            await old._active_turn
            old._pending_ask_options = ["continue"]
            if route == "retiring":
                # A typed reply may beat the scheduled retirement callback.
                old._retiring = True
                await windows_ui._submit_live_text(s, "continue")
            await s.retire_paused_live(old)
            assert s.live is None
            assert windows_ui._paused_live_spec == old.spec
            last = old_epoch
            if route != "voice":
                if route != "retiring":
                    await windows_ui._submit_live_text(s, "continue")
                typed = s._qwen_text_agent
                assert typed is not None
                last = typed._interrupt_seq
                assert last > old_epoch
                if route == "nack":
                    stop = typed.stop_stream

                    async def stop_after_takeover(*args):
                        assert s.live is None and s._qwen_text_agent is None
                        data = {"scope": "user-input", "cmd_ids": ["wait", "up"], "released": ["shift"]}
                        await s.receive(json.dumps({"type": "computer.input.nack", "data": data}))
                        await stop(*args)

                    monkeypatch.setattr(typed, "stop_stream", stop_after_takeover)
            await windows_ui._set_live_audio(s, True)
            assert s.live is not None and s.live is not old
            # The desktop reuses the wire. A queued wait or hold from the
            # previous agent must not belong to the new agent's epoch.
            assert s.live._interrupt_seq == last + 1
            assert any(e["type"] == "live.state" and e["data"]["on"] for e in ws.events)
        finally:
            await s.close()

    asyncio.run(run())


def test_windows_ui_idle_mute_ends_cleanly_and_failed_resume_keeps_task(monkeypatch, capsys):
    def read_sdui() -> list[dict]:
        out = capsys.readouterr().out
        return [json.loads(line[5:]) for line in out.splitlines() if line.startswith("SDUI ")]

    async def run():
        # 1) Idle mute closes live immediately and emits ended(muted) (no 300s leak).
        gate = asyncio.Event()
        started = asyncio.Event()
        adapter = _MultiStepQwenAdapter(gate, started)
        s, _, agent = _make_qwen_session(adapter)
        s.desktop = windows_ui
        await agent.start()
        monkeypatch.setattr(windows_ui, "_session", s)
        monkeypatch.setenv("STARDIVE_LIVE", "1")
        try:
            await windows_ui._set_live_audio(s, False)
            assert s.live is None
            assert {"event": "live", "kind": "ended", "reason": "muted"} in read_sdui()

            # 2) Failed resume after detached pause suppresses fatal live_off and keeps running job alive.
            release = asyncio.Event()
            s.job = asyncio.create_task(release.wait())
            monkeypatch.setattr(windows_ui, "_paused_live_spec", "qwen-direct:qwen3.8-omni-flash-realtime")
            monkeypatch.setattr(windows_ui, "_windows_muted_with_task", True)

            async def fail_start(spec, speak=False):
                # Emulating Session.live_start emitting live.state(on=False) on failure:
                windows_ui.send("live", kind="state", on=False, error="auth failed")
                raise RuntimeError("auth failed")

            s.live_start = fail_start
            read_sdui()
            await windows_ui._set_live_audio(s, True)
            events = read_sdui()
            assert not s.job.cancelled()
            assert not any(m.get("event") == "live" and m.get("kind") == "state" for m in events)
            assert any(
                m.get("event") == "live"
                and m.get("kind") == "audio_paused"
                and m.get("paused") is True
                and m.get("error")
                for m in events
            )
            assert windows_ui._paused_live_spec == "qwen-direct:qwen3.8-omni-flash-realtime"
            release.set()
            await s.job
        finally:
            monkeypatch.setattr(windows_ui, "_session", None)
            monkeypatch.setattr(windows_ui, "_paused_live_spec", None)
            monkeypatch.setattr(windows_ui, "_windows_muted_with_task", False)
            await s.close()

    asyncio.run(run())
