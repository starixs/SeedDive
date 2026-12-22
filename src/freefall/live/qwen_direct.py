"""StarDive Qwen-Direct Live mode (`qwen-direct:qwen3.8-omni-flash-realtime`).

Integrates the verified low-latency Architecture A1 engine directly into
StarDive's real `Session` protocol (`freefall.server.session.Session`):
- Consumes real StarDive binary PCM16 mic frames (`feed_audio`) and JPEG screen
  frames (`record_frame`).
- Uses 100 ms anti-tap `SpeechOnsetGate` + 650 ms Mandarin `EnergyVAD` for
  voice barge-in without chopping comma pauses.
- Streams `modalities: ["text"]` autoregressive plain-text DSL from
  `qwen3.8-omni-flash-realtime` with 32x32 dual-tier full-screen scaling
  (768 cruise / 2048 inspect) and 4-table SQLite cold memory.
- Maps unified 0-1000 coordinates directly into StarDive pixel commands
  (`computer.commands`) and native overlay drawings (`ink.draw`).
- Respects StarDive mode isolation (`guide` / `dry_run` never deliver mutating
  OS input; `takeover` immediately cancels in-flight streams and fences stale
  queued actions via `frame_ts`).
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from types import SimpleNamespace
from typing import Any

from ..commands import Command, MUTATING, parse_line
from ..config import Config, split_spec
from ..providers.base import ProviderError
from ..skydive.adapters.base import ModelSessionAdapter
from ..skydive.adapters.qwen_realtime import QwenRealtimeAdapter
from ..skydive.audio import CHUNK_BYTES, EnergyVAD, SpeechOnsetGate, is_filler_transcript
from ..skydive.context import CompactionPolicy, ContextManager
from ..skydive.dsl import ActionCommand, DSLStreamParser
from ..skydive.vision import (
    CRUISE_TOKEN_BUDGET,
    INSPECT_TOKEN_BUDGET,
    ScaledFrame,
    TileDiffDetector,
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


def dsl_to_stardive_line(cmd: ActionCommand, width: int, height: int) -> str | None:
    """Translate a normalized 0-1000 Skydive DSL command into a StarDive line command."""
    v = cmd.verb

    def px(x_norm: int) -> int:
        return max(0, min(max(0, width - 1), round(x_norm * width / 1000.0)))

    def py(y_norm: int) -> int:
        return max(0, min(max(0, height - 1), round(y_norm * height / 1000.0)))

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
    ) -> None:
        self.s = session
        self.spec = spec
        self.speak = speak
        self.bypass_gate = bypass_gate
        self.max_steps = max_steps
        self.cruise_budget = cruise_budget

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

        self.backend = SimpleNamespace(name=f"qwen-direct:{self.model}", max_fps=2.0)
        self.context = ContextManager(
            system_prompt=system_prompt if system_prompt is not None else ContextManager().system_prompt,
            policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=10),
        )
        self.onset_gate = SpeechOnsetGate(rms_threshold=300.0, onset_chunks=5)
        self.vad = EnergyVAD(silence_ms=max(650, min(1500, getattr(session.cfg, "live_silence_ms", 650) or 650)))
        self.diff_detector = TileDiffDetector(settle_ms=150.0)

        self._pcm16_buf = bytearray()
        self._queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        self._worker: asyncio.Task[None] | None = None
        self._active_turn: asyncio.Task[None] | None = None
        self._cancel_event = asyncio.Event()
        self._last_interrupt_ts: float = 0.0
        self._interrupt_reason: str = "nack"
        self._latest_frame: Frame | None = None
        self._frame_arrived = asyncio.Event()
        self._closed = False
        self._busy = False
        self.job: asyncio.Task[None] | None = None
        self.turn: asyncio.Task[None] | None = None
        self.stats: dict[str, Any] = {
            "turns": 0,
            "steps": 0,
            "commands_dispatched": 0,
            "draws_emitted": 0,
            "barge_ins": 0,
            "takeovers": 0,
            "ttfts_ms": [],
            "last_error": "",
            "ws_rollovers": 0,
        }

    async def start(self) -> None:
        await self.adapter.open(self.context.system_prompt)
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
        await self.adapter.close()

    def spoken(self, text: str) -> None:
        # Echo tracking hook called by Session when local TTS speaks.
        return None

    def record_frame(self, frame: Frame) -> None:
        self._latest_frame = frame
        self._frame_arrived.set()
        self.diff_detector.feed(frame.jpeg, time.monotonic())

    def feed_audio(self, payload: bytes, seq: int | None = None) -> None:
        if self._closed or not payload:
            return
        pcm16 = resample_pcm16(payload, self.rate, 16_000)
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
            utt = self.vad.feed(chunk)
            if utt is not None:
                self._queue.put_nowait(("utterance", utt.pcm))

    def flush_audio(self) -> None:
        """Flush buffered speech (useful for finite audio clips in tests/replay)."""
        utt = self.vad.flush()
        if utt is not None:
            self._queue.put_nowait(("utterance", utt.pcm))

    async def takeover(self, scope: str = "input") -> None:
        self.stats["takeovers"] += 1
        self._last_interrupt_ts = time.monotonic()
        self._interrupt_reason = f"takeover:{scope}"
        self._cancel_event.set()
        if self._active_turn is not None and not self._active_turn.done():
            self._active_turn.cancel()
            await asyncio.gather(self._active_turn, return_exceptions=True)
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
                self._busy = False
                continue
            if kind == "utterance":
                pcm: bytes = payload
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
                self._active_turn = asyncio.create_task(self._run_utterance(pcm, barge_note))
                self.turn = self._active_turn
                try:
                    await self._active_turn
                except asyncio.CancelledError:
                    pass
                finally:
                    self._busy = False

    async def _get_latest_frame(self, timeout_s: float = 1.5) -> Frame | None:
        frame = self.s.ring.newest() or self._latest_frame
        if frame is not None:
            return frame
        self._frame_arrived.clear()
        try:
            await asyncio.wait_for(self._frame_arrived.wait(), timeout=timeout_s)
        except asyncio.TimeoutError:
            return self.s.ring.newest() or self._latest_frame
        return self.s.ring.newest() or self._latest_frame

    async def _run_utterance(self, audio_pcm: bytes, user_note: str = "") -> None:
        self._busy = True
        self.stats["turns"] += 1
        await self.s.label("Working")
        next_tier = "cruise"
        pending_pcm: bytes | None = audio_pcm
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
                turn_rec = self.context.start_turn(
                    user_text=pending_text,
                    frame=scaled,
                    receipt=last_receipt,
                )
                # When in-place WS pruning (`max_hot_ws_turns`) is enabled, keep
                # the warm WebSocket open across compactions (zero reconnect stall).
                # Otherwise roll over the WS cleanly on compaction with VFS carry-over.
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
                pending_text = ""
                pending_pcm = None

                parser = DSLStreamParser()
                raw_chunks: list[str] = []
                executed: list[str] = []
                terminal = False

                try:
                    async for delta in self.adapter.stream_turn(
                        context=self.context,
                        frame=scaled,
                        user_text=step_text,
                        audio_pcm=step_pcm,
                        cancel_event=self._cancel_event,
                    ):
                        if self._cancel_event.is_set():
                            break
                        raw_chunks.append(delta)
                        for ev in parser.feed(delta):
                            if ev.kind == "ready" and ev.command is not None:
                                rcpt, ctl = await self._dispatch_dsl(ev.command, raw_frame, frame_ts)
                                executed.append(f"{ev.command.verb}->{rcpt}")
                                if ctl == "inspect":
                                    next_tier = "inspect"
                                elif ctl in ("done", "asked", "cancelled"):
                                    terminal = True
                                    break
                        if terminal or self._cancel_event.is_set():
                            break
                except Exception as exc:
                    # Transparent 1-step recovery on transient WS drop during long sessions.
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
                    parser.cancel(self._interrupt_reason)
                    break

                for fev in parser.finish():
                    if fev.kind == "ready" and fev.command is not None:
                        rcpt, ctl = await self._dispatch_dsl(fev.command, raw_frame, frame_ts)
                        executed.append(f"{fev.command.verb}->{rcpt}")
                        if ctl == "inspect":
                            next_tier = "inspect"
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
                    self.context.set_task("voice_goal", tel.transcript, status="active")
                    await self.s.emit("live.transcript", role="user", text=tel.transcript, final=True)

                if tel.error:
                    self.stats["last_error"] = tel.error
                last_receipt = "; ".join(executed) or (f"error:{tel.error}" if tel.error else "no_command")
                self.context.finish_turn(turn_rec, "".join(raw_chunks), last_receipt)

                if tel.error or terminal or not executed:
                    break

                # Wait briefly for client to push an updated post-action frame.
                prev_seq = raw_frame.seq
                deadline = time.monotonic() + 0.35
                while time.monotonic() < deadline and not self._cancel_event.is_set():
                    newest = self.s.ring.newest() or self._latest_frame
                    if newest is not None and newest.seq > prev_seq:
                        break
                    await asyncio.sleep(0.02)
        finally:
            if not self._closed:
                await self.s.label("Listening")

    async def _dispatch_dsl(self, cmd: ActionCommand, raw_frame: Frame, frame_ts: float) -> tuple[str, str]:
        if frame_ts < self._last_interrupt_ts or self._cancel_event.is_set():
            return "skipped_stale_context", "cancelled"

        if cmd.verb == "inspect":
            return "scheduled_inspect", "inspect"

        if cmd.verb == "note":
            self.context.add_note(str(cmd.args.get("text", "")))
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
        if cmd.verb in ("draw_box", "draw_label", "clear"):
            self.stats["draws_emitted"] += 1
            if cmd.verb == "clear":
                await self.s.emit("ink.draw", shape="clear", params={})
                return "ok", "continue"
            if cmd.verb == "draw_box":
                params = {
                    "x": round(int(cmd.args["x"]) * raw_frame.width / 1000.0),
                    "y": round(int(cmd.args["y"]) * raw_frame.height / 1000.0),
                    "w": max(4, round(int(cmd.args["w"]) * raw_frame.width / 1000.0)),
                    "h": max(4, round(int(cmd.args["h"]) * raw_frame.height / 1000.0)),
                    "label": str(cmd.args.get("label", "")),
                }
                await self.s.emit("ink.draw", shape="rect", params=params, color="#ef4444", ttl_ms=8000)
                return "ok", "continue"
            params = {
                "x": round(int(cmd.args["x"]) * raw_frame.width / 1000.0),
                "y": round(int(cmd.args["y"]) * raw_frame.height / 1000.0),
                "text": str(cmd.args.get("text", "")),
            }
            await self.s.emit("ink.draw", shape="text", params=params, color="#2563eb", ttl_ms=8000)
            return "ok", "continue"

        line = dsl_to_stardive_line(cmd, raw_frame.width, raw_frame.height)
        if not line:
            return "ignored", "continue"

        parsed = parse_line(line, width=raw_frame.width, height=raw_frame.height)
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
