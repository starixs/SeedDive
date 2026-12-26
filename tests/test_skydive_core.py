"""Offline unit and regression tests for the independent Skydive mode."""

from __future__ import annotations

import asyncio
import io
import math
import struct
import time
import wave
from contextlib import closing
from typing import AsyncIterator

import pytest
from PIL import Image, ImageDraw

from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.skydive.audio import CHUNK_BYTES, EnergyVAD, SpeechOnsetGate, is_filler_transcript, pcm16_to_wav
from freefall.skydive.context import ColdMemoryStore, CompactionPolicy, ContextManager, TurnRecord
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
    assert parse_dsl_line(
        '<seed:tool_call><function name="click"><parameter name="point"><point>252 383</point></parameter></function></seed:tool_call>'
    ).args == {"x": 252, "y": 383}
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

    # Aspect-ratio optimization eliminates greedy single-side squashing
    for sw, sh, budget, max_distort in [
        (1280, 800, CRUISE_TOKEN_BUDGET, 0.015),
        (2048, 1280, INSPECT_TOKEN_BUDGET, 0.001),
        (1280, 720, CRUISE_TOKEN_BUDGET, 0.016),
        (1000, 1000, CRUISE_TOKEN_BUDGET, 0.001),
    ]:
        dw, dh, tiles = compute_tile_dimensions(sw, sh, budget)
        assert dw % 32 == 0 and dh % 32 == 0 and tiles <= budget
        assert abs((dw / dh) / (sw / sh) - 1.0) <= max_distort

    # cursor_norm does not paint a circle over model screenshot pixels
    solid = _solid_jpeg((240, 240, 240), (640, 400))
    scaled_with_cursor = scale_frame(solid, frame_ts=1.0, seq=1, cursor_norm=(500, 500))
    with Image.open(io.BytesIO(scaled_with_cursor.jpeg)) as im:
        r, g, b = im.getpixel((im.width // 2, im.height // 2))
        assert min(r, g, b) > 220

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


@pytest.mark.parametrize("reuse", [False, True])
def test_history_and_media_commit_together_even_after_rollback(tmp_path, reuse):
    import sqlite3

    path = tmp_path / "rollback.sqlite"
    frame = scale_frame(_solid_jpeg((230, 30, 150), (640, 400)), frame_ts=1.0, seq=1)
    wav = pcm16_to_wav(bytes(640))
    with closing(ColdMemoryStore(path, reuse_frames=reuse, encryption_key=bytes(32))) as store:
        store.db.execute(
            "CREATE TEMP TRIGGER reject_turn BEFORE INSERT ON history_items "
            "BEGIN SELECT RAISE(ABORT, 'simulated failure'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="simulated failure"):
            store.archive_turn(TurnRecord(1, 1.0, "first", frame=frame, audio_wav=wav))
        assert store.db.execute("SELECT count(*) FROM history_blobs").fetchone() == (0,)
        assert not store.db.in_transaction
        store.db.execute("DROP TRIGGER reject_turn")
        store.archive_turn(TurnRecord(2, 2.0, "second", frame=frame, audio_wav=wav))
    with closing(ColdMemoryStore(path, encryption_key=bytes(32))) as reopened:
        assert reopened.load_step_frame(1) is None
        assert reopened.load_step_frame(2).jpeg == frame.jpeg
        assert reopened.get_blob("audio:2")["data"] == wav
        assert reopened.db.execute("SELECT count(*) FROM history_blobs").fetchone() == (2,)


def test_persistent_contexts_isolate_recall_and_compaction(tmp_path):
    path = tmp_path / "memory.sqlite"
    policy = CompactionPolicy(max_hot_images=1, max_turns_before_compact=2)

    def archive(ctx, label, color):
        frame = scale_frame(_solid_jpeg(color, (640, 400)), frame_ts=1.0, seq=1)
        ctx.set_task(label, f"{label}-task")
        ctx.add_note(f"{label}-note")
        first = ctx.start_turn(user_text="first", frame=frame)
        assert first.step_id == 1
        ctx.finish_turn(first, f"note {label}-action")
        ctx.finish_turn(ctx.start_turn(user_text="second", frame=None), "wait 100")
        ctx.start_turn(user_text="third", frame=None)
        assert ctx.compactions == 1
        return frame.jpeg

    with closing(ColdMemoryStore(path)) as store_a:
        a = ContextManager(store=store_a, policy=policy)
        red = archive(a, "alpha", (255, 0, 0))
        with closing(ColdMemoryStore(path)) as store_b:
            b = ContextManager(store=store_b, policy=policy)
            assert b.recall_frame(1) is None
            blue = archive(b, "bravo", (0, 0, 255))
            header = b.build_messages()[1]["content"][0]["text"]
            assert "alpha" not in header
            assert all(token in header for token in ("bravo-task", "bravo-note", "bravo-action"))
            assert "alpha" not in b.live_snapshot()
            assert "bravo-note" in b.live_snapshot()
            assert b.recall_frame(1).jpeg == blue
        recalled = a.recall_frame(1)
        assert recalled.seq == 1 and recalled.jpeg == red


def test_persistent_context_keeps_legacy_store_records_readable(tmp_path):
    path = tmp_path / "memory.sqlite"
    frame = scale_frame(_solid_jpeg((0, 255, 0)), frame_ts=1.0, seq=1)
    with closing(ColdMemoryStore(path)) as store:
        store.archive_turn(TurnRecord(step_id=1, ts=1.0, user_text="legacy", frame=frame))
        store.write_file("vfs/notes.md", "legacy note")
        store.upsert_task("t1", "legacy task")
    with closing(ColdMemoryStore(path)) as store:
        ctx = ContextManager(store=store)
        assert ctx.recall_frame(1) is None
        ctx.set_task("t1", "new task")
        ctx.add_note("new note")
        ctx.finish_turn(ctx.start_turn(user_text="new", frame=None), "wait 100")
        assert store.load_step_frame(1).jpeg == frame.jpeg
        assert store.read_file("vfs/notes.md") == "legacy note"
        assert any(t["task_id"] == "t1" and t["title"] == "legacy task" for t in store.list_tasks())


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
    chunk_tone = struct.pack(
        f"<{CHUNK_BYTES // 2}h", *[int(4500 * math.sin(2 * math.pi * 440 * i / sr)) for i in range(CHUNK_BYTES // 2)]
    )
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
        rt = SkydiveRuntime(
            _FakeAdapter(["type 正在输入一段长文本\n", "done 已暂停\n"], delay_s=0.002),
            env,
            enable_roi_guard=False,
            settle_delay_s=0,
        )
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

    async def stream_turn(
        self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None
    ) -> AsyncIterator[str]:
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


@pytest.mark.parametrize("takeover", [False, True])
def test_wait_uses_only_motion_that_settles_on_a_new_screen(takeover):
    async def run():
        env = _FakeEnv()
        runtime = SkydiveRuntime(_FakeAdapter([]), env)
        loop = SkydiveEventLoop(runtime)
        source = await env.capture_frame()
        new = _solid_jpeg((30, 30, 30), (640, 400))
        task = asyncio.create_task(runtime._execute_command(ActionCommand("wait", {"ms": 5000}), source))
        async with asyncio.timeout(1):
            while not runtime.diff_detector.waiting_for_change:
                await asyncio.sleep(0)
            now = time.monotonic()
            for offset, image in (
                (0, source.jpeg),
                (0.1, new),
                (0.2, source.jpeg),
                (0.4, source.jpeg),
                (0.5, new),
                (0.6, new),
            ):
                assert not loop.feed_screen_frame(image, ts=now + offset)
            if takeover:
                loop.notify_physical_takeover(ts=now + 0.65)
                assert not loop.feed_screen_frame(new, ts=now + 0.7)
                receipt, control = await task
                assert not receipt.ok and control == "cancelled" and not env.executed
                assert not loop.screen_wake_count and not runtime.diff_detector.waiting_for_change
                return
            assert loop.feed_screen_frame(new, ts=now + 0.7)
            assert not loop.feed_screen_frame(new, ts=now + 0.8)
            receipt, control = await task
        assert receipt.ok and control == "continue" and "screen_settled" in receipt.detail
        assert receipt.effective_wait_ms < 1000 and env.executed == [("wait", None, None)]
        assert loop.queue.empty() and loop.screen_wake_count == 1
        assert not runtime.diff_detector.waiting_for_change
        assert not loop.feed_screen_frame(new, ts=now + 1.0)

    asyncio.run(run())


@pytest.mark.parametrize("step,found", [(1, True), (999, False)])
def test_runtime_history_receipt_matches_qwen_wire(step, found):
    import json

    from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter

    class Socket:
        def __init__(self):
            self.events = []
            self.batches = []
            self.replies = iter(["inspect", f"load_history {step}", "done ok"])
            self.incoming = []

        async def send(self, raw):
            event = json.loads(raw)
            self.events.append(event)
            if event["type"] == "response.create":
                self.batches.append(self.events)
                self.events = []
                self.incoming.extend(
                    [
                        json.dumps({"type": "response.text.delta", "delta": next(self.replies) + "\n"}),
                        '{"type":"response.done"}',
                    ]
                )

        async def recv(self):
            return self.incoming.pop(0)

        async def close(self):
            pass

    async def run():
        adapter = QwenRealtimeAdapter("offline")
        socket = adapter._ws = Socket()
        env = _FakeEnv()
        runtime = SkydiveRuntime(adapter, env, settle_delay_s=0)
        try:
            result = await runtime.run_episode(user_text="observe")
            (receipt,) = result.steps[1].receipts
            assert receipt.ok is found
            assert len(socket.batches) == 3
            first = next(e["image"] for e in socket.batches[0] if e["type"] == "input_image_buffer.append")
            images = [e["image"] for e in socket.batches[2] if e["type"] == "input_image_buffer.append"]
            assert len(images) == 1 + int(found)
            if found:
                assert images[0] == first
            else:
                assert receipt.status == "history_unavailable"
            assert not env.executed
        finally:
            await adapter.close()
            runtime.context.store.close()

    asyncio.run(run())


@pytest.mark.parametrize("provider", ["qwen", "doubao"])
def test_expired_turn_does_not_accept_a_buffered_action(provider):
    from freefall.skydive.adapters.doubao_realtime import DoubaoSeedRealtimeAdapter
    from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter

    class Socket:
        async def send(self, raw):
            pass

        async def recv(self):
            if provider == "doubao":
                return '{"type":"response.function_call_arguments.done","items":[{"arguments":{"dsl":"click 9 9"}}]}'
            return next(self.pending)

        async def close(self):
            pass

    async def run():
        adapter_cls = QwenRealtimeAdapter if provider == "qwen" else DoubaoSeedRealtimeAdapter
        adapter = adapter_cls("offline", timeout_s=0)
        socket = adapter._ws = Socket()
        socket.pending = iter(
            [
                '{"type":"response.text.delta","delta":"click 9 9"}',
                '{"type":"response.done"}',
            ]
        )
        env = _FakeEnv()
        runtime = SkydiveRuntime(adapter, env, settle_delay_s=0, max_steps=1)
        try:
            result = await runtime.run_episode(audio_pcm=bytes(CHUNK_BYTES))
            assert not env.executed
            assert result.final_status == "error"
            assert adapter.last_telemetry.error.endswith("_timeout")
            assert adapter._ws is None
        finally:
            await adapter.close()
            runtime.context.store.close()

    asyncio.run(run())


@pytest.mark.parametrize("provider", ["qwen", "doubao"])
def test_receipt_latency_is_not_a_model_timeout(monkeypatch, provider):
    from types import SimpleNamespace

    from freefall.skydive.adapters import doubao_realtime, qwen_realtime

    class Socket:
        async def send(self, raw):
            pass

        async def recv(self):
            return next(self.pending)

        async def close(self):
            pass

    async def run():
        now = 0
        module = qwen_realtime if provider == "qwen" else doubao_realtime
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now))
        if provider == "qwen":
            adapter = module.QwenRealtimeAdapter("offline", timeout_s=1)
            delta = "response.text.delta"
        else:
            adapter = module.DoubaoSeedRealtimeAdapter("offline", timeout_s=1, use_tool_channel=False)
            delta = "response.output_text.delta"
        socket = adapter._ws = Socket()
        socket.pending = iter(
            [
                '{"type":"' + delta + '","delta":"click 9 9"}',
                '{"type":"response.done"}',
            ]
        )
        context = ContextManager()
        try:
            stream = adapter.stream_turn(context=context, frame=None, user_text="", audio_pcm=bytes(CHUNK_BYTES))
            assert await anext(stream) == "click 9 9"
            now += 2  # caller is waiting for a client receipt
            assert await anext(stream, None) is None
            assert not adapter.last_telemetry.error
        finally:
            await adapter.close()
            context.store.close()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["session.created", "session.updated", "transcription"])
def test_asr_rejected_stage_stops_uplink_without_echoing_payload(monkeypatch, failure):
    import json
    from contextlib import asynccontextmanager

    from freefall.skydive import audio

    stages = ["session.created", "session.updated", "transcription"]
    sent = []

    class Socket:
        async def send(self, raw):
            sent.append(json.loads(raw)["type"])

        async def recv(self):
            stage = stages.pop(0)
            if stage == failure:
                return '{"type":"error","error":{"message":"synthetic-detail"}}'
            if stage == "transcription":
                return '{"type":"conversation.item.input_audio_transcription.completed"}'
            return json.dumps({"type": stage})

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield Socket()

    monkeypatch.setattr(audio, "ws_connect", connect)
    with pytest.raises(RuntimeError, match=failure) as error:
        asyncio.run(audio.QwenRealtimeASR("offline").transcribe_stream(bytes(CHUNK_BYTES)))
    assert "synthetic-detail" not in str(error.value)
    assert ("session.update" in sent) == (failure != "session.created")
    assert ("input_audio_buffer.append" in sent) == (failure == "transcription")
    assert ("input_audio_buffer.commit" in sent) == (failure == "transcription")


def test_doubao_handshake_cancel_releases_the_partial_session(monkeypatch):
    from freefall.skydive.adapters import doubao_realtime

    async def run():
        pending = asyncio.Event()

        class Socket:
            closed = False

            async def send(self, raw):
                pass

            async def recv(self):
                pending.set()
                await asyncio.Future()

            async def close(self):
                self.closed = True

        socket = Socket()

        async def connect(*args, **kwargs):
            return socket

        monkeypatch.setattr(doubao_realtime, "ws_connect", connect)
        adapter = doubao_realtime.DoubaoSeedRealtimeAdapter("offline")
        async with asyncio.timeout(2):
            task = asyncio.create_task(adapter.open("test"))
            await pending.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert socket.closed
        assert adapter._ws is None

    asyncio.run(run())


@pytest.mark.parametrize("stage", ["open", "recv", "wait", "capture", "receipt"])
def test_takeover_wakes_model_and_timer_but_keeps_an_inflight_receipt(stage):
    async def run():
        pending = asyncio.Event()
        received = asyncio.Event()
        release = asyncio.Event()

        class Adapter(_FakeAdapter):
            async def open(self, prompt):
                if stage == "open":
                    pending.set()
                    await asyncio.Future()

            async def stream_turn(self, **kwargs):
                if stage == "recv":
                    yield "type part"
                    pending.set()
                    await asyncio.Future()
                yield "wait 8000\n" if stage == "wait" else "click 123 456\n"
                yield "click 111 222\n"

        class Env(_FakeEnv):
            def on_stream_event(self, ev):
                super().on_stream_event(ev)
                if stage == "wait" and ev.kind == "ready":
                    pending.set()

            async def capture_frame(self, **kwargs):
                frame = await super().capture_frame(**kwargs)
                if stage == "capture" and self.seq == 2:
                    pending.set()
                    await release.wait()
                return frame

            async def execute(self, cmd, **kwargs):
                if stage == "receipt":
                    pending.set()
                    await release.wait()
                    received.set()
                return await super().execute(cmd, **kwargs)

        env = Env()
        runtime = SkydiveRuntime(Adapter([]), env, settle_delay_s=0)
        try:
            async with asyncio.timeout(1):
                task = asyncio.create_task(runtime.run_episode(user_text="test"))
                await pending.wait()
                runtime.trigger_nack()
                release.set()
                result = await task
            assert result.final_status == "cancelled"
            if stage == "receipt":
                assert received.is_set()
                assert [cmd[0] for cmd in env.executed] == ["click"]
                assert [r.status for r in result.steps[0].receipts] == ["ok"]
            else:
                assert not env.executed
            if stage == "recv":
                assert any(e.kind == "cancelled" and e.reason == "nack" for e in env.stream_events)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            runtime.context.store.close()

    asyncio.run(run())


def test_cancelling_episode_owner_is_not_swallowed_as_takeover():
    async def run():
        pending = asyncio.Event()

        class Adapter(_FakeAdapter):
            async def stream_turn(self, **kwargs):
                pending.set()
                await asyncio.Future()
                yield "done unexpected"

        runtime = SkydiveRuntime(Adapter([]), _FakeEnv())
        try:
            async with asyncio.timeout(1):
                task = asyncio.create_task(runtime.run_episode(user_text="start"))
                await pending.wait()
                runtime.trigger_voice_barge_in()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
        finally:
            runtime.context.store.close()

    asyncio.run(run())


@pytest.mark.parametrize("queued", [False, True])
def test_takeover_drops_partial_and_queued_speech_but_accepts_new_audio(queued):
    async def run():
        adapter = _FakeAdapter(["done fresh\n"])
        runtime = SkydiveRuntime(adapter, _FakeEnv(), settle_delay_s=0)
        loop = SkydiveEventLoop(runtime)
        for _ in range(8):
            loop.feed_audio_chunk(struct.pack("<h", 1500) * (CHUNK_BYTES // 2))
        if queued:
            assert loop.flush_audio()
        loop.notify_physical_takeover()
        assert not loop.flush_audio()
        for _ in range(8):
            loop.feed_audio_chunk(struct.pack("<h", 2500) * (CHUNK_BYTES // 2))
        assert loop.flush_audio()
        loop.request_shutdown()
        episodes = await loop.run_until_shutdown()
        assert [result.final_text for result in episodes] == ["fresh"]

    asyncio.run(run())


def test_runtime_drains_terminal_tail_before_next_voice_turn():
    import json

    from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter

    class Socket:
        def __init__(self):
            self.incoming = []
            self.replies = iter(["done first\n", "done second\n"])

        async def send(self, raw):
            if json.loads(raw)["type"] == "response.create":
                for text in (next(self.replies), "click 100 200\n"):
                    self.incoming.append(json.dumps({"type": "response.text.delta", "delta": text}))
                self.incoming.append('{"type":"response.done","response":{"usage":{"output_tokens":7}}}')

        async def recv(self):
            return self.incoming.pop(0)

        async def close(self):
            pass

    async def run():
        adapter = QwenRealtimeAdapter("offline")
        socket = adapter._ws = Socket()
        env = _FakeEnv()
        runtime = SkydiveRuntime(adapter, env, settle_delay_s=0, max_steps=1)
        try:
            results = [await runtime.run_episode(audio_pcm=bytes(CHUNK_BYTES)) for _ in range(2)]
            assert not env.executed
            assert [r.final_text for r in results] == ["first", "second"]
            assert [r.total_output_tokens for r in results] == [7, 7]
            assert not socket.incoming
        finally:
            await adapter.close()
            runtime.context.store.close()

    asyncio.run(run())


def test_runtime_does_not_post_truncated_action_on_incomplete_response():
    from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter

    class Socket:
        def __init__(self):
            self.events = iter(
                [
                    '{"type":"response.text.delta","delta":"click 500 500"}',
                    '{"type":"response.done","response":{"status":"incomplete"}}',
                ]
            )

        async def send(self, raw):
            pass

        async def recv(self):
            return next(self.events)

        async def close(self):
            pass

    async def run():
        adapter = QwenRealtimeAdapter("offline")
        adapter._ws = Socket()
        env = _FakeEnv()
        runtime = SkydiveRuntime(adapter, env, settle_delay_s=0, max_steps=1)
        try:
            result = await runtime.run_episode(audio_pcm=bytes(CHUNK_BYTES))
            assert not env.executed and result.final_status == "error"
            assert adapter._ws is None
        finally:
            await adapter.close()
            runtime.context.store.close()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["error", "effect_unknown"])
def test_runtime_stops_failed_action_tail_and_preserves_completed_work(failure):
    class Env(_FakeEnv):
        async def execute(self, cmd, **kwargs):
            receipt = await super().execute(cmd, **kwargs)
            if cmd.verb == "type":
                return ExecReceipt(ok=False, status=failure, detail="no_input_focused")
            return receipt

    async def run():
        env = Env()
        replies = ["click 100 200\ntype draft\nkey Enter\ndone saved\n", "ask check focus\n"]
        runtime = SkydiveRuntime(_FakeAdapter(replies), env, settle_delay_s=0, enable_roi_guard=False)
        result = await runtime.run_episode(user_text="save a draft")
        assert [cmd[0] for cmd in env.executed] == ["click", "type"]
        assert [r.status for r in result.steps[0].receipts] == ["ok", failure]
        assert result.final_status == "error" and result.final_text == failure

    asyncio.run(run())


@pytest.mark.parametrize("command", ["wait 0", "inspect", "load_history 99"])
def test_runtime_replans_before_accepting_more_input(command):
    async def run():
        env = _FakeEnv()
        adapter = _FakeAdapter([f"{command}\nclick 500 500\ndone premature\n", "done checked\n"])
        rt = SkydiveRuntime(adapter, env, enable_roi_guard=False, settle_delay_s=0)
        result = await rt.run_episode(user_text="wait until ready")
        assert env.executed == ([("wait", None, None)] if command == "wait 0" else [])
        assert [step.frame_seq for step in result.steps] == [1, 2]
        assert result.final_status == "done" and result.final_text == "checked"
        assert len(result.steps[0].commands) == 1
        assert env.tiers[-1] == ("inspect" if command == "inspect" else "cruise")

    asyncio.run(run())


@pytest.mark.parametrize(
    "action",
    [
        "click 500 500",
        "double_click 500 500",
        "right_click 500 500",
        "drag 100 200 500 600",
        "scroll 500 500 0 -300",
        "open Notes",
        "type draft",
        "key Enter",
    ],
)
def test_runtime_defers_done_until_ui_action_has_new_frame(action):
    async def run():
        env = _FakeEnv()
        adapter = _FakeAdapter([f"{action}\ndone premature\n", "done checked\n"])
        rt = SkydiveRuntime(adapter, env, enable_roi_guard=False, settle_delay_s=0)
        result = await rt.run_episode(user_text="perform the action")

        verb = action.split()[0]
        point = (500, 500) if verb in ("click", "double_click", "right_click") else (None, None)
        assert env.executed == [(verb, *point)]
        assert [step.frame_seq for step in result.steps] == [1, 2]
        assert result.steps[0].receipts[-1].status == "deferred_new_frame"
        assert result.final_status == "done" and result.final_text == "checked"

    asyncio.run(run())


def test_runtime_inspect_elapsed_credit_roi_guard_and_nack():
    async def _run():
        # 1. inspect -> 2048 frame -> click -> deferred done -> fresh frame -> done
        env = _FakeEnv()
        rt = SkydiveRuntime(
            _FakeAdapter(["inspect\n", "click 500 500\ndone premature\n", "done clicked\n"]),
            env,
            enable_roi_guard=False,
            settle_delay_s=0,
        )
        res = await rt.run_episode(user_text="click center")
        assert res.final_status == "done" and res.final_text == "clicked"
        assert env.tiers == ["cruise", "inspect", "cruise"]
        assert env.executed == [("click", 500, 500)]

        # 2. ROI mutation guard aborts click when screen mutates during RTT
        env2 = _FakeEnv()
        env2.mutate_on_second_capture = True
        rt2 = SkydiveRuntime(
            _FakeAdapter(["click 500 500\nkey Enter\ndone sent\n", "done stopped\n"]),
            env2,
            enable_roi_guard=True,
            settle_delay_s=0,
        )
        res2 = await rt2.run_episode(user_text="click center")
        assert res2.steps[0].receipts[0].status == "skipped_roi_mutated"
        assert env2.executed == []
        assert res2.final_text == "stopped"

        # 3. NACK cancels mid-stream typing deterministically on first delta event
        env3 = _FakeEnv()
        rt3 = SkydiveRuntime(
            _FakeAdapter(["type hello world\n"], delay_s=0.001), env3, enable_roi_guard=False, settle_delay_s=0
        )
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


def test_flywheel_repeated_benchmark_isolates_each_recording(tmp_path):
    import json
    from freefall.skydive.flywheel import FlywheelRecorder

    async def record():
        for i in range(2):
            fw = FlywheelRecorder(tmp_path, episode_id="same-task")
            fw.start()
            fw.record_frame(1, 1.0, _solid_jpeg((i, 40, 100)))
            if not i:
                fw.record_audio(1.0, bytes(640))
            fw.record_event("receipt", {"attempt": i})
            manifest = await fw.close()
            rows = [json.loads(row) for row in fw.trajectory_path.read_text().splitlines()]
            assert len(rows) == manifest["events"]
            assert manifest["has_audio_wav"] == (i == 0)
            assert rows[-1]["payload"]["attempt"] == i
            assert fw.dir == tmp_path / manifest["episode_id"]
        assert len(list(tmp_path.glob("*/manifest.json"))) == 2

    asyncio.run(record())


def test_flywheel_failed_frame_cannot_publish_success_manifest(tmp_path):
    from freefall.skydive.flywheel import FlywheelRecorder

    async def record():
        fw = FlywheelRecorder(tmp_path)
        fw.frames_dir.rmdir()  # Simulate loss of the output directory during recording.
        fw.start()
        fw.record_frame(1, 1.0, _solid_jpeg((123, 0, 0)))
        with pytest.raises(OSError):
            await fw.close()
        assert not fw.manifest_path.exists()

    asyncio.run(record())


def test_flywheel_streams_audio_to_disk_before_close(tmp_path):
    import wave
    from freefall.skydive.flywheel import FlywheelRecorder

    async def record():
        recorder = FlywheelRecorder(tmp_path)
        recorder.start()
        pcm = bytes(range(256)) * 100
        for n in range(8):
            recorder.record_audio(n * 0.02, pcm)
        try:
            async with asyncio.timeout(2):
                while not recorder.audio_path.exists() or recorder.audio_path.stat().st_size < len(pcm):
                    await asyncio.sleep(0.01)
        finally:
            await recorder.close()
        with wave.open(str(recorder.audio_path)) as f:
            assert f.readframes(f.getnframes()) == pcm * 8

    asyncio.run(record())


@pytest.mark.parametrize(
    "command",
    ["grounding", "eval", "chrome-eval --html fixture.html", "advanced-eval", "play-2048", "osworld-bench"],
)
def test_online_eval_requires_consent_before_loading_keys(command, monkeypatch, capsys):
    from freefall.skydive import __main__ as cli

    monkeypatch.setattr(cli, "load_env_file", lambda _: pytest.fail("requested credentials"))
    with pytest.raises(SystemExit) as exc:
        cli.main(command.split())
    assert exc.value.code == 2
    assert "--allow-paid" in capsys.readouterr().err
    assert cli.build_parser().parse_args([*command.split(), "--allow-paid"]).allow_paid


def test_winlab_requires_explicit_mode_before_host_lookup(monkeypatch):
    import runpy
    import sys
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "scripts" / "run_skydive_winlab.py"
    main = runpy.run_path(str(script))["main"]
    monkeypatch.setitem(main.__globals__, "_load_host_cfg", lambda _: pytest.fail("looked up host"))
    monkeypatch.setattr(sys, "argv", [str(script)])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
