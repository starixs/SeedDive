"""Real session and wire, synthetic desktop and scripted realtime service."""

import asyncio
import json
import struct
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall import raixis_auth
from freefall.config import RAIXIS_REALTIME, RAIXIS_SEED, Config
from freefall.live import seed_realtime as seed
from freefall.server.session import Session
from test_seed_realtime import Peer
from test_seed_stream import until
from test_server import frame

ASR = "conversation.item.input_audio_transcription."


@asynccontextmanager
async def hosted(monkeypatch, mode="drive"):
    peer = Peer()
    messages = []
    monkeypatch.setattr(raixis_auth, "get_access_token", lambda: "fixture")
    monkeypatch.setattr(raixis_auth, "api_base", lambda: "https://gateway.example")
    monkeypatch.setattr(seed, "_Connect", AsyncMock(return_value=peer))

    async def send(raw):
        if isinstance(raw, str):
            event = json.loads(raw)
            messages.append((event["type"], event["data"]))

    s = Session(
        Config(provider=RAIXIS_SEED, live_provider=RAIXIS_REALTIME, stt="off", decider="fake"),
        ws=SimpleNamespace(send=send),
    )
    s.owner = True
    s.mode = mode
    s.modes.add(mode)
    try:
        peer.push("session.created")
        await s.live_start(RAIXIS_REALTIME)
        s.live.feed_audio(struct.pack("<h", 2500) * 1920)
        await until(lambda: len(peer.sent) >= 5)
        s.media(frame(1))
        yield s, peer, messages
    finally:
        peer.push("session.closed")
        await s.close()


def request(peer, utterance, n=1, op="start", name="submit_task", **args):
    peer.push(ASR + "started", item_id=f"u{n}")
    peer.push(ASR + "completed", item_id=f"u{n}", text=utterance)
    peer.push("response.created", response_id=f"r{n}")
    call(peer, n, name, op=op, **args)


def call(peer, n, name="submit_task", cid=None, **args):
    peer.push(
        "response.function_call_arguments.done",
        response_id=f"r{n}",
        items=[dict(name=name, call_id=cid or f"c{n}", arguments=json.dumps(args))],
    )


async def result(peer, cid="c1"):
    def results():
        return {
            i["call_id"]: json.loads(i["content"][0]["text"])
            for e in peer.sent
            if e["type"] == "conversation.item.create"
            for i in e["items"]
        }

    await until(lambda: cid in results())
    return results()[cid]


@pytest.mark.parametrize("mode", ["drive", "background"])
def test_only_final_user_request_goes_to_shared_planner(monkeypatch, mode):
    async def run():
        async with hosted(monkeypatch, mode) as (s, peer, messages):
            tools = peer.sent[0]["session"]["tools"]
            assert {t["name"] for t in tools} == {"submit_task"}
            assert "cua_run_code" not in peer.sent[0]["session"]["instructions"]
            start = AsyncMock(return_value={"task_id": 17})
            monkeypatch.setattr(s, "start", start)
            request(peer, "打开归档文件夹")
            assert (await result(peer))["ok"]
            assert start.await_args.args[0] == "打开归档文件夹"
            call(peer, 1, cid="c2", op="start")
            assert not (await result(peer, "c2"))["ok"]
            start.assert_awaited_once()
            assert not any(k == "computer.commands" for k, _ in messages)

    asyncio.run(run())


@pytest.mark.parametrize("name", ["act", "cua_run_code", "task", "draw", "submit_task"])
def test_unadvertised_action_or_model_text_is_never_executed(monkeypatch, name):
    async def run():
        async with hosted(monkeypatch) as (s, peer, messages):
            monkeypatch.setattr(s, "start", AsyncMock())
            request(peer, "你好", name=name, text="打开私人文件")
            assert not (await result(peer))["ok"]
            s.start.assert_not_awaited()
            assert not any(k == "computer.commands" for k, _ in messages)

    asyncio.run(run())


def test_hosted_silence_releases_cloud_while_desktop_job_runs(monkeypatch):
    async def run():
        async with hosted(monkeypatch) as (s, peer, _):
            s.job = asyncio.create_task(asyncio.Event().wait())
            agent = s.live
            agent._last_activity -= 10
            assert agent._can_sleep()
            await until(lambda: any(e["type"] == "session.close" for e in peer.sent))
            peer.push("session.closed")
            await until(lambda: agent.backend._ws is None)
            assert s.live is agent and not s.job.done()
            await s.live_stop()
            assert not s.job.done()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["drive", "background"])
def test_real_planner_keeps_the_full_folder_name(monkeypatch, mode):
    from freefall.types import Frame
    from test_completion_feedback import listing
    from brain_host import as_brain_host

    as_brain_host(monkeypatch, "macos")

    async def run():
        async with hosted(monkeypatch, mode) as (s, peer, _):
            s.platform = "macos"
            s.capture_mode = "app"
            s.target_app = "Finder"
            f = s.ring.push(Frame(b"synthetic", 1280, 831, s.clock.now()))
            s.elements.put(listing(f.seq, "Home", ["蚯蚓APP", "蚯蚓APP.txt"]))
            monkeypatch.setattr(s, "_require_key_async", AsyncMock())
            monkeypatch.setattr(s, "plan", AsyncMock())
            request(peer, "打开蚯蚓 APP")
            assert (await result(peer))["ok"]
            await s.job
            brain, task = s.plan.await_args.args[:2]
            assert task.title == "打开蚯蚓 APP"
            assert not brain.gate.direct and brain.executor.live_action is None
            assert brain.cfg.mode == mode

    asyncio.run(run())


@pytest.mark.parametrize("op", ["supplement", "replace", "start"])
def test_speech_during_planning(monkeypatch, op):
    async def run():
        async with hosted(monkeypatch) as (s, peer, _):
            monkeypatch.setattr(s, "_require_key_async", AsyncMock())
            monkeypatch.setattr(s, "plan", AsyncMock())
            initial = s.tasks.add("查看本地项目", activate=True)
            s.current = initial.id
            old = s.job = asyncio.create_task(asyncio.Event().wait())
            request(peer, ("停止当前任务，改为" if op == "replace" else "") + "只看昨天修改的文件", op=op)
            reply = await result(peer)
            if op == "start":
                assert not reply["ok"] and not old.done()
                return
            assert reply["ok"] and old.cancelled()
            await s.job
            _, task = s.plan.await_args.args[:2]
            assert ("查看本地项目" in task.title) == (op == "supplement")
            assert task.title.endswith("只看昨天修改的文件")
            assert (task.id == initial.id) == (op == "supplement")

    asyncio.run(run())


def test_unanswered_speech_can_sleep_without_cancelling_planner(monkeypatch):
    async def run():
        async with hosted(monkeypatch) as (s, peer, _):
            s.job = asyncio.create_task(asyncio.Event().wait())
            peer.push(ASR + "completed", text="进展如何")
            await until(lambda: s.live.backend.reply_pending)
            s.live._last_activity -= 6
            assert not s.live._can_sleep()
            s.live._last_activity -= 10
            assert s.live._can_sleep()
            assert not s.job.done()

    asyncio.run(run())


def test_planner_submission_is_terminal_for_the_voice_turn(monkeypatch):
    async def run():
        async with hosted(monkeypatch) as (s, peer, messages):
            monkeypatch.setattr(s, "start", AsyncMock(return_value={"task_id": 42}))
            request(peer, "打开归档文件夹")
            assert (await result(peer))["ok"]
            peer.push("response.output_text.done", response_id="r1", text="已经打开")
            peer.push("response.done", response_id="r1")
            await until(lambda: any(k == "live.activity" and not d["active"] for k, d in messages))
            assert not s.live.backend.reply_pending
            assert not any(d.get("text") == "已经打开" for _, d in messages)

    asyncio.run(run())


@pytest.mark.parametrize("changed", [False, True])
def test_question_while_planning_checks_frame_before_resuming(monkeypatch, changed):
    from freefall.commands import parse_line
    from freefall.server.dispatch import WireSink

    async def run():
        async with hosted(monkeypatch) as (s, peer, _):
            s.job = asyncio.create_task(asyncio.Event().wait())
            s.request = AsyncMock(return_value={"ok": True})
            s.cmd_id = "check"
            current = s.ring.newest()
            current.meta["display"] = 1
            peer.push(ASR + "completed", text="进展如何")
            await until(s.live.holding_input)
            action = asyncio.create_task(WireSink(s).execute(parse_line("click 20 14"), current))
            await asyncio.sleep(0)
            assert not action.done() and not s.request.called
            if changed:
                s.media(frame(2, "red"))
                s.ring.newest().meta["display"] = 1
            peer.push("response.created", response_id="q")
            peer.push("response.done", response_id="q")
            result = await asyncio.wait_for(action, 1)
            assert result.error == ("stale_target" if changed else None)
            assert s.request.await_count == int(not changed)
            assert not s.job.done()

    asyncio.run(run())


def test_supplement_cannot_repeat_unacknowledged_input(monkeypatch):
    async def run():
        async with hosted(monkeypatch) as (s, peer, _):
            initial = s.tasks.add("查看本地项目", activate=True)
            s.current = initial.id
            s.job = asyncio.create_task(asyncio.Event().wait())
            s.sent_cmd_id = "unconfirmed"
            s.pending[s.sent_cmd_id] = asyncio.get_running_loop().create_future()
            monkeypatch.setattr(s, "start", AsyncMock(return_value={"task_id": 8}))
            request(peer, "只看昨天修改的文件", op="supplement")
            assert not (await result(peer))["ok"]
            s.start.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["drive", "background"])
def test_folder_request_runs_once_through_receipt_and_fresh_evidence(monkeypatch, mode):
    from io import BytesIO
    from PIL import Image
    from brain_host import as_brain_host
    from freefall.providers.fake import FakeProvider
    from freefall.types import Frame
    from test_completion_feedback import listing

    as_brain_host(monkeypatch, "macos")

    async def run():
        async with hosted(monkeypatch, mode) as (s, peer, events):
            s.platform = "macos"
            s.capture_mode = "app"
            s.target_app = "Finder"
            s.voice_context.restore("test-account", False)
            model = FakeProvider(script=["double 170 118\nclick 300 200\n", "double 170 118\n"])
            monkeypatch.setattr("freefall.server.session.get_provider", lambda *args: model)
            monkeypatch.setattr(s, "_require_key_async", AsyncMock())
            actions = []

            def view(title, names, at):
                jpg = BytesIO()
                Image.new("RGB", (1280, 831), "white" if names else "blue").save(jpg, "JPEG")
                f = s.ring.push(
                    Frame(
                        jpg.getvalue(), 1280, 831, s.clock.now(), meta={"captured": at, "client_ts": at, "display": 1}
                    )
                )
                s.elements.put(listing(f.seq, title, names))

            view("Home", ["Archive"], 1.0)

            async def desktop(*args, cmds):
                actions.append(cmds[0]["line"])
                view("Archive", [], 3.0)
                return dict(ok=True, observed={"via": "pid-events"}, at=2.0)

            s.request = desktop
            request(peer, "双击Archive文件夹")
            assert (await result(peer))["ok"]
            await asyncio.wait_for(s.job, 4)
            assert actions == ["double 170 118"]
            assert len(model.calls) == 1
            updates = [d for k, d in events if k == "task.updated"]
            assert updates[0]["origin"] == "user"
            assert updates[-1]["state"] == "done"
            assert any(role == "task" for role, _ in s.voice_context.turns)

    asyncio.run(run())


def test_abandoned_partial_transcript_never_submits_or_extends_paid_silence(monkeypatch):
    async def run():
        async with hosted(monkeypatch) as (s, peer, events):
            peer.push(ASR + "started", item_id="abandoned")
            peer.push(ASR + "delta", delta="打开")
            await until(lambda: any(k == "live.transcript" for k, _ in events))
            assert not s.live._can_sleep()
            s.live._last_activity -= 5.1
            assert s.live._can_sleep()
            assert s.live.hosted.ready is None
            assert s.current is None

    asyncio.run(run())


@pytest.mark.parametrize("swap", ["account", "display", "mode"])
def test_changed_scope_after_speech_refuses_submitted_task(monkeypatch, swap):
    async def run():
        async with hosted(monkeypatch) as (s, peer, _):
            s.voice_context.restore("a", False)
            monkeypatch.setattr(s, "start", AsyncMock())
            peer.push(ASR + "completed", item_id="x", text="打开归档文件夹")
            peer.push("response.created", response_id="r1")
            await until(lambda: s.live.hosted.ready is not None)
            if swap == "account":
                s.voice_context.restore("b", False)
            elif swap == "display":
                s._frame_generation += 1
            else:
                s.mode = "background"
            call(peer, 1, op="start")
            assert not (await result(peer))["ok"]
            s.start.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["drive", "background"])
@pytest.mark.parametrize("op", ["start", "supplement", "replace"])
@pytest.mark.parametrize("draining", [True, False])
def test_new_spoken_goal_after_completion(monkeypatch, mode, op, draining):
    async def run():
        async with hosted(monkeypatch, mode) as (s, peer, events):
            release = asyncio.Event()
            old = s.job = s.finishing_job = asyncio.create_task(release.wait())
            entered = asyncio.Event()
            wait = s.wait_finishing_job

            async def draining_job():
                entered.set()
                await wait()

            monkeypatch.setattr(s, "wait_finishing_job", draining_job)
            monkeypatch.setattr(s, "start", AsyncMock(return_value={"task_id": 2}))
            if not draining:
                release.set()
                await old
            request(peer, "再打开项目文件夹。", op=op)
            if draining:
                await until(lambda: entered.is_set() or any(k == "error" for k, _ in events))
                assert not s.start.called
                release.set()
            assert (await result(peer))["ok"]
            s.start.assert_awaited_once()
            assert s.start.await_args.args[0] == "再打开项目文件夹。"
            assert s.start.await_args.kwargs["key"] is None
            assert not old.cancelled()

    asyncio.run(run())


@pytest.mark.parametrize("words", ["帮我从浏览器上打开抖音", "请用浏览器打开公开示例", "在浏览器里搜索天气"])
def test_new_request_keeps_full_scope_and_target(monkeypatch, words):
    from freefall import instant
    from freefall.server.windows_outcome import activation_goal

    async def run():
        async with hosted(monkeypatch) as (s, peer, events):
            monkeypatch.setattr(s, "start", AsyncMock(return_value={"task_id": 2}))
            request(peer, words, op="start")
            assert (await result(peer))["ok"]
            s.start.assert_awaited_once()
            assert s.start.await_args.args[0] == words
            assert instant.match(words, platform="windows") is None
            assert activation_goal(words) is None

    asyncio.run(run())


@pytest.mark.parametrize(
    "words", ["只看昨天的", "打开它", "打开了吗", "然后呢", "再试一次", "打开归档文件夹了吗？", "从浏览器上打开它"]
)
def test_late_fragment_does_not_replay_completed_task(monkeypatch, words):
    async def run():
        async with hosted(monkeypatch) as (s, peer, events):
            monkeypatch.setattr(s, "start", AsyncMock())
            request(peer, words, op="supplement")
            assert (await result(peer))["error"] == "needs_clarification"
            s.start.assert_not_awaited()
            assert any(k == "say" for k, _ in events)
            assert not any(k == "error" for k, _ in events)

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["drive", "background"])
@pytest.mark.parametrize(
    "status", ["ready", "local", "direction", "ambiguous", "stale", "pending", "missing_proof", "shortcut", "takeover"]
)
@pytest.mark.parametrize("scope", ["app", "screen"])
@pytest.mark.parametrize("raixis_grid", [False, True])
def test_scoped_screen_folder_voice(monkeypatch, mode, status, scope, raixis_grid):
    from io import BytesIO
    from PIL import Image
    from brain_host import as_brain_host
    from freefall.providers.fake import FakeProvider
    from freefall.providers.raixis import RaixisProvider
    from freefall.types import Frame

    as_brain_host(monkeypatch, "macos")

    async def run():
        async with hosted(monkeypatch, mode) as (s, peer, events):
            s.platform = "macos"
            s.capture_mode = scope
            s.target_app = "Fixture" if scope == "app" else None
            s.capabilities = set(s.capabilities) | {"ax.query", "ax.directory"}
            if status == "direction":
                s.capabilities.add("ax.directory.window")
            s.voice_context.restore("test-account", False)
            from freefall.server.dispatch import WireGate

            risk = AsyncMock(return_value=(0.0, 1.0, "fixture"))
            monkeypatch.setattr(WireGate, "risk", risk)
            if status == "local":
                s.platform = None  # StarDive.app omits platform on the wire.
                s.capabilities.add("ax.directory.local")
            token = "dir_local-00000000-0000-0000-0000-000000000001" if status == "local" else "dir_fixture"
            model = FakeProvider(script=["double 300 210\n"] * 2)
            if raixis_grid:
                model.coordinate_space = RaixisProvider.coordinate_space
            monkeypatch.setattr("freefall.server.session.get_provider", lambda *args: model)
            monkeypatch.setattr(s, "_require_key_async", AsyncMock())
            from freefall.server.dispatch import SessionBrain

            visual = AsyncMock(return_value=0.97)

            async def check(brain):
                brain._last_check_seq = brain.ring.newest().seq
                return await visual()

            monkeypatch.setattr(SessionBrain, "_early_done", check)
            actions, queries, completion = [], [], []

            def frame_at(at):
                jpg = BytesIO()
                Image.new("RGB", (1280, 831), "white" if at == 1 else "blue").save(jpg, "JPEG")
                s.ring.push(
                    Frame(
                        jpg.getvalue(), 1280, 831, s.clock.now(), meta={"captured": at, "client_ts": at, "display": 1}
                    )
                )

            frame_at(1.0)

            async def desktop(key, kind, timeout, **data):
                if kind == "ax.query":
                    queries.append(data)
                    if actions:
                        assert data["directory_token"] == token
                        if status == "takeover":
                            s.planning.completion_trace = completion.append
                            s.planning.interrupt("user input")
                        return dict(
                            directory_status={"pending": "pending", "missing_proof": "missing"}.get(status, "opened"),
                            directory_token=token,
                            elements=[],
                            frame=[1280, 831],
                        )
                    assert "归档" in data["directory_names"]
                    if status == "direction":
                        assert data["directory_side"] == "right" and data["directory_app"] == "访达"
                    if status == "shortcut":
                        assert data["directory_gesture"] == "shortcut"
                    elif mode == "background":
                        assert data["directory_gesture"] == ("open" if status == "local" else "double")
                    return dict(
                        directory_status="ready"
                        if status in ("pending", "missing_proof", "shortcut", "local", "direction", "takeover")
                        else status,
                        directory_token=token,
                        frame=[1280, 831],
                        elements=[dict(n=1, role="AXTextField", value="归档", x=150, y=110, w=40, h=16)],
                    )
                cmd = data["cmds"][0]
                if cmd["line"].startswith(("say ", "done ")):
                    return dict(ok=True, observed={"via": "noop"})
                actions.append(cmd)
                if not cmd["line"].startswith("click "):
                    frame_at(3.0)
                return dict(ok=True, observed={"via": "hid-events"}, at=2.0)

            s.request = desktop
            words = "选中归档文件夹，然后按 Command+O" if status == "shortcut" else "打开归档文件夹。"
            request(peer, "打开右边那个访达窗口里的归档文件夹。" if status == "direction" else words)
            assert (await result(peer))["ok"]
            await asyncio.wait_for(s.job, 5)
            assert queries and not model.calls
            if mode in ("drive", "background") and status in ("local", "ready"):
                assert risk.await_count == (0 if status == "local" else 1)
            assert not s._conversation_tasks
            updates = [d for k, d in events if k == "task.updated"]
            if status == "missing_proof" and mode in ("drive", "background"):
                visual.assert_awaited_once()
            else:
                visual.assert_not_awaited()
            if status == "shortcut":
                verbs = [cmd["line"].split()[0] for cmd in actions]
                assert verbs == ["click", "press"]
                assert all(cmd["open_folder"] == {"table": token, "n": 1} for cmd in actions)
                assert updates[-1]["state"] == "done"
            elif status == "takeover":
                assert any("status=stopped" in line for line in completion)
                assert len(actions) == 1 and len(queries) == 2
                assert updates[-1]["state"] == "stopped"
                assert not any(k == "say" and "已打开" in d.get("text", "") for k, d in events)
            elif status == "pending":
                assert len(actions) == 1 and len(queries) == 2
                assert not any(k == "say" and "已打开" in d.get("text", "") for k, d in events)
            elif status in ("missing_proof", "ready", "local", "direction"):
                assert len(actions) == 1
                assert actions[0]["open_folder"] == {"table": token, "n": 1}
                # AX coordinates belong to this 1280 x 831 frame, even on a grid-based model.
                assert actions[0]["line"].split()[:3] == ["double", "170", "118"]
                assert updates[-1]["state"] == "done"
                assert len(queries) == 2
            else:
                assert not actions
                assert updates[-1]["needs_input"] is True

    asyncio.run(run())


@pytest.mark.parametrize("op", ["supplement", "replace"])
@pytest.mark.parametrize("words", ["请从工作区打开季度报告", "在工具栏里点击视图", "用侧边栏查找草稿"])
def test_windows_idle_scoped_request_uses_complete_transcript(monkeypatch, op, words):
    async def run():
        async with hosted(monkeypatch) as (s, peer, messages):
            s.platform = "windows"
            s.desktop = SimpleNamespace(send=lambda *a, **kw: None)
            monkeypatch.setattr(s, "start", AsyncMock(return_value={"task_id": 4}))
            request(peer, words, op=op)
            assert (await result(peer))["ok"]
            s.start.assert_awaited_once()
            assert s.start.await_args.args == (words,)
            assert s.start.await_args.kwargs["key"] is None

    asyncio.run(run())


@pytest.mark.parametrize(
    "text",
    [
        "在列表里打开它",
        "在窗口上不要点击确认",
        "在列表里点击哪个？",
        "从菜单打开",
        "继续上一次",
        "在对话框输入它",
        "在对话框不要输入你好",
        "在对话框输入",
        "在对话框输入什么？",
    ],
)
def test_scoped_fragment_is_not_a_new_task(text):
    from freefall.live.hosted_tasks import standalone_request

    assert not standalone_request(text, scoped=True)


@pytest.mark.parametrize(
    "text",
    [
        "点保存",
        "点一下保存",
        "点开设置",
        "轻点发送",
        "帮我点一下保存",
        "在对话框点保存",
    ],
)
def test_bare_dian_opens_a_standalone_request(text):
    from freefall.live.hosted_tasks import standalone_request

    assert standalone_request(text, scoped=True)


@pytest.mark.parametrize(
    "text",
    [
        "点",
        "点一下",
        "点哪个？",
        "在列表里点它",
        "在对话框不要点保存",
    ],
)
def test_bare_dian_without_a_target_is_not_a_new_task(text):
    from freefall.live.hosted_tasks import standalone_request

    assert not standalone_request(text, scoped=True)


@pytest.mark.parametrize(
    "text",
    [
        "点击",
        "点开",
        "按下",
        "切换到",
        "帮我点击",
        "麻烦点开",
        "请按下",
        "再切换到",
        "在对话框点击",
    ],
)
def test_bare_multi_character_verb_without_target_is_not_a_new_task(text):
    from freefall.live.hosted_tasks import standalone_request

    assert not standalone_request(text, scoped=True)


@pytest.mark.parametrize(
    "text",
    [
        "点击一下保存",
        "切换到设置",
        "在对话框按下回车",
        "双击保存",
    ],
)
def test_multi_character_verb_keeps_its_target(text):
    from freefall.live.hosted_tasks import standalone_request

    assert standalone_request(text, scoped=True)


@pytest.mark.parametrize("op", ["supplement", "replace"])
@pytest.mark.parametrize(
    "words",
    [
        "在对话框输入你好",
        "帮我在搜索框里输入天气",
        "输入你好",
        "在微信对话框发送收到",
        "在浏览器里打开知乎",
        "按下回车",
        "点一下保存",
        "帮我点保存按钮",
        "在对话框点一下保存",
    ],
)
def test_macos_idle_scoped_and_input_requests_submit_cleanly(monkeypatch, op, words):
    async def run():
        async with hosted(monkeypatch) as (s, peer, events):
            s.platform = "macos"
            monkeypatch.setattr(s, "start", AsyncMock(return_value={"task_id": 7}))
            request(peer, words, op=op)
            assert (await result(peer))["ok"]
            s.start.assert_awaited_once()
            assert s.start.await_args.args == (words,)
            assert s.start.await_args.kwargs["key"] is None
            assert not any(k == "say" for k, _ in events)

    asyncio.run(run())


def test_stalled_response_releases_input_and_returns_to_local_listening(monkeypatch):
    async def run():
        async with hosted(monkeypatch) as (s, peer, messages):
            s.job = asyncio.create_task(asyncio.Event().wait())
            agent = s.live
            peer.push(ASR + "completed", text="进展如何")
            peer.push("response.created", response_id="stalled")
            await until(lambda: agent.backend.response_id and agent.holding_input())
            agent._last_activity -= 6
            assert not agent._can_sleep()
            agent._last_activity -= 20
            assert agent._can_sleep()
            await until(lambda: any(e["type"] == "session.close" for e in peer.sent))
            peer.push("session.closed")
            await until(lambda: not agent.holding_input())
            assert s.live is agent and not s.job.done()
            assert any(k == "live.activity" and not d["active"] and d["who"] == "agent" for k, d in messages)

    asyncio.run(run())


@pytest.mark.parametrize("tool", [False, True])
def test_output_before_tool_is_only_published_for_a_conversation(monkeypatch, tool):
    import base64

    async def run():
        async with hosted(monkeypatch) as (s, peer, events):
            s.voice_context.restore("owner", False)
            monkeypatch.setattr(s, "start", AsyncMock(return_value={"task_id": 42}))
            monkeypatch.setattr(s, "emit_media", AsyncMock())
            s.live.speak = True
            peer.push(ASR + "completed", text="打开归档文件夹" if tool else "暗号是什么")
            peer.push("response.created", response_id="r1")
            peer.push("response.output_text.done", response_id="r1", text="示例回答")
            peer.push("response.output_audio.delta", response_id="r1", delta=base64.b64encode(bytes(960)).decode())
            await until(lambda: peer.incoming.empty())
            assert not s.emit_media.called
            assert not any(d.get("text") == "示例回答" for _, d in events)
            if tool:
                call(peer, 1, op="start")
                assert (await result(peer))["ok"]
            peer.push("response.done", response_id="r1")
            await until(
                lambda: any(k == "live.activity" and d["who"] == "agent" and not d["active"] for k, d in events)
            )
            assert s.emit_media.await_count == int(not tool)
            assert (("assistant", "示例回答") in s.voice_context.turns) == (not tool)
            assert any(d.get("text") == "示例回答" for _, d in events) == (not tool)

    asyncio.run(run())


def test_wake_refreshes_memory_and_does_not_resume_cleared_dialog(monkeypatch):
    async def run():
        async with hosted(monkeypatch) as (s, peer, _):
            peer.push("session.closed")
            await s.live_stop()
            s.set_memory("fixture-old-preference")
            await s.live_start(RAIXIS_REALTIME)
            before = peer.sent[0]["session"]
            old_sid = s.live.backend._hosted_session
            s.set_memory("")
            s.set_memory("fixture-new-preference")
            peer.push("session.created")
            s.live.feed_audio(struct.pack("<h", 2500) * 1920)
            await until(lambda: len([e for e in peer.sent if e["type"] == "session.create"]) == 2)
            latest = [e["session"] for e in peer.sent if e["type"] == "session.create"][-1]
            assert before is not latest
            assert "fixture-old-preference" not in latest["instructions"]
            assert "fixture-new-preference" in latest["instructions"]
            assert s.live.backend._hosted_session != old_sid

    asyncio.run(run())


def test_memory_revoked_during_negotiation_retries_before_sending_audio(monkeypatch):
    async def run():
        async with hosted(monkeypatch) as (s, first, _):
            first.push("session.closed")
            await s.live_stop()
            s.set_memory("fixture-secret")
            await s.live_start(RAIXIS_REALTIME)
            awaiting, fresh = Peer(), Peer()
            awaiting.subprotocol = "raixis.context.v1"
            connect = AsyncMock(side_effect=[awaiting, fresh])
            monkeypatch.setattr(seed, "_Connect", connect)
            s.live.feed_audio(struct.pack("<h", 2800) * 1920)
            await until(lambda: connect.await_count == 1)
            s.set_memory("")
            awaiting.push("raixis.context", owner="owner", resuming=True)
            fresh.push("session.created")
            try:
                await until(lambda: len(fresh.sent) > 1)
                assert awaiting.closed and not awaiting.sent
                assert fresh.sent[1]["type"] == "input_audio_buffer.append"
                assert "fixture-secret" not in fresh.sent[0]["session"]["instructions"]
                assert (
                    len({c.kwargs["additional_headers"]["X-SeedDive-Session-Id"] for c in connect.await_args_list}) == 2
                )
            finally:
                fresh.push("session.closed")
                awaiting.push("session.closed")

    asyncio.run(run())


def test_clearing_memory_retires_active_dialog_but_keeps_listener(monkeypatch):
    async def run():
        async with hosted(monkeypatch) as (s, peer, _):
            agent = s.live
            s.set_memory("fixture-preference")
            s.set_memory("")
            await until(lambda: any(e["type"] == "session.close" for e in peer.sent))
            peer.push("session.closed")
            await until(lambda: agent.backend._ws is None)
            assert s.live is agent
            peer.push("session.created")
            agent.feed_audio(struct.pack("<h", 3000) * 1920)
            await until(lambda: len([e for e in peer.sent if e["type"] == "session.create"]) == 2)
            assert s.live is agent

    asyncio.run(run())


@pytest.mark.parametrize(
    "case",
    [
        "normal",
        "held",
        "other_point",
        "foreign",
        "blocked",
        "disabled",
        "retired",
        "floor",
        "raw",
        "legacy",
    ],
)
def test_local_directory_risk_exception_is_scoped(case, monkeypatch):
    from brain_host import as_brain_host

    as_brain_host(monkeypatch, "macos")
    from freefall.commands import parse_line
    from freefall.server.dispatch import WireGate

    async def run():
        s = Session(Config(decider="fake"), ws=SimpleNamespace())
        s.platform, s.mode, s.owner = "macos", "drive", True
        s.current = 1
        if case != "foreign":
            s.user_tasks.add(1)
        if case != "legacy":
            s.capabilities = set(s.capabilities) | {"ax.directory.local"}
        gate = WireGate(s, None)
        gate.fast_path = case != "disabled"
        route = SimpleNamespace(
            token="dir_local-00000000-0000-0000-0000-000000000001",
            lines=["double 15 20"],
            valid=lambda: case != "retired",
            brain=SimpleNamespace(task="打开资料文件夹", executor=SimpleNamespace()),
        )
        gate.directory = route
        route.brain.executor.screen_directory = None if case == "raw" else route
        if case == "held":
            s.state["held"] = ["cmd"]
        if case == "blocked":
            route.token = "dir_untrusted"
        gate.risk = AsyncMock(return_value=(0.1, 10, "fixture"))
        cmd = parse_line("double 15 21" if case == "other_point" else "double 15 20")
        result = await gate.assess(cmd, under="Delete selected" if case == "floor" else "")
        assert gate.risk.await_count == int(case != "normal")
        if case == "floor":
            assert result.action == "confirm"

    asyncio.run(run())
