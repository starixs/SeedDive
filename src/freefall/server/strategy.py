"""One user task, one route decision, one verified local move at a time."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from enum import Enum, auto

from ..brain.loop import RunResult
from ..clock import ActionTiming
from ..commands import Command, parse_line
from ..config import Config
from ..platforms import resolve_platform
from ..providers.raixis import RaixisProvider
from ..strategies import Strategy, candidates
from ..types import Frame

# Allow for a heartbeat, the accessibility read and a short animation.
READBACK_SECONDS = 4.0
ARROWS = frozenset(("left", "right", "up", "down"))


class Dispatch(Enum):
    SENT = auto()
    VIEW_CHANGED = auto()
    STOP = auto()


@dataclass(frozen=True)
class Observation:
    frame: Frame
    state: Any


def eligible(session, brain, text: str) -> dict[str, Strategy]:
    if (
        session.local
        or session.mode in ("dry-run", "guide")
        or not (
            resolve_platform(session.platform) == "macos"
            or (
                resolve_platform(session.platform) == "windows"
                and session.mode == "background"
                and session.private_capture
                and "input.single_window" in session.capabilities
            )
        )
        or not isinstance(brain.provider, RaixisProvider)
        or len(text) > 512
    ):
        return {}
    return candidates(text)


class Run:
    def __init__(self, brain, policy: Strategy, end: float):
        self.end = end
        self.brain = brain
        self.policy = policy
        self.session = brain.executor.s
        self.generation = self.session._frame_generation
        self.target = self.session.target_app
        self.completed = 0

    def active(self) -> bool:
        s = self.session
        focus = s.state.get("ax_focus") or {}
        return (
            isinstance(focus, dict)
            and focus.get("role") not in ("AXTextField", "AXTextArea", "AXSearchField", "AXComboBox")
            and not focus.get("context")
            and s.job is asyncio.current_task()
            and s.planning is self.brain
            and asyncio.get_running_loop().time() < self.end
            and not s._closed
            and not s.stopping
            and not s.guard_tripped()
            and not self.brain._stopping()
            and s.private_capture
            and s.mode == "background"
            and "input.single_window" in s.capabilities
            and s.target_app == self.target
            and s._frame_generation == self.generation
            and not s.frames_held
            and not s.state.get("held")
            and not self.brain.gate.held
        )

    def read(self, frame):
        if not frame or self.session.frame_hold(frame) or "captured" not in frame.meta:
            return None
        age = self.session.clock.now() - frame.t + (frame.meta["client_ts"] - frame.meta["captured"])
        # WindowServer can count the sharing indicator as a window. The Mac
        # client verifies the single real window at the point of dispatch.
        if not 0 <= age <= READBACK_SECONDS:
            return None
        table = self.session.elements.for_frame(frame.width, frame.height)
        if table is None or table.frame_seq != frame.seq:
            return None
        return self.policy.read(frame, table)

    async def observe(
        self, previous: Observation | None = None, move: str = "", *, after: int = -1
    ) -> Observation | None:
        """Never repeat an input while waiting for a coherent frame and AX table."""
        b = self.brain
        if previous:
            after = previous.frame.seq
        try:
            async with asyncio.timeout(READBACK_SECONDS):
                while self.active():
                    frame = b.ring.newest()
                    if not frame or frame.seq <= after or not frame.meta.get("meta_received"):
                        await b.ring.wait_for(
                            lambda f, after=after: f.seq > after and f.meta.get("meta_received"), READBACK_SECONDS
                        )
                        frame = b.ring.newest()
                    if not frame:
                        return None
                    after = frame.seq
                    await b.elements.wait_for(frame.seq, frame.width, frame.height)
                    if frame is not b.ring.newest() or not self.active():
                        continue
                    if previous:
                        # Server-side receive order cannot date a delayed screenshot.
                        at = b._last_posted_client_t
                        if at is None or frame.meta.get("captured", -1) <= at:
                            continue
                    state = self.read(frame)
                    # A moving tile can pass exactly through a cell centre and
                    # look like a settled board before the new tile appears.
                    if state is None or (previous and not self.policy.verified(previous.state, move, state)):
                        continue
                    return Observation(frame, state)
        except TimeoutError:
            pass
        return None

    def current(self, observation: Observation) -> bool:
        if not self.active():
            return False
        latest = self.brain.ring.newest()
        return latest is not None and latest.seq >= observation.frame.seq and self.read(latest) == observation.state

    async def press(self, observation: Observation, move: str) -> Dispatch:
        b = self.brain
        if move not in ARROWS or not self.active():
            return Dispatch.STOP
        frame = b.ring.newest()
        if frame is not observation.frame:
            # Computation raced a capture. A fresh decision must first prove
            # that the user did not change the state under us.
            return Dispatch.VIEW_CHANGED
        if not self.current(observation):
            return Dispatch.STOP
        b.table = b.elements.latest
        cmd = parse_line(f"press {move}", width=frame.width, height=frame.height)
        if not isinstance(cmd, Command):
            return Dispatch.STOP
        timing = ActionTiming.unplanned(1, self.completed + 1, cmd.raw, frame.t, b.clock.now())
        b.executor.strategy_guard = lambda: self.current(observation)
        try:
            await b._dispatch(cmd, timing, frame)
        finally:
            b.executor.strategy_guard = None
        if not self.active() or timing.extra.get("verdict") != "allow" or timing.extra.get("skipped"):
            return Dispatch.STOP
        error = timing.extra.get("error")
        if error == "strategy_frame_advanced":
            return Dispatch.VIEW_CHANGED
        if error or self.session.sent_cmd_id != timing.extra.get("cmd_id"):
            return Dispatch.STOP
        return Dispatch.SENT

    async def play(self) -> RunResult:
        observation = await self.observe()
        if observation is None:
            return RunResult("unverified", error=self.policy.instructions)
        decision_started = self.brain.clock.now()
        while self.active():
            if result := self.policy.result(observation.state):
                return RunResult("done", result, turns=1, commands=self.completed)
            if self.completed >= self.policy.max_steps:
                return RunResult("stopped", "已达本次任务的操作上限。")
            move = await asyncio.to_thread(self.policy.choose, observation.state)
            if move is None:
                return RunResult("stopped", "当前局面没有可行的移动。")
            dispatch = await self.press(observation, move)
            if dispatch is Dispatch.VIEW_CHANGED:
                if self.brain.clock.now() - decision_started < READBACK_SECONDS:
                    fresh = await self.observe(after=observation.frame.seq)
                    if fresh is not None and fresh.state == observation.state:
                        observation = fresh
                        continue
                return RunResult("stopped", "按键前局面发生变化或未稳定。")
            if dispatch is Dispatch.STOP:
                return RunResult("stopped", "目标已变化、操作被中断或按键未获确认。")
            updated = await self.observe(observation, move)
            if updated is None:
                return RunResult("unverified", error=f"第 {self.completed + 1} 步按键后未能核实新局面，已停止。")
            observation = updated
            self.completed += 1
            decision_started = self.brain.clock.now()
        return RunResult("stopped")


async def execute(brain, text: str, options: dict[str, Strategy], deadline: asyncio.Timeout) -> RunResult:
    s = brain.executor.s
    if not s.private_capture or s.mode != "background":
        return RunResult("asked", next(iter(options.values())).instructions)
    if "input.single_window" not in s.capabilities:
        return RunResult("asked", "当前客户端不能核对接收按键的窗口，请先更新 StarDive。")
    generation, target = s._frame_generation, s.target_app
    choice = await brain.provider.select_strategy(text, list(options))
    if (
        brain._stopping()
        or s.stopping
        or s._frame_generation != generation
        or s.frames_held
        or s.target_app != target
        or deadline.expired()
    ):
        return RunResult("stopped")
    if choice not in options:
        return RunResult("asked", "锐识未确认连续操作目标，请说明游戏和希望达成的目标。")
    policy = options[choice]
    # Only extend the default task deadline. Preserve a user's explicit limit.
    end = asyncio.get_running_loop().time() + policy.max_seconds
    if "max_seconds" in s.cfg.named or s.cfg.max_seconds != Config.max_seconds:
        when = deadline.when()
        if when is not None:
            end = min(end, when)
    deadline.reschedule(end)
    brain.task = text
    with brain.acting():
        try:
            run = Run(brain, policy, end)
            result = await run.play()
            brain._log("run_done", status=result.status, commands=run.completed, turns=1)
            return result
        finally:
            await brain._let_go_bounded("strategy ended")
            brain.executor.release_all()
