"""Run adversarial Live event schedules through the agent with an in-memory client."""

from __future__ import annotations

import argparse
import asyncio
import json
import random
from collections import Counter
from contextlib import nullcontext
from io import BytesIO

from PIL import Image

from freefall.capture.ring import FrameRing
from freefall.live import LIVE_VENDORS
from freefall.live.agent import LiveAgent
from freefall.live.base import LiveEvent
from freefall.live.fake import FakeLiveBackend
from freefall.types import Frame

CLEANUP_TIMEOUT_S = 3
SCENARIOS = ("interrupt", "cancel", "redelivery", "lost_reply", "frame_burst")


class Fixture:
    """Barriers allow cancellation on either side of the simulated state change."""

    def __init__(self):
        self.ring = FrameRing()
        self.clock = self
        self.acting = self.stopping = self._closed = False
        self.labels = []
        self.actions = []
        self.final = []
        self.events = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.changed = asyncio.Event()
        self.finish = asyncio.Event()

    def now(self):
        return len(self.events) / 1000

    async def label(self, value):
        self.labels.append(value)

    async def emit(self, kind, **data):
        self.events.append(kind)
        if kind == "live.transcript" and data.get("final") and data["role"] == "agent":
            self.final.append(data["text"])

    def live_turn(self):
        return nullcontext(True)

    async def live_act(self, lines):
        self.entered.set()
        await self.release.wait()
        self.actions.extend(lines)
        self.events.append("changed")
        self.changed.set()
        await self.finish.wait()
        return [f"{line} (ok)" for line in lines]


class Wire(FakeLiveBackend):
    max_fps = 1000.0

    def __init__(self):
        super().__init__(script=[])
        self.replies = []
        self.sent = []
        self.frame_ready = asyncio.Event()
        self.drop = False

    async def send_frame(self, frame, note=""):
        self.sent.append(frame.seq)
        self.frame_ready.set()
        return True

    async def send_tool_result(self, call_id, name, result):
        if self.drop:
            self.drop = False
            raise ConnectionError("simulated lost delivery")
        self.replies.append((call_id, result["ok"]))


async def settle(agent):
    while agent.tasks:
        # Cancelling gather waits for every worker's cancellation handler.
        # Let the deadline interrupt this wait, then cancel tools explicitly.
        await asyncio.shield(asyncio.gather(*agent.tasks, return_exceptions=True))
        await asyncio.sleep(0)


async def frames(agent, fx, wire, phase, rng):
    """Hold the producer between bursts so only the newest frame is useful."""
    pump = asyncio.create_task(agent._frames())
    latest = []
    try:
        for j in range(phase + 2):
            for _ in range(rng.randint(2, 6)):
                buf = BytesIO()
                Image.new("RGB", (96, 64), "black" if j % 2 else "white").save(buf, "JPEG")
                fx.ring.push(Frame(buf.getvalue(), 96, 64, fx.now()))
            latest.append(fx.ring.seq)
            await wire.frame_ready.wait()
            wire.frame_ready.clear()
            fx.events.append("frame")
        return wire.sent == latest
    finally:
        pump.cancel()
        await asyncio.gather(pump, return_exceptions=True)


async def calls(agent, fx, wire, scenario, phase, rng):
    cid = f"call-{rng.randrange(1000)}"
    event = LiveEvent("tool_call", call_id=cid, name="act", args={"lines": ["press tab"]})
    wire.drop = scenario == "lost_reply"
    await agent._on_event(event)
    if phase >= 1:
        await fx.entered.wait()
    if phase >= 2:
        fx.release.set()
        await fx.changed.wait()
    if phase >= 3:
        fx.finish.set()
        await settle(agent)
    fx.events.append(scenario)
    retries = 0

    def counts():
        return len(wire.replies), len(agent.metrics.errors)

    # Two replies to one retry can hide a missing reply to the previous one.
    lost = scenario == "lost_reply"
    delivered = int(phase == 3 and not lost)
    errors = int(phase == 3 and lost)
    on_time = counts() == (delivered, errors)
    if scenario == "cancel":
        await agent._on_event(LiveEvent("tool_cancel", args={"ids": [cid]}))
    else:
        retries = rng.randint(1, 4)
        for _ in range(retries):
            await agent._on_event(event)
            if phase == 3:
                delivered += 1
            on_time &= counts() == (delivered, errors)
    fx.release.set()
    fx.finish.set()
    await settle(agent)
    # Redelivery after the task was removed must use the cached answer, even
    # after cancellation or a transport error while sending the first reply.
    before_replay, errors = counts()
    on_time &= errors == int(lost)
    await agent._on_event(event)
    await settle(agent)
    actions = 0 if scenario == "cancel" and phase < 2 else 1
    success = scenario != "cancel" or phase == 3
    if fx.actions != ["press tab"] * actions or wire.replies != [(cid, success)] * (before_replay + 1):
        return False
    if scenario == "cancel":
        return on_time and before_replay == delivered and not agent.metrics.errors
    # Only phase 3 sends retries after the original answer is cached.
    cached = retries if phase == 3 else 0
    if scenario == "redelivery":
        return on_time and before_replay == 1 + cached and not agent.metrics.errors
    if before_replay != cached:
        return False
    # Same command with a fresh ID is a new request, even on this connection.
    fresh = LiveEvent("tool_call", call_id=f"{cid}-next", name="act", args={"lines": ["press tab"]})
    fx.events.append("fresh_call")
    await agent._on_event(fresh)
    await settle(agent)
    return (
        on_time
        and fx.actions == ["press tab", "press tab"]
        and wire.replies[before_replay:] == [(cid, True), (fresh.call_id, True)]
        and len(agent.metrics.errors) == 1
    )


async def trial(scenario, phase, seed):
    rng = random.Random(seed)
    fx, wire = Fixture(), Wire()
    agent = LiveAgent(fx, wire, None, None, idle_gap_s=0)
    passed = False
    fault = None
    try:
        async with asyncio.timeout(3):
            if scenario == "interrupt":
                fragments = ["First ", "answer ", "is ", "obsolete."]
                split = rng.randint(1, phase + 1)
                for text in fragments[:split]:
                    await agent._on_event(LiveEvent("transcript_out", text=text))
                await agent._on_event(LiveEvent("activity", active=True))
                await agent._on_event(LiveEvent("transcript_in", text="Stop", final=True))
                await agent._on_event(LiveEvent("interrupted"))
                if phase % 2:
                    await agent._on_event(LiveEvent("turn_complete"))
                await agent._on_event(LiveEvent("transcript_out", text="Fresh."))
                await agent._on_event(LiveEvent("turn_complete"))
                passed = (
                    fx.final == ["Fresh."]
                    and not fx.actions
                    and agent.metrics.interrupts == 1
                    and agent.user_text == "Stop"
                )
            elif scenario == "frame_burst":
                passed = await frames(agent, fx, wire, phase, rng)
            else:
                passed = await calls(agent, fx, wire, scenario, phase, rng)
    except TimeoutError:
        fault = "timeout"
    finally:
        # Closing the agent must not add another effect or reply after scoring.
        counts = len(fx.actions), len(wire.replies)
        try:
            async with asyncio.timeout(CLEANUP_TIMEOUT_S):
                await agent.close()
                await settle(agent)
        except TimeoutError:
            passed = False
            fault = fault or "cleanup_timeout"
            agent.cancel_tools()
            await asyncio.sleep(0)
        except asyncio.CancelledError:
            agent.cancel_tools()
            raise
        if counts != (len(fx.actions), len(wire.replies)):
            passed = False
    return dict(
        scenario=scenario,
        phase=phase,
        seed=seed,
        passed=passed,
        fault=fault,
        changes=len(fx.actions),
        replies=len(wire.replies),
        reply_ids=[cid for cid, _ in wire.replies],
        repeated=agent.repeated_calls,
        dropped_replies=len(agent.metrics.errors),
        frames_seen=fx.ring.seq,
        frames_sent=len(wire.sent),
        final_replies=len(fx.final),
        events=list(fx.events),
    )


async def run(names, seeds):
    trials = [await trial(name, phase, seed) for name in names for phase in range(4) for seed in seeds]
    return dict(
        schema="live-events-v1",
        synthetic=True,
        vendor_sessions={name: "not_run" for name in sorted(set(LIVE_VENDORS.values()) - {"fake"})},
        total=len(trials),
        passed=sum(r["passed"] for r in trials),
        failed_by_scenario=Counter(r["scenario"] for r in trials if not r["passed"]),
        trials=trials,
    )


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--scenario", choices=SCENARIOS)
    p.add_argument("--seed", type=int, action="append")
    args = p.parse_args(argv)
    data = asyncio.run(run([args.scenario] if args.scenario else SCENARIOS, args.seed or [1, 2, 3]))
    print(json.dumps(data, indent=2))
    return int(data["passed"] != data["total"])


if __name__ == "__main__":
    raise SystemExit(main())
