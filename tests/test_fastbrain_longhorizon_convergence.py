"""Regression tests for cross-PR state convergence and abnormal-state hardening."""

from __future__ import annotations

import asyncio
import base64
import json
import struct
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall.audio.silero import SileroDetector
from freefall.config import Config
from freefall.live.qwen_direct import INSPECT_CAPTURE_MAX_EDGE, QwenDirectLiveAgent
from freefall.live.speaker_lock import SpeakerExecutionLock
from freefall.audio.speaker_embedding import MODEL_SHA256, SpeakerEncoder
from freefall.audio.speaker_profile import MacSpeakerProfileStore, MemoryProfileBackend
from freefall.server.session import Session
from freefall.skydive.adapters import qwen_realtime
from freefall.skydive.audio_gate import AudioGate
from freefall.skydive.context import ColdMemoryStore
from freefall.skydive.pointer_trail import HumanPointerTrail
from freefall.types import Frame
from test_qwen_live_control import Client
from test_skydive_ws_window import _Peer, _Turn


def _tone(level: int) -> bytes:
    return struct.pack("<480h", *(int(level * math.sin(i * math.pi / 30)) for i in range(480)))


VOICE = _tone(3000)
SILENCE = bytes(960)


async def _until(predicate, *, timeout_s: float = 3.0) -> None:
    async with asyncio.timeout(timeout_s):
        while not predicate():
            await asyncio.sleep(0.01)


class _FakeWS:
    def __init__(self) -> None:
        self.events: list[str] = []

    async def send(self, raw: str) -> None:
        self.events.append(raw)


def test_qwen_duplex_keep_task_pause_retires_after_completion(monkeypatch):
    """Pausing mic (keep_task=True) during a QwenDuplex turn must retire paused live once done."""

    async def run():
        gate_release = asyncio.Event()
        turn_entered = asyncio.Event()

        peer = _Peer([_Turn("click 500 500", "好的"), _Turn("done 完成")])
        dial = AsyncMock(side_effect=[peer])
        monkeypatch.setattr(qwen_realtime, "ws_connect", dial)

        client = Client("success")
        client.frame(1)
        now = [0.0]
        gate = AudioGate(SileroDetector(probability=lambda samples: 1), clock=lambda: now[0])
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        agent = client.session.live = QwenDirectLiveAgent(
            client.session,
            adapter=adapter,
            db_path=":memory:",
            audio_gate=gate,
            stream_audio_live=True,
            heartbeat_s=0.1,
        )
        assert agent.duplex is not None

        async def stub_transcribe(pcm, rate):
            return "点一下"

        agent.duplex.recognizer = SimpleNamespace(transcribe=stub_transcribe)

        orig_run = agent.duplex.run

        async def gated_run(c):
            turn_entered.set()
            await gate_release.wait()
            return await orig_run(c)

        agent.duplex.run = gated_run
        await agent.start()

        try:
            # Feed voiced utterance + flush to trigger duplex turn.
            for _ in range(12):
                now[0] += 0.02
                agent.feed_audio_packet(VOICE, round(now[0] * 50), now[0])
                await asyncio.sleep(0)
            agent.flush_audio()
            await agent.duplex.events.join()
            await asyncio.wait_for(turn_entered.wait(), 3.0)

            # User mutes mic while duplex task is running (keep_task=True).
            await client.session.live_stop(keep_task=True)
            assert agent.audio_paused is True
            assert client.session.live is agent
            assert any(d.get("on") is False and d.get("task_active") is True for d in client.states)

            # Let the in-flight duplex turn finish: paused live must retire automatically!
            gate_release.set()
            await _until(
                lambda: (
                    client.session.live is None and bool(client.states) and client.states[-1]["task_active"] is False
                )
            )
            assert client.states[-1]["on"] is False
            assert client.states[-1]["task_active"] is False
        finally:
            if not agent._closed:
                await agent.close()

    asyncio.run(run())


def test_qwen_duplex_discard_audio_and_pause_mailbox_and_speaking_state(monkeypatch):
    """discard_audio() must reset duplex candidate/gate; _is_speaking() must reflect duplex."""

    async def run():
        peer = _Peer([_Turn("done ok")])
        dial = AsyncMock(side_effect=[peer])
        monkeypatch.setattr(qwen_realtime, "ws_connect", dial)

        client = Client("success")
        client.frame(1)
        now = [0.0]
        gate = AudioGate(SileroDetector(probability=lambda samples: 1), clock=lambda: now[0])
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        agent = client.session.live = QwenDirectLiveAgent(
            client.session,
            adapter=adapter,
            db_path=":memory:",
            audio_gate=gate,
            stream_audio_live=True,
            heartbeat_s=0.1,
        )
        assert agent.duplex is not None
        await agent.start()
        try:
            for _ in range(10):
                now[0] += 0.02
                agent.feed_audio_packet(VOICE, round(now[0] * 50), now[0])
                await asyncio.sleep(0)
            await agent.duplex.events.join()
            assert agent._is_speaking() is True
            assert agent.duplex.current is not None

            agent.discard_audio()
            assert agent.duplex.current is None
            assert agent.duplex.gate.state == "closed"
            assert agent._is_speaking() is False
        finally:
            await agent.close()

    asyncio.run(run())


def test_pointer_trail_clears_last_human_pt_after_ai_action():
    """Returning to the pre-click position after AI click + grace must not be dropped as stationary."""
    trail = HumanPointerTrail(window_s=6.0, suppress_radius_pt=12.0, grace_s=0.8)
    assert trail.record_pointer(100.0, 100.0, ts=1.0, from_client_state=True) is True
    trail.begin_ai_pointer_action(500.0, 500.0, ts=1.5)
    trail.finish_ai_pointer_action(500.0, 500.0, ts=1.6, sent=True)
    # After 0.8s grace, user moves mouse back to (100, 100): must be accepted as fresh human sample!
    assert trail.record_pointer(100.0, 100.0, ts=3.0, from_client_state=True) is True
    latest = trail.latest_human_pointer(now=3.1)
    assert latest is not None
    assert (latest.x_pt, latest.y_pt) == (100.0, 100.0)


@pytest.mark.parametrize(
    "phrase,duration,expected",
    [
        ("别点了", 0.5, "fast_stop"),
        ("住手", 0.4, "fast_stop"),
        ("取消任务", 0.6, "fast_stop"),
        ("don't click", 0.5, "fast_stop"),
        ("别点了", 0.8, "pending"),
        ("停止然后点击", 0.4, "pending"),
    ],
)
def test_speaker_lock_fast_stop_accepts_abort_phrases(phrase, duration, expected):
    np = pytest.importorskip("numpy")

    owner = np.eye(192, dtype=np.float32)[0]
    profile = MacSpeakerProfileStore(MemoryProfileBackend()).save_enrollment(
        owner, model_sha256=MODEL_SHA256, enabled=True
    )
    lock = SpeakerExecutionLock("sess", profile, encoder=SpeakerEncoder(extractor=lambda x: owner))
    lock.begin_utterance(1, "u1")
    assert lock.check_fast_stop(1, "u1", phrase, duration_s=duration) == expected


def test_consecutive_2048_inspect_request_accepts_next_2048_frame():
    """Second consecutive inspect request when prev_frame is already 2048px must not burn 800ms timeout."""

    async def run():
        ws = _FakeWS()
        s = Session(Config(stt="none", provider="fake:scripted", decider="local"), ws)
        s.capabilities.add("frame.inspect")
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:")

        prev = Frame(seq=1, t=1.0, jpeg=b"\xff\xd8\xff\xd9", width=INSPECT_CAPTURE_MAX_EDGE, height=1280)
        prev.meta["meta_received"] = True
        s.ring.push(prev)

        async def push_next():
            await asyncio.sleep(0.02)
            nxt = Frame(seq=2, t=1.05, jpeg=b"\xff\xd8\xff\xd9", width=INSPECT_CAPTURE_MAX_EDGE, height=1280)
            nxt.meta["meta_received"] = True
            s.ring.push(nxt)

        pusher = asyncio.create_task(push_next())
        t0 = asyncio.get_running_loop().time()
        got = await agent._request_inspect_frame(prev)
        elapsed = asyncio.get_running_loop().time() - t0
        await pusher
        assert got is not None and got.seq == 2
        assert agent._last_hires_status == "ok"
        assert elapsed < 0.4
        agent.context.store.close()

    asyncio.run(run())


def test_native_pure_audio_goal_survives_ws_reconnect_without_asr(monkeypatch):
    """Pure-audio voice task must natively replay pinned PCM on WS reconnect without ASR, and wipe on revoke."""
    import base64
    from freefall.skydive.context import ContextManager
    from freefall.skydive.vision import scale_frame
    from test_qwen_direct_session import _jpeg

    async def run():
        peer1 = _Peer([_Turn("click 500 500")])
        peer2 = _Peer([_Turn("done 已完成")])
        dial = AsyncMock(side_effect=[peer1, peer2])
        monkeypatch.setattr(qwen_realtime, "ws_connect", dial)

        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        ctx = ContextManager(system_prompt="sys")
        frame = scale_frame(_jpeg(640, 400, (40, 60, 80)), frame_ts=1.0, seq=1, tier="cruise")
        orig_pcm = VOICE * 6  # 120ms distinct non-zero audio

        # Turn 1: pure audio (zero ASR text).
        await adapter.open("sys")
        ctx.start_turn(frame=frame, user_text="", audio_wav=None)
        out1 = []
        async for chunk in adapter.stream_turn(context=ctx, frame=frame, user_text="", audio_pcm=orig_pcm):
            out1.append(chunk)
        assert "".join(out1).strip() == "click 500 500"
        assert adapter._pinned_voice_pcm == orig_pcm

        # Simulate 30s idle disconnect / network drop preserving active goal.
        await adapter.disconnect_idle()
        assert adapter._ws is None and adapter._pinned_voice_pcm == orig_pcm

        # Turn 2: visual follow-up on fresh WS (no new audio) -> must natively replay orig_pcm!
        ctx.start_turn(frame=frame, user_text="step 2", audio_wav=None)
        out2 = []
        async for chunk in adapter.stream_turn(context=ctx, frame=frame, user_text="step 2", audio_pcm=None):
            out2.append(chunk)
        assert "".join(out2).strip() == "done 已完成"
        replayed = b"".join(
            base64.b64decode(e["audio"]) for e in peer2.sent if e["type"] == "input_audio_buffer.append"
        )
        assert replayed == orig_pcm
        texts = [
            c["text"]
            for e in peer2.sent
            if e["type"] == "conversation.item.create"
            for c in e["item"]["content"]
            if c.get("type") == "input_text"
        ]
        assert any("WS重连恢复" in t for t in texts)

        # Revoking / retiring active goal must immediately wipe pinned voice PCM from RAM.
        adapter.retire_active_goal()
        assert adapter._pinned_voice_pcm == b""
        await adapter.close()

    asyncio.run(run())


def test_model_note_sensitive_intent_and_display_topology_readonly_without_asr():
    """Pure-audio turns infer sensitive_intent from model notes and display_readonly from display topology."""
    from freefall.skydive.dsl import ActionCommand

    async def run():
        client = Client("success")
        s = client.session
        s.display_inbox = SimpleNamespace(foreground=1, route=lambda _text: SimpleNamespace(read_only=False))
        frame_ro = Frame(seq=1, t=1.0, jpeg=b"\xff\xd8\xff\xd9", width=640, height=400)
        frame_ro.meta["display"] = 2  # Read-only reference screen (not foreground=1)
        frame_ro.meta["meta_received"] = True
        s.ring.push(frame_ro)

        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:")
        try:
            # 1. Ground-truth display topology blocks click on read-only screen even with readonly=False!
            rcpt, ctrl = await agent._dispatch_dsl(
                ActionCommand("click", {"x": 500, "y": 500}, "click 500 500"),
                frame_ro,
                1.0,
                readonly=False,
                display_readonly=False,
            )
            assert (rcpt, ctrl) == ("read_only_display", "blocked")
        finally:
            agent.context.store.close()

        # 2. Model's own `note` containing sensitive keyword propagates sensitive_intent=True on pure audio!
        from test_qwen_direct_session import _StubAdapter

        seen_sensitive: list[bool] = []
        client2 = Client("success")
        client2.frame(1)
        stub = _StubAdapter(["note 准备确认转账付款\nclick 500 500\n", "done 已完成\n"])
        agent2 = QwenDirectLiveAgent(client2.session, adapter=stub, db_path=":memory:", heartbeat_s=0.1)
        orig_dispatch = agent2._dispatch_dsl

        async def spy_dispatch(cmd, *a, **kw):
            if cmd.verb == "click":
                seen_sensitive.append(bool(kw.get("sensitive_intent")))
            return await orig_dispatch(cmd, *a, **kw)

        agent2._dispatch_dsl = spy_dispatch
        try:
            await agent2._run_utterance(VOICE * 6, "", text_input=False, local_transcript="")
            assert seen_sensitive == [True]
        finally:
            agent2.context.store.close()

    asyncio.run(run())


def test_duplex_finish_bounded_probe_never_stalls_realtime_api(monkeypatch):
    """A stalled local SenseVoice probe must never block QwenDuplex.finish() beyond the short bound."""

    async def run():
        peer = _Peer([_Turn("done ok")])
        dial = AsyncMock(side_effect=[peer])
        monkeypatch.setattr(qwen_realtime, "ws_connect", dial)

        client = Client("success")
        client.frame(1)
        now = [0.0]
        gate = AudioGate(SileroDetector(probability=lambda samples: 1), clock=lambda: now[0])
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        agent = client.session.live = QwenDirectLiveAgent(
            client.session,
            adapter=adapter,
            db_path=":memory:",
            audio_gate=gate,
            stream_audio_live=True,
            heartbeat_s=0.1,
        )

        async def hung_transcribe(pcm, rate):
            await asyncio.sleep(5.0)
            return "too late"

        agent.duplex.recognizer = SimpleNamespace(transcribe=hung_transcribe)
        await agent.start()
        try:
            for _ in range(12):
                now[0] += 0.02
                agent.feed_audio_packet(VOICE, round(now[0] * 50), now[0])
                await asyncio.sleep(0)
            # Trigger 200ms probe_asr then flush immediately while probe is still hung!
            for _ in range(10):
                now[0] += 0.02
                agent.feed_audio_packet(SILENCE, round(now[0] * 50), now[0])
                await asyncio.sleep(0)
            t0 = asyncio.get_running_loop().time()
            agent.flush_audio()
            await agent.duplex.events.join()
            elapsed = asyncio.get_running_loop().time() - t0
            assert elapsed < 0.5, f"Hung SenseVoice probe stalled finish() for {elapsed:.2f}s"
            await _until(lambda: agent.turn is not None and agent.turn.done())
            assert client.answers == ["ok"]
        finally:
            await agent.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Layer 1 Long-Horizon Fast-Brain Closure Regression Tests
# ---------------------------------------------------------------------------


def test_pure_voice_checkpoint_resume_via_click_and_spoken_continue_without_asr(monkeypatch):
    """Pure-audio long task pausing at checkpoint resumes cleanly via BOTH click '继续' AND spoken '继续' (zero ASR)."""

    class _SayClient(Client):
        def __init__(self, outcome="success"):
            super().__init__(outcome)
            self.says: list[dict] = []

        async def send(self, raw):
            msg = json.loads(raw)
            if msg.get("type") == "say":
                self.says.append(msg["data"])
            await super().send(raw)

    async def run():
        # Scenario A: Pure-audio task hits step cap -> WS idle disconnects -> user clicks '继续' (text_input=True).
        # Must keep pinned voice PCM intact, natively replay it on the fresh WS, and inject checkpoint resume anchor!
        peer1 = _Peer([_Turn("click 200 200"), _Turn("click 300 200")])
        peer2 = _Peer([_Turn("done 点击继续后从断点完成")])
        monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[peer1, peer2]))

        client = _SayClient("success")
        s = client.session
        client.frame(1)
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        agent = s.live = QwenDirectLiveAgent(
            s,
            adapter=adapter,
            max_steps=2,
            max_observe_steps=0,
            stall_limit=0.0,
            milestone_interval=0,
            heartbeat_s=0.05,
            db_path=":memory:",
        )
        await agent.start()
        orig_pcm = VOICE * 8
        try:
            await agent._run_utterance(orig_pcm, "", text_input=False, local_transcript="")
            assert agent._checkpoint_paused is True
            assert agent._pending_ask_options == ["继续"]
            assert adapter._pinned_voice_pcm == orig_pcm

            # Simulate idle WS disconnect while waiting for user to click "继续".
            await adapter.disconnect_idle()
            assert adapter._ws is None and adapter._pinned_voice_pcm == orig_pcm

            # Click "继续" chip -> text_input=True with voice_goal="继续" on pure-audio task!
            await agent._run_utterance(None, "继续", text_input=True)
            assert agent._checkpoint_paused is False
            replayed = b"".join(
                base64.b64decode(e["audio"]) for e in peer2.sent if e["type"] == "input_audio_buffer.append"
            )
            assert replayed == orig_pcm
            p2_texts = "\n".join(
                c["text"]
                for e in peer2.sent
                if e["type"] == "conversation.item.create"
                for c in e["item"]["content"]
                if c.get("type") == "input_text"
            )
            assert "从上次检查点续跑" in p2_texts
            assert client.says[-1]["text"] == "点击继续后从断点完成"
        finally:
            await agent.close()

        # Scenario B: Pure-audio task hits step cap -> WS disconnects -> user SPEAKS "继续" with NO local ASR!
        # Must preserve & replay original voice goal PCM BEFORE the new utterance (never wipe goal!),
        # and keep the first committed item_id as the voice-goal source for hot-window pinning.
        peer3 = _Peer([_Turn("click 200 200"), _Turn("click 300 200")])
        peer4 = _Peer([_Turn("done 语音继续后从断点完成")])
        monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[peer3, peer4]))

        client2 = _SayClient("success")
        s2 = client2.session
        client2.frame(1)
        adapter2 = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        agent2 = s2.live = QwenDirectLiveAgent(
            s2,
            adapter=adapter2,
            max_steps=2,
            max_observe_steps=0,
            stall_limit=0.0,
            milestone_interval=0,
            heartbeat_s=0.05,
            db_path=":memory:",
        )
        await agent2.start()
        continue_pcm = SILENCE * 2 + VOICE * 3
        try:
            await agent2._run_utterance(orig_pcm, "", text_input=False, local_transcript="")
            assert agent2._checkpoint_paused is True
            assert adapter2._pinned_voice_pcm == orig_pcm

            await adapter2.disconnect_idle()
            await agent2._run_utterance(continue_pcm, "", text_input=False, local_transcript="")
            assert agent2._checkpoint_paused is False
            assert agent2.context.steering is False  # Restored cleanly in finally
            # Collect committed audio segments (respecting any input_audio_buffer.clear before goal replay).
            committed_segments: list[bytes] = []
            buf = bytearray()
            for ev in peer4.sent:
                et = ev.get("type")
                if et == "input_audio_buffer.clear":
                    buf.clear()
                elif et == "input_audio_buffer.append":
                    buf.extend(base64.b64decode(ev["audio"]))
                elif et == "input_audio_buffer.commit":
                    committed_segments.append(bytes(buf))
                    buf.clear()
            # Original voice goal committed FIRST, followed by user's spoken "继续" clip SECOND!
            assert committed_segments == [orig_pcm, continue_pcm]
            assert client2.answers[-1] == "语音继续后从断点完成"
        finally:
            await agent2.close()

    asyncio.run(run())


def test_mid_task_transient_ws_retry_and_checkpoint_fallback_vs_permanent_44xx(monkeypatch, caplog):
    """Hosted mid-task retries up to 2 transient WS drops/timeouts, never retries 4402, and checkpoints on exhaustion."""
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import Close

    class _SayClient(Client):
        def __init__(self, outcome="success"):
            super().__init__(outcome)
            self.says: list[dict] = []

        async def send(self, raw):
            msg = json.loads(raw)
            if msg.get("type") == "say":
                self.says.append(msg["data"])
            await super().send(raw)

    async def run():
        # 1. Hosted mode: step 1 succeeds, step 2 hits 2 transient drops (1006 + 1011), 3rd socket finishes cleanly!
        drop_1006 = ConnectionClosedError(Close(1006, "net blip"), None, None)
        drop_1011 = ConnectionClosedError(Close(1011, "server hiccup"), None, None)
        p1 = _Peer([_Turn("click 200 200"), _Turn(drop=drop_1006)])
        p2 = _Peer([_Turn(drop=drop_1011)])
        p3 = _Peer([_Turn("done 两次瞬断后无缝完成")])
        monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[p1, p2, p3]))

        client = _SayClient("success")
        s = client.session
        client.frame(1)
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=adapter, max_steps=6, stall_limit=0.0, milestone_interval=0, heartbeat_s=0.05, db_path=":memory:"
        )
        agent._hosted = True
        monkeypatch.setattr(agent, "_sleep_cancelable", AsyncMock(return_value=True))
        await agent.start()
        try:
            await agent._run_utterance(None, "整理季度报告", text_input=True)
            assert agent.stats["transient_retries"] == 2
            assert agent._checkpoint_paused is False
            assert client.says[-1]["text"] == "两次瞬断后无缝完成"
        finally:
            await agent.close()

        # 2. Exhausted retries (3 drops) -> saves resumable checkpoint + emits options=["继续"]!
        d1 = ConnectionClosedError(Close(1006, "blip1"), None, None)
        d2 = ConnectionClosedError(Close(1006, "blip2"), None, None)
        d3 = ConnectionClosedError(Close(1006, "blip3"), None, None)
        q1 = _Peer([_Turn("click 200 200"), _Turn(drop=d1)])
        q2 = _Peer([_Turn(drop=d2)])
        q3 = _Peer([_Turn(drop=d3)])
        q4 = _Peer([_Turn("done 故障检查点续跑完成")])
        monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[q1, q2, q3, q4]))

        client2 = _SayClient("success")
        s2 = client2.session
        client2.frame(1)
        adapter2 = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        agent2 = s2.live = QwenDirectLiveAgent(
            s2,
            adapter=adapter2,
            max_steps=6,
            stall_limit=0.0,
            milestone_interval=0,
            heartbeat_s=0.05,
            db_path=":memory:",
        )
        agent2._hosted = True
        monkeypatch.setattr(agent2, "_sleep_cancelable", AsyncMock(return_value=True))
        await agent2.start()
        try:
            await agent2._run_utterance(None, "跨表核对数据", text_input=True)
            assert agent2.stats["transient_retries"] == 2
            assert agent2._checkpoint_paused is True
            assert agent2._pending_ask_options == ["继续"]
            assert client2.says[-1].get("options") == ["继续"]
            assert "当前进度与笔记已保存" in client2.says[-1]["text"]

            # Resume after network recovers
            await agent2._run_utterance(None, "继续", text_input=True)
            assert agent2._checkpoint_paused is False
            assert client2.says[-1]["text"] == "故障检查点续跑完成"
        finally:
            await agent2.close()

        # 3. Permanent 4402 quota error -> ZERO retries and NO false checkpoint!
        assert (
            QwenDirectLiveAgent._is_transient_ws_exception(ConnectionClosedError(Close(4402, "quota"), None, None))
            is False
        )
        assert (
            QwenDirectLiveAgent._is_transient_ws_exception(ConnectionClosedError(Close(4403, "unauth"), None, None))
            is False
        )
        assert (
            QwenDirectLiveAgent._is_transient_ws_exception(ConnectionClosedError(Close(1006, "net"), None, None))
            is True
        )
        assert (
            QwenDirectLiveAgent._is_transient_ws_exception(ConnectionClosedError(Close(4502, "upstream"), None, None))
            is True
        )

    asyncio.run(run())
    assert "qwen_direct_ws_retry" in caplog.text and "qwen_direct_turn_error" in caplog.text
    for reason in ("net blip", "server hiccup", "blip1", "blip2", "blip3"):
        assert reason not in caplog.text


def test_input_takeover_pauses_goal_for_resume_while_escape_hard_cancels(monkeypatch):
    """Human input takeover suspends active goal for '继续' resume; double-Esc ('escape') hard-retires it."""

    async def run():
        gate_hit = asyncio.Event()
        peer1 = _Peer([_Turn("click 500 500")])
        peer2 = _Peer([_Turn("done 接管后续跑完成")])
        monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[peer1, peer2]))

        class HoldingClient(Client):
            def __init__(self):
                super().__init__("success")
                self.says: list[dict] = []

            async def send(self, raw):
                msg = json.loads(raw)
                if msg.get("type") == "say":
                    self.says.append(msg["data"])
                if msg.get("type") == "computer.commands":
                    gate_hit.set()
                    return
                await super().send(raw)

        client = HoldingClient()
        s = client.session
        client.frame(1)
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=adapter, max_steps=6, stall_limit=0.0, milestone_interval=0, heartbeat_s=0.05, db_path=":memory:"
        )
        await agent.start()
        orig_pcm = VOICE * 7
        try:
            # Queue through the real worker loop so _active_turn and _cancel_event follow production lifecycle.
            agent._queue.put_nowait(("utterance", (orig_pcm, False, None, None, None, None, "")))
            await asyncio.wait_for(gate_hit.wait(), timeout=2.0)
            await agent.takeover("input")
            await _until(lambda: agent.turn is not None and agent.turn.done() and not agent._busy)

            # Input takeover aborted the live socket immediately, yet preserved pinned voice goal for resume!
            assert adapter._ws is None
            assert peer1.transport.abort.called or peer1.closed == 1
            assert agent._takeover_paused is True
            assert adapter._pinned_voice_pcm == orig_pcm

            # Clicking or typing "继续" resumes the original pure-voice goal on peer2!
            agent.submit_text("继续")
            await _until(lambda: bool(client.says) and client.says[-1]["text"] == "接管后续跑完成")
            assert agent._takeover_paused is False
            replayed = b"".join(
                base64.b64decode(e["audio"]) for e in peer2.sent if e["type"] == "input_audio_buffer.append"
            )
            assert replayed == orig_pcm
            p2_texts = "\n".join(
                c["text"]
                for e in peer2.sent
                if e["type"] == "conversation.item.create"
                for c in e["item"]["content"]
                if c.get("type") == "input_text"
            )
            assert "接管后从检查点续跑" in p2_texts

            # Explicit double-Esc takeover("escape") must hard-retire any paused goal!
            adapter._pinned_voice_pcm = orig_pcm
            agent._checkpoint_paused = True
            await agent.takeover("escape")
            assert agent._checkpoint_paused is False
            assert agent._takeover_paused is False
            assert adapter._pinned_voice_pcm == b""
        finally:
            await agent.close()

    asyncio.run(run())


def test_line_boundary_notes_compaction_preserves_head_tail_without_cache_churn(tmp_path):
    """Existing ContextManager notes/compaction trim cleanly on line boundaries with static separator and zero prompt bloat."""
    from freefall.skydive.context import DEFAULT_SYSTEM_PROMPT, ContextManager

    # Frozen system prompt must stay clean (no injected bookkeeping syntax that degrades Prefix Cache or TTFA).
    assert "[plan]" not in DEFAULT_SYSTEM_PROMPT and "[todo]" not in DEFAULT_SYSTEM_PROMPT

    db_path = tmp_path / "notes_compact.sqlite"
    store1 = ColdMemoryStore(db_path, encrypt=False)
    try:
        ctx1 = ContextManager(store=store1, scope_key="workspace/longrun/")
        ctx1.record_user_intent("对比 5 家竞品定价并汇总表格", source="text")
        ctx1.add_note("A公司年付299元")
        ctx1.add_note("B公司按量计费每千次5元")
        # Sensitive payload must still be redacted before entering existing vfs/notes.md.
        ctx1.add_note("登录密码是 SuperSecretPass123")
        # Exceed 1200-char window with 30 long notes.
        for i in range(1, 31):
            ctx1.add_note(f"中间采集记录第{i:02d}条：页面元素与价格字段校验通过，耗时 {100 + i}ms，无异常波动。")
        ctx1._persist_checkpoint()

        snap1 = ctx1.build_recovery_packet()
        assert "TaskLedger:" not in snap1  # No duplicate parallel ledger section
        assert "A公司年付299元" in snap1  # Earliest anchor line preserved cleanly
        assert "中间采集记录第30条" in snap1  # Newest tail line preserved cleanly
        assert "\n...\n" in snap1  # Static cache-friendly separator (no dynamic counter)
        assert "省略中间" not in snap1
        assert "SuperSecretPass123" not in snap1

        # Adding one more note keeps the head prefix + static separator byte-identical (no counter churn).
        head_before = snap1.split("\n...\n", 1)[0]
        ctx1.add_note("中间采集记录第31条：完成最终核对。")
        snap2 = ctx1.build_recovery_packet()
        assert snap2.split("\n...\n", 1)[0] == head_before
        assert "中间采集记录第31条" in snap2
    finally:
        store1.close()

    # Cold restart hydration uses the same clean line-boundary compaction on existing vfs/notes.md.
    store2 = ColdMemoryStore(db_path, encrypt=False)
    try:
        ctx2 = ContextManager(store=store2, scope_key="workspace/longrun/", hydrate=True)
        restored = ctx2.build_recovery_packet()
        assert "A公司年付299元" in restored
        assert "中间采集记录第31条" in restored
        assert "\n...\n" in restored
        assert "SuperSecretPass123" not in restored
    finally:
        store2.close()


def test_duplex_spoken_continue_resumes_paused_pure_voice_checkpoint_and_stop_cancels(monkeypatch):
    """Full QwenDuplex path: spoken '继续' preserves & replays pinned voice goal; spoken '停' cancels paused goal."""

    async def run():
        peer1 = _Peer([_Turn("click 200 200"), _Turn("click 300 200")])
        peer2 = _Peer([_Turn("done 全双工语音继续完成")])
        monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[peer1, peer2]))

        client = Client("success")
        s = client.session
        client.frame(1)
        now = [0.0]
        gate = AudioGate(SileroDetector(probability=lambda _samples: 1), clock=lambda: now[0])
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        agent = s.live = QwenDirectLiveAgent(
            s,
            adapter=adapter,
            audio_gate=gate,
            max_steps=2,
            max_observe_steps=0,
            stall_limit=0.0,
            milestone_interval=0,
            heartbeat_s=0.05,
            db_path=":memory:",
        )
        spoken_text = ["继续"]

        async def fake_transcribe(_pcm, _rate):
            return spoken_text[0]

        agent.duplex.recognizer = SimpleNamespace(transcribe=fake_transcribe)
        await agent.start()
        orig_pcm = VOICE * 8
        try:
            # 1. Pure-audio task hits step cap -> checkpoint pause with pinned voice PCM.
            await agent._run_utterance(orig_pcm, "", text_input=False, local_transcript="")
            assert agent._checkpoint_paused is True
            assert adapter._pinned_voice_pcm == orig_pcm

            # Disconnect idle WS so duplex resume must replay pinned voice goal natively.
            await adapter.disconnect_idle()
            assert adapter._ws is None

            # 2. User speaks "继续" through the real QwenDuplex packet ingress!
            for _ in range(12):
                now[0] += 0.02
                agent.feed_audio_packet(VOICE, round(now[0] * 50), now[0])
                await asyncio.sleep(0)
            agent.flush_audio()
            await agent.duplex.events.join()
            await _until(lambda: bool(client.answers) and client.answers[-1] == "全双工语音继续完成")
            assert agent._checkpoint_paused is False

            # Verify committed audio segments on peer2: original voice goal FIRST, spoken "继续" SECOND!
            committed: list[bytes] = []
            buf = bytearray()
            for ev in peer2.sent:
                et = ev.get("type")
                if et == "input_audio_buffer.clear":
                    buf.clear()
                elif et == "input_audio_buffer.append":
                    buf.extend(base64.b64decode(ev["audio"]))
                elif et == "input_audio_buffer.commit":
                    committed.append(bytes(buf))
                    buf.clear()
            assert len(committed) == 2
            assert committed[0] == orig_pcm
            p2_texts = "\n".join(
                c["text"]
                for e in peer2.sent
                if e["type"] == "conversation.item.create"
                for c in e["item"]["content"]
                if c.get("type") == "input_text"
            )
            assert "从上次检查点续跑" in p2_texts

            # 3. Speaking "停" while paused at checkpoint must cancel paused state & retire pinned voice goal!
            adapter._pinned_voice_pcm = orig_pcm
            agent._checkpoint_paused = True
            agent._pending_ask_options = ["继续"]
            spoken_text[0] = "停"
            for _ in range(12):
                now[0] += 0.02
                agent.feed_audio_packet(VOICE, round(now[0] * 50), now[0])
                await asyncio.sleep(0)
            agent.flush_audio()
            await agent.duplex.events.join()
            assert agent._checkpoint_paused is False
            assert agent._pending_ask_options == []
            assert adapter._pinned_voice_pcm == b""
        finally:
            await agent.close()

    asyncio.run(run())


def test_push_live_audio_chunks_large_bursts_to_avoid_4400_frame_overflow(monkeypatch):
    """Buffered voice bursts (e.g. post-speaker-lock drain or queued 5s turns) must chunk <= 6,400B per WS frame."""
    from freefall.skydive.audio import CHUNK_BYTES

    async def run():
        peer = _Peer([_Turn("done ok")])
        monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[peer]))
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        await adapter.open("sys")
        try:
            # 5 seconds of 16 kHz PCM16 (160,000 bytes -> ~213 KB base64 if unchunked!).
            burst = (VOICE[:640]) * 250
            assert len(burst) == 160_000
            assert await adapter.push_live_audio(burst) is True
            appends = [e for e in peer.sent if e.get("type") == "input_audio_buffer.append"]
            assert len(appends) == 25  # 160,000 / 6,400
            decoded = [base64.b64decode(e["audio"]) for e in appends]
            assert all(len(part) <= CHUNK_BYTES * 10 for part in decoded)
            assert b"".join(decoded) == burst
            assert bytes(adapter._prestreamed) == burst
        finally:
            await adapter.close()

    asyncio.run(run())


def test_push_live_audio_stops_cleanly_on_detach_and_socket_swap(monkeypatch):
    """Mid-burst detach or socket replacement must return False with zero _prestreamed pollution or leakage."""

    class HookPeer(_Peer):
        def __init__(self, on_first_append):
            super().__init__([_Turn("done ok")])
            self._on_first_append = on_first_append
            self._fired = False

        async def send(self, raw):
            await super().send(raw)
            if self.sent[-1].get("type") == "input_audio_buffer.append" and not self._fired:
                self._fired = True
                await self._on_first_append()

    async def run():
        burst = (VOICE[:640]) * 250  # 160,000 B

        # Case 1: detach_socket() mid-burst -> returns False, no AttributeError, _prestreamed stays empty
        adapter1 = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        ws1 = HookPeer(lambda: _async_call(lambda: adapter1.detach_socket(abort=True, preserve_goal=False)))
        monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[ws1]))
        await adapter1.open("sys")
        try:
            assert await adapter1.push_live_audio(burst) is False
            assert adapter1._ws is None
            assert bytes(adapter1._prestreamed) == b""
        finally:
            await adapter1.close()

        # Case 2: socket replaced mid-burst -> returns False, zero old chunks leaked onto ws2
        adapter2 = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        ws_b = _Peer([_Turn("done ok")])

        async def swap():
            await adapter2.retire_socket(abort=True)
            await adapter2.open("sys")

        ws_a = HookPeer(swap)
        monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[ws_a, ws_b]))
        await adapter2.open("sys")
        try:
            assert await adapter2.push_live_audio(burst) is False
            assert sum(e.get("type") == "input_audio_buffer.append" for e in ws_a.sent) == 1
            assert sum(e.get("type") == "input_audio_buffer.append" for e in ws_b.sent) == 0
            assert bytes(adapter2._prestreamed) == b""
        finally:
            await adapter2.close()

    async def _async_call(fn):
        fn()

    asyncio.run(run())


def test_completed_short_command_not_cancelled_by_short_noise_during_final_verify(monkeypatch):
    """A 100ms noise opening while a 600ms completed short command is in final speaker verify must not kill it."""
    import threading
    from test_fastbrain_full_duplex_e2e import OWNER, SILENCE, live, make_lock, until, uploaded

    async def run():
        peer = _Peer([_Turn("done ok")])
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()

        def extract(_samples):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(3)
            return OWNER

        lock = make_lock(extract)
        async with live(monkeypatch, [peer], lock) as (agent, _client, mic, _dial):
            # 600ms owner short command + 600ms silence -> EOU COMMITTED -> final=True verifying
            await mic.feed(30)
            for _ in range(30):
                mic.now += 0.02
                agent.feed_audio_packet(SILENCE, round(mic.now * 50), mic.now)
                await asyncio.sleep(0)
            await asyncio.wait_for(entered.wait(), 2)
            first = agent.duplex.finishing or agent.duplex.current
            assert first is not None and lock.state.status == "verifying"

            # 100ms short noise opens a new gate while final verify is in-flight
            for _ in range(5):
                mic.now += 0.02
                agent.feed_audio_packet(VOICE, round(mic.now * 50), mic.now)
                await asyncio.sleep(0)

            # First command's inference finishes -> must NOT be cancelled by the 100ms noise
            assert lock.state.status == "verifying" and first.permit is None
            release.set()
            # The five noise packets arrived during verification. Drain that
            # handoff before advancing the simulated mic by another 600 ms.
            await agent.duplex.events.join()
            assert first.permit is not None
            await mic.feed(30, SILENCE)
            await until(lambda: agent.turn and agent.turn.done())
            await agent.duplex.events.join()

            assert first.permit is not None
            assert len(uploaded(peer)) >= 38400
            assert sum(e.get("type") == "input_audio_buffer.commit" for e in peer.sent) == 1
            assert lock.state.reason == "too_short"

    asyncio.run(run())
