"""A planner can settle one question without changing a same-title task.

Adapted from Freefall #2519 by jiangjiangshishi123 (d7ead4b) and #2509 by ritwiz06 (fa3239a), MIT.
"""

import asyncio
import json

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from freefall.mcp import build
from freefall.providers.fake import FakeProvider
from test_mcp_wait_resume import poll_clock, read
from test_routines import app


async def read_pair(client, first, second):
    listing = await client.call_tool("freefall_tasks", {})
    assert not listing.isError
    text = [json.loads(item.text) for item in listing.content]
    structured = listing.structuredContent["result"]
    records = {}
    for key in (first, second):
        status = await client.call_tool("freefall_task_status", {"id": key})
        assert not status.isError
        (item,) = status.content
        task = json.loads(item.text)
        assert task["task_id"] == key
        for rows in (text, structured):
            assert [row for row in rows if row["task_id"] == key] == [task]
        records[key] = task
    return records[first], records[second]


@pytest.mark.parametrize(
    ("finish", "other"),
    [(False, "done"), (True, "done"), (True, "say")],
    ids=["note-only", "finish", "second-question-stays-open"],
)
def test_planner_finishes_only_the_named_question(tmp_path, monkeypatch, finish, other):
    title, question, answer = "Prepare a draft", "Which folder?", "Archive selected"

    async def run():
        async with app(tmp_path, monkeypatch, enabled=False) as fixture:
            async with create_connected_server_and_client_session(build(fixture.session)) as client:
                planner = FakeProvider(script=[f'say "{question}"\n', f'{other} "{question}"\n'])
                monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
                first = (await fixture.ask(title))["task_id"]
                second = (await fixture.ask(title))["task_id"]
                assert first != second
                asked, control = await read_pair(client, first, second)
                for task in (asked, control):
                    assert task["title"] == title and task["state"] == "done" and task["notes"] == [question]
                assert asked["outcome"] == "needs_input"
                assert control["outcome"] == ("completed" if other == "done" else "needs_input")

                if finish:
                    plan = f'task activate {first}\nnote "{answer}"\ntask done {first}\ndone "Recorded"\n'
                    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: FakeProvider(script=plan))
                    await fixture.ask(f"Use Archive for task {first} and mark it done")
                else:
                    # Append the same note without starting another run or closing the question.
                    fixture.session.tasks.note_for(first, answer)
                    await fixture.session.publish_tasks()

                updated, sibling = await read_pair(client, first, second)
                assert sibling == control
                latest = {row["task_id"]: row for row in fixture.data("task.updated")}
                assert latest[first].get("needs_input", False) is (not finish)
                assert latest[second].get("needs_input", False) is (other == "say")
                assert updated["title"] == title and updated["state"] == "done"
                assert updated["notes"] == [question, answer]
                assert updated["outcome"] == ("completed" if finish else "needs_input")

    asyncio.run(run())


def test_planner_finish_without_a_note_updates_only_the_open_question(tmp_path, monkeypatch):
    async def run():
        async with app(tmp_path, monkeypatch, enabled=False) as fixture:
            planner = FakeProvider(script='say "Which folder?"\n')
            monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
            question = await fixture.ask("Prepare a draft")
            assert question["needs_input"] is True
            first = question["task_id"]
            dismissed = (await fixture.ask("Prepare a draft"))["task_id"]
            await fixture.receive("task.dismiss", task_id=dismissed)
            start = len(fixture.data("task.updated"))
            plan = f'task done {dismissed}\ntask done {first}\ndone "Recorded"\n'
            monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: FakeProvider(script=plan))
            await fixture.ask("Close the open question")
            await fixture.session.publish_tasks()
            changes = fixture.data("task.updated")[start:]
            assert [row for row in changes if row["task_id"] in (first, dismissed)] == [
                {k: v for k, v in question.items() if k != "needs_input"}
            ]
            async with create_connected_server_and_client_session(build(fixture.session)) as client:
                closed, stopped = await read_pair(client, first, dismissed)
                assert closed["outcome"] == "completed" and closed["notes"] == ["Which folder?"]
                assert stopped["state"] == stopped["outcome"] == "stopped"

    asyncio.run(run())


@pytest.mark.parametrize(
    "ending, expected", [("ask", "needs_input"), ("stop", "stopped"), ("done", "completed"), ("timeout", "stopped")]
)
def test_planner_finishing_its_own_row_does_not_end_the_running_job(tmp_path, monkeypatch, ending, expected):
    async def run():
        async with asyncio.timeout(8), app(tmp_path, monkeypatch, enabled=False) as fixture:
            session = fixture.session
            entered, resume = asyncio.Event(), asyncio.Event()

            class Planner(FakeProvider):
                async def stream(self, *args, **kwargs):
                    yield f"task done {session.current}\n"
                    await resume.wait()
                    if ending == "timeout":
                        deadline = session.planning._deadline
                        assert deadline is not None
                        monkeypatch.setattr(session.clock, "now", lambda: deadline)
                    yield 'say "Which folder?"\n' if ending == "ask" else 'done "Saved"\n'

            async def tick():
                pass

            poll_clock(monkeypatch, tick)
            fixture.after = lambda _: entered.set()  # The client has received the planner's task line.
            monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: Planner(script=""))
            async with create_connected_server_and_client_session(build(session)) as client:
                key = (await read(client, "freefall_run_task", text="Prepare a draft"))["task_id"]
                await entered.wait()
                try:
                    row = await read(client, "freefall_task_status", id=key)
                    listing = await read(client, "freefall_tasks")
                    pending = await read(client, "freefall_wait_task", id=key, timeout_s=1)
                    updates = [t["state"] for t in fixture.data("task.updated")]
                    assert not session.job.done()
                    if ending == "stop":
                        await read(client, "freefall_stop")
                finally:
                    resume.set()
                await asyncio.gather(session.job, return_exceptions=True)
                final = await read(client, "freefall_wait_task", id=key)
                assert row["state"] == "active" and row["outcome"] is None
                assert listing == row and updates == ["active"]
                assert pending == {**row, "timed_out": True}
                assert final == {**await read(client, "freefall_task_status", id=key), "timed_out": False}
                assert final["task_id"] == key and final["outcome"] == expected
                assert fixture.data("task.updated")[-1]["state"] == final["state"]

    asyncio.run(run())


def test_observe_keeps_the_running_task_when_the_planner_changes_note_targets(tmp_path, monkeypatch):
    async def run():
        async with app(tmp_path, monkeypatch, enabled=False) as fixture:
            session = fixture.session
            current = session.tasks.add("Prepare a draft", activate=True)
            session.current = current.id
            session.tasks.done(current.id)
            for _ in range(10):
                later = session.tasks.add(current.title)
                session.tasks.done(later.id)
            target = session.tasks.add(current.title)
            session.tasks.note("Next step")
            snapshot = session.observed_tasks(finished_kept=1)
            assert [t["task_id"] for t in snapshot["tasks"]] == [current.id, later.id, target.id]
            assert snapshot["tasks_omitted"] == 9
            running, finished, active = snapshot["tasks"]
            assert (running["state"], running["outcome"], running["notes"]) == ("queued", None, [])
            assert finished["outcome"] == "completed"
            assert (active["state"], active["notes"]) == ("active", ["Next step"])

    asyncio.run(run())


@pytest.mark.parametrize("block_update", [False, True])
def test_cancelled_stop_settles_only_after_the_planner_releases_the_task(tmp_path, monkeypatch, block_update):
    async def run():
        async with asyncio.timeout(8), app(tmp_path, monkeypatch, enabled=False) as fixture:
            session = fixture.session
            target = session.tasks.add("Note target")
            activated, draining, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

            class Planner(FakeProvider):
                async def stream(self, *args, **kwargs):
                    yield f"task done {session.current}\ntask activate {target.id}\n"
                    try:
                        await asyncio.Event().wait()
                    finally:
                        draining.set()
                        try:
                            await release.wait()
                        except asyncio.CancelledError:
                            # The stop caller can cancel the same worker a second time.
                            await release.wait()

            def seen(f):
                if f.lines[-1] == f"task activate {target.id}":
                    activated.set()
                return seen

            fixture.after = seen
            monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: Planner(script=""))
            key = (await session.start("Prepare a draft"))["task_id"]
            await activated.wait()
            job = session.job
            original_publish = session.publish_tasks
            if block_update:
                # The MCP peer is gone and the app is no longer draining updates.
                monkeypatch.setattr(session, "publish_tasks", asyncio.Event().wait)
            session.held.add("shift")
            stop = asyncio.create_task(session.stop())
            try:
                await draining.wait()
                # Cancelling the waiter again must not cancel the planner's
                # cleanup or let the stop publish a settled task prematurely.
                for _ in range(2):
                    stop.cancel()
                    done, _ = await asyncio.wait({stop, job}, timeout=0.02, return_when=asyncio.FIRST_COMPLETED)
                    assert not done
                assert not job.done()
                assert session.current == key
                pending = await session.call("task_status", id=key)
                assert pending["state"] == "queued" and pending["outcome"] is None
                assert session.tasks.active().id == target.id
            finally:
                release.set()
                await asyncio.gather(stop, job, return_exceptions=True)
                session.publish_tasks = original_publish

            with pytest.raises(asyncio.CancelledError):
                await stop
            assert session.current is None and session.tasks.active() is None
            assert not session.stopping and not session.held
            final = await session.call("task_status", id=key)
            assert final["state"] == final["outcome"] == "stopped"
            other = await session.call("task_status", id=target.id)
            assert other["state"] == "queued" and other["outcome"] is None
            if not block_update:
                latest = {row["task_id"]: row["state"] for row in fixture.data("task.updated")}
                assert latest[key] == "stopped" and latest[target.id] == "queued"

    asyncio.run(run())
