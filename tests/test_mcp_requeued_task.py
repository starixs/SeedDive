"""A planner can switch the task receiving notes without starting a second run."""

import asyncio
import json
from unittest.mock import AsyncMock

from mcp.shared.memory import create_connected_server_and_client_session

from freefall.config import Config
from freefall.mcp import build
from freefall.providers.fake import FakeProvider
from freefall.server.session import HEADER, Session
from test_protocol_spec import FakeWS, jpeg


def test_mcp_keeps_notes_and_outcomes_by_id_when_the_planner_switches_tasks(monkeypatch):
    title = "Prepare a draft"
    saved, added, question = "Saved outline", "Include figures", "Which folder?"

    async def run():
        session = Session(Config(provider="fake", decider="fake", log_sessions=False), ws=FakeWS())
        async with create_connected_server_and_client_session(build(session)) as client:
            session.media(HEADER.pack(1, 0, 1) + jpeg())
            session.request = AsyncMock(return_value={"ok": True})

            # A completed task has the same title and initial note as the queued one.
            control = session.tasks.add(title)
            queued = session.tasks.add(title)
            session.tasks.done(control.id)
            assert queued.status == "queued"
            for task in (control, queued):
                session.tasks.note(saved, task.id)

            model = FakeProvider(script=f'task activate {queued.id}\nnote "{added}"\nsay "{question}"\n')
            monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: model)
            started = await client.call_tool("freefall_run_task", {"text": title, "mode": "drive"})
            assert not started.isError
            run_id = json.loads(started.content[0].text)["task_id"]
            await asyncio.wait_for(session.job, timeout=5)

            expected = {
                control.id: ("done", "completed", [saved]),
                queued.id: ("queued", None, [saved, added]),
                run_id: ("done", "needs_input", [question]),
            }
            listed = await client.call_tool("freefall_tasks", {})
            statuses = {key: await client.call_tool("freefall_task_status", {"id": key}) for key in expected}
        return expected, listed, statuses

    expected, listed, statuses = asyncio.run(run())
    assert not listed.isError
    rows = [json.loads(item.text) for item in listed.content]
    assert len(rows) == len(expected) == 3
    for key, status in statuses.items():
        assert not status.isError
        task = json.loads(status.content[0].text)
        assert [row for row in rows if row["task_id"] == key] == [task]
        assert task["title"] == title
        assert (task["state"], task["outcome"], task["notes"]) == expected[key]
