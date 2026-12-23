"""freefall_status and freefall_wait_task: two MCP tools that save callers work.

freefall_status tells a caller the mode, whether a task runs and which models
freefall_run_task accepts, without taking or sending a screenshot (observe
does both). freefall_wait_task waits for a task to end instead of the caller
polling freefall_task_status in a loop, and says when it stopped waiting.

Offline: the fake app session from test_server, fake provider and decider.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from mcp.shared.memory import create_connected_server_and_client_session

from freefall import mcp as freefall_mcp
from freefall.mcp import build
from test_server import client, until
from ws_test_server import socket_dir


def body(result) -> dict:
    assert not result.isError, result.content
    assert all(part.type == "text" for part in result.content)  # never an image
    return json.loads(result.content[0].text)


def test_status_names_the_mode_and_models_without_a_screenshot():
    async def run():
        async with client() as (ws, s), create_connected_server_and_client_session(build(s)) as c:
            status = body(await c.call_tool("freefall_status", {}))
            assert status["mode"] == "dry-run" and status["label"] == "Listening"
            assert status["busy"] is False and status["screen_held"] is False
            assert status["provider"] == "fake" and status["decider"] == "fake"
            assert "fake" in status["providers"] and "fake" in status["deciders"]
            assert status["raixis_logged_in"] is False
            assert not any("key" in name.lower() for name in status)

    asyncio.run(run())


def test_status_says_busy_while_a_task_runs():
    async def run():
        async with client() as (ws, s), create_connected_server_and_client_session(build(s)) as c:
            await c.call_tool("freefall_run_task", {"text": "hello"})
            await until(ws, "computer.commands")
            assert body(await c.call_tool("freefall_status", {}))["busy"] is True
            await c.call_tool("freefall_stop", {})

    asyncio.run(run())


def test_wait_returns_when_the_task_ends(monkeypatch):
    monkeypatch.setattr(freefall_mcp, "WAIT_POLL_S", 0.01)

    async def run():
        async with client() as (ws, s), create_connected_server_and_client_session(build(s)) as c:
            key = body(await c.call_tool("freefall_run_task", {"text": "hello"}))["task_id"]
            await until(ws, "computer.commands")
            waiting = asyncio.create_task(c.call_tool("freefall_wait_task", {"id": key, "timeout_s": 60}))
            await asyncio.sleep(0.05)
            assert not waiting.done()  # still running: the call waits
            await c.call_tool("freefall_stop", {})
            status = body(await asyncio.wait_for(waiting, 10))
            assert status["task_id"] == key and status["outcome"] == "stopped"
            assert status["timed_out"] is False

    asyncio.run(run())


def test_wait_says_it_timed_out_while_the_task_still_runs(monkeypatch):
    monkeypatch.setattr(freefall_mcp, "WAIT_POLL_S", 0.01)

    async def run():
        async with client() as (ws, s), create_connected_server_and_client_session(build(s)) as c:
            key = body(await c.call_tool("freefall_run_task", {"text": "hello"}))["task_id"]
            await until(ws, "computer.commands")
            status = body(await c.call_tool("freefall_wait_task", {"id": key, "timeout_s": 1}))
            assert status["timed_out"] is True and status["outcome"] is None
            await c.call_tool("freefall_stop", {})

    asyncio.run(run())


def test_wait_on_an_unknown_task_is_an_error():
    async def run():
        async with client() as (ws, s), create_connected_server_and_client_session(build(s)) as c:
            result = await c.call_tool("freefall_wait_task", {"id": 999})
            assert result.isError
            assert "unknown task" in " ".join(p.text for p in result.content if getattr(p, "text", None))

    asyncio.run(run())


# ------------------------------------------------ a backend switch mid-wait
class LocalSession:
    """Stand-in for the MCP server's local fallback Session. Each one numbers
    its tasks from 1 (#1159), so task 1 in the second one is another task."""

    # This legacy backend reports "active" without running a local planner.
    job = None
    made = []

    def _capture_active(self):
        return False

    def __init__(self, cfg, *, task_ids):
        assert callable(task_ids)  # Deliberately simulate a legacy backend reusing IDs.
        self.closed = False
        self.number = len(LocalSession.made) + 1
        LocalSession.made.append(self)

    async def call(self, op, **args):
        assert op == "task_status" and args["id"] == 1 and not self.closed
        if self.number == 1:
            return dict(task_id=1, title="Open notes", state="active", notes=[], outcome=None)
        return dict(task_id=1, title="Open notes", state="done", notes=["other task"], outcome="completed")

    async def close(self):
        self.closed = True


# macOS refuses a Unix socket path of 104 bytes or more, and pytest's own temp
# folder under a long checkout (make ci's .scratch/pytest-tmp) easily passes it.
SOCKET_PATH_MAX = 103


@pytest.fixture
def short_dir():
    with socket_dir() as tmp:
        yield Path(tmp)


def bridge_with_local_sessions(monkeypatch, directory):
    LocalSession.made = []
    path = directory / "control.sock"
    if sys.platform != "win32":  # Windows reaches the brain over a loopback port, not this path
        assert len(os.fsencode(path)) <= SOCKET_PATH_MAX, path
    monkeypatch.setattr(freefall_mcp, "socket_path", lambda _: path)
    monkeypatch.setattr(freefall_mcp, "load_config", lambda: None)
    monkeypatch.setattr(freefall_mcp, "Session", LocalSession)
    return freefall_mcp.Bridge(), path


async def app_answers(path):
    """A brain with the app connected, answering every control request."""

    async def handle(reader, writer):
        await reader.readline()
        writer.write(json.dumps({"value": {"mode": "dry-run"}}).encode() + b"\n")
        await writer.drain()
        writer.close()

    return await asyncio.start_unix_server(handle, path=str(path))


def text(result) -> str:
    return " ".join(p.text for p in result.content if getattr(p, "text", None))


@pytest.mark.skipif(sys.platform == "win32", reason="the brain's control socket is a Unix socket here")
def test_wait_never_returns_another_tasks_result_after_the_local_session_is_replaced(monkeypatch, short_dir):
    monkeypatch.setattr(freefall_mcp, "WAIT_POLL_S", 0)
    bridge, path = bridge_with_local_sessions(monkeypatch, short_dir)

    async def run():
        # The transient app must answer the status request only. A slow runner
        # can otherwise send the second lookup to the app instead of local 2.
        app_gone = asyncio.Event()
        call_from = bridge.call_from

        async def local_lookups(op, **args):
            if op == "task_status" and LocalSession.made:
                await asyncio.wait_for(app_gone.wait(), 5)
            return await call_from(op, **args)

        monkeypatch.setattr(bridge, "call_from", local_lookups)
        async with create_connected_server_and_client_session(build(bridge)) as c:
            waiting = asyncio.create_task(c.call_tool("freefall_wait_task", {"id": 1, "timeout_s": 10}))
            deadline = asyncio.get_running_loop().time() + 5
            while not LocalSession.made:  # first lookup: local session 1, task 1 active
                if waiting.done():  # failed before it (a socket error): fail now, not at a timeout
                    pytest.fail(f"the wait ended before its first lookup: {text(waiting.result())}")
                assert asyncio.get_running_loop().time() < deadline, "no first lookup within 5 s"
                await asyncio.sleep(0.01)
            server = await app_answers(path)
            assert body(await c.call_tool("freefall_status", {})) == {"mode": "dry-run", "raixis_logged_in": False}
            server.close()
            await server.wait_closed()
            path.unlink(missing_ok=True)
            assert LocalSession.made[0].closed  # the app answered, so the bridge closed it
            app_gone.set()
            result = await asyncio.wait_for(waiting, 10)
            assert len(LocalSession.made) == 2  # the next lookup made a new one, task 1 is "done" there
            assert result.isError and "unknown task" in text(result)
            assert "other task" not in text(result)

    asyncio.run(run())


def test_wait_on_one_local_session_keeps_its_task(monkeypatch, short_dir):
    """Same-session control: no switch, so the wait follows task 1 to its end."""
    monkeypatch.setattr(freefall_mcp, "WAIT_POLL_S", 0.01)
    bridge, _ = bridge_with_local_sessions(monkeypatch, short_dir)
    answers = iter(["active", "active", "done"])

    async def call(self, op, **args):
        state = next(answers)
        return dict(task_id=1, state=state, outcome="completed" if state == "done" else None)

    monkeypatch.setattr(LocalSession, "call", call)

    async def run():
        async with create_connected_server_and_client_session(build(bridge)) as c:
            status = body(await c.call_tool("freefall_wait_task", {"id": 1, "timeout_s": 10}))
            assert status["outcome"] == "completed" and status["timed_out"] is False
            assert len(LocalSession.made) == 1

    asyncio.run(run())


class Scripted:
    """A bridge that only answers task_status, as the tests script it."""

    async def close(self):
        pass


def test_wait_ends_on_an_older_brains_answer_without_an_outcome(monkeypatch):
    """A brain from before the outcome field reports state only: done and
    stopped still end the wait instead of running out the timeout."""
    monkeypatch.setattr(freefall_mcp, "WAIT_POLL_S", 0.01)

    class OlderBrain(Scripted):
        def __init__(self):
            self.answers = iter(["active", "stopped"])

        async def call(self, op, **args):
            return dict(task_id=args["id"], state=next(self.answers))

    async def run():
        async with create_connected_server_and_client_session(build(OlderBrain())) as c:
            status = body(await c.call_tool("freefall_wait_task", {"id": 4, "timeout_s": 10}))
            assert status["state"] == "stopped" and status["timed_out"] is False

    asyncio.run(run())


def test_the_timeout_is_how_long_it_keeps_checking(monkeypatch):
    """A task that ends after timeout_s but by the next check comes back as a
    result (timed_out false), never as a timeout with its outcome missing."""
    monkeypatch.setattr(freefall_mcp, "WAIT_POLL_S", 0.6)

    class EndsLate(Scripted):
        def __init__(self):
            self.t0 = None

        async def call(self, op, **args):
            now = asyncio.get_running_loop().time()
            self.t0 = self.t0 or now
            done = now - self.t0 >= 1.1  # after the 1 s budget, before the check at 1.2 s
            return dict(task_id=1, state="done" if done else "active", outcome="completed" if done else None)

    async def run():
        async with create_connected_server_and_client_session(build(EndsLate())) as c:
            status = body(await c.call_tool("freefall_wait_task", {"id": 1, "timeout_s": 1}))
            assert status["outcome"] == "completed" and status["timed_out"] is False

    asyncio.run(run())


def test_status_from_an_older_brain_says_to_update_it():
    """A brain from before the status op (v0.3.0, with the app connected)
    answers "unknown operation". The tool says to update it, and does not
    answer from a local session, which would describe another session."""

    class OlderBrain(Scripted):
        def __init__(self):
            self.ops = []

        async def call(self, op, **args):
            self.ops.append(op)
            raise ValueError("unknown operation")

    async def run():
        brain = OlderBrain()
        async with create_connected_server_and_client_session(build(brain)) as c:
            result = await c.call_tool("freefall_status", {})
            assert result.isError and "older than this MCP server" in text(result)
            assert "update" in text(result) and "freefall_observe" in text(result)
            assert brain.ops == ["status"]  # asked once, no fallback

    asyncio.run(run())


@pytest.mark.skipif(sys.platform == "win32", reason="the brain's control socket is a Unix socket here")
def test_status_from_an_older_app_brain_does_not_fall_back_to_a_local_session(monkeypatch, short_dir):
    bridge, path = bridge_with_local_sessions(monkeypatch, short_dir)

    async def handle(reader, writer):
        await reader.readline()
        writer.write(json.dumps({"error": "unknown operation"}).encode() + b"\n")
        await writer.drain()
        writer.close()

    async def run():
        server = await asyncio.start_unix_server(handle, path=str(path))
        try:
            async with create_connected_server_and_client_session(build(bridge)) as c:
                result = await c.call_tool("freefall_status", {})
                assert result.isError and "older than this MCP server" in text(result)
                assert LocalSession.made == []
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(run())
