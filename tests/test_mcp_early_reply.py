"""Both MCP reads should keep a parsed question when early completion overlaps it (#2033).

Adapted from Freefall #2492 by jiangjiangshishi123 (4db6aef, MIT).
"""

import asyncio
import json

from mcp.shared.memory import create_connected_server_and_client_session

from freefall.decide.fake import FakeDecider
from freefall.mcp import build
from freefall.providers.fake import FakeProvider
from test_routines import App
from test_server import frame

SCROLL = "scroll 30 20 0 32"
QUESTION = "Which list?"


async def run_task(app, mcp, monkeypatch, verb, seq):
    # Release the early verdict only after the second line has streamed in full.
    streamed = asyncio.Event()

    class Planner(FakeProvider):
        async def stream(self, *args, **kwargs):
            async for piece in super().stream(*args, **kwargs):
                yield piece
            if len(self.calls) == 2:
                streamed.set()

    class Judge(FakeDecider):
        async def decide(self, questions, **kwargs):
            if questions[0].name == "step_done":
                await streamed.wait()
            return await super().decide(questions, **kwargs)

    planner = Planner(script=[SCROLL + "\n", f'{verb} "{QUESTION}"\n'])
    judge = Judge({"risk": 0, "step_done": 0.80})
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)
    monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: judge)
    app.session.media(frame(seq))
    app.after = lambda client: client.session.media(frame(seq + 1, "blue"))
    previous = app.session.job
    start = await mcp.call_tool("freefall_run_task", {"text": "Show the list"})
    assert not start.isError
    job = app.session.job
    assert job is not None and job is not previous, "freefall_run_task did not start a new job"
    await asyncio.wait_for(job, timeout=4)
    assert streamed.is_set() and len(planner.calls) == 2
    assert sum("step_done" in c["questions"] for c in judge.calls) == 1
    final = app.data("task.updated")[-1]
    (started,) = start.content
    assert final["task_id"] == json.loads(started.text)["task_id"]
    return final


def test_mcp_distinguishes_a_held_question_from_done(tmp_path, monkeypatch):
    async def run():
        app = App(tmp_path)
        try:
            await app.session.create(dict(mode="background", modes=["background"], target_app="FixtureApp"))
            async with create_connected_server_and_client_session(build(app.session)) as mcp:
                asked = await run_task(app, mcp, monkeypatch, "say", 1)
                done = await run_task(app, mcp, monkeypatch, "done", 3)
                assert asked["task_id"] != done["task_id"]
                assert asked["needs_input"] is True and "needs_input" not in done
                assert "outcome" not in asked and "outcome" not in done
                listing = await mcp.call_tool("freefall_tasks", {})
                assert not listing.isError
                rows = [json.loads(item.text) for item in listing.content]
                for final, expected in ((asked, "needs_input"), (done, "completed")):
                    key = final["task_id"]
                    status = await mcp.call_tool("freefall_task_status", {"id": key})
                    assert not status.isError
                    (detail,) = status.content
                    task = json.loads(detail.text)
                    assert task["task_id"] == key and task["state"] == final["state"] == "done"
                    assert task["title"] == final["title"] == "Show the list"
                    for items in (rows, listing.structuredContent["result"]):
                        assert len(items) == 2
                        assert [row for row in items if row["task_id"] == key] == [task]
                    assert task["outcome"] == expected and task["notes"] == final["notes"]
                assert asked["notes"] == [QUESTION] and QUESTION not in done["notes"]
                assert app.lines == [SCROLL, f'say "{QUESTION}"', SCROLL]
                assert [row["text"] for row in app.data("say")] == [QUESTION]
        finally:
            await app.session.close()

    asyncio.run(run())
