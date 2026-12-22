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
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, Sequence

from .adapters.base import ModelSessionAdapter, TurnTelemetry
from .audio import pcm16_to_wav
from .context import CompactionPolicy, ContextManager
from .dsl import ActionCommand, DSLStreamParser, StreamActionEvent
from .vision import (
    ClickCalibration,
    ScaledFrame,
    TileDiffDetector,
    check_roi_mutation,
    scale_frame,
)


@dataclass
class ExecReceipt:
    ok: bool
    status: str  # "ok" | "skipped_stale_context" | "skipped_roi_mutated" | "error"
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
    async def execute(self, cmd: ActionCommand, *, x_norm: int | None = None, y_norm: int | None = None) -> ExecReceipt: ...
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
        self.settle_delay_s = settle_delay_s
        self.on_step = on_step

        self.diff_detector = TileDiffDetector()
        self._last_interrupt_ts: float = 0.0
        self._cancel_event = asyncio.Event()
        self._bg_writes: list[asyncio.Task[Any]] = []

    def trigger_nack(self, ts: float | None = None) -> None:
        """Human physical takeover (mouse/key): record fence & abort in-flight request."""
        self._last_interrupt_ts = ts if ts is not None else time.monotonic()
        self._cancel_event.set()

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
    ) -> EpisodeResult:
        t_ep0 = time.monotonic()
        self.clear_nack()
        self.context.set_task(task_id, task_title or user_text or "voice-task", "active")
        await self.adapter.open(self.context.system_prompt)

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

        for _ in range(self.max_steps):
            if self._cancel_event.is_set():
                result.final_status = "cancelled"
                break

            frame = await self.env.capture_frame(tier=next_tier)
            next_tier = "cruise"
            cursor = self.env.current_cursor_norm()
            wav = pcm16_to_wav(pending_pcm) if pending_pcm else None

            turn_rec = self.context.start_turn(
                user_text=pending_text,
                frame=frame,
                audio_wav=wav,
                cursor_norm=cursor,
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

            async for delta in self.adapter.stream_turn(
                context=self.context,
                frame=frame,
                user_text=step_user_text,
                audio_pcm=step_audio_pcm,
                audio_wav=wav,
                cancel_event=self._cancel_event,
            ):
                raw_chunks.append(delta)
                evs = parser.feed(delta)
                for ev in evs:
                    stream_events.append(ev)
                    self.env.on_stream_event(ev)
                    if ev.kind == "ready" and ev.command is not None:
                        if first_action_ms is None:
                            first_action_ms = (time.monotonic() - t_step0) * 1000.0
                        cmd = ev.command
                        commands.append(cmd)
                        rcpt, ctl = await self._execute_command(cmd, frame)
                        receipts.append(rcpt)
                        if ctl == "inspect":
                            next_tier = "inspect"
                        elif ctl.startswith("recall:"):
                            recalled_frame = self.context.recall_frame(int(ctl.split(":", 1)[1]))
                        elif ctl == "done":
                            terminal_status = "done"
                            terminal_text = cmd.args.get("text", "")
                        elif ctl == "asked":
                            terminal_status = "asked"
                            terminal_text = cmd.args.get("text", "")
                        elif ctl == "cancelled":
                            terminal_status = "cancelled"
                            break
                if terminal_status is not None or self._cancel_event.is_set():
                    break

            if self._cancel_event.is_set():
                for cev in parser.cancel("nack"):
                    stream_events.append(cev)
                    self.env.on_stream_event(cev)
                terminal_status = "cancelled"
            else:
                for fev in parser.finish():
                    stream_events.append(fev)
                    self.env.on_stream_event(fev)
                    if fev.kind == "ready" and fev.command is not None:
                        if first_action_ms is None:
                            first_action_ms = (time.monotonic() - t_step0) * 1000.0
                        cmd = fev.command
                        commands.append(cmd)
                        rcpt, ctl = await self._execute_command(cmd, frame)
                        receipts.append(rcpt)
                        if ctl == "inspect":
                            next_tier = "inspect"
                        elif ctl.startswith("recall:"):
                            recalled_frame = self.context.recall_frame(int(ctl.split(":", 1)[1]))
                        elif ctl == "done":
                            terminal_status = "done"
                            terminal_text = cmd.args.get("text", "")
                        elif ctl == "asked":
                            terminal_status = "asked"
                            terminal_text = cmd.args.get("text", "")

            raw_text = "".join(raw_chunks)
            tel = self.adapter.last_telemetry
            last_receipt_str = "; ".join(
                f"{c.verb}->{r.status}" + (f"({r.detail})" if r.detail else "")
                for c, r in zip(commands, receipts)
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
                result.final_status = "error"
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
                await asyncio.sleep(self.settle_delay_s)
        else:
            result.final_status = "max_steps"

        await self.flush_writes()
        self.context.set_task(task_id, task_title or user_text or "voice-task", result.final_status)
        result.total_ms = (time.monotonic() - t_ep0) * 1000.0
        return result

    async def _execute_command(self, cmd: ActionCommand, source_frame: ScaledFrame) -> tuple[ExecReceipt, str]:
        # Temporal fence: never deliver input derived from a frame older than human takeover.
        if source_frame.frame_ts < self._last_interrupt_ts or self._cancel_event.is_set():
            return ExecReceipt(ok=False, status="skipped_stale_context", detail="frame_ts < last_interrupt_ts"), "cancelled"

        if cmd.verb == "inspect":
            return ExecReceipt(ok=True, status="ok", detail="scheduled_2048_inspect"), "inspect"

        if cmd.verb == "note":
            self.context.add_note(cmd.args.get("text", ""))
            return ExecReceipt(ok=True, status="ok", detail="note_saved"), "continue"

        if cmd.verb == "load_history":
            step_id = int(cmd.args["step_id"])
            return ExecReceipt(ok=True, status="ok", detail=f"recall_{step_id}"), f"recall:{step_id}"

        if cmd.verb == "done":
            return ExecReceipt(ok=True, status="ok", detail=cmd.args.get("text", "")), "done"

        if cmd.verb == "ask":
            return ExecReceipt(ok=True, status="ok", detail=cmd.args.get("text", "")), "asked"

        if cmd.verb == "wait":
            requested_ms = float(cmd.args.get("ms", 300))
            elapsed_ms = max(0.0, (time.monotonic() - source_frame.frame_ts) * 1000.0)
            remaining_ms = max(0.0, requested_ms - elapsed_ms)
            if remaining_ms > 0:
                await asyncio.sleep(remaining_ms / 1000.0)
            env_rcpt = await self.env.execute(cmd)
            detail = f"requested={requested_ms:.0f}ms credit={elapsed_ms:.0f}ms slept={remaining_ms:.0f}ms"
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
