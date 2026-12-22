"""Offline unit and regression tests for the independent Skydive mode."""

from __future__ import annotations

import asyncio
import io
import math
import struct
import time
import wave
from typing import AsyncIterator

import pytest
from PIL import Image, ImageDraw

from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.skydive.audio import CHUNK_BYTES, EnergyVAD, SpeechOnsetGate, is_filler_transcript, pcm16_to_wav
from freefall.skydive.context import ColdMemoryStore, CompactionPolicy, ContextManager
from freefall.skydive.dsl import ActionCommand, DSLStreamParser, parse_dsl_line, parse_dsl_text
from freefall.skydive.runtime import ExecReceipt, SkydiveEventLoop, SkydiveRuntime
from freefall.skydive.vision import (
    CRUISE_TOKEN_BUDGET,
    INSPECT_TOKEN_BUDGET,
    ClickCalibration,
    ScaledFrame,
    TileDiffDetector,
    check_roi_mutation,
    compute_tile_dimensions,
    logical_to_norm,
    norm_to_logical,
    scale_frame,
)


def _solid_jpeg(color: tuple[int, int, int], size: tuple[int, int] = (1280, 800)) -> bytes:
    im = Image.new("RGB", size, color)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def test_dsl_parsing_variants_and_deepseek_point():
    assert parse_dsl_line("click 520,310") == ActionCommand("click", {"x": 520, "y": 310}, raw="click 520,310")
    assert parse_dsl_line("click 752 500 on 0-1000 grid.").args == {"x": 752, "y": 500}
    assert parse_dsl_line("1. double_click 120 880").verb == "double_click"
    assert parse_dsl_line("<｜｜point｜｜>[[500,500]]<｜｜/point｜｜>").args == {"x": 500, "y": 500}
    assert parse_dsl_line("点击 250 382") == ActionCommand("click", {"x": 250, "y": 382}, raw="点击 250 382")
    assert parse_dsl_line('<seed:tool_call><function name="click"><parameter name="point"><point>252 383</point></parameter></function></seed:tool_call>').args == {"x": 252, "y": 383}
    assert parse_dsl_line('<click x="252" y="654" />').args == {"x": 252, "y": 654}
    assert parse_dsl_line("type 湖心厅").args == {"text": "湖心厅"}
    assert parse_dsl_line("key cmd+w").args == {"combo": "cmd+w"}
    assert parse_dsl_line("inspect").verb == "inspect"
    assert parse_dsl_line("load_history 3").args == {"step_id": 3}
    assert parse_dsl_line("draw_box 100 200 300 40 按钮").args == {
        "x": 100,
        "y": 200,
        "w": 300,
        "h": 40,
        "label": "按钮",
    }
    # Corner-format fallback observed on doubao-seed-2-1-lite: (x1, y1, x2, y2) where x1+x2 > 1000
    assert parse_dsl_line("draw_box 584 195 681 280 真正的PDF").args == {
        "x": 584,
        "y": 195,
        "w": 97,
        "h": 85,
        "label": "真正的PDF",
    }
    cmds = parse_dsl_text("```text\n# comment\nmove 500,500\nclick 500 500\ndone ok\n```")
    assert [c.verb for c in cmds] == ["move", "click", "done"]


def test_dsl_stream_parser_begin_delta_ready_and_cancel():
    parser = DSLStreamParser()
    e1 = parser.feed("typ")
    assert e1 == []
    e2 = parser.feed("e 湖心")
    assert [e.kind for e in e2] == ["begin", "delta"]
    assert e2[0].verb == "type"
    assert e2[1].delta == "湖心"
    e3 = parser.feed("厅\n")
    assert [e.kind for e in e3] == ["delta", "ready"]
    assert e3[0].delta == "厅"
    assert e3[1].command == ActionCommand("type", {"text": "湖心厅"}, raw="type 湖心厅")

    # Partial line cancelled mid-flight on NACK
    e4 = parser.feed("draw_label 100 200 正在")
    assert any(e.kind == "begin" and e.verb == "draw_label" for e in e4)
    e5 = parser.cancel("nack")
    assert len(e5) == 1 and e5[0].kind == "cancelled" and e5[0].reason == "nack"


def test_vision_32x32_dual_tier_scaling_and_coordinates():
    cw, ch, ct = compute_tile_dimensions(3024, 1964, CRUISE_TOKEN_BUDGET)
    assert cw % 32 == 0 and ch % 32 == 0 and ct <= CRUISE_TOKEN_BUDGET
    iw, ih, it = compute_tile_dimensions(3024, 1964, INSPECT_TOKEN_BUDGET)
    assert iw % 32 == 0 and ih % 32 == 0 and it <= INSPECT_TOKEN_BUDGET
    assert it > ct

    # Full-screen aspect ratio preserved (zero crop)
    assert abs((cw / ch) - (3024 / 1964)) < 0.08
    assert abs((iw / ih) - (3024 / 1964)) < 0.05

    # Unified 0-1000 <-> logical points with negative left-monitor origin
    lx, ly = norm_to_logical(500, 500, 1512, 982, origin_x=-1512, origin_y=0)
    assert pytest.approx(lx) == -756.0
    assert pytest.approx(ly) == 491.0
    nx, ny = logical_to_norm(lx, ly, 1512, 982, origin_x=-1512, origin_y=0)
    assert (nx, ny) == (500, 500)


def test_vision_tile_diff_settle_and_roi_guard():
    f1 = _solid_jpeg((240, 240, 240), (640, 400))
    im2 = Image.new("RGB", (640, 400), (240, 240, 240))
    ImageDraw.Draw(im2).rectangle([280, 160, 360, 240], fill=(220, 20, 20))
    b2 = io.BytesIO()
    im2.save(b2, format="JPEG", quality=80)
    f2 = b2.getvalue()

    det = TileDiffDetector(settle_ms=150.0)
    det.mark_action_dispatched(0.0)
    changed, _, settled = det.feed(f1, 0.01)
    assert changed and not settled
    changed, _, settled = det.feed(f2, 0.05)
    assert changed and not settled
    changed, _, settled = det.feed(f2, 0.12)
    assert not changed and not settled
    changed, _, settled = det.feed(f2, 0.25)
    assert not changed and settled

    mutated_center, diff_center = check_roi_mutation(f1, f2, 500, 500)
    mutated_corner, diff_corner = check_roi_mutation(f1, f2, 50, 50)
    assert mutated_center and diff_center > 25.0
    assert not mutated_corner and diff_corner < 5.0


def test_click_calibration_bias_and_snap():
    cal = ClickCalibration(dx_norm=0, dy_norm=16, snap_radius_norm=25)
    controls = [(460, 480, 540, 520)]
    # Model hit y=484 -> +16 -> (500, 500) inside box
    x, y, snapped = cal.apply(500, 484, controls)
    assert (x, y) == (500, 500) and not snapped
    # Slightly outside box edge -> snaps to center
    x2, y2, snapped2 = cal.apply(555, 484, controls)
    assert (x2, y2) == (500, 500) and snapped2


def test_context_append_only_compaction_and_sqlite_lazy_recall():
    store = ColdMemoryStore(":memory:")
    ctx = ContextManager(
        policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=3),
        store=store,
    )
    ctx.set_task("t1", "fill draft")

    frames = []
    for i in range(1, 5):
        fr = scale_frame(_solid_jpeg((i * 50, 100, 150), (640, 400)), frame_ts=float(i), seq=i)
        frames.append(fr)
        rec = ctx.start_turn(user_text=f"step {i}", frame=fr)
        msgs = ctx.build_messages()
        assert msgs[0]["role"] == "system" and msgs[0]["content"] == ctx.system_prompt
        if i == 2:
            # Turn 1 prefix stays intact (Append-Only) before compaction.
            assert len(msgs) == 4  # system + u1 + a1 + u2
        ctx.finish_turn(rec, f"click {i * 100} 500", receipt="click->ok")

    assert ctx.compactions >= 1
    assert store.read_file("vfs/compacted.md") is not None
    # Lazy recall step 1 frame from SQLite cold blobs
    recalled = ctx.recall_frame(1)
    assert recalled is not None and recalled.tier == "recalled" and recalled.jpeg == frames[0].jpeg
    store.close()


def test_context_preserves_turn0_audio_and_asr_transcript_across_steps():
    ctx = ContextManager(policy=CompactionPolicy(max_hot_images=3, max_turns_before_compact=10))
    fr1 = scale_frame(_solid_jpeg((10, 20, 30), (1280, 800)), frame_ts=1.0, seq=1)
    fr2 = scale_frame(_solid_jpeg((40, 50, 60), (1280, 800)), frame_ts=2.0, seq=2)
    wav = pcm16_to_wav(b"\x01\x02" * 320)

    rec1 = ctx.start_turn(user_text="", frame=fr1, audio_wav=wav)
    assert "1088x704" not in rec1.user_text and "grid=0..1000" in rec1.user_text
    ctx.append_turn_user_text("User said: 打开日历文本文件")
    ctx.finish_turn(rec1, "click 360 490", receipt="click->ok")

    ctx.start_turn(user_text="", frame=fr2, audio_wav=None, receipt="click->ok")
    msgs = ctx.build_messages(include_audio=True)
    # Turn 0 stays byte-identical with its original audio_wav & appended ASR transcript
    turn0_parts = msgs[1]["content"]
    assert any(p["type"] == "audio_wav" and p["wav"] == wav for p in turn0_parts)
    assert any(p["type"] == "text" and "打开日历文本文件" in p["text"] for p in turn0_parts)
    assert "prev_receipt: click->ok" in ctx.latest_turn_text()


def test_audio_wav_wrap_and_energy_vad():
    sr = 16000
    silence = b"\x00" * (CHUNK_BYTES * 6)
    tone_samples = [int(4000 * math.sin(2 * math.pi * 440 * i / sr)) for i in range(sr // 2)]
    tone = struct.pack(f"<{len(tone_samples)}h", *tone_samples)
    tail_silence = b"\x00" * (CHUNK_BYTES * 20)
    stream = silence + tone + tail_silence

    vad = EnergyVAD(rms_threshold=300.0, silence_ms=200)
    utts = []
    for off in range(0, len(stream), CHUNK_BYTES):
        u = vad.feed(stream[off : off + CHUNK_BYTES])
        if u is not None:
            utts.append(u)
    assert len(utts) == 1
    wav = pcm16_to_wav(utts[0].pcm)
    with wave.open(io.BytesIO(wav), "rb") as wf:
        assert wf.getnchannels() == 1 and wf.getframerate() == 16000 and wf.getsampwidth() == 2

    # Regression: 360ms mid-sentence comma pause must NOT sever a Mandarin utterance under default 650ms VAD.
    comma_gap = b"\x00" * (CHUNK_BYTES * 18)  # 360ms
    end_gap = b"\x00" * (CHUNK_BYTES * 40)  # 800ms
    two_clause = silence + tone + comma_gap + tone + end_gap
    vad_default = EnergyVAD()
    clause_utts = []
    for off in range(0, len(two_clause), CHUNK_BYTES):
        u = vad_default.feed(two_clause[off : off + CHUNK_BYTES])
        if u is not None:
            clause_utts.append(u)
    assert len(clause_utts) == 1
    assert clause_utts[0].duration_ms > 1300.0


def test_speech_onset_anti_tap_and_event_driven_barge_in():
    sr = 16000
    chunk_tone = struct.pack(f"<{CHUNK_BYTES // 2}h", *[int(4500 * math.sin(2 * math.pi * 440 * i / sr)) for i in range(CHUNK_BYTES // 2)])
    chunk_quiet = b"\x00" * CHUNK_BYTES

    # 1. Anti-tap gate suppresses short 40ms keyboard tap during protected playback/execution
    gate = SpeechOnsetGate(rms_threshold=300.0, onset_chunks=5)
    for _ in range(2):
        onset, speaking = gate.feed(chunk_tone, protected=True)
        assert not onset and not speaking
    onset, speaking = gate.feed(chunk_quiet, protected=True)
    assert not onset and not speaking and gate.suppressed_packets >= 2

    # 2. Sustained 100ms (5x20ms) speech triggers immediate voice barge-in onset
    fired = False
    for _ in range(5):
        onset, speaking = gate.feed(chunk_tone, protected=True)
        if onset:
            fired = True
    assert fired and speaking
    assert is_filler_transcript("嗯，") and not is_filler_transcript("请停一下")

    # 3. Event-driven loop wakes on screen settle and cancels mid-stream on voice barge-in
    async def _run():
        env = _FakeEnv()
        rt = SkydiveRuntime(_FakeAdapter(["type 正在输入一段长文本\n", "done 已暂停\n"], delay_s=0.002), env, enable_roi_guard=False, settle_delay_s=0)
        loop = SkydiveEventLoop(rt)
        ep1, ep2 = await loop.run_with_injected_barge_in(
            initial_pcm=chunk_tone * 10,
            barge_in_pcm=chunk_tone * 10,
            barge_after_step=0,
        )
        assert ep1.final_status == "cancelled"
        assert any(e.kind == "cancelled" and e.reason == "voice_barge_in" for e in env.stream_events)
        assert ep2.final_status == "done" and loop.barge_in_count == 1

    asyncio.run(_run())


class _FakeAdapter(ModelSessionAdapter):
    arch = "fake"
    model = "fake-1"
    name = "fake:1"

    def __init__(self, replies: list[str], delay_s: float = 0.0) -> None:
        super().__init__()
        self._replies = list(replies)
        self._delay_s = delay_s

    async def stream_turn(self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None) -> AsyncIterator[str]:
        reply = self._replies.pop(0) if self._replies else "done fallback"
        self.last_telemetry = TurnTelemetry(model=self.model, arch=self.arch, audio_mode="text", raw_text=reply)
        for ch in reply:
            if cancel_event is not None and cancel_event.is_set():
                self.last_telemetry.cancelled = True
                return
            if self._delay_s:
                await asyncio.sleep(self._delay_s)
            yield ch


class _FakeEnv:
    def __init__(self) -> None:
        self.seq = 0
        self.tiers: list[str] = []
        self.executed: list[tuple[str, int | None, int | None]] = []
        self.stream_events = []
        self.frame_color = (240, 240, 240)
        self.mutate_on_second_capture = False

    async def capture_frame(self, *, tier: str = "cruise") -> ScaledFrame:
        self.seq += 1
        self.tiers.append(tier)
        col = (20, 20, 20) if (self.mutate_on_second_capture and self.seq >= 2) else self.frame_color
        return scale_frame(_solid_jpeg(col, (1280, 800)), frame_ts=time.monotonic(), seq=self.seq, tier=tier)

    def current_cursor_norm(self):
        return (500, 500)

    def visible_control_boxes_norm(self):
        return [(480, 480, 520, 520)]

    async def execute(self, cmd: ActionCommand, *, x_norm=None, y_norm=None) -> ExecReceipt:
        self.executed.append((cmd.verb, x_norm, y_norm))
        return ExecReceipt(ok=True, status="ok")

    def on_stream_event(self, event):
        self.stream_events.append(event)


def test_runtime_inspect_elapsed_credit_roi_guard_and_nack():
    async def _run():
        # 1. inspect -> escalates next capture to 2048 inspect tier -> click -> done
        env = _FakeEnv()
        rt = SkydiveRuntime(_FakeAdapter(["inspect\n", "click 500 500\ndone clicked\n"]), env, enable_roi_guard=False, settle_delay_s=0)
        res = await rt.run_episode(user_text="click center")
        assert res.final_status == "done"
        assert env.tiers == ["cruise", "inspect"]
        assert env.executed == [("click", 500, 500)]

        # 2. ROI mutation guard aborts click when screen mutates during RTT
        env2 = _FakeEnv()
        env2.mutate_on_second_capture = True
        rt2 = SkydiveRuntime(_FakeAdapter(["click 500 500\n", "done stopped\n"]), env2, enable_roi_guard=True, settle_delay_s=0)
        res2 = await rt2.run_episode(user_text="click center")
        assert res2.steps[0].receipts[0].status == "skipped_roi_mutated"
        assert env2.executed == []

        # 3. NACK cancels mid-stream typing deterministically on first delta event
        env3 = _FakeEnv()
        rt3 = SkydiveRuntime(_FakeAdapter(["type hello world\n"], delay_s=0.001), env3, enable_roi_guard=False, settle_delay_s=0)
        orig_on_event = env3.on_stream_event

        def _nack_on_delta(event):
            orig_on_event(event)
            if event.kind == "delta":
                rt3.trigger_nack()

        env3.on_stream_event = _nack_on_delta
        res3 = await rt3.run_episode(user_text="type something")
        assert res3.final_status == "cancelled"
        assert any(e.kind == "begin" and e.verb == "type" for e in env3.stream_events)
        assert any(e.kind == "cancelled" and e.reason == "nack" for e in env3.stream_events)
        assert env3.executed == []

        # 4. elapsed_credit deducts already-elapsed frame age from wait duration AND forwards wait to env
        env4 = _FakeEnv()
        old_frame = scale_frame(_solid_jpeg((240, 240, 240), (640, 400)), frame_ts=time.monotonic() - 0.45, seq=1)
        rt4 = SkydiveRuntime(_FakeAdapter([]), env4, enable_roi_guard=False, settle_delay_s=0)
        rcpt, ctl = await rt4._execute_command(ActionCommand("wait", {"ms": 500}), old_frame)
        assert rcpt.ok and ctl == "continue" and rcpt.effective_wait_ms < 120.0
        assert env4.executed == [("wait", None, None)]

    asyncio.run(_run())
