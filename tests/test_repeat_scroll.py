"""An intervening Tab retires a scroll repeat. A reply alone keeps it (public #2009)."""

import asyncio
import json

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from freefall.config import Config
from freefall.mcp import build
from freefall.providers.fake import FakeProvider
from freefall.types import Frame
from test_mcp_decide_label import session as local_session
from test_server import ack, client, until


@pytest.fixture
def planner(monkeypatch):
    model = FakeProvider(script='done "planned"\n')
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: model)
    return model


def requests(planner):
    return [call["messages"][-1].content.splitlines()[0] for call in planner.calls]


@pytest.mark.parametrize("tab", [True, False], ids=["tab", "reply"])
def test_again_in_a_live_delegate(planner, tab):
    async def run():
        # Keep the whole sequence inside the 15 s repeat window.
        async with asyncio.timeout(10), client() as (ws, s):
            s.cfg.live_provider = "fake:fixture"
            await s.live_start()

            async def accept(line):
                (cmd,) = (await until(ws, "computer.commands"))["cmds"]
                assert cmd["mode"] == "drive" and cmd["line"] == line
                await ack(ws, cmd)
                if line.startswith("scroll"):
                    from test_server import frame

                    seq = s.ring.seq + 1
                    await ws.send(frame(seq, color="gray" if seq % 2 else "silver"))

            async def delegate(text, line):
                started = await s.live.tool_task("delegate", text)
                assert started["ok"]
                await accept(line)
                await until(ws, "task.updated", state="done", task_id=started["task_id"])
                await s.job

            scroll = "scroll 64 48 0 360"
            await delegate("scroll down", scroll)
            assert not planner.calls
            if tab:
                result, _ = await asyncio.gather(s.live.tool_act(["press tab"]), accept("press tab"))
                assert result["ok"]
            else:
                assert (await s.live.tool_say("Here it is"))["ok"]
                await until(ws, "say", text="Here it is")

            await delegate("again", 'done "planned"' if tab else scroll)
            assert requests(planner) == (["Task: again"] if tab else [])

    asyncio.run(run())


@pytest.mark.parametrize("tab", [True, False], ids=["tab", "reply"])
def test_again_in_a_local_mcp_run(planner, tab, monkeypatch):
    async def run():
        s = local_session(Config(provider="fake", decider="fake"))
        s.cfg.app_response_timeout_s = 0.01
        observed = []
        wait_for_change = s.ring.wait_change_after

        async def capture_scroll(t, timeout, client_t=None):
            # The fake capture has no thread. Publish once the scroll has
            # actually been submitted, independently of the MCP round trip.
            assert timeout == s.cfg.app_response_timeout_s
            frame = Frame(b"changed-" + str(s.ring.seq + 1).encode(), 64, 40, s.clock.now())
            assert frame.t > t
            asyncio.get_running_loop().call_soon(s.ring.push, frame)
            actual = await wait_for_change(t, timeout, client_t)
            assert actual is frame
            observed.append(frame.seq)
            return actual

        monkeypatch.setattr(s.ring, "wait_change_after", capture_scroll)
        async with asyncio.timeout(10), create_connected_server_and_client_session(build(s)) as mcp:

            async def task(text):
                started = await mcp.call_tool("freefall_run_task", {"text": text, "mode": "drive"})
                assert not started.isError
                task_id = json.loads(started.content[0].text)["task_id"]
                await s.job
                result = await mcp.call_tool("freefall_task_status", {"id": task_id})
                assert not result.isError
                status = json.loads(result.content[0].text)
                assert status["task_id"] == task_id and status["title"] == text
                assert status["outcome"] == "completed"
                return status["notes"]

            first = await task("scroll down")
            assert first == ["instant: scroll 32 20 0 360 (ok)"]
            assert not planner.calls
            if tab:
                result = await mcp.call_tool("freefall_act", {"lines": ["press tab"]})
                assert not result.isError and result.content[0].text == "press tab (ok)"
            else:
                assert await task("Describe this page") == ["planned"]

            assert await task("again") == (["planned"] if tab else first)
            assert requests(planner) == (["Task: again"] if tab else ["Task: Describe this page"])
            assert len(observed) == (1 if tab else 2)

    asyncio.run(run())


def test_local_mcp_scroll_without_a_new_frame_cannot_complete(planner):
    async def run():
        s = local_session(Config(provider="fake", decider="fake"))
        s.cfg.app_response_timeout_s = 0.01
        async with asyncio.timeout(10), create_connected_server_and_client_session(build(s)) as mcp:
            started = await mcp.call_tool("freefall_run_task", {"text": "scroll down", "mode": "drive"})
            assert not started.isError
            task_id = json.loads(started.content[0].text)["task_id"]
            await s.job
            result = await mcp.call_tool("freefall_task_status", {"id": task_id})
            assert not result.isError
            assert json.loads(result.content[0].text)["outcome"] == "stopped"
            assert not planner.calls

    asyncio.run(run())
