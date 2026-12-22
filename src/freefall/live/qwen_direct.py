"""StarDive Qwen-Direct Live mode (`qwen-direct:qwen3.8-omni-flash-realtime`).

Integrates the full Skydive architecture directly into StarDive's real `Session`
protocol (`freefall.server.session.Session`):
- P0: `load_history` lazy recall from 4-table encrypted local SQLite, `<1 ms`
  pre-click `check_roi_mutation` popup guard, strict dual-queue execution
  (`actions` serial vs `writes` async background queue), event-driven
  `screen_settled` / popup wake + `0.5-1 fps` active heartbeat.
- P1: `SpectralSileroVAD` (Silero ONNX when present, multi-feature spectral
  speech detector fallback), true live 20 ms audio pre-streaming over warm WS,
  full `begin`/`delta`/`ready`/`cancelled` streaming DSL execution (live
  progressive `type` & `draw_ink`/`draw_label` + immediate `clear` withdraw on
  interrupt), and full vector/text/ink primitives (`rect`, `circle`, `arrow`,
  `line`, `text`, `clear`).
- P2: Async synchronized `FlywheelRecorder` (video frames + WAV audio + JSONL
  trajectory for SFT/RL) and multi-display SEI cursor/origin/scale telemetry.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ..commands import Command, MUTATING, parse_line
from ..config import Config, split_spec
from ..providers.base import ProviderError
from ..skydive.adapters.base import ModelSessionAdapter
from ..skydive.adapters.qwen_realtime import QwenRealtimeAdapter
from ..skydive.audio import (
    CHUNK_BYTES,
    SpectralSileroVAD,
    SpeechOnsetGate,
    is_filler_transcript,
)
from ..skydive.context import ColdMemoryStore, CompactionPolicy, ContextManager
from ..skydive.dsl import ActionCommand, DSLStreamParser, StreamActionEvent
from ..skydive.flywheel import FlywheelRecorder
from ..skydive.vision import (
    CRUISE_TOKEN_BUDGET,
    INSPECT_TOKEN_BUDGET,
    ScaledFrame,
    TileDiffDetector,
    check_roi_mutation,
    logical_to_norm,
    scale_frame,
)
from ..types import Frame
from .base import resample_pcm16

DEFAULT_MODEL = "qwen3.8-omni-flash-realtime"

_KEY_NORM = {
    "arrowup": "up",
    "arrowdown": "down",
    "arrowleft": "left",
    "arrowright": "right",
    "return": "enter",
    "esc": "escape",
}
_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?")


def dsl_to_stardive_line(
    cmd: ActionCommand,
    width: int,
    height: int,
    *,
    origin_x: int = 0,
    origin_y: int = 0,
) -> str | None:
    """Translate a normalized 0-1000 Skydive DSL command into a StarDive line command."""
    v = cmd.verb

    def px(x_norm: int) -> int:
        return origin_x + max(0, min(max(0, width - 1), round(x_norm * width / 1000.0)))

    def py(y_norm: int) -> int:
        return origin_y + max(0, min(max(0, height - 1), round(y_norm * height / 1000.0)))

    if v == "click":
        return f"click {px(int(cmd.args['x']))} {py(int(cmd.args['y']))}"
    if v == "double_click":
        return f"double {px(int(cmd.args['x']))} {py(int(cmd.args['y']))}"
    if v == "right_click":
        return f"click {px(int(cmd.args['x']))} {py(int(cmd.args['y']))} right"
    if v == "move":
        return f"move {px(int(cmd.args['x']))} {py(int(cmd.args['y']))}"
    if v == "drag":
        return (
            f"drag {px(int(cmd.args['x1']))} {py(int(cmd.args['y1']))} "
            f"{px(int(cmd.args['x2']))} {py(int(cmd.args['y2']))}"
        )
    if v == "scroll":
        return (
            f"scroll {px(int(cmd.args['x']))} {py(int(cmd.args['y']))} "
            f"{int(cmd.args['dx'])} {int(cmd.args['dy'])}"
        )
    if v == "type":
        text = str(cmd.args.get("text", ""))
        return f"type {json.dumps(text, ensure_ascii=False)}"
    if v == "key":
        raw = str(cmd.args.get("combo", "")).strip()
        if not raw:
            return None
        parts = [_KEY_NORM.get(p.strip().lower(), p.strip().lower()) for p in raw.split("+") if p.strip()]
        return "press " + "+".join(parts)
    if v == "wait":
        return f"wait {int(cmd.args.get('ms', 300))}"
    if v == "draw_box":
        x = px(int(cmd.args["x"]))
        y = py(int(cmd.args["y"]))
        w = max(4, round(int(cmd.args["w"]) * width / 1000.0))
        h = max(4, round(int(cmd.args["h"]) * height / 1000.0))
        lbl = str(cmd.args.get("label", "")).strip()
        return f"box {x} {y} {w} {h} {json.dumps(lbl, ensure_ascii=False)}" if lbl else f"box {x} {y} {w} {h}"
    if v == "draw_label":
        x = px(int(cmd.args["x"]))
        y = py(int(cmd.args["y"]))
        txt = str(cmd.args.get("text", "")).strip()
        return f"label {x} {y} {json.dumps(txt, ensure_ascii=False)}"
    if v == "clear":
        return "clear"
    return None


class QwenDirectLiveAgent:
    """First-class StarDive Live agent backed by `qwen3.8-omni-flash-realtime`."""

    rate = 24_000  # StarDive clients stream 24 kHz mono PCM16

    def __init__(
        self,
        session,
        spec: str = f"qwen-direct:{DEFAULT_MODEL}",
        *,
        speak: bool = False,
        adapter: ModelSessionAdapter | None = None,
        bypass_gate: bool = True,
        max_steps: int = 16,
        cruise_budget: int = CRUISE_TOKEN_BUDGET,
        system_prompt: str | None = None,
        db_path: str | Path | None = None,
        encrypt_memory: bool = False,
        enable_roi_guard: bool = True,
        roi_threshold: float = 28.0,
        stream_audio_live: bool = False,
        stream_dsl_deltas: bool = True,
        auto_screen_wake: bool = False,
        heartbeat_s: float = 1.5,
        flywheel_dir: str | Path | None = None,
    ) -> None:
        self.s = session
        self.spec = spec
        self.speak = speak
        self.bypass_gate = bypass_gate
        self.max_steps = max_steps
        self.cruise_budget = cruise_budget
        self.enable_roi_guard = enable_roi_guard
        self.roi_threshold = roi_threshold
        self.stream_audio_live = stream_audio_live
        self.stream_dsl_deltas = stream_dsl_deltas
        self.auto_screen_wake = auto_screen_wake
        self.heartbeat_s = heartbeat_s

        _, model = split_spec(spec)
        self.model = model or DEFAULT_MODEL
        if adapter is not None:
            self.adapter = adapter
        else:
            api_key = (
                session.cfg.api_key("dashscope")
                or os.environ.get("QWEN_API_KEY")
                or os.environ.get("DASHSCOPE_API_KEY")
                or ""
            )
            if not api_key.strip():
                raise ProviderError("no Qwen API key (set DASHSCOPE_API_KEY or QWEN_API_KEY)")
            host = "dashscope.aliyuncs.com"
            if hasattr(session.cfg, "qwen_host"):
                try:
                    host = session.cfg.qwen_host()
                except Exception:
                    host = "dashscope.aliyuncs.com"
            self.adapter = QwenRealtimeAdapter(api_key, model=self.model, host=host, max_hot_ws_turns=4)

        self.backend = SimpleNamespace(name=f"qwen-direct:{self.model}", max_fps=4.0)

        resolved_db = db_path or os.environ.get("STARDIVE_SKYDIVE_DB") or ":memory:"
        should_encrypt = encrypt_memory or (str(resolved_db) != ":memory:")
        store = ColdMemoryStore(resolved_db, encrypt=should_encrypt)
        self.context = ContextManager(
            system_prompt=system_prompt if system_prompt is not None else ContextManager().system_prompt,
            policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=10),
            store=store,
        )
        self.onset_gate = SpeechOnsetGate(rms_threshold=300.0, onset_chunks=5)
        self.vad = SpectralSileroVAD(
            silence_ms=max(650, min(1500, getattr(session.cfg, "live_silence_ms", 650) or 650))
        )
        self.diff_detector = TileDiffDetector(settle_ms=150.0)

        fw_root = flywheel_dir or os.environ.get("STARDIVE_FLYWHEEL_DIR") or ""
        self.flywheel: FlywheelRecorder | None = (
            FlywheelRecorder(fw_root, meta={"spec": spec, "model": self.model}) if fw_root else None
        )

        # SEI multi-display cursor + origin telemetry
        self._display_origin: tuple[int, int] = (0, 0)
        self._display_size: tuple[int, int] = (0, 0)
        self._cursor_pt: tuple[float, float] | None = None
        self._cursor_vel: tuple[float, float] = (0.0, 0.0)

        # Dual-queue separation: `_queue` drives serial `actions`; `_write_queue` isolates disk/SQLite/flywheel writes.
        self._pcm16_buf = bytearray()
        self._queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        self._write_queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        self._audio_tx_queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._worker: asyncio.Task[None] | None = None
        self._write_worker: asyncio.Task[None] | None = None
        self._audio_tx_worker: asyncio.Task[None] | None = None
        self._active_turn: asyncio.Task[None] | None = None
        self._cancel_event = asyncio.Event()
        self._last_interrupt_ts: float = 0.0
        self._interrupt_reason: str = "nack"
        self._latest_frame: Frame | None = None
        self._frame_arrived = asyncio.Event()
        self._closed = False
        self._busy = False
        self._live_streaming_active = False
        self._streaming_ink_active = False
        self._streaming_type_sent: dict[int, str] = {}
        self._streaming_ink_buf: dict[int, str] = {}
        self.job: asyncio.Task[None] | None = None
        self.turn: asyncio.Task[None] | None = None
        self.stats: dict[str, Any] = {
            "turns": 0,
            "steps": 0,
            "commands_dispatched": 0,
            "draws_emitted": 0,
            "stream_deltas_emitted": 0,
            "stream_cancels_emitted": 0,
            "roi_blocks": 0,
            "history_recalls": 0,
            "screen_wakes": 0,
            "live_audio_chunks_sent": 0,
            "async_writes_completed": 0,
            "barge_ins": 0,
            "takeovers": 0,
            "ttfts_ms": [],
            "last_error": "",
            "ws_rollovers": 0,
        }

    async def start(self) -> None:
        await self.adapter.open(self.context.system_prompt)
        if self.flywheel is not None:
            self.flywheel.start()
        if self._write_worker is None:
            self._write_worker = asyncio.create_task(self._drain_writes(), name="qwen-direct-writes")
        if self.stream_audio_live and self._audio_tx_worker is None:
            self._audio_tx_worker = asyncio.create_task(self._drain_live_audio(), name="qwen-direct-audio-tx")
        if self._worker is None:
            self._worker = asyncio.create_task(self._loop(), name="qwen-direct-live")

    async def close(self) -> None:
        self._closed = True
        self._cancel_event.set()
        self._queue.put_nowait(("shutdown", None))
        if self._active_turn is not None and not self._active_turn.done():
            self._active_turn.cancel()
            await asyncio.gather(self._active_turn, return_exceptions=True)
        if self._worker is not None and not self._worker.done():
            await asyncio.gather(self._worker, return_exceptions=True)
        if self._audio_tx_worker is not None and not self._audio_tx_worker.done():
            self._audio_tx_queue.put_nowait(None)
            await asyncio.gather(self._audio_tx_worker, return_exceptions=True)
        if self._write_worker is not None and not self._write_worker.done():
            self._write_queue.put_nowait(("shutdown", None))
            await asyncio.gather(self._write_worker, return_exceptions=True)
        if self.flywheel is not None:
            await self.flywheel.close()
        await self.adapter.close()
        self.context.store.close()

    async def _drain_writes(self) -> None:
        """Isolated background `writes` queue so SQLite/flywheel disk I/O never stalls actions."""
        while True:
            kind, payload = await self._write_queue.get()
            if kind == "shutdown":
                break
            try:
                if kind == "archive_turn":
                    turn_rec, raw_text, receipt = payload
                    self.context.finish_turn(turn_rec, raw_text, receipt)
                    self.stats["async_writes_completed"] += 1
                elif kind == "note":
                    self.context.add_note(str(payload))
                    self.stats["async_writes_completed"] += 1
                elif kind == "task":
                    tid, title, status = payload
                    self.context.set_task(tid, title, status=status)
                    self.stats["async_writes_completed"] += 1
            except Exception as exc:
                self.stats["last_error"] = f"write_err:{exc}"

    async def _drain_live_audio(self) -> None:
        """Streams 20 ms PCM16 chunks continuously into warm WS while the user is speaking."""
        while True:
            chunk = await self._audio_tx_queue.get()
            if chunk is None:
                break
            if isinstance(self.adapter, QwenRealtimeAdapter) and not self._busy:
                try:
                    ok = await self.adapter.push_live_audio(chunk)
                    if ok:
                        self.stats["live_audio_chunks_sent"] += 1
                except Exception:
                    pass

    def spoken(self, text: str) -> None:
        return None

    def update_pointer(
        self,
        x_pt: float,
        y_pt: float,
        *,
        vx: float = 0.0,
        vy: float = 0.0,
        display_origin: tuple[int, int] | None = None,
        display_size: tuple[int, int] | None = None,
    ) -> None:
        """Ingest client SEI desktop-logical cursor position, velocity, and display layout."""
        self._cursor_pt = (float(x_pt), float(y_pt))
        self._cursor_vel = (float(vx), float(vy))
        if display_origin is not None:
            self._display_origin = (int(display_origin[0]), int(display_origin[1]))
        if display_size is not None:
            self._display_size = (int(display_size[0]), int(display_size[1]))
        if self.flywheel is not None:
            self.flywheel.record_event(
                "sei",
                {
                    "cursor_pt": [round(x_pt, 1), round(y_pt, 1)],
                    "vel": [round(vx, 1), round(vy, 1)],
                    "origin": list(self._display_origin),
                    "display_size": list(self._display_size),
                },
            )

    def _current_sei(self, frame: Frame, scaled: ScaledFrame) -> tuple[tuple[int, int] | None, str]:
        dw = self._display_size[0] or frame.width
        dh = self._display_size[1] or frame.height
        ox, oy = self._display_origin
        cursor_norm: tuple[int, int] | None = None
        parts: list[str] = []
        if self._cursor_pt is not None and dw > 0 and dh > 0:
            cursor_norm = logical_to_norm(self._cursor_pt[0], self._cursor_pt[1], dw, dh, ox, oy)
            parts.append(
                f"sei_cursor_pt=({self._cursor_pt[0]:.0f},{self._cursor_pt[1]:.0f}) "
                f"vel=({self._cursor_vel[0]:.0f},{self._cursor_vel[1]:.0f})"
            )
        if ox != 0 or oy != 0 or (dw > 0 and scaled.width > 0):
            sx = dw / max(1, scaled.width)
            sy = dh / max(1, scaled.height)
            parts.append(f"display_origin=({ox},{oy}) pt_per_px=({sx:.2f},{sy:.2f})")
        return cursor_norm, " ".join(parts)

    def record_frame(self, frame: Frame) -> None:
        now = time.monotonic()
        self._latest_frame = frame
        self._frame_arrived.set()
        changed, ratio, settled = self.diff_detector.feed(frame.jpeg, now)
        if self.flywheel is not None and changed:
            self.flywheel.record_frame(frame.seq, now, frame.jpeg, width=frame.width, height=frame.height)
        if self.auto_screen_wake and not self._busy and not self._closed:
            if settled or ratio >= 0.12:
                self.stats["screen_wakes"] += 1
                reason = "popup_changed" if ratio >= 0.12 else "screen_settled"
                self._queue.put_nowait(("screen_wake", (reason, ratio)))

    def feed_audio(self, payload: bytes, seq: int | None = None) -> None:
        if self._closed or not payload:
            return
        now = time.monotonic()
        pcm16 = resample_pcm16(payload, self.rate, 16_000)
        if self.flywheel is not None:
            self.flywheel.record_audio(now, pcm16)
        self._pcm16_buf.extend(pcm16)
        while len(self._pcm16_buf) >= CHUNK_BYTES:
            chunk = bytes(self._pcm16_buf[:CHUNK_BYTES])
            del self._pcm16_buf[:CHUNK_BYTES]
            onset, _ = self.onset_gate.feed(chunk, protected=self._busy)
            if onset and self._busy:
                self.stats["barge_ins"] += 1
                self._last_interrupt_ts = time.monotonic()
                self._interrupt_reason = "voice_barge_in"
                self._cancel_event.set()
                self._queue.put_nowait(("barge_in", self._last_interrupt_ts))
                if self.flywheel is not None:
                    self.flywheel.record_event("barge_in", {"reason": "voice_barge_in"}, ts=self._last_interrupt_ts)

            was_speaking = self.vad.is_speaking
            utt = self.vad.feed(chunk)
            if self.stream_audio_live and not self._busy and self.vad.is_speaking:
                if not was_speaking:
                    self._live_streaming_active = True
                    for pre in list(self.vad.preroll):
                        self._audio_tx_queue.put_nowait(pre)
                else:
                    self._audio_tx_queue.put_nowait(chunk)

            if utt is not None:
                prestreamed = self._live_streaming_active and self.stats["live_audio_chunks_sent"] > 0
                self._live_streaming_active = False
                self._queue.put_nowait(("utterance", (utt.pcm, prestreamed)))

    def flush_audio(self) -> None:
        """Flush buffered speech (useful for finite audio clips in tests/replay)."""
        utt = self.vad.flush()
        if utt is not None:
            prestreamed = self._live_streaming_active and self.stats["live_audio_chunks_sent"] > 0
            self._live_streaming_active = False
            self._queue.put_nowait(("utterance", (utt.pcm, prestreamed)))

    async def takeover(self, scope: str = "input") -> None:
        self.stats["takeovers"] += 1
        self._last_interrupt_ts = time.monotonic()
        self._interrupt_reason = f"takeover:{scope}"
        self._cancel_event.set()
        if self.flywheel is not None:
            self.flywheel.record_event("takeover", {"scope": scope}, ts=self._last_interrupt_ts)
        if self._active_turn is not None and not self._active_turn.done():
            self._active_turn.cancel()
            await asyncio.gather(self._active_turn, return_exceptions=True)
        if self._streaming_ink_active:
            self._streaming_ink_active = False
            await self.s.emit("ink.draw", shape="clear", params={})
        await self.s.label("Listening")

    def cancel_tools(self) -> bool:
        had = self._active_turn is not None and not self._active_turn.done()
        self._last_interrupt_ts = time.monotonic()
        self._interrupt_reason = "cancel_tools"
        self._cancel_event.set()
        if had and self._active_turn is not None:
            self._active_turn.cancel()
        return had

    async def _loop(self) -> None:
        interrupted = False
        while not self._closed:
            kind, payload = await self._queue.get()
            if kind == "shutdown":
                break
            if kind == "barge_in":
                interrupted = True
                if self._active_turn is not None and not self._active_turn.done():
                    self._active_turn.cancel()
                    await asyncio.gather(self._active_turn, return_exceptions=True)
                if self._streaming_ink_active:
                    self._streaming_ink_active = False
                    await self.s.emit("ink.draw", shape="clear", params={})
                self._busy = False
                continue
            if kind == "screen_wake":
                reason, ratio = payload
                if self._busy or self._closed:
                    continue
                self._cancel_event.clear()
                note = f"[SCREEN EVENT: {reason} changed_ratio={ratio:.2f}; inspect latest frame and act if needed.]"
                self._active_turn = asyncio.create_task(self._run_utterance(None, note, prestreamed_audio=False))
                self.turn = self._active_turn
                try:
                    await self._active_turn
                except asyncio.CancelledError:
                    pass
                finally:
                    self._busy = False
                continue
            if kind == "utterance":
                pcm, prestreamed = payload if isinstance(payload, tuple) else (payload, False)
                if self._active_turn is not None and not self._active_turn.done():
                    self._cancel_event.set()
                    self._active_turn.cancel()
                    await asyncio.gather(self._active_turn, return_exceptions=True)
                self._cancel_event.clear()
                barge_note = (
                    "[VOICE BARGE-IN: User interrupted previous pending actions; follow this new voice command.]"
                    if interrupted
                    else ""
                )
                interrupted = False
                self._active_turn = asyncio.create_task(
                    self._run_utterance(pcm, barge_note, prestreamed_audio=prestreamed)
                )
                self.turn = self._active_turn
                try:
                    await self._active_turn
                except asyncio.CancelledError:
                    pass
                finally:
                    self._busy = False

    async def _get_latest_frame(self, timeout_s: float | None = None) -> Frame | None:
        frame = self.s.ring.newest() or self._latest_frame
        if frame is not None:
            return frame
        self._frame_arrived.clear()
        try:
            await asyncio.wait_for(self._frame_arrived.wait(), timeout=timeout_s or self.heartbeat_s)
        except asyncio.TimeoutError:
            return self.s.ring.newest() or self._latest_frame
        return self.s.ring.newest() or self._latest_frame

    async def _handle_stream_event(self, ev: StreamActionEvent, raw_frame: Frame) -> None:
        """Handle live `begin` / `delta` / `cancelled` token-level events before newline."""
        if not self.stream_dsl_deltas:
            return
        if ev.kind == "begin":
            if ev.verb in ("draw_label", "draw_ink"):
                self._streaming_ink_buf[ev.action_id] = ""
            elif ev.verb == "type":
                self._streaming_type_sent[ev.action_id] = ""
            return
        if ev.kind == "delta":
            self.stats["stream_deltas_emitted"] += 1
            if ev.verb == "draw_ink" and ev.action_id in self._streaming_ink_buf:
                buf = self._streaming_ink_buf[ev.action_id] + ev.delta
                self._streaming_ink_buf[ev.action_id] = buf
                nums = [float(x) for x in _NUM_RE.findall(buf)]
                if len(nums) >= 4 and len(nums) % 2 == 0:
                    x1, y1, x2, y2 = nums[-4], nums[-3], nums[-2], nums[-1]
                    self._streaming_ink_active = True
                    await self.s.emit(
                        "ink.draw",
                        shape="line",
                        params={
                            "x1": round(x1 * raw_frame.width / 1000.0),
                            "y1": round(y1 * raw_frame.height / 1000.0),
                            "x2": round(x2 * raw_frame.width / 1000.0),
                            "y2": round(y2 * raw_frame.height / 1000.0),
                        },
                        color="#ef4444",
                        ttl_ms=8000,
                    )
                    self.stats["draws_emitted"] += 1
            elif ev.verb == "draw_label" and ev.action_id in self._streaming_ink_buf:
                buf = self._streaming_ink_buf[ev.action_id] + ev.delta
                self._streaming_ink_buf[ev.action_id] = buf
                nums = [float(x) for x in _NUM_RE.findall(buf)]
                if len(nums) >= 2:
                    txt = re.sub(r"^(?:\s*-?\d+(?:\.\d+)?[\s,]*){2}", "", buf).strip().strip('"\'「」')
                    if txt:
                        self._streaming_ink_active = True
                        await self.s.emit(
                            "ink.draw",
                            shape="text",
                            params={
                                "x": round(nums[0] * raw_frame.width / 1000.0),
                                "y": round(nums[1] * raw_frame.height / 1000.0),
                                "text": txt,
                            },
                            color="#2563eb",
                            ttl_ms=4000,
                        )
            return
        if ev.kind == "cancelled":
            self.stats["stream_cancels_emitted"] += 1
            self._streaming_ink_buf.pop(ev.action_id, None)
            self._streaming_type_sent.pop(ev.action_id, None)
            if self._streaming_ink_active:
                self._streaming_ink_active = False
                await self.s.emit("ink.draw", shape="clear", params={})

    async def _run_utterance(
        self,
        audio_pcm: bytes | None,
        user_note: str = "",
        *,
        prestreamed_audio: bool = False,
    ) -> None:
        self._busy = True
        self.stats["turns"] += 1
        await self.s.label("Working")
        next_tier = "cruise"
        recalled_frame: ScaledFrame | None = None
        pending_pcm: bytes | None = audio_pcm
        pending_prestreamed = prestreamed_audio
        pending_text = user_note
        last_receipt = ""
        last_compactions = self.context.compactions

        try:
            for _ in range(self.max_steps):
                if self._cancel_event.is_set() or self._closed:
                    break
                raw_frame = await self._get_latest_frame()
                if raw_frame is None:
                    await self.s.emit("live.transcript", role="agent", text="未收到屏幕画面", final=True)
                    break

                frame_ts = time.monotonic()
                budget = INSPECT_TOKEN_BUDGET if next_tier == "inspect" else self.cruise_budget
                scaled: ScaledFrame = scale_frame(
                    raw_frame.jpeg,
                    frame_ts=frame_ts,
                    seq=raw_frame.seq,
                    tier=next_tier,
                    budget_tokens=budget,
                )
                next_tier = "cruise"
                cursor_norm, sei_note = self._current_sei(raw_frame, scaled)
                turn_rec = self.context.start_turn(
                    user_text=pending_text,
                    frame=scaled,
                    cursor_norm=cursor_norm,
                    sei_note=sei_note,
                    receipt=last_receipt,
                    recalled_frame=recalled_frame,
                )
                step_recalled = recalled_frame
                recalled_frame = None

                # When in-place WS pruning (`max_hot_ws_turns`) is enabled, keep
                # the warm WebSocket open across compactions (zero reconnect stall).
                rollover_snapshot = ""
                in_place_ws = bool(getattr(self.adapter, "max_hot_ws_turns", None))
                if self.context.compactions != last_compactions and self.adapter.arch == "realtime_ws":
                    last_compactions = self.context.compactions
                    if not in_place_ws:
                        await self.adapter.reset_session(self.context.system_prompt)
                        self.stats["ws_rollovers"] += 1
                        rollover_snapshot = self.context._window_header
                step_text = pending_text
                if rollover_snapshot:
                    step_text = f"{rollover_snapshot}\n{turn_rec.user_text}" if turn_rec.user_text else rollover_snapshot
                step_pcm = pending_pcm
                step_prestreamed = pending_prestreamed
                pending_text = ""
                pending_pcm = None
                pending_prestreamed = False

                parser = DSLStreamParser()
                raw_chunks: list[str] = []
                executed: list[str] = []
                terminal = False

                stream_kwargs: dict[str, Any] = {
                    "context": self.context,
                    "frame": scaled,
                    "user_text": step_text,
                    "audio_pcm": step_pcm,
                    "cancel_event": self._cancel_event,
                }
                if isinstance(self.adapter, QwenRealtimeAdapter):
                    stream_kwargs["prestreamed_audio"] = step_prestreamed
                    stream_kwargs["recalled_frame"] = step_recalled

                try:
                    async for delta in self.adapter.stream_turn(**stream_kwargs):
                        if self._cancel_event.is_set():
                            break
                        raw_chunks.append(delta)
                        for ev in parser.feed(delta):
                            if ev.kind in ("begin", "delta", "cancelled"):
                                await self._handle_stream_event(ev, raw_frame)
                            elif ev.kind == "ready" and ev.command is not None:
                                self._streaming_ink_buf.pop(ev.action_id, None)
                                self._streaming_type_sent.pop(ev.action_id, None)
                                rcpt, ctl = await self._dispatch_dsl(ev.command, raw_frame, frame_ts)
                                executed.append(f"{ev.command.verb}->{rcpt}")
                                if ctl == "inspect":
                                    next_tier = "inspect"
                                elif ctl.startswith("recall:"):
                                    recalled_frame = self.context.recall_frame(int(ctl.split(":", 1)[1]))
                                elif ctl in ("done", "asked", "cancelled"):
                                    terminal = True
                                    break
                        if terminal or self._cancel_event.is_set():
                            break
                except Exception as exc:
                    if self.adapter.arch == "realtime_ws" and not self._cancel_event.is_set() and not self._closed:
                        await self.adapter.reset_session(self.context.system_prompt)
                        self.stats["ws_rollovers"] += 1
                        self.stats["last_error"] = f"ws_recovered:{exc}"
                        last_receipt = "ws_reconnected"
                        pending_text = self.context._window_header or ""
                        continue
                    self.stats["last_error"] = str(exc)
                    break

                if self._cancel_event.is_set():
                    for cev in parser.cancel(self._interrupt_reason):
                        await self._handle_stream_event(cev, raw_frame)
                    break

                for fev in parser.finish():
                    if fev.kind in ("begin", "delta", "cancelled"):
                        await self._handle_stream_event(fev, raw_frame)
                    elif fev.kind == "ready" and fev.command is not None:
                        self._streaming_ink_buf.pop(fev.action_id, None)
                        self._streaming_type_sent.pop(fev.action_id, None)
                        rcpt, ctl = await self._dispatch_dsl(fev.command, raw_frame, frame_ts)
                        executed.append(f"{fev.command.verb}->{rcpt}")
                        if ctl == "inspect":
                            next_tier = "inspect"
                        elif ctl.startswith("recall:"):
                            recalled_frame = self.context.recall_frame(int(ctl.split(":", 1)[1]))
                        elif ctl in ("done", "asked", "cancelled"):
                            terminal = True
                            break

                tel = self.adapter.last_telemetry
                self.stats["steps"] += 1
                if tel.ttft_ms > 0:
                    self.stats["ttfts_ms"].append(round(tel.ttft_ms, 1))
                if tel.transcript:
                    if is_filler_transcript(tel.transcript) and not executed:
                        break
                    self._write_queue.put_nowait(("task", ("voice_goal", tel.transcript, "active")))
                    await self.s.emit("live.transcript", role="user", text=tel.transcript, final=True)

                if tel.error:
                    self.stats["last_error"] = tel.error
                raw_text = "".join(raw_chunks)
                last_receipt = "; ".join(executed) or (f"error:{tel.error}" if tel.error else "no_command")
                # Offload SQLite persistence onto dedicated async `writes` queue (zero action-path block).
                self._write_queue.put_nowait(("archive_turn", (turn_rec, raw_text, last_receipt)))
                if self.flywheel is not None:
                    self.flywheel.record_event(
                        "dsl",
                        {
                            "step": turn_rec.step_id,
                            "raw": raw_text,
                            "receipt": last_receipt,
                            "ttft_ms": round(tel.ttft_ms, 1),
                            "input_tokens": tel.input_tokens,
                        },
                    )

                if tel.error or terminal or not executed:
                    break

                # Wait briefly (capped by active heartbeat) for post-action frame update.
                prev_seq = raw_frame.seq
                deadline = time.monotonic() + min(0.35, self.heartbeat_s)
                while time.monotonic() < deadline and not self._cancel_event.is_set():
                    newest = self.s.ring.newest() or self._latest_frame
                    if newest is not None and newest.seq > prev_seq:
                        break
                    await asyncio.sleep(0.015)
        finally:
            self._streaming_ink_active = False
            if not self._closed:
                await self.s.label("Listening")

    async def _dispatch_dsl(self, cmd: ActionCommand, raw_frame: Frame, frame_ts: float) -> tuple[str, str]:
        if frame_ts < self._last_interrupt_ts or self._cancel_event.is_set():
            return "skipped_stale_context", "cancelled"

        if cmd.verb == "inspect":
            return "scheduled_inspect", "inspect"

        if cmd.verb == "load_history":
            sid = int(cmd.args.get("step_id", 0))
            self.stats["history_recalls"] += 1
            return f"recalled({sid})", f"recall:{sid}"

        if cmd.verb == "note":
            self._write_queue.put_nowait(("note", str(cmd.args.get("text", ""))))
            return "note_saved", "continue"

        if cmd.verb == "done":
            txt = str(cmd.args.get("text", "")).strip()
            if txt:
                await self.s.emit("live.transcript", role="agent", text=txt, final=True)
            return "done", "done"

        if cmd.verb == "ask":
            txt = str(cmd.args.get("text", "")).strip()
            if txt:
                await self.s.emit("live.transcript", role="agent", text=txt, final=True)
            return "asked", "asked"

        if cmd.verb == "wait":
            requested_ms = float(cmd.args.get("ms", 300))
            elapsed_ms = max(0.0, (time.monotonic() - frame_ts) * 1000.0)
            rem = max(0.0, requested_ms - elapsed_ms)
            if rem > 0:
                await asyncio.sleep(rem / 1000.0)
            return f"waited({rem:.0f}ms)", "continue"

        # Native StarDive screen overlay drawing (allowed in guide, dry_run, drive, background!)
        if cmd.verb in ("draw_box", "draw_circle", "draw_arrow", "draw_line", "draw_label", "draw_ink", "clear"):
            ox, oy = self._display_origin
            self.stats["draws_emitted"] += 1
            if cmd.verb == "clear":
                self._streaming_ink_active = False
                await self.s.emit("ink.draw", shape="clear", params={})
                return "ok", "continue"
            if cmd.verb == "draw_box":
                params = {
                    "x": ox + round(int(cmd.args["x"]) * raw_frame.width / 1000.0),
                    "y": oy + round(int(cmd.args["y"]) * raw_frame.height / 1000.0),
                    "w": max(4, round(int(cmd.args["w"]) * raw_frame.width / 1000.0)),
                    "h": max(4, round(int(cmd.args["h"]) * raw_frame.height / 1000.0)),
                    "label": str(cmd.args.get("label", "")),
                }
                await self.s.emit("ink.draw", shape="rect", params=params, color="#ef4444", ttl_ms=8000)
                return "ok", "continue"
            if cmd.verb == "draw_circle":
                params = {
                    "x": ox + round(int(cmd.args["x"]) * raw_frame.width / 1000.0),
                    "y": oy + round(int(cmd.args["y"]) * raw_frame.height / 1000.0),
                    "r": max(4, round(int(cmd.args["r"]) * min(raw_frame.width, raw_frame.height) / 1000.0)),
                    "label": str(cmd.args.get("label", "")),
                }
                await self.s.emit("ink.draw", shape="circle", params=params, color="#ef4444", ttl_ms=8000)
                return "ok", "continue"
            if cmd.verb in ("draw_arrow", "draw_line"):
                params = {
                    "x1": ox + round(int(cmd.args["x1"]) * raw_frame.width / 1000.0),
                    "y1": oy + round(int(cmd.args["y1"]) * raw_frame.height / 1000.0),
                    "x2": ox + round(int(cmd.args["x2"]) * raw_frame.width / 1000.0),
                    "y2": oy + round(int(cmd.args["y2"]) * raw_frame.height / 1000.0),
                }
                if cmd.args.get("label"):
                    params["label"] = str(cmd.args["label"])
                shape = "arrow" if cmd.verb == "draw_arrow" else "line"
                await self.s.emit("ink.draw", shape=shape, params=params, color="#ef4444", ttl_ms=8000)
                return "ok", "continue"
            if cmd.verb == "draw_ink":
                pts = cmd.args.get("points") or []
                for i in range(1, len(pts)):
                    x1, y1 = pts[i - 1]
                    x2, y2 = pts[i]
                    await self.s.emit(
                        "ink.draw",
                        shape="line",
                        params={
                            "x1": ox + round(int(x1) * raw_frame.width / 1000.0),
                            "y1": oy + round(int(y1) * raw_frame.height / 1000.0),
                            "x2": ox + round(int(x2) * raw_frame.width / 1000.0),
                            "y2": oy + round(int(y2) * raw_frame.height / 1000.0),
                        },
                        color="#ef4444",
                        ttl_ms=8000,
                    )
                return "ok", "continue"
            params = {
                "x": ox + round(int(cmd.args["x"]) * raw_frame.width / 1000.0),
                "y": oy + round(int(cmd.args["y"]) * raw_frame.height / 1000.0),
                "text": str(cmd.args.get("text", "")),
            }
            await self.s.emit("ink.draw", shape="text", params=params, color="#2563eb", ttl_ms=8000)
            return "ok", "continue"

        # Pre-click `<1 ms` ROI mutation guard: abort click if sudden popup shifted target pixels during API RTT.
        if self.enable_roi_guard and cmd.verb in ("click", "double_click", "right_click"):
            newest = self.s.ring.newest() or self._latest_frame
            if newest is not None and newest.seq > raw_frame.seq:
                mutated, diff_val = check_roi_mutation(
                    raw_frame.jpeg,
                    newest.jpeg,
                    int(cmd.args["x"]),
                    int(cmd.args["y"]),
                    mean_diff_threshold=self.roi_threshold,
                )
                if mutated:
                    self.stats["roi_blocks"] += 1
                    return f"skipped_roi_mutated({diff_val:.1f})", "continue"

        ox, oy = self._display_origin
        line = dsl_to_stardive_line(cmd, raw_frame.width, raw_frame.height, origin_x=ox, origin_y=oy)
        if not line:
            return "ignored", "continue"

        parsed = parse_line(line, width=raw_frame.width + abs(ox), height=raw_frame.height + abs(oy))
        if not isinstance(parsed, Command):
            return "invalid_line", "continue"

        # Hard mode boundary (AGENTS.md): guide & dry_run NEVER post mutating OS input!
        mode = getattr(self.s, "mode", "dry_run")
        if parsed.verb in MUTATING and mode in ("guide", "dry_run"):
            return f"blocked_mode:{mode}", "continue"

        if not self.bypass_gate:
            out = await self.s.live_act([line])
            self.stats["commands_dispatched"] += 1
            return str(out[-1] if out else "ok"), "continue"

        # Zero-server-interception fast path: dispatch directly to StarDive client (`computer.commands`).
        self.s.serial += 1
        self.s.cmd_id = f"c_{self.s.serial:012d}"
        item = {
            "cmd_id": self.s.cmd_id,
            "line": parsed.raw,
            "seq": raw_frame.seq,
            "frame_seq": raw_frame.seq,
            "mode": mode,
        }
        reply = await self.s.request(self.s.cmd_id, "computer.commands", 15, cmds=[item])
        self.stats["commands_dispatched"] += 1
        if reply and reply.get("ok") is True:
            return "ok", "continue"
        return f"rejected:{(reply or {}).get('error', 'no_ack')}", "continue"


def create(model: str, config: Config, **kw: Any) -> QwenDirectLiveAgent:
    raise RuntimeError("qwen-direct must be created via Session.live_start()")
