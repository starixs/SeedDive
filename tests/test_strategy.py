"""Real session, simulated private client. No live screen, events, network or saved login."""

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
import brain_host

from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.providers.raixis import RaixisProvider
from freefall.server import strategy
from freefall.strategies import candidates
from freefall.strategies.merge import MERGE
from test_merge_board import sample
from test_routines import App

START = (1024, 0, 1024, 0) + (0,) * 12
END = (2048, 0, 0, 2) + (0,) * 12
GOAL = "帮我玩到2048"


@pytest.mark.parametrize(
    "text",
    [
        GOAL,
        "帮我把这局玩到 2048！",
        "请帮我合出二零四八。",
        "帮我玩到两千零四十八。",
        "win 2048",
        "帮我玩2048，直到合出2048",
    ],
)
def test_explicit_goals(text):
    assert candidates(text) == {"merge_2048": MERGE}


@pytest.mark.parametrize(
    "text",
    [
        "写一个2048游戏",
        "怎么才能玩到2048？",
        "玩到2048分",
        "不要帮我玩到2048",
        "帮我玩到2048再发给同事",
        "2048",
        "2048走一步",
        "play 2048 until the score passes 100",
        "只帮我按左键",
        "帮我玩到2048？",
    ],
)
def test_other_intents_are_not_long_tasks(text):
    assert not candidates(text)


@pytest.mark.parametrize(
    "answer,ok",
    [
        ('{"strategy":"merge_2048"}', True),
        ('{"strategy":"other"}', False),
        ('{"strategy":"none","strategy":"merge_2048"}', False),
        ('{"strategy":"merge_2048","cmd":"press up"}', False),
        ('[["strategy","merge_2048"]]', False),
        ("press up", False),
    ],
)
def test_route_is_text_only_and_requires_one_known_id(monkeypatch, answer, ok):
    calls = []

    async def stream(*, payload, **kwargs):
        calls.append(payload)
        yield answer

    model = RaixisProvider("doubao-seed-2-2-turbo", Config())
    monkeypatch.setenv("RAIXIS_ACCESS_TOKEN", "test")
    monkeypatch.setattr(model, "_stream_responses_once", stream)
    choice = asyncio.run(model.select_strategy(GOAL, [MERGE.name]))
    assert choice == (MERGE.name if ok else None)
    assert len(calls) == 1
    assert calls[0]["stardive_strategy"] == {"candidates": [MERGE.name], "request": GOAL}
    assert GOAL not in str(calls[0]["input"]) and "none" in str(calls[0]["input"])


def show(client, cells, score, *, captured=1, won=False, left=84):
    f, t = sample(cells, score=score, overlay=won, left=left)
    s = client.session
    f.t = s.clock.now()
    f.meta = dict(meta_received=True, client_ts=captured, captured=captured, windows=2)
    s.ring.push(f)
    t.frame_seq = f.seq
    s.elements.put(t)


@asynccontextmanager
async def harness(tmp_path, monkeypatch, *, private=True, capable=True, platform="macos"):
    brain_host.as_brain_host(monkeypatch, platform)
    client = App(tmp_path)
    s = client.session
    m = RaixisProvider("doubao-seed-2-2-turbo", s.cfg)
    route = AsyncMock(return_value=MERGE.name)
    monkeypatch.setattr(m, "select_strategy", route)
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: m)
    monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: FakeDecider({"risk": 0}))
    monkeypatch.setattr(strategy, "READBACK_SECONDS", 0.35)
    monkeypatch.setattr("freefall.strategies.merge.merge_search.choose", lambda cells: "left")
    try:
        await s.create(
            dict(
                mode="background",
                modes=["background"],
                platform=platform,
                capture="app" if private else "screen",
                target_app="FixtureApp",
                capabilities=["routines"] + (["input.single_window"] if capable else []),
            )
        )
        show(client, START, 0)
        yield client, route
    finally:
        await s.close()


@pytest.mark.parametrize("platform", ["macos", "windows"])
def test_one_spoken_task_has_one_route_one_command_and_a_verified_score(tmp_path, monkeypatch, platform):
    async def run():
        async with harness(tmp_path, monkeypatch, platform=platform) as (client, route):
            client.after = lambda c: show(c, END, 2048, won=True)
            done = await client.ask(GOAL, spoken=True)
            assert done["state"] == "done" and "routine" not in done
            route.assert_awaited_once_with(GOAL, [MERGE.name])
            assert client.lines == ["press left"]
            assert client.commands[0]["single_window"] is True
            assert client.commands[0]["frame_seq"] == 1
            assert "得分 2048" in client.data("say")[-1]["text"]
            assert client.data("computer.safety.finished")[0]["outcome"] == "allow"
            assert not client.session.pending

    asyncio.run(run())


@pytest.mark.parametrize(
    "case", ["failed", "wrong_score", "wrong_board", "late_capture", "moved", "no_frame", "unchanged"]
)
def test_no_replay_on_unknown_result(tmp_path, monkeypatch, case):
    async def run():
        async with harness(tmp_path, monkeypatch) as (client, route):
            if case == "failed":
                client.reply = dict(ok=False, error="no acknowledgement")
            elif case == "wrong_score":
                client.after = lambda c: show(c, END, 2044, won=True)
            elif case == "wrong_board":
                client.after = lambda c: show(c, (2048, 2, 2, 0) + (0,) * 12, 2048, won=True)
            elif case == "late_capture":
                client.after = lambda c: show(c, END, 2048, won=True, captured=0.4)
            elif case == "moved":
                client.after = lambda c: show(c, END, 2048, won=True, left=30)
            elif case == "unchanged":
                client.after = lambda c: show(c, START, 0)
            done = await client.ask(GOAL)
            assert done["state"] == "stopped"
            assert client.lines == ["press left"] and not client.data("say")
            assert route.await_count == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    "case", ["no_capability", "screen", "declined", "hold", "focus", "held", "stale", "stop", "preflight"]
)
def test_invalid_authority_never_sends_a_key(tmp_path, monkeypatch, case):
    async def run():
        async with harness(tmp_path, monkeypatch, private=case != "screen", capable=case != "no_capability") as (
            c,
            route,
        ):
            s = c.session
            if case == "declined":
                route.return_value = None
            if case == "focus":
                s.state["ax_focus"] = {"role": "AXTextField"}
            if case == "held":
                s.state["held"] = ["cmd"]
            if case == "stale":
                s.ring.newest().meta["client_ts"] = 12
            if case in ("hold", "stop"):

                async def changed(*args):
                    if case == "hold":
                        s.note_frames_held("paused")
                        s.note_frames_held(None)
                    else:
                        s.planning.interrupt()
                    return MERGE.name

                route.side_effect = changed
            if case == "preflight":
                original = c.send

                async def send(msg):
                    if json.loads(msg)["type"] == "computer.safety.finished":
                        show(c, END, 2048, won=True)
                    await original(msg)

                c.send = send
            done = await c.ask(GOAL)
            assert done["state"] == "stopped" or done.get("needs_input")
            assert not c.lines
            if case in ("screen", "no_capability"):
                route.assert_not_called()

    asyncio.run(run())


def test_generic_step_limit_and_stop_during_readback(tmp_path, monkeypatch):
    async def run():
        async with harness(tmp_path, monkeypatch) as (c, _):
            fake = replace(MERGE, max_steps=1, result=lambda state: None)
            monkeypatch.setattr(strategy, "candidates", lambda text: {fake.name: fake})
            c.after = lambda c: show(c, END, 2048, won=True)
            assert (await c.ask(GOAL))["state"] == "stopped"
            assert c.lines == ["press left"]
        async with harness(tmp_path, monkeypatch) as (c, _):
            c.reply = None
            await c.receive("input.text.append", text=GOAL)
            async with asyncio.timeout(2):
                await c.blocked.wait()
                await c.session.stop()
            assert c.lines == ["press left"] and not c.session.pending and not c.session.turn_busy()

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["before_send", "at_client"])
def test_only_a_proven_unposted_move_can_replan_on_a_matching_new_frame(tmp_path, monkeypatch, phase):
    async def run():
        async with harness(tmp_path, monkeypatch) as (c, route):
            original = c.send
            refreshed = False

            async def send(msg):
                nonlocal refreshed
                event = json.loads(msg)["type"]
                if phase == "before_send" and not refreshed and event == "computer.safety.finished":
                    refreshed = True
                    show(c, START, 0)
                if event == "computer.commands":
                    if not refreshed:
                        c.reply = dict(ok=False, error="strategy_frame_advanced")
                        show(c, START, 0)
                        refreshed = True
                    else:
                        show(c, END, 2048, won=True)
                await original(msg)

            c.send = send
            done = await c.ask(GOAL)
            assert done["state"] == "done"
            assert [cmd["frame_seq"] for cmd in c.commands] == ([2] if phase == "before_send" else [1, 2])
            assert route.await_count == 1

    asyncio.run(run())


def test_animation_frame_does_not_trigger_another_move(tmp_path, monkeypatch):
    async def run():
        async with harness(tmp_path, monkeypatch) as (c, route):

            def animate(c):
                show(c, (1024, 1024, 0, 0) + (0,) * 12, 0)
                # A valid-looking intermediate image has no spawned tile.
                asyncio.get_running_loop().call_soon(lambda: show(c, END, 2048, won=True))

            c.after = animate
            done = await c.ask(GOAL)
            assert done["state"] == "done"
            assert c.lines == ["press left"]

    asyncio.run(run())


def test_strategy_cannot_be_started_by_a_replayed_title_or_an_mcp_task(tmp_path, monkeypatch):
    async def run():
        async with harness(tmp_path, monkeypatch) as (c, route):
            from freefall.brain.loop import RunResult

            ordinary = AsyncMock(return_value=RunResult("done", "ordinary planner"))
            monkeypatch.setattr("freefall.server.session.SessionBrain.run", ordinary)
            await c.ask(GOAL, replay=True)
            await c.session.call("run_task", text=GOAL)
            await c.session.job
            assert ordinary.await_count == 2 and not c.lines
            route.assert_not_awaited()

    asyncio.run(run())
