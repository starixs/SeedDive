"""Resume a timed-out MCP wait and keep concurrent waits independent (#1941)."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from mcp.shared.memory import create_connected_server_and_client_session

from freefall import mcp
from freefall.brain import RunResult
from freefall.config import Config
from freefall.server.session import Session
from test_protocol_spec import FakeWS


def poll_clock(monkeypatch, on_poll):
    """Advance only the wait tool's clock. The SDK and event loop use real time."""
    now = 0.0
    clock = SimpleNamespace(time=lambda: now)

    async def sleep(delay):
        nonlocal now
        now += delay
        await asyncio.sleep(0)  # Let the SDK and the outer test deadline run.
        await on_poll()

    monkeypatch.setattr(mcp, "asyncio", SimpleNamespace(get_running_loop=lambda: clock, sleep=sleep))


async def read(client, tool, **args):
    response = await client.call_tool(tool, args)
    assert not response.isError, response.content
    return json.loads(response.content[0].text)


def test_resume_wait_on_the_original_task(monkeypatch, tmp_path):
    async def run():
        cfg = Config(provider="fake", decider="fake", data_dir=str(tmp_path), log_sessions=False)
        session = Session(cfg, ws=FakeWS())
        session.start = AsyncMock(wraps=session.start)
        title, note = "Prepare a draft", "Which folder?"

        async def plan(_):
            return await answer

        async def poll():
            if reply is not None:  # The second wait has seen the original task still running.
                answer.set_result(reply)
                await session.job

        brain = SimpleNamespace(run=plan, cfg=SimpleNamespace(mode="drive"), said=[])
        monkeypatch.setattr(session, "brain", lambda *a, **kw: brain)
        poll_clock(monkeypatch, poll)
        async with asyncio.timeout(5), create_connected_server_and_client_session(mcp.build(session)) as client:
            expected = {}
            for status, outcome in (("asked", "needs_input"), ("done", "completed")):
                answer = asyncio.get_running_loop().create_future()
                reply = None
                task = await read(client, "freefall_run_task", text=title)
                key = task["task_id"]
                assert key not in expected
                first = await read(client, "freefall_wait_task", id=key, timeout_s=1)
                assert first["task_id"] == key and first["state"] == "active"
                assert first["timed_out"] is True and first["outcome"] is None

                reply = RunResult(status, summary=note, turns=1)
                final = await read(client, "freefall_wait_task", id=key)
                detail = await read(client, "freefall_task_status", id=key)
                assert final == {**detail, "timed_out": False}
                assert detail["task_id"] == key and detail["state"] == "done"
                assert detail["title"] == title and detail["notes"] == [note] and detail["outcome"] == outcome
                expected[key] = detail
                assert session.start.await_count == len(expected)

                listed = await client.call_tool("freefall_tasks", {})
                assert not listed.isError
                rows = [json.loads(item.text) for item in listed.content]
                assert len(rows) == len(expected)
                assert {row["task_id"]: row for row in rows} == expected

    asyncio.run(run())


def test_concurrent_wait_cannot_retarget_the_pending_wait(monkeypatch):
    """Script the bridge replies while two callers share one SDK connection."""

    async def run():
        polling, resume = asyncio.Event(), asyncio.Event()
        original, replacement = object(), object()
        switched = False
        row = dict(task_id=1, title="Prepare a draft", notes=[])

        async def lookup(op, *, id):
            nonlocal switched
            assert op == "task_status"
            if id == 2:  # The app answers another wait while the local wait is pending.
                switched = True
                return "app", dict(task_id=2, state="done", outcome="completed")
            assert id == 1
            if not switched:
                return original, dict(row, state="active", outcome=None)
            return replacement, dict(row, state="done", notes=["other task"], outcome="completed")

        async def call(op, **args):
            # A caller that checks only the ID would get the replacement's result.
            _, status = await lookup(op, **args)
            return status

        async def poll():
            polling.set()
            await resume.wait()

        poll_clock(monkeypatch, poll)
        bridge = SimpleNamespace(call=call, call_from=lookup, close=AsyncMock())
        async with asyncio.timeout(5), create_connected_server_and_client_session(mcp.build(bridge)) as client:
            assert "freefall_wait_task" in {tool.name for tool in (await client.list_tools()).tools}
            async with asyncio.TaskGroup() as group:
                pending = group.create_task(client.call_tool("freefall_wait_task", {"id": 1}))
                await polling.wait()
                other = await read(client, "freefall_wait_task", id=2)
                assert other == dict(task_id=2, state="done", outcome="completed", timed_out=False)
                assert not pending.done()
                resume.set()
            result = pending.result()
            message = " ".join(part.text for part in result.content)
            assert result.isError, message
            assert "unknown task" in message and "other task" not in message

    asyncio.run(run())
