"""Independent event-driven Skydive runtime.

Key architectural choices (per user specification for independent validation):
- Zero server-side safety interception: prioritizes raw accuracy and latency.
- Strict separation of `actions` (serial execution) and `writes` (async cold store).
- Client-side temporal fencing (`frame_ts` vs `last_interrupt_ts` -> `stale_context`),
  `elapsed_credit` on `wait`, and optional `<1 ms` pre-click ROI mutation guard.
- Pluggable local execution calibration (`ClickCalibration`: raw pure-vision
  default vs data-driven offset/AX snap).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator, Awaitable
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, Sequence

from .adapters.base import ModelSessionAdapter, TurnTelemetry
from .audio import EnergyVAD, SpectralSileroVAD, SpeechOnsetGate, VADUtterance, is_filler_transcript, pcm16_to_wav
from .context import CompactionPolicy, ContextManager
from .dsl import ActionCommand, DSLStreamParser, StreamActionEvent
from .progress import TaskProgress
from .vision import (
    ClickCalibration,
    ScaledFrame,
    TileDiffDetector,
    check_roi_mutation,
)


_UI_ACTIONS_REQUIRING_FRESH_FRAME = frozenset(
    {"click", "double_click", "right_click", "drag", "scroll", "open", "type", "key"}
)


@dataclass
class ExecReceipt:
    ok: bool
    status: str  # "ok" | "deferred_new_frame" | "skipped_stale_context" | "skipped_roi_mutated" | "error"
    detail: str = ""
    effective_wait_ms: float = 0.0
    snapped: bool = False
    executed_x: int | None = None
    executed_y: int | None = None


class DesktopEnvironment(Protocol):
    """Abstract desktop surface (simulated browser/Finder harness or real OS)."""

    async def capture_frame(self, *, tier: str = "cruise") -> ScaledFrame: ...
    def current_cursor_norm(self) -> tuple[int, int] | None: ...
    def visible_control_boxes_norm(self) -> Sequence[tuple[int, int, int, int]]: ...
    async def execute(
        self, cmd: ActionCommand, *, x_norm: int | None = None, y_norm: int | None = None
    ) -> ExecReceipt: ...
    def on_stream_event(self, event: StreamActionEvent) -> None: ...


@dataclass
class StepTrace:
    step_id: int
    frame_seq: int
    frame_ts: float
    tier: str
    telemetry: TurnTelemetry
    stream_events: list[StreamActionEvent] = field(default_factory=list)
    commands: list[ActionCommand] = field(default_factory=list)
    receipts: list[ExecReceipt] = field(default_factory=list)
    first_action_ms: float | None = None


@dataclass
class EpisodeResult:
    adapter_name: str
    arch: str
    model: str
    steps: list[StepTrace] = field(default_factory=list)
    final_status: str = "incomplete"  # "done" | "asked" | "max_steps" | "cancelled" | "error"
    final_text: str = ""
    total_ms: float = 0.0
    total_cached_tokens: int = 0
    total_input_tokens: int = 0
    total_output_tokens: int = 0


class SkydiveRuntime:
    """Event-driven Skydive orchestrator completely orthogonal to model adapters."""

    def __init__(
        self,
        adapter: ModelSessionAdapter,
        env: DesktopEnvironment,
        *,
        context: ContextManager | None = None,
        calibration: ClickCalibration | None = None,
        enable_roi_guard: bool = True,
        roi_threshold: float = 28.0,
        max_steps: int = 8,
        max_observe_steps: int = 0,
        stall_limit: float = 0.0,
        settle_delay_s: float = 0.05,
        on_step: Callable[[StepTrace], None] | None = None,
    ) -> None:
        self.adapter = adapter
        self.env = env
        self.context = context or ContextManager(policy=CompactionPolicy())
        self.calibration = calibration or ClickCalibration()
        self.enable_roi_guard = enable_roi_guard
        self.roi_threshold = roi_threshold
        self.max_steps = max_steps
        self.max_observe_steps = max(0, int(max_observe_steps))
        self.stall_limit = float(stall_limit)
        self.settle_delay_s = settle_delay_s
        self.on_step = on_step

        self.diff_detector = TileDiffDetector()
        self._last_interrupt_ts: float = 0.0
        self._interrupt_reason: str = "nack"
        self._cancel_event = asyncio.Event()
        self._dispatch_allowed = asyncio.Event()
        self._dispatch_allowed.set()
        self._pending: asyncio.Future[str | None] | None = None
        self._bg_writes: list[asyncio.Task[Any]] = []

    @property
    def waiting_for_screen(self) -> bool:
        return self.diff_detector.waiting_for_change and not self._cancel_event.is_set()

    def trigger_nack(self, ts: float | None = None) -> None:
        self._interrupt("nack", ts)

    def trigger_voice_barge_in(self, ts: float | None = None) -> None:
        self._interrupt("voice_barge_in", ts)

    def _interrupt(self, reason: str, ts: float | None) -> None:
        self._last_interrupt_ts = ts if ts is not None else time.monotonic()
        self._interrupt_reason = reason
        self._cancel_event.set()
        self._dispatch_allowed.set()
        if self._pending is not None:
            self._pending.cancel()

    async def _interruptible(self, operation: Awaitable[str | None]) -> str | None:
        # Interrupt model I/O and timers, never an action awaiting its receipt.
        self._pending = asyncio.ensure_future(operation)
        try:
            return await self._pending
        except asyncio.CancelledError:
            owner = asyncio.current_task()
            if self._cancel_event.is_set() and owner is not None and not owner.cancelling():
                return None
            raise
        finally:
            self._pending = None

    def clear_nack(self) -> None:
        self._cancel_event.clear()

    async def flush_writes(self) -> None:
        if self._bg_writes:
            await asyncio.gather(*self._bg_writes, return_exceptions=True)
            self._bg_writes.clear()

    async def run_episode(
        self,
        *,
        user_text: str = "",
        audio_pcm: bytes | None = None,
        task_id: str = "task-1",
        task_title: str = "",
        on_event: Callable[[StreamActionEvent, int], None] | None = None,
    ) -> EpisodeResult:
        t_ep0 = time.monotonic()
        self.clear_nack()
        self.context.set_task(task_id, task_title or user_text or "voice-task", "active")
        await self._interruptible(self.adapter.open(self.context.system_prompt))
        if self._cancel_event.is_set():
            await self.adapter.close()

        result = EpisodeResult(
            adapter_name=self.adapter.name,
            arch=self.adapter.arch,
            model=self.adapter.model,
        )

        next_tier = "cruise"
        recalled_frame: ScaledFrame | None = None
        last_receipt_str = ""
        pending_text = user_text
        pending_pcm = audio_pcm
        progress = TaskProgress(stall_limit=self.stall_limit)
        action_steps = 0
        observe_steps = 0
        step_idx = 0

        while True:
            if action_steps >= self.max_steps or step_idx >= self.max_steps + self.max_observe_steps:
                result.final_status = "max_steps"
                break
            if self._cancel_event.is_set():
                result.final_status = "cancelled"
                break

            frame = await self.env.capture_frame(tier=next_tier)
            if self._cancel_event.is_set():
                result.final_status = "cancelled"
                break
            if step_idx == 0:
                progress.seed_initial_state(frame.jpeg)
            review_hint = progress.next_hint(frame.jpeg) if self.stall_limit > 0 else ""
            if self.stall_limit > 0 and progress.consume_inspect_flag():
                next_tier = "inspect"
            else:
                next_tier = "cruise"
            cursor = self.env.current_cursor_norm()
            wav = pcm16_to_wav(pending_pcm) if pending_pcm else None

            turn_rec = self.context.start_turn(
                user_text=pending_text,
                frame=frame,
                audio_wav=wav,
                cursor_norm=cursor,
                sei_note=review_hint,
                receipt=last_receipt_str,
                recalled_frame=recalled_frame,
            )
            recalled_frame = None
            # Consume initial utterance on step 1; subsequent self-driven steps carry receipts + new frames.
            step_user_text = pending_text
            step_audio_pcm = pending_pcm
            pending_text = ""
            pending_pcm = None

            parser = DSLStreamParser()
            stream_events: list[StreamActionEvent] = []
            commands: list[ActionCommand] = []
            receipts: list[ExecReceipt] = []
            raw_chunks: list[str] = []
            t_step0 = time.monotonic()
            first_action_ms: float | None = None
            terminal_status: str | None = None
            terminal_text = ""
            observe = False

            async def consume(
                events,
                *,
                frame=frame,
                t_step0=t_step0,
                stream_events=stream_events,
                commands=commands,
                receipts=receipts,
            ):
                nonlocal first_action_ms, next_tier, recalled_frame, terminal_status, terminal_text, observe
                for ev in events:
                    stream_events.append(ev)
                    self.env.on_stream_event(ev)
                    if on_event is not None:
                        on_event(ev, len(result.steps))
                    if self._cancel_event.is_set():
                        break
                    if ev.kind != "ready" or ev.command is None:
                        continue
                    if first_action_ms is None:
                        first_action_ms = (time.monotonic() - t_step0) * 1000.0
                    cmd = ev.command
                    commands.append(cmd)
                    receipt, control = await self._execute_command(cmd, frame)
                    if control == "recall":
                        sid = int(cmd.args["step_id"])
                        recalled_frame = self.context.recall_frame(sid)
                        if recalled_frame is None:
                            receipt = ExecReceipt(ok=False, status="history_unavailable", detail=str(sid))
                    receipts.append(receipt)
                    if control == "inspect":
                        next_tier = "inspect"
                    if control in ("done", "asked", "cancelled"):
                        # Dispatch proves input was sent, not that its UI effect landed.
                        # A same-turn done must yield to a fresh frame before completion.
                        if control == "done" and any(
                            previous.verb in _UI_ACTIONS_REQUIRING_FRESH_FRAME for previous in commands[:-1]
                        ):
                            receipts[-1] = ExecReceipt(
                                ok=True, status="deferred_new_frame", detail="ui_action_unverified"
                            )
                            observe = True
                            break
                        terminal_status = control
                        terminal_text = cmd.args.get("text", "")
                        break
                    # An unavailable history item or a skipped click can be
                    # reconsidered using a new view. Never act on the old tail.
                    if control in ("inspect", "recall") or receipt.status == "skipped_roi_mutated":
                        observe = True
                        break
                    if not receipt.ok:
                        terminal_status = "error"
                        terminal_text = receipt.status
                        break
                    if cmd.verb == "wait":
                        observe = True
                        break

            stream = self.adapter.stream_turn(
                context=self.context,
                frame=frame,
                user_text=step_user_text,
                audio_pcm=step_audio_pcm,
                audio_wav=wav,
                cancel_event=self._cancel_event,
            )
            try:
                while not self._cancel_event.is_set():
                    delta = await self._interruptible(anext(stream, None))
                    if delta is None or self._cancel_event.is_set():
                        break
                    # Finish the response and usage record before reusing the same socket.
                    if terminal_status is None and not observe:
                        raw_chunks.append(delta)
                        await consume(parser.feed(delta))
            finally:
                # A cancelled receipt can leave the generator suspended at yield.
                if isinstance(stream, AsyncGenerator):
                    await stream.aclose()

            if self._cancel_event.is_set() or self.adapter.last_telemetry.error:
                reason = self._interrupt_reason if self._cancel_event.is_set() else "model_error"
                for cev in parser.cancel(reason):
                    stream_events.append(cev)
                    self.env.on_stream_event(cev)
                terminal_status = "cancelled"
            elif terminal_status is None and not observe:
                await consume(parser.finish())

            raw_text = "".join(raw_chunks)
            tel = self.adapter.last_telemetry
            if tel.input_tokens > 0:
                self.context.observe_usage(tel.input_tokens)
            if self.adapter.arch == "realtime_ws" and (self._cancel_event.is_set() or tel.error):
                if (
                    tel.error
                    and not tel.cancelled
                    and not self._cancel_event.is_set()
                    and hasattr(self.adapter, "retire_socket")
                ):
                    await self.adapter.retire_socket(preserve_goal=True)
                else:
                    await self.adapter.close()
            last_receipt_str = "; ".join(
                f"{c.verb}->{r.status}" + (f"({r.detail})" if r.detail else "") for c, r in zip(commands, receipts)
            ) or (f"error:{tel.error}" if tel.error else "no_command")

            # Async cold archiving (writes queue isolated from actions queue).
            async def _archive(rec=turn_rec, txt=raw_text, rstr=last_receipt_str) -> None:
                self.context.finish_turn(rec, txt, rstr)

            self._bg_writes.append(asyncio.create_task(_archive()))

            trace = StepTrace(
                step_id=turn_rec.step_id,
                frame_seq=frame.seq,
                frame_ts=frame.frame_ts,
                tier=frame.tier,
                telemetry=tel,
                stream_events=stream_events,
                commands=commands,
                receipts=receipts,
                first_action_ms=first_action_ms,
            )
            result.steps.append(trace)
            result.total_cached_tokens += tel.cached_tokens
            result.total_input_tokens += tel.input_tokens
            result.total_output_tokens += tel.output_tokens
            if self.on_step:
                self.on_step(trace)

            if tel.error:
                result.final_status = "cancelled" if tel.cancelled else "error"
                result.final_text = tel.error
                break
            if terminal_status is not None:
                result.final_status = terminal_status
                result.final_text = terminal_text
                break
            if not commands:
                # Model returned prose/empty without valid DSL; stop cleanly instead of spinning.
                result.final_status = "done"
                result.final_text = raw_text.strip()
                break
            if self.settle_delay_s > 0:
                await self._interruptible(asyncio.sleep(self.settle_delay_s))

            last_cmd = commands[-1]
            progress.observe(last_cmd, frame.jpeg)
            novel_note = False
            for c in commands:
                if c.verb == "note" and progress.record_note_output(str(c.args.get("text", ""))):
                    novel_note = True
            is_obs_only = all(c.verb in ("inspect", "load_history") for c in commands)
            if self.stall_limit > 0:
                after_frame = await self.env.capture_frame(tier="cruise")
                verdict = progress.evaluate_step(
                    verbs=[c.verb for c in commands],
                    receipts=[r.status for r in receipts],
                    before_jpeg=frame.jpeg,
                    after_jpeg=after_frame.jpeg,
                    novel_note_written=novel_note,
                    is_pure_observe=is_obs_only,
                )
                if verdict.should_halt:
                    result.final_status = "stuck"
                    result.final_text = progress.limit_message(
                        f"stall:{verdict.halt_reason}", action_steps=action_steps
                    )
                    break
            if is_obs_only and observe_steps < self.max_observe_steps:
                observe_steps += 1
            else:
                action_steps += 1
            step_idx += 1

        await self.flush_writes()
        self.context.set_task(task_id, task_title or user_text or "voice-task", result.final_status)
        result.total_ms = (time.monotonic() - t_ep0) * 1000.0
        return result

    async def _wait_for_dispatch(self) -> None:
        while not self._dispatch_allowed.is_set():
            await self._dispatch_allowed.wait()

    async def _execute_command(self, cmd: ActionCommand, source_frame: ScaledFrame) -> tuple[ExecReceipt, str]:
        # Hold only unsent input. Never interrupt a receipt or retry an issued action.
        await self._wait_for_dispatch()
        # Temporal fence: never deliver input derived from a frame older than human takeover.
        if source_frame.frame_ts < self._last_interrupt_ts or self._cancel_event.is_set():
            return ExecReceipt(
                ok=False, status="skipped_stale_context", detail="frame_ts < last_interrupt_ts"
            ), "cancelled"

        if cmd.verb == "inspect":
            return ExecReceipt(ok=True, status="ok", detail="scheduled_2048_inspect"), "inspect"

        if cmd.verb == "note":
            self.context.add_note(cmd.args.get("text", ""))
            return ExecReceipt(ok=True, status="ok", detail="note_saved"), "continue"

        if cmd.verb == "load_history":
            step_id = int(cmd.args["step_id"])
            return ExecReceipt(ok=True, status="ok", detail=f"recall_{step_id}"), "recall"

        if cmd.verb == "done":
            return ExecReceipt(ok=True, status="ok", detail=cmd.args.get("text", "")), "done"

        if cmd.verb == "ask":
            return ExecReceipt(ok=True, status="ok", detail=cmd.args.get("text", "")), "asked"

        if cmd.verb == "wait":
            requested_ms = float(cmd.args.get("ms", 300))
            elapsed_ms = max(0.0, (time.monotonic() - source_frame.frame_ts) * 1000.0)
            remaining_ms = max(0.0, requested_ms - elapsed_ms)
            reason = None
            if remaining_ms > 0:
                started = time.monotonic()
                reason = await self._interruptible(self.diff_detector.wait_for_change(source_frame.jpeg, remaining_ms))
                if reason:
                    remaining_ms = (time.monotonic() - started) * 1000
                if self._cancel_event.is_set():
                    return ExecReceipt(ok=False, status="cancelled"), "cancelled"
            await self._wait_for_dispatch()
            if self._cancel_event.is_set():
                return ExecReceipt(ok=False, status="cancelled"), "cancelled"
            env_rcpt = await self.env.execute(cmd)
            detail = f"requested={requested_ms:.0f}ms credit={elapsed_ms:.0f}ms slept={remaining_ms:.0f}ms"
            if reason:
                detail = f"{detail} {reason}"
            if env_rcpt.detail:
                detail = f"{detail} {env_rcpt.detail}"
            return ExecReceipt(
                ok=env_rcpt.ok,
                status=env_rcpt.status,
                detail=detail,
                effective_wait_ms=remaining_ms,
            ), "continue"

        if cmd.verb in ("click", "double_click", "right_click", "move"):
            raw_x = int(cmd.args["x"])
            raw_y = int(cmd.args["y"])
            controls = self.env.visible_control_boxes_norm()
            cx, cy, snapped = self.calibration.apply(raw_x, raw_y, controls=controls)

            # Fast pre-click ROI mutation guard to catch sudden popups during API RTT.
            if self.enable_roi_guard and cmd.verb != "move":
                live_frame = await self.env.capture_frame(tier="cruise")
                while not self._dispatch_allowed.is_set():
                    await self._wait_for_dispatch()
                    if self._cancel_event.is_set():
                        return ExecReceipt(ok=False, status="cancelled"), "cancelled"
                    live_frame = await self.env.capture_frame(tier="cruise")
                if self._cancel_event.is_set():
                    return ExecReceipt(ok=False, status="skipped_stale_context"), "cancelled"
                if live_frame.seq != source_frame.seq:
                    mutated, diff = check_roi_mutation(
                        source_frame.jpeg,
                        live_frame.jpeg,
                        cx,
                        cy,
                        mean_diff_threshold=self.roi_threshold,
                    )
                    if mutated:
                        return ExecReceipt(
                            ok=False,
                            status="skipped_roi_mutated",
                            detail=f"roi_diff={diff:.1f}",
                            executed_x=cx,
                            executed_y=cy,
                        ), "continue"

            rcpt = await self.env.execute(cmd, x_norm=cx, y_norm=cy)
            rcpt.snapped = snapped
            rcpt.executed_x = cx
            rcpt.executed_y = cy
            self.diff_detector.mark_action_dispatched(time.monotonic())
            return rcpt, "continue"

        rcpt = await self.env.execute(cmd)
        self.diff_detector.mark_action_dispatched(time.monotonic())
        return rcpt, "continue"


@dataclass
class RuntimeEvent:
    """Asynchronous event feeding the persistent event-driven Skydive loop."""

    kind: str  # "voice_onset" | "voice_utterance" | "physical_nack" | "shutdown"
    ts: float
    payload: Any = None


@dataclass(eq=False)
class _Interruption:
    clip: VADUtterance
    confirmed: bool = False


class SkydiveEventLoop:
    """Persistent event-driven reactive core loop (zero polling while idle).

    Integrates all 4 asynchronous producers:
    1. Live audio stream (`SpeechOnsetGate` 100 ms anti-tap -> hold until final transcript;
       `EnergyVAD` 650 ms endpoint -> new utterance turn).
    2. Screen monitor (`TileDiffDetector` 150 ms settle -> wakes next step or
       catches asynchronous pop-ins without blind timer polling).
    3. Human physical takeover (`physical_nack` -> immediate abort + `frame_ts` fence).
    4. Elapsed-credit timers (`wait MS` -> wakes early if `screen_settled` arrives first).
    """

    def __init__(
        self,
        runtime: SkydiveRuntime,
        *,
        onset_gate: SpeechOnsetGate | None = None,
        vad: EnergyVAD | SpectralSileroVAD | None = None,
        vad_silence_ms: int = 650,
    ) -> None:
        self.runtime = runtime
        self.onset_gate = onset_gate or SpeechOnsetGate()
        self.vad = vad or EnergyVAD(silence_ms=vad_silence_ms)
        self.queue: asyncio.Queue[RuntimeEvent] = asyncio.Queue()
        self.barge_in_count: int = 0
        self.screen_wake_count: int = 0
        self.physical_nack_count: int = 0
        self.episodes: list[EpisodeResult] = []
        self._recording_interruption = False
        self._interruptions: list[_Interruption] = []
        self._busy = False

    @property
    def pending_interruption(self) -> VADUtterance | None:
        """Latest clip awaiting a final transcript. Capture it when notified."""
        return next((item.clip for item in reversed(self._interruptions) if not item.confirmed), None)

    @property
    def is_busy(self) -> bool:
        return self._busy

    def feed_audio_chunk(self, chunk: bytes, *, ts: float | None = None) -> list[str]:
        """Feed one 20 ms 16 kHz mono PCM16 chunk from microphone / virtual audio device.

        On `transcript_pending`, the audio source must call resolve_interruption
        with pending_interruption and its final transcript. Until then unsent
        actions wait. Physical takeover and shutdown remain immediate.
        """
        now = ts if ts is not None else time.monotonic()
        emitted: list[str] = []
        protected = self._busy or bool(self._interruptions)
        if isinstance(self.vad, SpectralSileroVAD):
            onset, utt = self.vad.feed_with_gate(chunk, self.onset_gate, protected=protected)
        else:
            onset, _ = self.onset_gate.feed(chunk, protected=protected)
            utt = self.vad.feed(chunk)
        if onset and protected and not self.runtime._cancel_event.is_set():
            self._recording_interruption = True
            self.runtime._dispatch_allowed.clear()
            emitted.append("voice_onset")

        if utt is not None:
            kind = self._finish_audio(utt, now)
            if kind:
                emitted.append(kind)
        return emitted

    def _finish_audio(self, utt: VADUtterance, now: float) -> str | None:
        self.onset_gate.reset()
        # A dispatch hold can belong to an earlier clip, even during a short tap.
        if self._recording_interruption:
            self._recording_interruption = False
            self._interruptions.append(_Interruption(utt))
            return "transcript_pending"
        if (self._busy or self._interruptions) and not self.runtime._cancel_event.is_set():
            # The VAD can accept a short pulse before the protected onset gate.
            return None
        self.queue.put_nowait(RuntimeEvent("voice_utterance", now, utt.pcm))
        return "voice_utterance"

    def resolve_interruption(self, clip: VADUtterance, transcript: str) -> None:
        """Cancel immediately on real speech, but deliver clips in recording order."""
        item = next((entry for entry in self._interruptions if entry.clip is clip), None)
        if item is None or item.confirmed:
            return

        now = time.monotonic()
        if is_filler_transcript(transcript):
            self._interruptions.remove(item)
            if not self._interruptions and not self._recording_interruption:
                self.runtime._dispatch_allowed.set()
        else:
            item.confirmed = True
            self.barge_in_count += 1
            self.runtime.trigger_voice_barge_in(now)

        while self._interruptions and self._interruptions[0].confirmed:
            ready = self._interruptions.pop(0)
            self.queue.put_nowait(RuntimeEvent("voice_onset", now))
            self.queue.put_nowait(RuntimeEvent("voice_utterance", now, ready.clip.pcm))

    def flush_audio(self, *, ts: float | None = None) -> bool:
        utt = self.vad.flush()
        return utt is not None and self._finish_audio(utt, ts if ts is not None else time.monotonic()) is not None

    def feed_screen_frame(self, image_bytes: bytes, *, ts: float | None = None) -> bool:
        """Feed a capture frame to `TileDiffDetector`; wakes the loop only when UI settles."""
        if not self.runtime.waiting_for_screen:
            return False
        now = ts if ts is not None else time.monotonic()
        _, _, settled = self.runtime.diff_detector.feed(image_bytes, now)
        if settled:
            self.screen_wake_count += 1
        return settled

    def notify_physical_takeover(self, *, ts: float | None = None) -> None:
        now = ts if ts is not None else time.monotonic()
        self.physical_nack_count += 1
        self._interruptions.clear()
        self._recording_interruption = False
        self.runtime.trigger_nack(now)
        # No audio captured before takeover may start a new episode after it.
        self.vad.reset()
        self.onset_gate.reset()
        while not self.queue.empty():
            event = self.queue.get_nowait()
            if event.kind == "shutdown":
                self.queue.put_nowait(event)
                return
        self.queue.put_nowait(RuntimeEvent("physical_nack", now))

    def request_shutdown(self) -> None:
        if self._interruptions or self._recording_interruption:
            self._interruptions.clear()
            self._recording_interruption = False
            self.runtime.trigger_nack()
        self.queue.put_nowait(RuntimeEvent("shutdown", time.monotonic()))

    async def run_until_shutdown(self, *, task_prefix: str = "live") -> list[EpisodeResult]:
        """Run the reactive loop until `request_shutdown()` is received."""
        turn_idx = 0
        interrupted_flag = False
        while True:
            ev = await self.queue.get()
            if ev.kind == "shutdown":
                break

            if ev.kind in ("voice_onset", "physical_nack"):
                interrupted_flag = True
                self._busy = False
                continue

            if ev.kind == "voice_utterance":
                pcm: bytes = ev.payload
                turn_idx += 1
                barge_note = (
                    "[VOICE BARGE-IN: previous pending actions were cancelled by user speech; "
                    "obey this new voice instruction in the same session, preserving completed UI state.]"
                    if interrupted_flag
                    else ""
                )
                interrupted_flag = False
                self._busy = True
                # Cancellation wakes the previous episode. A later clip may still
                # need to hold unsent actions in this one.
                if self._recording_interruption or self._interruptions:
                    self.runtime._dispatch_allowed.clear()
                try:
                    ep = await self.runtime.run_episode(
                        user_text=barge_note,
                        audio_pcm=pcm,
                        task_id=f"{task_prefix}-{turn_idx}",
                    )
                    self.episodes.append(ep)
                finally:
                    self._busy = False

        await self.runtime.flush_writes()
        return self.episodes

    async def run_with_injected_barge_in(
        self,
        *,
        initial_pcm: bytes,
        barge_in_pcm: bytes,
        barge_after_step: int = 2,
        task_id: str = "barge-in",
        task_title: str = "voice-barge-in",
        barge_utterance_hint: str = "",
    ) -> tuple[EpisodeResult, EpisodeResult]:
        """Deterministic live-API harness for testing mid-workflow voice barge-in.

        1. Starts `initial_pcm` in the active session.
        2. As soon as step `barge_after_step` finishes and step `barge_after_step + 1`
           begins streaming, injects real speech onset -> `trigger_voice_barge_in()`,
           aborting the in-flight request & cancelling pending actions via temporal fence.
        3. Preserves the SAME session & `ContextManager`, captures a fresh post-interrupt
           frame, and delivers `barge_in_pcm` so the model halts or pivots cleanly.
        """
        rt = self.runtime
        barge_fired = False

        def _trigger_on_next_stream(ev: StreamActionEvent, completed_steps: int) -> None:
            nonlocal barge_fired
            if not barge_fired and completed_steps >= barge_after_step and ev.kind in ("begin", "delta"):
                barge_fired = True
                self.barge_in_count += 1
                rt.trigger_voice_barge_in()

        ep1 = await rt.run_episode(
            user_text="",
            audio_pcm=initial_pcm,
            task_id=task_id,
            task_title=task_title,
            on_event=_trigger_on_next_stream,
        )
        # If the initial episode finished before step N+1 streamed, still exercise barge-in cleanly.
        if not barge_fired:
            self.barge_in_count += 1
            rt.trigger_voice_barge_in()

        # Same session, same ContextManager (Append-Only!), fresh frame + interrupting audio.
        note = (
            "[VOICE BARGE-IN: User interrupted mid-task with a new voice command; "
            "pending actions from the previous step were cancelled. Inspect the current screen "
            "and follow the new voice instruction strictly without re-doing discarded targets.]"
        )
        ep2 = await rt.run_episode(
            user_text=note,
            audio_pcm=barge_in_pcm,
            task_id=task_id,
            task_title=barge_utterance_hint or task_title,
        )
        return ep1, ep2
