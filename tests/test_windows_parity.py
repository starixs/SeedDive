"""Offline Windows planner and privacy regressions. Real OS checks live in e2e_windows.rs."""

import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from brain_host import as_brain_host

from freefall import instant
from freefall.brain.completion import ExplorerGoal, FolderGoal
from freefall.config import Config
from freefall.elements import MAX_ELEMENTS, ElementTable
from freefall.providers.fake import FakeProvider
from freefall.server.session import Session
from freefall.types import Frame


def listing(key, title, *rows):
    elements = {1: dict(id="explorer-dir-" + key, title=title, role="text", x=10, y=8, w=120, h=24)}
    for n, (child, name) in enumerate(rows, 2):
        elements[n] = dict(id="explorer-child-" + child, title=name, role="row", x=4, y=40 * n, w=180, h=32)
    return ElementTable(key, 1, 300, 200, elements)


@pytest.mark.parametrize(
    "change",
    ["ready", "missing_cap", "missing_owner", "missing_proof", "background", "private", "app_only", "target_only"],
)
def test_native_open_requires_verified_full_screen_drive(monkeypatch, change):
    from freefall.commands import Command, quote

    async def run():
        s = session(monkeypatch)
        s.owner = change != "missing_owner"
        s.owner_proof = None if change == "missing_proof" else "verified"
        if change != "missing_cap":
            s.capabilities.add("input.open_app")
        if change == "background":
            s.mode = "background"
        s.modes = {s.mode}
        if change in ("private", "app_only"):
            s.capture_mode = "app"
        if change in ("private", "target_only"):
            s.target_app = "Fixture"
        s.request = AsyncMock()
        s._require_key_async = AsyncMock(side_effect=ValueError("planner"))
        s.start_instant = Mock(return_value="instant")
        b = s.brain(planning=True, model=FakeProvider())
        assert any('open "Exact display name"' in hint for hint in b.hints) == (change == "ready")
        if change == "ready":
            assert await s.start("打开计算器", user=True) == "instant"
            assert s.start_instant.call_args.args[1].kind == "open"
            names = [r"C:\Tools\App.exe", "https://example.org", "App --flag"]
        else:
            names = ["计算器"]
        for name in names:
            with pytest.raises(ValueError, match="planner"):
                await s.start("open " + name, user=True)
            cmd = Command("open", {"text": name}, "open " + quote(name))
            result = await b.executor.execute(cmd, s.ring.newest())
            assert result.error == "unsupported_app"
        s.request.assert_not_awaited()

    asyncio.run(run())


def test_explorer_verified_by_directory_and_row():
    parent, child, other = "a" * 16, "b" * 16, "c" * 16
    source = listing(parent, "Parent", (child, "测试"))
    task = "打开测试文件夹"
    goal = FolderGoal.from_table(task, source)
    assert isinstance(goal, ExplorerGoal)
    assert goal.row_id(source) == 2 and goal.contains(source, {"x": 8, "y": 100})
    assert not goal.matches(source)
    assert not goal.matches(listing(other, "测试"))
    assert not goal.matches(listing(child, "Other"))
    assert goal.matches(listing(child, "测试"))
    moved = listing(parent, "Parent", (child, "测试"))
    moved.elements[2]["x"] += 1
    assert not goal.same_row(source, moved)
    duplicate = listing(parent, "Parent", (child, "测试"), (other, "测试"))
    assert FolderGoal.from_table(task, duplicate) is None
    source.truncated = True
    assert not FolderGoal.from_table(task, source)
    source.truncated = False
    source.elements[2]["id"] = "1"
    assert not FolderGoal.from_table(task, source)


def session(monkeypatch):
    as_brain_host(monkeypatch, "windows")
    s = Session(Config(data_dir="", provider="fake", decider="fake"), ws=object())
    s.mode, s.platform, s.capture_mode = "drive", "windows", "screen"
    s.app_notes = False
    s.ring.push(Frame(b"fixture", 320, 180, s.clock.now(), meta=dict(display=1, meta_received=True)))
    return s


@pytest.mark.parametrize(
    "error,reason",
    [
        ("off_target_window: the target app is not in front", "key_not_sent"),
        ("off_target_window: another window came to the front while typing", "typing_interrupted"),
        ("off_target_window", "off_target_window"),
        ("no acknowledgement", "no_ack"),
    ],
)
def test_keyboard_failure_stops_and_preserves_reason(monkeypatch, error, reason):
    from freefall.brain.loop import Brain
    from freefall.clock import ActionTiming
    from freefall.commands import parse_line
    from freefall.server import dispatch

    async def run():
        s = session(monkeypatch)
        s.desktop, s.owner = Mock(), True
        s.emit = AsyncMock()
        b = s.brain(planning=True, model=FakeProvider())
        b._check_workflow = True
        b.task = "切换当前视图"
        b.report = AsyncMock()
        frame = s.ring.newest()
        calls = []

        async def refused(brain, cmd, timing, *args):
            calls.append(cmd.verb)
            s.sent_cmd_id = s.cmd_id
            timing.extra.update(error=error, verdict="allow")

        monkeypatch.setattr(Brain, "_dispatch", refused)
        marks = Mock()
        monkeypatch.setattr(dispatch, "timeline_mark", marks)
        cmd = parse_line("press tab")
        await b._dispatch(cmd, ActionTiming(1, 1, cmd.raw), frame)
        assert b.killswitch.stopped
        marks.assert_any_call("command_result", cmd_id=s.cmd_id, verb="press", reason=reason)
        assert calls == ["press"]
        s.tasks.close()

    asyncio.run(run())


def test_gateway_history_is_local_and_cleared_on_capture_change(monkeypatch):
    import json

    from freefall.server import windows_click
    from freefall.server.session import ArkConversation

    async def run():
        s = session(monkeypatch)
        s.desktop, s.owner = Mock(), True
        s.live = Mock(spec=ArkConversation)
        s.cfg.provider = "raixis:test"
        monkeypatch.setattr(windows_click, "foreground", lambda: 1)
        for seq in range(2, 23):
            frame = s.ring.push(Frame(b"fixture", 320, 180, s.clock.now()))
            data = dict(seq=seq, display=1, scale=1, mapping_floor=max(0, seq - 15))
            await s.receive(json.dumps(dict(type="media.frame.meta", data=data)))
            assert s.click_history.frames[-1][0] is frame
        assert len(s.click_history.frames) == 21 and s.mapping_floor == 7
        s.mode = "background"
        s.ring.push(Frame(b"fixture", 320, 180, s.clock.now()))
        data["seq"] = 23
        await s.receive(json.dumps(dict(type="media.frame.meta", data=data)))
        assert s.click_history is None

    asyncio.run(run())


@pytest.mark.parametrize(
    "error", ["open_needs_location", "open_not_found", "focus_unverified", "open_failed", "off_target_window"]
)
@pytest.mark.parametrize("route", ["sentence", "hosted", "changed"])
def test_visual_open_only_after_explicit_no_input(error, route, monkeypatch):
    from freefall.server.session import ArkConversation, SeedRealtimeAgent

    async def run():
        s = session(monkeypatch)
        s.desktop = Mock()
        s.owner = True
        s.live = Mock(spec=ArkConversation)
        s.live.job = asyncio.current_task()
        s.cfg.provider = "raixis:test"
        s.emit = s.fresh = s.publish_tasks = s.label = AsyncMock()
        s.plan = AsyncMock()
        text = "打开飞书"
        task = s.tasks.add(text, activate=True)
        if route != "sentence":
            s.live = Mock(spec=SeedRealtimeAgent)
            s.live.hosted = True
            s.job = asyncio.current_task()
            s.current = task.id
            s.voice_context.restore("test-account", False)
            s._conversation_tasks[task.id] = s.voice_context.owner if route == "hosted" else "other"
        intent = instant.match(text, last_scroll=None, now=10, platform="windows", app=None)
        direct = NS(
            _wait_frames=AsyncMock(return_value=None),
            raw=AsyncMock(),
            timings=[NS(extra={"error": error})],
            confirmed=[],
            cfg=NS(mode="drive"),
        )
        planner = NS(hints=[], executor=NS())
        s.brain = Mock(side_effect=[direct, planner])
        await s.run_instant(task, intent)
        direct.raw.assert_awaited_once()
        if error in ("open_needs_location", "open_not_found") and route != "changed":
            s.plan.assert_awaited_once_with(planner, task)
            assert planner.executor.locate_open
        else:
            s.plan.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("success", [False, True])
def test_instant_followup_is_private_and_respects_memory(success, monkeypatch):
    async def run():
        s = session(monkeypatch)
        s.desktop, s.desktop_memory = Mock(), Mock()
        s.desktop_memory.context.return_value = ""
        s.emit = s.fresh = s.publish_tasks = s.label = AsyncMock()
        text = "打开飞书"
        task = s.tasks.add(text, activate=True)
        s.mark_user_task(task)
        intent = instant.match(text, last_scroll=None, now=10, platform="windows", app=None)
        extra = {} if success else {"error": "focus_unverified:private diagnostic"}
        s.brain = Mock(
            return_value=NS(
                _wait_frames=AsyncMock(return_value=None),
                raw=AsyncMock(),
                timings=[NS(extra=extra)],
                confirmed=[],
                cfg=NS(mode="drive"),
            )
        )
        await s.run_instant(task, intent)
        del s.brain
        assert len(s.history) == 1
        s.desktop.save_context.assert_called_once_with(s)
        b = s.brain(planning=True, model=FakeProvider())
        prompt = "\n".join(b.private_hints)
        assert text in prompt and "private diagnostic" not in prompt
        assert ("focus_unverified" in prompt) == (not success)
        s.desktop_memory = None
        assert not s.history

    asyncio.run(run())


@pytest.mark.parametrize("count", [25, 33, MAX_ELEMENTS, MAX_ELEMENTS + 1])
def test_foreground_prompt_uses_element_table_budget(count, monkeypatch):
    from freefall.brain.prompt import build_context

    async def run():
        s = session(monkeypatch)
        s.desktop, s.owner = Mock(), True
        s.capabilities = {"ax.query"}
        b = s.brain(planning=True, model=FakeProvider())
        b.task = "找到工具栏中的目标"
        frame = s.ring.newest()
        items = [
            dict(role="button", title=f"工具 {i + 1}", x=(i % 16) * 20, y=(i // 16) * 16, w=18, h=14)
            for i in range(count)
        ]
        s.request = AsyncMock(return_value=dict(frame=[320, 180], windows=[[0, 0, 320, 180]], elements=items))
        hints = await b._frame_hints(frame)
        prompt = build_context(
            task=b.task, frame=frame, turn=1, max_turns=1, held="", confirmed=[], feedback=[], hints=hints
        )
        controls = json.loads(
            next(line for line in prompt.splitlines() if line.startswith("Foreground controls")).split(": ", 1)[1]
        )
        assert [c["name"] for c in controls] == [item["title"] for item in items[:MAX_ELEMENTS]]
        s.request.assert_awaited_once()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["none", "image", "display", "size"])
def test_screen_hint_fails_closed_when_surface_changes(change, monkeypatch):
    async def run():
        s = session(monkeypatch)
        s.capabilities = {"ax.query"}
        b = s.brain(planning=True, model=FakeProvider())
        b.space = "pixels"
        frame = s.ring.newest()

        async def request(*args, **kwargs):
            if change in ("image", "display"):
                s.ring.push(
                    Frame(
                        b"other" if change == "image" else frame.jpeg,
                        320,
                        180,
                        s.clock.now(),
                        meta=dict(display=2 if change == "display" else 1, meta_received=True),
                    )
                )
            rect = dict(x=10, y=12, w=24, h=16)
            return dict(
                frame=[310 if change == "size" else 320, 180],
                windows=[[0, 0, 300, 160]],
                elements=[
                    dict(role="button", title="Clear", **rect),
                    dict(role="field", title="private", value="private", **rect),
                    dict(role="button", title="Password", **rect),
                    dict(role="button", title="Hidden", enabled=False, **rect),
                ],
            )

        s.request = request
        result = "".join(await b._foreground_controls(s, frame))
        if change == "none":
            assert "Clear" in result and '"x":22' in result
            assert all(x not in result for x in ["private", "Password", "Hidden"])
        else:
            assert not result

    asyncio.run(run())


@pytest.mark.parametrize(
    "text",
    [
        "请在计算器上点击数字七按钮",
        "请点击计算器里的数字五按钮，点击之后检查结果。",
        "请在计算器上点击数字九按钮 看到末尾是九就完成",
        "请只点击计算器中的数字8按钮，然后观察结果，显示值为8才算完成。",
    ],
)
def test_single_button_voice_is_readback_only(text):
    from freefall.server.dispatch import _click_then_observe

    assert _click_then_observe(text)
    assert not _click_then_observe("请在计算器上点击数字七按钮两次")
    assert not _click_then_observe("请在计算器上点击数字七按钮再点击九按钮")
