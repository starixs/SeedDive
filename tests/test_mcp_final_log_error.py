"""A failed final log write must not change the result returned to an MCP client."""

import asyncio
import errno
import io
import json
from unittest.mock import AsyncMock

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from freefall.config import Config
from freefall.mcp import build
from freefall.providers.base import ProviderError
from freefall.server.session import Session
from freefall.telemetry import Telemetry
from freefall.types import Frame
from test_unreadable_reply_retry import Planner


class FullAtRunDone(io.StringIO):
    """Preserve the attempted final record even after telemetry closes the file."""

    def __init__(self):
        super().__init__()
        self.attempts = []

    def write(self, line):
        record = json.loads(line)
        if record["type"] == "run_done":
            self.attempts.append(record)
            raise OSError(errno.ENOSPC, "log full")
        return super().write(line)


@pytest.mark.parametrize(
    "verb, result, state, outcome",
    [
        ("say", "asked", "done", "needs_input"),
        ("done", "done", "done", "completed"),
        (None, "error", "stopped", "stopped"),
    ],
)
def test_mcp_outcome_survives_a_failed_run_done_write(monkeypatch, verb, result, state, outcome):
    title, note = "Prepare a draft", "Which folder?"
    reply = f'{verb} "{note}"\n' if verb else ProviderError("HTTP 401 from example.invalid")
    model = Planner(reply)
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: model)
    log = FullAtRunDone()

    async def run():
        s = Session(Config(provider="fake", decider="fake", log_sessions=False), ws=object())
        s.emit = AsyncMock()
        s.request = AsyncMock(return_value={"ok": True})
        s.ring.push(Frame(b"test", 80, 60, s.clock.now()))
        s.telemetry = Telemetry("unused", s.clock, enabled=False)
        s.telemetry._fh = log
        # An earlier task with the same title and note makes the returned id matter.
        other = s.tasks.add(title)
        s.tasks.note(note, other.id)
        s.tasks.done(other.id)
        async with create_connected_server_and_client_session(build(s)) as client:
            started = await client.call_tool("freefall_run_task", {"text": title, "mode": "drive"})
            assert not started.isError
            task_id = json.loads(started.content[0].text)["task_id"]
            await asyncio.wait_for(s.job, timeout=5)
            status = await client.call_tool("freefall_task_status", {"id": task_id})
            tasks = await client.call_tool("freefall_tasks", {})
        errors = [call.kwargs for call in s.emit.await_args_list if call.args == ("error",)]
        return task_id, other.id, status, tasks, errors

    task_id, other_id, status, tasks, errors = asyncio.run(run())
    (final,) = log.attempts
    assert final["status"] == result
    assert task_id != other_id
    assert not status.isError and not tasks.isError
    got = json.loads(status.content[0].text)
    rows = [json.loads(item.text) for item in tasks.content]
    assert len(rows) == 2
    assert {row["task_id"] for row in rows} == {task_id, other_id}
    assert [row for row in rows if row["task_id"] == task_id] == [got]
    assert (got["task_id"], got["state"], got["outcome"]) == (task_id, state, outcome)
    if verb:
        assert not errors and got["notes"] == [note]
    else:
        (error,) = errors
        assert "HTTP 401 from example.invalid" in final["error"]
        assert final["error"] in error["message"]
        assert error["code"] == "error" and "log full" not in error["message"]
        assert got["notes"] == [error["message"]]
