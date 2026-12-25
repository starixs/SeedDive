"""A stopped task can already have changed the app. Both MCP reads must keep that warning (#1981)."""

import asyncio
import json

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from brain_host import as_brain_host
from freefall.mcp import build
from freefall.providers.fake import FakeProvider
from test_routines import App
from test_server import frame


@pytest.mark.parametrize("case", ["no-action", "one-click", "failed-first"])
def test_mcp_reads_keep_the_earlier_action_in_the_stop_note(tmp_path, monkeypatch, case):
    as_brain_host(monkeypatch, "windows")
    prose = "The page is still loading.\n"
    mode = "background"
    if case == "failed-first":
        # Both lines arrive together. The client refuses the first and never receives the second.
        script = ["click 20 10\nclick 10 10\n", prose, prose, prose]
        expected = ["click 20 10"]
    else:
        # The refused shortcut counts as a command, but never reaches the app.
        first = ["click 10 10\n"] if case == "one-click" else []
        script = first + ["press alt+tab\n", "Scroll down to see more results.\n", prose]
        expected = ["click 10 10"] if first else []
    planner = FakeProvider(script=script, chunk=180)
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    async def run():
        app = App(tmp_path)
        app.approve = False
        if case == "failed-first":
            app.reply = {"ok": False, "error": "no_target_app"}
        app.session.cfg.max_turns = 8
        async with create_connected_server_and_client_session(build(app.session)) as mcp:
            await app.session.create(dict(mode=mode, modes=[mode], platform="windows", target_app="FixtureApp"))
            app.session.media(frame())
            app.after = lambda client: client.session.media(frame(18, "blue"))
            final = await app.ask("Advance the fixture and finish the exercise")
            assert [c for event in app.data("computer.commands") for c in event["cmds"]] == app.commands
            assert app.lines == expected
            assert all(c["mode"] == mode for c in app.commands)
            replies = [e["data"]["results"][0] for e in app.sent if e["type"] == "computer.command.results"]
            ok = case == "one-click"
            assert [(r["cmd_id"], r["ok"]) for r in replies] == [(c["cmd_id"], ok) for c in app.commands]
            if case == "failed-first":
                assert replies[0]["error"] == "no_target_app"

            key = final["task_id"]
            assert key == app.data("task.updated")[0]["task_id"]
            status = await mcp.call_tool("freefall_task_status", {"id": key})
            listing = await mcp.call_tool("freefall_tasks", {})
            assert not status.isError and not listing.isError
            task = json.loads(status.content[0].text)
            rows = [json.loads(item.text) for item in listing.content]
            assert task["task_id"] == key and rows == [task]
            assert final["state"] == task["state"] == task["outcome"] == "stopped"
            assert final["notes"] == task["notes"]
            note = task["notes"][-1]
            error = app.data("error")[-1]
            assert error["code"] == "stuck" and error["message"] == note
            # Task-list edits can succeed without a desktop action.
            ending = "so nothing ran on the desktop"
            if case == "failed-first":
                assert "no line" in note and ending in note and "earlier" not in note
            else:
                assert "refused" in note and "could not be read" in note
                if case == "one-click":
                    ending += " in them, after earlier desktop actions ran"
                assert note.endswith(ending)

    asyncio.run(run())
