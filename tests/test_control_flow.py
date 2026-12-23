import asyncio
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from brain_host import as_brain_host
from PIL import Image
from test_hosted_tasks import hosted, request, result

from freefall.providers.fake import FakeProvider
from freefall.server.dispatch import SessionBrain, WireGate
from freefall.types import Frame


@pytest.mark.parametrize("scope", ["screen", "app"])
@pytest.mark.parametrize("mode", ["drive", "background", "guide", "dry-run"])
@pytest.mark.parametrize("source", ["voice", "typed"])
@pytest.mark.parametrize("reply", ["", "第二个", "changed", "model", "button"])
def test_control_roundtrip(monkeypatch, scope, mode, source, reply):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with hosted(monkeypatch, mode=mode) as (s, peer, messages):
            s.platform = None
            s.capture_mode = scope
            s.target_app = "Fixture" if scope == "app" else None
            s.consent = True
            s.capabilities = set(s.capabilities) | {"ax.controls", "ax.query", "ax.controls.confirm"}
            s.voice_context.restore("test-account", False)
            model = FakeProvider(script=['say "候选 #2"\npress #1\n'] * 3)
            monkeypatch.setattr("freefall.server.session.get_provider", lambda *args: model)
            monkeypatch.setattr(s, "_require_key_async", AsyncMock())
            risk = AsyncMock(return_value=(0, 2, "fixture"))
            monkeypatch.setattr(WireGate, "risk", risk)
            monkeypatch.setattr(SessionBrain, "_early_done", AsyncMock(return_value=0.99))

            def push(t):
                f = BytesIO()
                Image.new("RGB", (800, 600), "white" if t == 1 else "red").save(f, "JPEG")
                s.ring.push(
                    Frame(f.getvalue(), 800, 600, s.clock.now(), meta={"captured": t, "client_ts": t, "display": 1})
                )

            push(1)
            actions = []
            queries = []

            async def desktop(key, kind, timeout, **data):
                if kind == "ax.query":
                    assert "controls_frame" in data
                    queries.append(key)
                    items = [
                        dict(
                            n=1,
                            id="a",
                            role="AXButton" if reply == "button" else "AXTab",
                            title="控制台" if reply in ("model", "button") else "概览",
                            x=90,
                            y=80,
                            w=100,
                            h=30,
                        )
                    ]
                    if reply:
                        items.append(dict(items[0], n=2, id="b", x=240))
                        if len(queries) > 1:
                            items[1].update(n=3, x=250, id="c" if reply == "changed" else "b")
                    return dict(controls_table="ui_fixture", frame=[800, 600], elements=items)
                cmd = data["cmds"][0]
                if not cmd["line"].startswith(("say ", "done ")):
                    actions.append(cmd)
                    push(3)
                return dict(ok=True, observed={"via": "ax-press"}, at=2.0)

            s.request = desktop
            if source == "voice":
                request(peer, "点击概览")
                assert (await result(peer))["ok"]
            else:
                await s.start("点击概览", user=True)
            await asyncio.wait_for(s.job, 6)
            if reply:
                assert not actions and s.asked
                original = next(iter(s.asked))
                if source == "voice":
                    request(peer, "对" if reply in ("model", "button") else "第二个", 2)
                    from test_hosted_tasks import until

                    await until(lambda: len(queries) == 2)
                else:
                    await s.start("对" if reply in ("model", "button") else "第二个", user=True)
                await asyncio.wait_for(s.job, 6)
                assert len(queries) == 2 and s.tasks.get(original).status == "done"
                if reply == "changed":
                    assert not actions and original in s.asked
                    return
            assert len(model.calls) == int(reply in ("model", "button"))
            assert len(actions) == 1
            assert actions[0]["line"].startswith("point " if mode == "guide" else "press #3" if reply else "press #1")
            if mode in ("drive", "background"):
                assert risk.await_count == 0
                assert actions[0]["element"] == {"table": "ui_fixture", "n": 3 if reply else 1}

    asyncio.run(run())


@pytest.mark.parametrize("accepted", [True, False])
@pytest.mark.parametrize("model_offer", [True, False])
def test_single_button_proposal_asks_once_and_never_autoexecutes(monkeypatch, accepted, model_offer):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with hosted(monkeypatch, mode="drive") as (s, _, messages):
            s.capabilities = set(s.capabilities) | {"ax.query", "ax.controls", "ax.controls.confirm"}
            s.platform = None
            s.consent = True
            s.capture_mode = "screen"
            s.target_app = None
            model = FakeProvider(script=['say "候选 #1"\npress #1\n'])
            monkeypatch.setattr("freefall.server.session.get_provider", lambda *args: model)
            monkeypatch.setattr(s, "_require_key_async", AsyncMock())
            risk = AsyncMock(return_value=(0, 1, "test"))
            monkeypatch.setattr(WireGate, "risk", risk)
            monkeypatch.setattr(SessionBrain, "_early_done", AsyncMock(return_value=0.99))

            def push(at):
                buf = BytesIO()
                Image.new("RGB", (800, 600), "white" if at == 1 else "red").save(buf, "JPEG")
                s.ring.push(
                    Frame(buf.getvalue(), 800, 600, s.clock.now(), meta={"captured": at, "client_ts": at, "display": 1})
                )

            push(1)
            approvals = []
            actions = []

            async def desktop(key, kind, timeout, **data):
                if kind == "ax.query":
                    return dict(
                        controls_table="ui_f",
                        frame=[800, 600],
                        elements=[dict(n=1, id="a", role="AXButton", title="删除", x=90, y=80, w=100, h=30)],
                    )
                if kind == "confirm.request":
                    assert not actions
                    approvals.append(data["summary"])
                    return accepted
                cmd = data["cmds"][0]
                if cmd["line"].startswith("press "):
                    actions.append(cmd)
                    push(3)
                return dict(ok=True, observed={"via": "ax-press"}, at=2.0)

            s.request = desktop
            await s.start("点击垃圾桶" if model_offer else "点击删除项", user=True)
            await asyncio.wait_for(s.job, 5)
            assert len(approvals) == 1 and "删除" in approvals[0]
            assert len(actions) == int(accepted)
            assert not s.control_question
            assert risk.await_count == 0

    asyncio.run(run())


@pytest.mark.parametrize("answer,count,index", [("对", 1, 1), ("第二个", 2, 2)])
def test_folder_offer_never_sends_a_local_name_or_replays_an_old_location(monkeypatch, answer, count, index):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with hosted(monkeypatch, mode="drive") as (s, peer, messages):
            s.capabilities = set(s.capabilities) | {"ax.query", "ax.directory", "ax.directory.local", "ax.controls"}
            s.platform = None
            s.consent = True
            s.capture_mode = "screen"
            s.target_app = None
            mock = FakeProvider(script=['say "unexpected"\n'])
            monkeypatch.setattr("freefall.server.session.get_provider", lambda *args: mock)
            monkeypatch.setattr(s, "_require_key_async", AsyncMock())
            buf = BytesIO()
            Image.new("RGB", (800, 600), "white").save(buf, "JPEG")
            s.ring.push(
                Frame(buf.getvalue(), 800, 600, s.clock.now(), meta={"captured": 1, "client_ts": 1, "display": 1})
            )
            queries = []

            async def desktop(key, kind, timeout, **data):
                if kind == "ax.query":
                    queries.append(data)
                    if len(queries) == 1:
                        return dict(
                            directory_status="missing" if count == 1 else "ambiguous",
                            directory_options=[f"pick_{i + 1}" for i in range(count)],
                            frame=[800, 600],
                            elements=[],
                        )
                    return dict(directory_status="stale", frame=[800, 600], elements=[])
                assert data["cmds"][0]["line"].startswith("say ")
                return dict(ok=True, observed={"via": "noop"})

            s.request = desktop
            await s.start("打开归挡文件夹", user=True)
            await asyncio.wait_for(s.job, 4)
            assert s.control_question
            await s.start(answer, user=True)
            await asyncio.wait_for(s.job, 4)
            assert len(queries) == 2 and queries[1]["directory_choice"] == f"pick_{index}"
            assert queries[0]["directory_names"] == queries[1]["directory_names"]
            assert not mock.calls and s.asked

    asyncio.run(run())


@pytest.mark.parametrize("source", ["voice", "typed"])
@pytest.mark.parametrize(
    "task,name,line,asks",
    [
        ("切到飞书。", None, 'open "飞书"', False),
        ("点击发送", "发送", "press #1", False),
        ("点击确认付款", "确认付款", "press #1", True),
        ("点击删除", "删除", "press #1", True),
    ],
)
def test_screen_drive_authorizes_only_spending_and_deletion(monkeypatch, source, task, name, line, asks):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with hosted(monkeypatch) as (s, peer, messages):
            s.platform = None
            s.capture_mode, s.target_app = "screen", None
            s.capabilities = set(s.capabilities) | {"ax.query", "ax.controls", "ax.controls.confirm"}
            s.voice_context.restore("test-account", False)
            model = FakeProvider(script=['done "ok"\n'])
            monkeypatch.setattr("freefall.server.session.get_provider", lambda *args: model)
            monkeypatch.setattr(s, "_require_key_async", AsyncMock())
            score = AsyncMock(return_value=(None, 421, "timeout"))
            monkeypatch.setattr(WireGate, "risk", score)
            monkeypatch.setattr(SessionBrain, "_early_done", AsyncMock(return_value=0.99))
            seen = []

            def push(at):
                image = BytesIO()
                Image.new("RGB", (800, 600), "white" if at == 1 else "red").save(image, "JPEG")
                s.ring.push(
                    Frame(
                        image.getvalue(), 800, 600, s.clock.now(), meta={"captured": at, "client_ts": at, "display": 1}
                    )
                )

            async def desktop(key, kind, timeout, **data):
                if kind == "ax.query":
                    return dict(
                        controls_table="ui_a",
                        frame=[800, 600],
                        elements=[dict(n=1, id="a", role="AXButton", title=name, x=90, y=80, w=100, h=30)],
                    )
                if kind == "confirm.request":
                    seen.append("confirm")
                    return False
                cmd = data["cmds"][0]
                seen.append(cmd["line"])
                push(3)
                observed = {"via": "ax-press"} if name else {"via": "workspace", "open": "app", "application": "飞书"}
                return dict(ok=True, observed=observed, at=2.0)

            push(1)
            s.request = desktop
            if source == "voice":
                request(peer, task)
                assert (await result(peer))["ok"]
            else:
                await s.start(task, user=True)
            await asyncio.wait_for(s.job, 6)
            assert seen == (["confirm"] if asks else [line])
            score.assert_not_awaited()

    asyncio.run(run())


def test_visible_controls_without_compatible_text_field_leaves_planner_unconstrained(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with hosted(monkeypatch, mode="drive") as (s, _, _):
            s.platform = None
            s.capture_mode, s.target_app = "screen", None
            s.consent = True
            s.capabilities = set(s.capabilities) | {"ax.query", "ax.controls", "ax.controls.confirm"}
            s.voice_context.restore("test-account", False)
            model = FakeProvider(script=['click 320 420\ntype "你好"\n', 'done "ok"\n'])
            monkeypatch.setattr("freefall.server.session.get_provider", lambda *args: model)
            monkeypatch.setattr(s, "_require_key_async", AsyncMock())
            monkeypatch.setattr(SessionBrain, "_early_done", AsyncMock(return_value=0.99))

            def push(at):
                buf = BytesIO()
                Image.new("RGB", (800, 600), "white" if at == 1 else "red").save(buf, "JPEG")
                s.ring.push(
                    Frame(buf.getvalue(), 800, 600, s.clock.now(), meta={"captured": at, "client_ts": at, "display": 1})
                )

            push(1)
            actions = []

            async def desktop(key, kind, timeout, **data):
                if kind == "ax.query":
                    # Only buttons visible in AX; the chat editor itself is not exposed as an AX field.
                    return dict(
                        controls_table="ui_buttons_only",
                        frame=[800, 600],
                        elements=[dict(n=1, id="b1", role="AXButton", title="发送", x=700, y=500, w=60, h=30)],
                    )
                cmd = data["cmds"][0]
                if not cmd["line"].startswith(("say ", "done ")):
                    actions.append(cmd["line"])
                    push(3)
                return dict(ok=True, observed={"via": "hid-events"}, at=2.0)

            s.request = desktop
            await s.start("在对话框里输入你好", user=True)
            await asyncio.wait_for(s.job, 6)
            assert actions == ["click 320 420", 'type "你好"']
            # Turn 1 must not inject the "候选 #2" hint when no compatible field existed in AX.
            assert model.calls and "候选 #2" not in model.calls[0]["messages"][-1].content

    asyncio.run(run())


def test_visible_control_ax_focus_failed_falls_back_to_visual_planner(monkeypatch):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with hosted(monkeypatch, mode="drive") as (s, _, _):
            s.platform = None
            s.capture_mode, s.target_app = "screen", None
            s.consent = True
            s.capabilities = set(s.capabilities) | {"ax.query", "ax.controls", "ax.controls.confirm"}
            s.voice_context.restore("test-account", False)
            model = FakeProvider(script=['click 320 420\ntype "你好"\n', 'done "ok"\n'])
            monkeypatch.setattr("freefall.server.session.get_provider", lambda *args: model)
            monkeypatch.setattr(s, "_require_key_async", AsyncMock())
            monkeypatch.setattr(SessionBrain, "_early_done", AsyncMock(return_value=0.99))

            def push(at):
                buf = BytesIO()
                Image.new("RGB", (800, 600), "white" if at == 1 else "red").save(buf, "JPEG")
                s.ring.push(
                    Frame(buf.getvalue(), 800, 600, s.clock.now(), meta={"captured": at, "client_ts": at, "display": 1})
                )

            push(1)
            actions = []

            async def desktop(key, kind, timeout, **data):
                if kind == "ax.query":
                    return dict(
                        controls_table="ui_chat",
                        frame=[800, 600],
                        elements=[dict(n=1, id="c1", role="AXTextArea", title="发消息", x=200, y=400, w=400, h=80)],
                    )
                cmd = data["cmds"][0]
                actions.append(cmd["line"])
                if cmd["line"].startswith("type #1 "):
                    return dict(ok=False, error="ax_focus_failed", observed={"via": "none"})
                if not cmd["line"].startswith(("say ", "done ")):
                    push(3)
                return dict(ok=True, observed={"via": "hid-events"}, at=2.0)

            s.request = desktop
            await s.start("在对话框里输入你好", user=True)
            await asyncio.wait_for(s.job, 6)
            assert actions[:3] == ['type #1 "你好"', "click 320 420", 'type "你好"']
            assert len(model.calls) >= 1

    asyncio.run(run())
