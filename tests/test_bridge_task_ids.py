"""MCP task ids from the bridge's own session stay unique.

With no app connected, the MCP bridge answers from a dry-run session of its
own. That session counted task ids from 1, and the bridge starts a new one
after the app answered a call, and in every new MCP server process. So the
next local task got id 1 again, and a client polling the id of a task that
had exited got the next task's status instead: first `active`, then
`completed`. The tool says an unknown id never answers for another task.
#1039 and #1159 fixed this for app sessions; the bridge now keeps one counter
from the same per-process blocks for all of its local sessions.

Offline: one Hub, the real Bridge, the brain's control port replaced by an
in-memory connection to Hub.control. Tasks are seeded directly. No capture,
input or model.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

import freefall.mcp as mcp
from freefall.brain import RunResult
from freefall.config import Config
from test_task_ids_across_sessions import app_session, hub
from ws_test_server import socket_dir


class _Out:
    def __init__(self):
        self.out = b""

    def write(self, data):
        self.out += data

    async def drain(self):
        pass

    def close(self):
        pass


class _Port:
    """The brain's control port as the bridge sees it: one request line in,
    Hub.control's reply line out."""

    def __init__(self, h):
        self.h = h
        self.reader = asyncio.StreamReader()
        self.sent = b""

    def write(self, data):
        self.sent += data

    async def drain(self):
        r = asyncio.StreamReader()
        r.feed_data(self.sent)
        r.feed_eof()
        w = _Out()
        await self.h.control(r, w)
        self.reader.feed_data(w.out)
        self.reader.feed_eof()

    def close(self):
        pass


@pytest.fixture
def bridge_to(monkeypatch):
    """A Bridge whose brain connection goes to `h`, on every platform."""
    monkeypatch.setattr(mcp, "load_config", lambda: Config(provider="fake", decider="fake", stt="fake:search"))
    monkeypatch.setenv("FREEFALL_PORT", "8765")
    ours = mcp.socket_path(8765)
    brains = []
    real_unix = getattr(asyncio, "open_unix_connection", None)  # not on Windows

    async def unix(path, *args, **kwargs):
        if path == ours:
            port = _Port(brains[-1])
            return port.reader, port
        return await real_unix(path, *args, **kwargs)

    if real_unix is not None:
        monkeypatch.setattr(mcp.asyncio, "open_unix_connection", unix)

    def make(h):
        brains.append(h)
        b = mcp.Bridge()

        async def windows(path):
            port = _Port(h)
            return port.reader, port, None

        b._open_windows = windows
        return b

    return make


async def status(b, task_id):
    try:
        return await b.call("task_status", id=task_id)
    except ValueError as exc:
        return {"error": str(exc)}


def answers_only_for_itself(seen, first_id):
    """The old id gives the first task's own record, or unknown."""
    if "error" in seen:
        return "unknown task" in seen["error"]
    return seen["task_id"] == first_id and seen["state"] == "done" and seen["outcome"] == "completed"


@pytest.mark.parametrize("between", ["same local session", "app answered once", "mcp server restart"])
def test_an_exited_local_task_id_never_answers_for_the_next_task(bridge_to, between):
    async def run():
        h = hub()
        with socket_dir() as tmp:
            b = bridge_to(h)
            # No app connected: the brain says so and the bridge runs its own dry-run session.
            assert await b.call("tasks") == []
            first = b.local.tasks.add("Open the report", activate=True)
            b.local.tasks.done(first.id)
            assert (await status(b, first.id))["outcome"] == "completed"

            if between == "app answered once":
                async with app_session(h, tmp, "app"):
                    assert await b.call("tasks") == []  # the app answers: the bridge drops its own session
                    assert b.local is None
                    # While the app is connected, the local id is not one of its tasks.
                    assert "unknown task" in (await status(b, first.id)).get("error", "")
            elif between == "mcp server restart":
                await b.close()
                b = bridge_to(h)  # a new MCP server: a new Bridge

            await b.call("tasks")  # still no app: a local session again
            nxt = b.local.tasks.add("Open the report", activate=True)  # same title
            during = await status(b, first.id)
            mine = await status(b, nxt.id)
            unknown = await status(b, 987_654_321)
            b.local.tasks.done(nxt.id)
            after = await status(b, first.id)
            await b.close()
            return first.id, nxt.id, during, mine, unknown, after

    first_id, next_id, during, mine, unknown, after = asyncio.run(run())
    assert next_id != first_id
    assert answers_only_for_itself(during, first_id), during
    assert answers_only_for_itself(after, first_id), after
    assert mine["task_id"] == next_id and mine["state"] == "active"
    assert "unknown task" in unknown["error"]


def test_local_ids_keep_counting_across_many_app_answers(bridge_to):
    async def run():
        h = hub()
        ids = []
        with socket_dir() as tmp:
            b = bridge_to(h)
            for i in range(5):
                await b.call("tasks")
                ids.append(b.local.tasks.add(f"task {i}", activate=True).id)
                async with app_session(h, tmp, f"app{i}"):
                    await b.call("tasks")  # the app answers: the local session goes
            await b.close()
        return ids

    ids = asyncio.run(run())
    assert len(set(ids)) == len(ids) and ids == sorted(ids), ids


def test_two_bridges_in_one_process_hand_out_different_ids(bridge_to):
    async def run():
        h = hub()
        out = []
        for _ in range(2):
            b = bridge_to(h)
            await b.call("tasks")
            out.append(b.local.tasks.add("Open the report", activate=True).id)
            await b.close()
        return out

    a, b = asyncio.run(run())
    assert a != b


@pytest.fixture
def local_plan(monkeypatch):
    """Hold an actual dry run inside its planner without starting screen capture."""
    started, release = asyncio.Event(), asyncio.Event()

    async def plan(_):
        started.set()
        await release.wait()
        return RunResult("done", summary="draft ready", turns=1)

    def capture(session):
        session.capture = Mock()

    monkeypatch.setattr(mcp.Session, "_start_local_capture", capture)
    monkeypatch.setattr(
        mcp.Session, "brain", Mock(return_value=SimpleNamespace(run=plan, cfg=SimpleNamespace(mode="drive"), said=[]))
    )
    return started, release


@pytest.mark.parametrize("op", ["tasks", "local", "app", "app-at-finish", "status", "wait"])
def test_app_queries_preserve_the_running_local_task(bridge_to, local_plan, op):
    async def run():
        h = hub()
        b = bridge_to(h)
        started, release = local_plan
        app = mcp.Session(Config(provider="fake", decider="fake"), task_ids=h.task_ids)
        try:
            async with create_connected_server_and_client_session(mcp.build(b)) as client:
                task = await b.call("run_task", text="Prepare a draft")
                await started.wait()
                key = task["task_id"]
                local = b.local
                capturer = local.capture
                h.sessions.add(app)
                if op == "tasks":
                    assert [t["task_id"] for t in await b.call("tasks")] == [key]
                elif op == "local":
                    assert (await b.call("task_status", id=key))["state"] == "active"
                elif op == "status":
                    assert not (await b.call("status"))["busy"]  # the app is idle
                elif op == "wait":
                    release.set()
                    await local.job
                    result = await client.call_tool("freefall_wait_task", {"id": key})
                    assert not result.isError and json.loads(result.content[0].text)["outcome"] == "completed"
                else:
                    other = app.tasks.add("app task", activate=True)
                    if op == "app-at-finish":
                        call = app.call

                        async def reply(op, **args):
                            release.set()
                            await local.job
                            return await call(op, **args)

                        app.call = reply
                    assert (await b.call("task_status", id=other.id))["task_id"] == other.id
                assert b.local is local
                release.set()
                await local.job
                assert (await b.call("task_status", id=key))["outcome"] == "completed"
                assert await b.call("tasks") == await app.call("tasks")
                assert b.local is None
                capturer.stop.assert_called_once()
        finally:
            await b.close()
            await app.close()

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("existing", [False, True])
def test_a_delayed_app_reply_cannot_retire_a_newer_local_job(bridge_to, local_plan, monkeypatch, existing):
    async def run():
        h = hub()
        b = bridge_to(h)
        started, release = local_plan
        if existing:
            assert await b.call("tasks") == []  # same local session, currently idle
        app = mcp.Session(Config(provider="fake", decider="fake"), task_ids=h.task_ids)
        h.sessions.add(app)
        ready, deliver = asyncio.Event(), asyncio.Event()
        drain = _Port.drain

        async def delay(port):
            await drain(port)
            if not ready.is_set():
                ready.set()
                await deliver.wait()

        monkeypatch.setattr(_Port, "drain", delay)
        pending = asyncio.create_task(b.call("tasks"))
        try:
            await ready.wait()
            h.sessions.remove(app)
            task = await b.call("run_task", text="Prepare a draft")
            await started.wait()
            release.set()
            await b.local.job
            deliver.set()
            assert await pending == []
            assert (await b.call("task_status", id=task["task_id"]))["outcome"] == "completed"
        finally:
            deliver.set()
            await asyncio.gather(pending, return_exceptions=True)
            await b.close()
            await app.close()

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("overlap", ["connect", "tasks", "status", "app"])
def test_a_waiting_caller_can_read_the_outcome_before_idle_cleanup(bridge_to, local_plan, monkeypatch, overlap):
    async def run():
        h = hub()
        b = bridge_to(h)
        started, release = local_plan
        app = mcp.Session(Config(provider="fake", decider="fake"), task_ids=h.task_ids)
        polled, resume = asyncio.Event(), asyncio.Event()
        try:
            async with create_connected_server_and_client_session(mcp.build(b)) as client:
                key = (await b.call("run_task", text="Prepare a draft"))["task_id"]
                await started.wait()
                local = b.local
                call = local.call

                async def pause(op, **args):
                    result = await call(op, **args)
                    if op == "task_status" and result["state"] == "active":
                        polled.set()
                        await resume.wait()
                    return result

                monkeypatch.setattr(local, "call", pause)
                monkeypatch.setattr(mcp, "WAIT_POLL_S", 0.01)
                waiting = asyncio.create_task(client.call_tool("freefall_wait_task", {"id": key}))
                try:
                    await polled.wait()
                    h.sessions.add(app)
                    release.set()
                    await local.job
                    if overlap == "app":
                        other = app.tasks.add("app task", activate=True)
                        assert (await b.call("task_status", id=other.id))["task_id"] == other.id
                    elif overlap == "tasks":
                        assert await b.call("tasks") == []
                    elif overlap == "status":
                        assert not (await b.call("status"))["busy"]
                    resume.set()
                    result = await waiting
                    assert not result.isError
                    status = json.loads(result.content[0].text)
                    assert status["task_id"] == key and status["outcome"] == "completed" and not status["timed_out"]
                    assert await b.call("tasks") == await app.call("tasks")
                    assert b.local is None
                finally:
                    resume.set()
                    waiting.cancel()
                    await asyncio.gather(waiting, return_exceptions=True)
        finally:
            await b.close()
            await app.close()

    asyncio.run(asyncio.wait_for(run(), 5))


def test_app_status_during_local_start_does_not_close_the_session(bridge_to, local_plan, monkeypatch):
    async def run():
        h = hub()
        b = bridge_to(h)
        _, release = local_plan
        app = mcp.Session(Config(provider="fake", decider="fake"), task_ids=h.task_ids)
        preparing, resume = asyncio.Event(), asyncio.Event()

        async def prepare(session, spec):
            preparing.set()
            await resume.wait()

        monkeypatch.setattr(mcp.Session, "_require_key_async", prepare)
        starting = asyncio.create_task(b.call("run_task", text="Prepare a draft"))
        try:
            await preparing.wait()
            local = b.local
            assert local.job is None
            h.sessions.add(app)
            assert not (await b.call("status"))["busy"]
            assert b.local is local
            resume.set()
            task = await starting
            release.set()
            await local.job
            assert (await b.call("task_status", id=task["task_id"]))["outcome"] == "completed"
        finally:
            starting.cancel()
            await asyncio.gather(starting, return_exceptions=True)
            await b.close()
            await app.close()

    asyncio.run(asyncio.wait_for(run(), 5))
