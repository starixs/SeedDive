"""Per-task updates on one connection, using the real in-memory task store."""

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest

from freefall.config import Config
from freefall.live.agent import LiveAgent
from freefall.live.fake import FakeLiveBackend
from freefall.providers.fake import FakeProvider
from freefall.server.session import Session
from freefall.types import Frame


def app_fields(mcp):
    """An MCP task record (or list) as the app sees it: MCP adds `outcome`
    (public #1164), task.updated does not."""
    if isinstance(mcp, list):
        return [app_fields(t) for t in mcp]
    return {k: v for k, v in mcp.items() if k != "outcome"}


@asynccontextmanager
async def session():
    s = Session(Config(provider="fake", decider="fake"), ws=object())
    s.emit = AsyncMock()
    try:
        yield s
    finally:
        await s.close()


def take_updates(s):
    rows = [call.kwargs for call in s.emit.await_args_list if call.args == ("task.updated",)]
    s.emit.reset_mock()
    return rows


def test_new_task_does_not_replay_completed_tasks_or_read_their_notes():
    async def run():
        async with session() as s:
            old = s.tasks.add("first")
            s.tasks.done(old.id)
            await s.publish_tasks()
            assert take_updates(s) == app_fields(await s.call("tasks"))

            new = s.tasks.add("second")
            with patch.object(s.tasks, "notes", wraps=s.tasks.notes) as notes:
                await s.publish_tasks()
                await s.publish_tasks()
                notes.assert_called_once_with(new.id)
            first, second = app_fields(await s.call("tasks"))
            assert first["state"] == "done" and second["state"] == "active"
            assert take_updates(s) == [second]

    asyncio.run(run())


def test_updates_include_both_sides_of_a_switch_and_note_and_origin_changes():
    async def run():
        async with session() as s:
            first = s.tasks.add("first")
            second = s.tasks.add("second")
            await s.publish_tasks()
            assert take_updates(s) == app_fields(await s.call("tasks"))
            s.tasks.activate(second.id)
            await s.publish_tasks()
            assert take_updates(s) == app_fields(await s.call("tasks"))

            s.tasks.note_for(first.id, "note on the queued task")
            await s.publish_tasks()
            assert take_updates(s) == [app_fields(await s.call("task_status", id=first.id))]
            s.user_tasks.add(second.id)
            await s.publish_tasks()
            assert take_updates(s) == [app_fields(await s.call("task_status", id=second.id))]

            for op, state in [("task.dismiss", "stopped"), ("task.finish", "done")]:
                await s.receive(json.dumps({"type": op, "data": {"task_id": first.id}}))
                row = app_fields(await s.call("task_status", id=first.id))
                assert row["state"] == state
                assert take_updates(s) == [row]

    asyncio.run(run())


def test_retry_only_the_undelivered_task():
    async def run():
        async with session() as s:
            s.tasks.add("first")
            pending = s.tasks.add("second")
            s.emit.side_effect = [None, ConnectionError]
            with pytest.raises(ConnectionError):
                await s.publish_tasks()
            take_updates(s)
            s.emit.side_effect = None
            await s.publish_tasks()
            assert take_updates(s) == [s.describe(pending)]

    asyncio.run(run())


def test_note_added_during_delivery_survives_cancellation():
    async def run():
        async with session() as s:
            task = s.tasks.add("first")
            await s.publish_tasks()
            take_updates(s)
            s.tasks.note("one")
            entered = asyncio.Event()

            async def blocked(*args, **kwargs):
                entered.set()
                await asyncio.Future()

            s.emit.side_effect = blocked
            async with asyncio.timeout(3):
                sending = asyncio.create_task(s.publish_tasks())
                await entered.wait()
                s.tasks.note("two")
                retry = asyncio.create_task(s.publish_tasks())
                await asyncio.sleep(0)
                assert s.emit.await_count == 1
                s.emit.side_effect = None
                sending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await sending
                await retry
            assert [row["notes"] for row in take_updates(s)] == [["one"], ["one", "two"]]
            assert s.tasks.notes(task.id) == ["one", "two"]

    asyncio.run(run())


def test_live_status_reads_notes_only_for_the_last_eight_in_task_order():
    async def run():
        async with session() as s:
            agent = LiveAgent(s, None, None, None)
            assert await agent.tool_task() == {"ok": True, "tasks": []}
            for i in range(12):
                t = s.tasks.add(str(i))
                s.tasks.note(str(i), t.id)
            expected = (await s.call("tasks"))[-8:]
            with patch.object(s.tasks, "notes", wraps=s.tasks.notes) as notes:
                assert await agent.tool_task() == {"ok": True, "tasks": expected}
                assert notes.call_count == len(expected)

    asyncio.run(run())


@pytest.mark.parametrize(
    ("verb", "outcome", "ending"),
    [("say", "needs_input", "needs user input"), ("done", "completed", "ended (done)"), ("say", None, None)],
)
def test_live_reports_the_outcome_of_a_delegated_task(monkeypatch, verb, outcome, ending):
    # The same text can be a question or a completed task's summary.
    planner = FakeProvider(script=f'{verb} "Which folder?"\n')
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    async def run():
        async with session() as s:
            s.request = AsyncMock(return_value={"ok": True})
            s.ring.push(Frame(b"test", 80, 60, s.clock.now()))
            backend = FakeLiveBackend()
            backend.send_text = AsyncMock()
            agent = LiveAgent(s, backend, None, None)
            reply = await agent.tool_task("delegate", "Prepare the draft")
            key = reply["task_id"]
            if outcome is None:
                # The client reactivates the task before the old watcher wakes up.
                s.job.add_done_callback(lambda _: s.tasks.activate(key))
            await asyncio.gather(s.job, *agent.delegates)

            expected = await s.call("task_status", id=key)
            assert expected["outcome"] == outcome
            update = take_updates(s)[-1]
            assert update == {
                **app_fields(expected),
                "state": "done",
                **({"needs_input": True} if verb == "say" else {}),
            }
            assert await agent.tool_task("status") == {"ok": True, "tasks": [expected]}
            if ending is None:
                assert expected["state"] == "active"
                backend.send_text.assert_not_awaited()
            else:
                backend.send_text.assert_awaited_once_with(
                    f"[StarDive note] Delegated task #{key} {ending}: Which folder?"
                )

            await s.receive(json.dumps({"type": "task.dismiss", "data": {"task_id": key}}))
            assert (await agent.tool_task("status"))["tasks"][0]["outcome"] == "stopped"

    asyncio.run(run())


def test_routine_payload_goes_out_even_after_done_was_sent():
    # Dev keeps a routine candidate on the completed task's update (#539 port):
    # the delta must not swallow it because "done" was already published.
    from types import SimpleNamespace

    async def run():
        async with session() as s:
            t = s.tasks.add("first")
            s.tasks.done(t.id)
            await s.publish_tasks()
            assert "routine" not in take_updates(s)[0]
            candidate = SimpleNamespace(payload=lambda: {"steps": ["click 1 2"]})
            await s.publish_tasks(t.id, candidate)
            (row,) = take_updates(s)
            assert row["task_id"] == t.id and row["routine"] == {"steps": ["click 1 2"]}
            await s.publish_tasks()
            assert take_updates(s) == []

    asyncio.run(run())


@pytest.mark.parametrize("op", ["task.activate", "task.dismiss", "task.finish"])
@pytest.mark.parametrize("bad_id", [True, 1.5, " 1", "+1", "0_1", "１", "0", 2**63, str(2**63), "9" * 20])
def test_invalid_task_action_never_stops_or_changes_the_current_task(op, bad_id):
    async def run():
        async with session() as s:
            task = s.tasks.add("first")
            assert task.id == 1
            s.current = task.id
            with (
                patch.object(s, "stop", new_callable=AsyncMock) as stop,
                patch.object(s, "start", new_callable=AsyncMock) as start,
            ):
                with pytest.raises(ValueError, match="unknown task"):
                    await s.receive(json.dumps({"type": op, "data": {"task_id": bad_id}}))
                stop.assert_not_awaited()
                start.assert_not_awaited()
            assert s.tasks.active() == task
            assert not s.stopped
            assert take_updates(s) == []

    asyncio.run(run())


def test_task_status_rejects_out_of_range_ids_and_accepts_decimal_task_actions():
    async def run():
        async with session() as s:
            task = s.tasks.add("first")
            for key in (2**63 - 1, 2**63, -(2**63) - 1, True, 1.0):
                with pytest.raises(ValueError, match="unknown task: not started in this app session"):
                    await s.call("task_status", id=key)
            await s.receive(json.dumps({"type": "task.finish", "data": {"task_id": str(task.id)}}))
            assert (await s.call("task_status", id=task.id))["state"] == "done"

    asyncio.run(run())


def test_cancelled_stop_update_is_not_replaced_by_a_label_disconnect():
    async def run():
        async with asyncio.timeout(3), session() as s:
            s.current = s.tasks.add("First draft", activate=True).id
            s.held.add("shift")
            s.status = "Working"
            sending = asyncio.Event()
            labels = []

            async def emit(kind, **data):
                if kind == "task.updated":
                    sending.set()
                    await asyncio.Event().wait()
                elif kind == "computer.label.updated":
                    labels.append(data["label"])
                    raise OSError("disconnected")

            with patch.object(s, "emit", emit):
                stop = asyncio.create_task(s.stop())
                try:
                    await sending.wait()
                    assert s.turn_busy()
                finally:
                    stop.cancel()
                    await asyncio.gather(stop, return_exceptions=True)
                with pytest.raises(asyncio.CancelledError):
                    await stop
            assert labels == ["Paused"]
            assert not s.held and not s.stopping and s.current is None

    asyncio.run(run())


@pytest.mark.parametrize("followup", ["paused", "resumed", "replaced", "cancel_close"])
def test_cancelled_live_stop_gets_a_turn_complete_before_the_planner_drains(followup):
    from freefall.live.base import LiveEvent

    async def run():
        async with asyncio.timeout(5), session() as s:
            agent = s.live = LiveAgent(s, FakeLiveBackend(), None, None)
            row = s.tasks.add("Draft", activate=True)
            s.current, s.status = row.id, "Working"
            started, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

            async def planner():
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    draining.set()
                    await release.wait()

            s.job = asyncio.create_task(planner())
            await started.wait()
            await agent._on_event(LiveEvent("tool_call", call_id="one", name="task", args={"op": "stop"}))
            stop = agent._tool_tasks["one"]
            try:
                await draining.wait()
                await s.live_stop(keep_task=True)
                await agent._on_event(LiveEvent("tool_cancel", args={"ids": ["one"]}))
                await asyncio.sleep(0)
                await agent._on_event(LiveEvent("turn_complete"))
                assert s.turn_busy() and not stop.done()
                if followup == "cancel_close":
                    # A second cancellation may land after live_stop has detached the stream.
                    async def close():
                        stop.cancel()
                        await asyncio.sleep(0)

                    agent.backend.close = close
                elif followup == "resumed":
                    assert agent.resume_audio(agent.backend.name)
                elif followup == "replaced":
                    await s.live_stop(notify=False)
                    s.live_starts += 1
                    replacement = s.live = LiveAgent(s, FakeLiveBackend(), None, None)
                    replacement._awaiting_model = True
                    assert replacement.pause_audio()
            finally:
                release.set()
                await asyncio.gather(stop, s.job, return_exceptions=True)

            assert stop.cancelled() and not s.turn_busy()
            assert s.status == "Paused" and s.describe_mcp(s.tasks.get(row.id))["outcome"] == "stopped"
            states = [c.kwargs["task_active"] for c in s.emit.await_args_list if c.args == ("live.state",)]
            if followup in ("paused", "cancel_close"):
                assert states == [True, False] and agent.closed and s.live is None
            elif followup == "resumed":
                assert states == [True] and s.live is agent and not agent.closed
            else:
                assert states == [True] and s.live is replacement and not replacement.closed

    asyncio.run(run())
