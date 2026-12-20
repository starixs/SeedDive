import asyncio
import json

import pytest

from scripts import bench_live_events as events


@pytest.mark.parametrize("scenario", events.SCENARIOS)
@pytest.mark.parametrize("phase", range(4))
def test_replaying_the_same_schedule_is_stable(scenario, phase):
    a = asyncio.run(events.trial(scenario, phase, 4))
    b = asyncio.run(events.trial(scenario, phase, 4))
    assert a == b and a["passed"] and a["fault"] is None
    if scenario == "cancel":
        assert a["changes"] == int(phase >= 2)
        assert a["replies"] == (2 if phase == 3 else 1)
    elif scenario == "interrupt":
        assert a["final_replies"] == 1 and a["changes"] == 0
    elif scenario == "frame_burst":
        assert a["frames_sent"] == phase + 2 < a["frames_seen"]
    else:
        assert a["changes"] == (2 if scenario == "lost_reply" else 1)
        assert a["repeated"] >= 2 and a["replies"] >= 2
        assert a["dropped_replies"] == int(scenario == "lost_reply")


@pytest.mark.parametrize("late", [False, True], ids=["lost", "delayed-until-cancel"])
def test_replay_cannot_mask_a_missing_or_late_original_reply(monkeypatch, late):
    send = events.Wire.send_tool_result
    dispatch = events.LiveAgent._on_event
    held = []

    async def hold_first(self, call_id, name, result):
        if not held:
            held.append((call_id, name, result))
            return
        await send(self, call_id, name, result)

    async def cancel(self, event):
        if late and event.kind == "tool_cancel":
            await send(self.backend, *held[0])
        await dispatch(self, event)

    monkeypatch.setattr(events.Wire, "send_tool_result", hold_first)
    monkeypatch.setattr(events.LiveAgent, "_on_event", cancel)
    result = asyncio.run(events.trial("cancel", 3, 4))
    assert result["reply_ids"] == [held[0][0]] * (2 if late else 1)
    assert not result["passed"]


@pytest.mark.parametrize("phase", range(4))
def test_extra_reply_on_cancel_is_detected(monkeypatch, phase):
    original = events.LiveAgent._on_event

    async def extra_reply(self, event):
        await original(self, event)
        if event.kind == "tool_cancel":
            self.backend.replies.append((event.args["ids"][0], phase == 3))

    monkeypatch.setattr(events.LiveAgent, "_on_event", extra_reply)
    result = asyncio.run(events.trial("cancel", phase, 4))
    assert result["replies"] == (3 if phase == 3 else 2)
    assert not result["passed"]


@pytest.mark.parametrize("stall", ["close", "worker"])
def test_stuck_cleanup_fails_one_trial_and_continues(monkeypatch, stall):
    close = events.LiveAgent.close
    agents = []
    workers = []
    next_trial = asyncio.Event()

    async def stuck_worker(agent):
        try:
            await asyncio.Event().wait()
        finally:
            # Cancellation itself cannot finish until the next trial runs.
            async with asyncio.timeout(1):
                await next_trial.wait()
            agent.s.events.append("late")

    async def slow_shutdown(agent):
        agents.append(agent)
        await close(agent)
        if len(agents) == 1:
            if stall == "close":
                await asyncio.Event().wait()
            worker = asyncio.create_task(stuck_worker(agent))
            agent.tasks.add(worker)
            worker.add_done_callback(agent.tasks.discard)
            workers.append(worker)
        else:
            next_trial.set()

    async def run():
        async with asyncio.timeout(2):
            report = await events.run(["interrupt"], [4])
            await asyncio.sleep(0)
            assert all(worker.cancelled() for worker in workers)
            return report

    monkeypatch.setattr(events.LiveAgent, "close", slow_shutdown)
    monkeypatch.setattr(events, "CLEANUP_TIMEOUT_S", 0.01)
    report = asyncio.run(run())
    first, *rest = report["trials"]
    assert len(agents) == 4 and len(workers) == int(stall == "worker")
    assert first["fault"] == "cleanup_timeout" and not first["passed"]
    assert ("late" in agents[0].s.events) == (stall == "worker")
    assert "late" not in first["events"]
    assert report["failed_by_scenario"] == {"interrupt": 1}
    assert report["passed"] == 3 and all(t["passed"] and t["fault"] is None for t in rest)


def test_late_reply_during_cleanup_is_detected(monkeypatch):
    original = events.LiveAgent.close

    async def faulty(self):
        self.backend.replies.append(self.backend.replies[-1])
        await original(self)

    monkeypatch.setattr(events.LiveAgent, "close", faulty)
    result = asyncio.run(events.trial("cancel", 0, 4))
    assert result["replies"] == 2 and not result["passed"]


@pytest.mark.parametrize("scenario", ["redelivery", "lost_reply"])
@pytest.mark.parametrize("hold", [1, 2], ids=["original", "first-retry"])
def test_batching_two_replies_on_one_retry_is_detected(monkeypatch, scenario, hold):
    send = events.Wire.send_tool_result
    dispatch = events.LiveAgent._on_event
    attempts = []

    async def delay(self, call_id, name, result):
        attempts.append(result)
        if len(attempts) != hold:
            await send(self, call_id, name, result)

    async def flush(self, event):
        if len(attempts) == hold:
            await self._reply(event, attempts[-1])
        await dispatch(self, event)

    control = asyncio.run(events.trial(scenario, 3, 4))
    monkeypatch.setattr(events.Wire, "send_tool_result", delay)
    monkeypatch.setattr(events.LiveAgent, "_on_event", flush)
    result = asyncio.run(events.trial(scenario, 3, 4))
    assert control["passed"] and not result["passed"]
    assert result["reply_ids"] == control["reply_ids"]
    assert result["dropped_replies"] == control["dropped_replies"]


@pytest.mark.parametrize("phase", range(4))
def test_lost_reply_must_be_reported_before_replay(monkeypatch, phase):
    reply = events.LiveAgent._reply
    held = []

    async def late_error(self, event, result):
        dropping = self.backend.drop
        await reply(self, event, result)
        if dropping:
            held.append(self.metrics.errors.pop())
        elif held:
            self.metrics.errors.append(held.pop())

    monkeypatch.setattr(events.LiveAgent, "_reply", late_error)
    result = asyncio.run(events.trial("lost_reply", phase, 4))
    assert not held and result["dropped_replies"] == 1 and result["changes"] == 2
    assert not result["passed"]


@pytest.mark.parametrize("phase", range(3))
def test_retry_cannot_answer_before_the_running_call_finishes(monkeypatch, phase):
    send = events.Wire.send_tool_result
    dispatch = events.LiveAgent._on_event

    async def early(self, event):
        await dispatch(self, event)
        if self.repeated_calls == 1:
            await send(self.backend, event.call_id, event.name, {"ok": True})

    async def skip_original(self, call_id, name, result):
        monkeypatch.setattr(events.Wire, "send_tool_result", send)

    monkeypatch.setattr(events.LiveAgent, "_on_event", early)
    monkeypatch.setattr(events.Wire, "send_tool_result", skip_original)
    result = asyncio.run(events.trial("redelivery", phase, 1))
    assert result["changes"] == 1 and result["replies"] == 2
    assert not result["passed"]


def test_duplicate_mutation_is_detected(monkeypatch):
    orig = events.Fixture.live_act

    async def faulty(self, lines):
        result = await orig(self, lines)
        self.actions.extend(lines)
        return result

    monkeypatch.setattr(events.Fixture, "live_act", faulty)
    result = asyncio.run(events.trial("lost_reply", 2, 6))
    assert not result["passed"] and result["changes"] == 2


def test_answer_cache_keyed_by_arguments_is_detected(monkeypatch):
    original = events.LiveAgent.tool_act
    cache = {}

    async def faulty(self, lines):
        key = ("act", tuple(lines))
        if key not in cache:
            cache[key] = await original(self, lines)
        return cache[key]

    monkeypatch.setattr(events.LiveAgent, "tool_act", faulty)
    result = asyncio.run(events.trial("lost_reply", 0, 6))
    assert not result["passed"] and result["changes"] == 1 and result["replies"] == 2


def test_second_reply_must_use_its_own_id(monkeypatch):
    original = events.Wire.send_tool_result

    async def faulty(self, call_id, name, result):
        if self.replies:
            call_id = self.replies[0][0]
        await original(self, call_id, name, result)

    monkeypatch.setattr(events.Wire, "send_tool_result", faulty)
    result = asyncio.run(events.trial("lost_reply", 2, 6))
    assert not result["passed"] and result["changes"] == result["replies"] == 2


def test_late_fragment_of_interrupted_answer_is_detected(monkeypatch):
    original = events.LiveAgent._on_event

    async def faulty(self, event):
        await original(self, event)
        if event.kind == "interrupted":
            await original(self, events.LiveEvent("transcript_out", text="obsolete."))

    monkeypatch.setattr(events.LiveAgent, "_on_event", faulty)
    result = asyncio.run(events.trial("interrupt", 0, 6))
    assert not result["passed"] and result["final_replies"] == 1


def test_reordered_frames_are_detected_even_if_counts_match(monkeypatch):
    original = events.Wire.send_frame

    async def faulty(self, frame, note=""):
        sent = await original(self, frame, note)
        if len(self.sent) == 2:
            self.sent.reverse()
        return sent

    monkeypatch.setattr(events.Wire, "send_frame", faulty)
    result = asyncio.run(events.trial("frame_burst", 0, 6))
    assert not result["passed"] and result["frames_sent"] == 2


def test_late_duplicate_after_fresh_call_is_detected(monkeypatch):
    original = events.Wire.send_tool_result

    async def faulty(self, call_id, name, result):
        await original(self, call_id, name, result)
        if len(self.replies) == 2:
            self.replies.append(self.replies[0])

    monkeypatch.setattr(events.Wire, "send_tool_result", faulty)
    result = asyncio.run(events.trial("lost_reply", 0, 6))
    a, b, c = result["reply_ids"]
    assert not result["passed"] and a != b and a == c


def test_cached_reply_cannot_leak_between_trials():
    async def go():
        stopped = await events.trial("cancel", 0, 1)
        fresh = await events.trial("redelivery", 0, 1)
        return stopped, fresh

    a, b = asyncio.run(go())
    assert a["changes"] == 0 and b["changes"] == 1 and a["passed"] and b["passed"]


def test_cli_can_repeat_one_scenario(capsys):
    assert events.main(["--scenario", "redelivery", "--seed", "8"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["synthetic"] and d["passed"] == d["total"] == 4
    assert not d["failed_by_scenario"]
    assert set(d["vendor_sessions"].values()) == {"not_run"}
