"""Only the desktop confirmation path. No model, desktop input, credentials or network."""

import asyncio
import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch, MagicMock

sys.path.insert(
    0, str(Path(sys.executable).parents[2] if "--staged" in sys.argv else Path(__file__).resolve().parents[1])
)
sys.path.insert(
    1,
    str(
        Path(sys.executable).parent / "Lib/site-packages"
        if "--staged" in sys.argv
        else Path(__file__).resolve().parents[3] / "src"
    ),
)
import bridge
import native
from freefall.commands import parse_line
from freefall.brain.loop import Brain
from freefall.capture.ring import FrameRing
from freefall.elements import ElementTable
from freefall.server import windows_ui
from freefall.server.dispatch import SessionBrain, WireGate, WireSink, _approved_frame
from freefall.types import Frame


def test_pointer_events():
    sample = bridge.Task()
    sample.record = Mock()
    sample.service = NS(
        stdout=[
            b"SDUI " + json.dumps(data).encode()
            for data in (
                dict(
                    event="step", cmd_id="c_7", verb="click", point=dict(x=8, y=20), surface=dict(width=25, height=25)
                ),
                dict(event="ack", cmd_id="c_7", verb="click", channel="sendinput"),
                dict(event="ack", cmd_id="c_8", verb="click", channel="uia"),
                dict(event="ack", verb="inspect"),
                dict(event="ack", verb="press"),
                dict(event="input_refused", reason="off_target_window"),
            )
        ]
    )
    with patch.object(bridge, "emit") as emit:
        sample.events()
        assert [c.args[0] for c in emit.call_args_list] == ["step", "pointer_end", "pointer_end", "pointer_end"]
        assert emit.call_args_list[0].kwargs["cmd_id"] == "c_7"
        assert emit.call_args_list[1].kwargs == {"cmd_id": "c_7", "verb": "click", "ok": True}
        assert emit.call_args_list[2].kwargs == {"cmd_id": "c_8", "verb": "click", "ok": False}
        assert emit.call_args_list[3].kwargs == {"ok": False}
    print("PASS movement acknowledgement only on pointer actions, rejection cancels animation")


def test_foreground():
    name, key = "Sample", "11,22"
    for start, who, binding, ok, expected in (
        (500, 11, key, True, "target_ready"),
        (501, 99, key, True, "target_focused"),
        (501, 99, key, False, "focus_blocked"),
        (501, 88, key, True, "focus_changed"),
        (501, 99, "11,33", True, "target_changed"),
    ):
        api = Mock()
        api.GetForegroundWindow.side_effect = [start, 500]
        api.SetForegroundWindow.return_value = ok
        with (
            patch.object(native, "u", api),
            patch.object(native.os, "getppid", return_value=99),
            patch.object(native, "_app_windows", return_value={name: (key, 500)}),
            patch.object(native, "_window_pid", side_effect=lambda h, who=who: 11 if h == 500 else who),
            patch.object(native, "identity", return_value=(name, binding)),
        ):
            assert native.focus_bound_app(name, key) == expected
            assert api.SetForegroundWindow.call_count == int(expected in ("target_focused", "focus_blocked"))
    print("PASS mocked foreground handoff, PID reuse, user switch and OS refusal")


def test_island_bridge():
    test_pointer_events()
    test_foreground()
    req = dict(
        mode="drive",
        drive=True,
        scope="app",
        target="111,222",
        text="查看样例",
        pace=1,
        tolerance="standard",
        provider="raixis",
    )
    for mode, result, option in [
        ("drive", "wrong_provider", False),
        ("drive", "manual", False),
        ("drive", "done", True),
        ("drive", "done", "false"),
        ("drive", "done", None),
        *((m, "done", False) for m in bridge.MODES),
    ]:
        task = bridge.Task()
        task.record = Mock()
        service, client = Mock(), Mock()
        service.poll.return_value = None
        client.poll.return_value = client.wait.return_value = 0 if result == "done" else 2
        client.stdout = [b"SD verified\n", b"SD terminal done\n"]
        provider = bridge.ARK_RECIPIENT if result == "wrong_provider" else bridge.RECIPIENT
        probe = NS(
            returncode=0,
            stdout=(
                "brain verified: it is the brain this launch started\nconnected, no screen sent\n" + provider
            ).encode(),
        )
        if result == "manual":
            task.cancelled.set()
        with (
            patch.dict(os.environ, STARDIVE_ISLAND_INPUT="1", STARDIVE_DESKTOP_UI="1"),
            patch.object(bridge, "apps", return_value=[dict(key=req["target"], label="Sample")]),
            patch.object(
                bridge, "screens", return_value=[dict(key="7,-1200,0,0,900", label="Sample monitor", pointer=True)]
            ),
            patch.object(bridge, "focus_bound_app", return_value="target_focused") as focus,
            patch.object(bridge, "allowed_account"),
            patch.object(bridge.threading, "Thread"),
            patch.object(bridge.threading, "Timer"),
            patch.object(bridge.socket, "socket") as sock,
            patch.object(bridge.socket, "create_connection"),
            patch.object(bridge.sp, "run", return_value=probe),
            patch.object(bridge.sp, "Popen", side_effect=[service, client]) as spawn,
            patch.object(bridge, "emit"),
            patch.object(bridge, "confirm") as modal,
        ):
            sock.return_value.__enter__.return_value.getsockname.return_value = ("127.0.0.1", 1234)
            try:
                prefs = {} if option is None else {"confirmRisky": option}
                task.run({**req, **prefs, "mode": mode})
                assert result == "done"
            except bridge.Failure as e:
                assert result != "done"
                assert {"manual": "已停止", "wrong_provider": "接收方不符"}[result] in str(e)
            modal.assert_not_called()
            if result != "done":
                assert spawn.call_count == (1 if result == "wrong_provider" else 0)
                client.stdin.write.assert_not_called()
                continue
            assert spawn.call_count == 2
            assert focus.call_count == int(mode == "drive")
            args, env = spawn.call_args.args[0], spawn.call_args.kwargs["env"]
            assert args[1] == "--island-task" and "--text" not in args
            expected = "0" if option is False else "1"
            assert env["STARDIVE_BOUND_INSTANCE"] == req["target"] and env["STARDIVE_CONFIRM_RISKY"] == expected
            assert spawn.call_args_list[0].kwargs["env"]["STARDIVE_CONFIRM_RISKY"] == expected
            assert "STARDIVE_SHARE_NOTICE" not in env and "STARDIVE_ISLAND_INPUT" not in env
            client.stdin.write.assert_called_once_with(f"{mode}\t{prefs.get('text', req['text'])}\n".encode())
            phases = [c.args[0] for c in task.record.call_args_list]
            assert ("confirm_off" if option is False else "confirm_on") in phases
            assert phases[-1] == result and phases.count("submitted") == 1 and "consent" not in phases
    print("PASS mocked direct submit in all four modes, no startup dialog, stop, wrong provider and disabled mode")


async def approval_loop():
    """Exercise the real Windows gate, executor and retry decision with in-memory frames."""
    from freefall.safety.gate import TypedLine
    from PIL import Image
    from io import BytesIO

    def frame(marker):
        buf = BytesIO()
        img = Image.new("RGB", (320, 200), "white")
        if marker:
            img.paste("black", (270, 30, 275, 45))  # outside click patch
        img.save(buf, "JPEG")
        return Frame(
            buf.getvalue(), 320, 200, 9.9, meta={"display": 1, "region": [0, 0, 320, 200], "meta_received": True}
        )

    for restored in (True, False):
        ring = FrameRing()
        source = ring.push(frame(False))
        s = NS(
            platform="windows",
            desktop=NS(send=Mock(), surface=windows_ui.surface),
            private_capture=True,
            owner=True,
            mode="drive",
            target_app="Sample",
            local=False,
            held=set(),
            state={},
            cfg=NS(risk_threshold=0.6, risk_timeout_s=1, risk_fast_path=True),
            ring=ring,
            serial=0,
            cmd_id=None,
            sent_cmd_id=None,
            emit=AsyncMock(),
            label=AsyncMock(),
            clock=NS(now=lambda: 10),
            validate_mode=Mock(),
            frame_hold=lambda f: None,
            acted=[],
            action_times=[],
            typed_line=TypedLine(),
        )
        b = object.__new__(SessionBrain)
        b._navigation = None
        b.executor, b.gate = WireSink(s), WireGate(s, None)
        b.interrupted, b.killswitch, b.interrupt = asyncio.Event(), NS(trigger=Mock(), stopped=False), Mock()
        b._releasing, b.recording = False, None
        b.refuses = b.refuses_draw = b.skips_past_stroke_limit = b.refuses_long_type = Mock(return_value=False)
        b.report, b._line_receipts = AsyncMock(), MagicMock()
        responses = []

        async def updates(ring=ring, restored=restored):
            await asyncio.sleep(0.01)
            ring.push(frame(True))
            if restored:
                await asyncio.sleep(0.04)
                ring.push(frame(False))

        async def request(key, kind, *args, responses=responses, ring=ring, updates=updates, **kwargs):
            responses.append(kind)
            if kind == "confirm.request":
                asyncio.create_task(updates())
                return True
            assert kind == "computer.commands" and kwargs["cmds"][0]["frame_seq"] == ring.seq
            return {"ok": True}

        s.request = request

        async def simulated_plan(self, cmd, timing, source, *args):
            ok = await self.gate.ask(cmd, NS(reason="test"))
            timing.extra["verdict"] = "allow" if ok else "deny"
            if ok:
                timing.extra["error"] = (await self.executor.execute(cmd, source)).error

        with patch.object(Brain, "_dispatch", simulated_plan):
            for _ in range(3):
                await b._dispatch(parse_line("click 45 70"), NS(extra={}), source)
                if b.killswitch.trigger.called or "computer.commands" in responses:
                    break
        print("restored", restored, "requests", responses, "stopped", b.killswitch.trigger.called)
        assert responses.count("confirm.request") == 1
        assert responses.count("computer.commands") == int(restored)
        assert b.killswitch.trigger.called is not restored
    print("PASS temporary frame change settles after one confirmation, permanent change ends without retry")


async def speech_hold_trace():
    for reason in ("aborted", "stale"):
        ring = FrameRing()
        source = ring.push(Frame(b"", 320, 200, 9.9, meta={"display": 1}))
        live = NS(holding_input=lambda: True, wait_for_speech=AsyncMock(), job=asyncio.current_task())
        s = NS(
            live=live,
            job=live.job if reason == "stale" else None,
            owner=True,
            local=False,
            platform="windows",
            cmd_id="c_42",
            clock=NS(now=lambda: 10),
            ring=ring,
            mode="drive",
            desktop=NS(send=Mock(), surface=Mock(return_value={})),
            validate_mode=Mock(),
            label=AsyncMock(),
            request=AsyncMock(),
        )
        with (
            patch("freefall.server.dispatch.timeline_mark") as trace,
            patch("freefall.server.dispatch._approved_frame", return_value=None),
        ):
            result = await WireSink(s).execute(parse_line("click 45 70"), source)
        live.wait_for_speech.assert_awaited_once()
        s.desktop.send.assert_not_called()
        assert result.error and not s.request.called
        assert [c.args[0] for c in trace.call_args_list] == [
            "speech_hold_begin",
            "speech_hold_end",
            "speech_hold_" + reason,
        ]
        assert all(c.kwargs == {"cmd_id": "c_42", "verb": "click"} for c in trace.call_args_list)
    print("PASS voice wait, interrupted job and stale frame distinguished without dispatch")


async def desktop_preference():
    from freefall.safety.gate import TypedLine

    for owner, ask in ((False, False), (True, True), (True, False)):
        s = NS(
            platform="windows",
            owner=owner,
            confirmations=True,
            mode="drive",
            held=set(),
            state={},
            typed_line=TypedLine(),
            local=False,
            target_app="Sample",
            private_capture=True,
            cfg=NS(risk_threshold=0.6, risk_timeout_s=1, risk_fast_path=True),
            ring=FrameRing(),
            emit=AsyncMock(),
            label=AsyncMock(),
            clock=NS(now=lambda: 10),
            validate_mode=Mock(),
            frame_hold=lambda f: None,
            acted=[],
            action_times=[],
        )
        with (
            patch.dict(os.environ, STARDIVE_CONFIRM_RISKY="1" if ask else "0"),
            patch.object(windows_ui, "_enabled", True),
            patch.object(windows_ui, "_session", None),
            patch.object(windows_ui, "_loop", None),
        ):
            assert windows_ui.attach(s) == owner
        if not owner:
            assert s.confirmations
            continue
        assert s.confirmations is ask
        s.desktop = NS(send=Mock(), surface=windows_ui.surface)
        seen = []

        async def request(key, kind, *args, seen=seen, **kwargs):
            seen.append(kind)
            if kind == "confirm.request":
                return False
            assert kind == "computer.commands"
            return {"ok": True}

        s.request = request
        f = s.ring.push(Frame(b"mock", 900, 600, 9.9, meta={"display": 1, "region": [0, 0, 900, 600]}))
        gate, sink = WireGate(s, None), WireSink(s)
        # Ordinary messaging (click, type, Enter) no longer asks on Windows desktop.
        for i, line in enumerate(("click 200 450", 'type "你好"', "press return")):
            s.cmd_id = f"msg_{i}"
            cmd = parse_line(line)
            v = await gate.assess(cmd, f, "Task: 给样例发送消息")
            assert v.action == "allow", (line, v)
            v = await gate.finalize(cmd, v)
            assert v.action == "allow"
        # Spending / deletion asks when confirmRisky is on, and allows when off.
        seen.clear()
        s.acted.clear()
        for i, line in enumerate(("click 200 450", "press return")):
            s.cmd_id = str(i)
            cmd = parse_line(line)
            v = await gate.assess(cmd, f, "Task: 确认删除这个文件")
            assert v.action == "confirm", (line, v)
            v = await gate.finalize(cmd, v)
            if ask:
                assert v.action == "deny" and seen == ["confirm.request"]
                break
            assert v.action == "allow"
            assert not (await sink.execute(cmd, f)).error
        if not ask:
            assert seen == ["computer.commands"] * 2
            assert [x[1] for x in s.acted] == ["click", "press"]
            assert not any(c.args[0] == "approval_pending" for c in s.desktop.send.call_args_list)
            assert (await gate.check(parse_line('type "freefall run --yes-live --text demo"'), f)).action == "deny"
            assert len(seen) == 2
    print("PASS Windows attach, local approval policy: messaging exempt, deletion asks on/off, unowned and hard deny")


async def ws_approvals():
    """Exercise the resident session's real future and wire reply resolution without a desktop."""
    from freefall.safety.gate import TypedLine
    from freefall.server.session import Session

    class FakeSession(NS):
        request = Session.request
        resolve = Session.resolve
        receive = Session.receive

    async def check_mode(mode):
        requests = asyncio.Queue()
        actions = []

        async def emit(kind, *, confirm_id, countdown_s, **kwargs):
            assert kind == "confirm.request" and countdown_s == 60
            requests.put_nowait(confirm_id)

        s = FakeSession(
            platform="windows",
            mode=mode,
            desktop=None,
            owner=True,
            live=None,
            pending={},
            held=set(),
            cfg=NS(risk_threshold=0.6, risk_timeout_s=1, risk_fast_path=True),
            label=AsyncMock(),
            emit=emit,
            typed_line=TypedLine(),
            cmd_id="command",
        )
        gate = WireGate(s, None)

        async def answer(key, approved):
            await s.receive(json.dumps({"type": "confirm.reply", "data": {"confirm_id": key, "approved": approved}}))

        async def run(target):
            if await gate.ask(parse_line("click 45 70"), NS(reason="target is " + target)):
                actions.append(target)

        for target in ("Send", "Delete"):
            for case in ("cancel", "timeout", "disconnect", "approve"):
                actions.clear()
                job = asyncio.create_task(run(target))
                key = await asyncio.wait_for(requests.get(), timeout=2)
                await answer("stale", True)
                assert not actions and not job.done()
                if case in ("cancel", "disconnect"):
                    if case == "cancel":
                        job.cancel()
                    else:
                        s.pending[key].cancel()
                    await asyncio.gather(job, return_exceptions=True)
                    assert job.cancelled()
                else:
                    await answer(key, case == "approve")
                    await answer(key, True)
                    await job
                await answer(key, True)
                assert not s.pending and actions == ([target] if case == "approve" else [])

    for mode in ("drive", "background"):
        await check_mode(mode)
    print("PASS WS Send/Delete, Drive and Background: stale, cancelled, expired, disconnected 0, approved once")


def prompt_deadlines():
    for req, expected in [
        ({}, 3),
        ({"confirmTimeout": False}, 3),
        ({"confirmTimeout": "10"}, 3),
        ({"op": "live", "confirmTimeout": 1}, 30),
        *(({"op": "task", "confirmTimeout": n}, n) for n in (1, 3, 5, 10)),
    ]:
        assert bridge.confirmation_limit(req) == expected
        for requested in (0.75, 60):
            task = bridge.Task()
            task.confirm_limit = bridge.confirmation_limit(req)
            with (
                patch.object(bridge, "emit"),
                patch.object(bridge.time, "monotonic", return_value=10),
                patch.object(bridge.threading, "Thread") as thread,
            ):
                task.begin_prompt("delete", {"summary": "Delete", "seconds": requested})
                assert thread.call_args.kwargs["args"][2] == 10 + min(requested, expected)
    print("PASS compatibility prompt deadlines for tasks and live calls")


async def test():
    prompt_deadlines()
    await ws_approvals()
    await desktop_preference()
    await approval_loop()
    test_island_bridge()
    args = bridge.task_args("drive", "Sample", "test", island=True)
    assert args == ["--island-task", "--private", "Sample", "--mode", "drive", "--seconds", "150", "--yes"]
    assert "--private" not in bridge.task_args("drive", None, "test", island=True)
    for mode, text in (
        ("drive", ""),
        ("background", "  "),
        ("guide", "test"),
        ("dry-run", "test"),
        ("drive", "bad\nline"),
        ("background", "x\ty"),
    ):
        try:
            bridge.task_args(mode, "Sample", text, island=True)
        except bridge.Failure:
            continue
        raise AssertionError("invalid island request")
    print("PASS scope binding and single complete instruction only")
    live = Frame(b"same", 900, 600, 58.9, seq=59, meta={"display": 1, "region": [10, 80, 900, 600]})
    old = replace(live, t=1, seq=1)
    field = dict(role="field", title="消息", x=120, y=450, w=340, h=48)
    table = ElementTable("t", 59, 900, 600, {1: field})
    ring = FrameRing()
    ring.push(live, seq=59)
    s = NS(
        platform="windows",
        desktop=NS(send=Mock(), surface=windows_ui.surface),
        private_capture=True,
        owner=True,
        mode="drive",
        target_app="Sample",
        local=False,
        held=set(),
        state={},
        cfg=NS(risk_threshold=0.6, risk_timeout_s=1, risk_fast_path=True),
        elements=NS(latest=table),
        ring=ring,
        cmd_id="c_1",
        label=AsyncMock(),
        request=AsyncMock(return_value=True),
        clock=NS(now=lambda: 59),
        validate_mode=Mock(),
        frame_hold=lambda f: None,
        acted=[],
        action_times=[],
    )
    from freefall.safety.gate import TypedLine

    s.typed_line = TypedLine()
    gate = WireGate(s, None)
    b = object.__new__(SessionBrain)
    b.executor, b.gate, b.table = WireSink(s), gate, table
    b._planned_held, b._plan_app, b._focus = set(), None, None
    b._client_stale = True

    async def plan(line, task="给测试用户发送消息"):
        cmd = parse_line(line, elements=table)
        decision = await gate.assess(cmd, live, "Task: " + task, **b._plan(cmd))
        return cmd, decision

    cmd, v = await plan("click 135 468")
    assert cmd.raw == "focus #1" and v.action == "allow", (cmd, v)
    cmd, v = await plan('type "你好"')
    assert cmd.raw == 'type #1 "你好"' and v.fast and v.action == "allow", (cmd, v)
    assert (await plan("press return"))[1].action == "allow"
    # Start a separate deletion task. The previous message field is not its target.
    b._focus = None
    assert (await plan("press return", task="删除选中的文件"))[1].action == "confirm"
    assert (await plan('type "你好"'))[1].action == "allow"
    # A named message field alone is not a payment dialog under target-first policy.
    with patch.dict(field, dialog="确认付款"):
        assert (await plan('type #1 "a\\nb"', task="确认付款下单"))[1].action == "confirm"
    with patch.object(table, "truncated", True):
        assert not (await plan('type #1 "hello"'))[1].fast
    print("PASS bound UIA focus and single-line text, messaging exempt, payment/deletion asks")

    for changes in (
        dict(role="button", title="Send"),
        dict(role="text"),
        dict(title="密码"),
        dict(title="支付"),
        dict(title="Delete"),
        dict(secure=True),
        dict(enabled=False),
        dict(dialog="Send"),
        dict(value="draft"),
        dict(can_type=False),
        dict(title=""),
    ):
        table.elements[1] = {**field, **changes}
        cmd, v = await plan("click 135 468")
        assert cmd.verb == "click" and not v.fast, (changes, cmd, v)
    table.elements[1] = field
    table.elements[2] = dict(role="text", title="消息", x=130, y=455, w=40, h=26)
    assert (await plan("click 135 468"))[0].raw == "focus #1"
    assert (await plan('type "你好"'))[1].fast
    for changes in (
        dict(title="发送"),
        dict(title="密码"),
        dict(dialog="send"),
        dict(x=110),
        dict(role="button"),
        dict(role="field"),
        dict(title="其他"),
    ):
        table.elements[2] = dict(dict(role="text", title="消息", x=130, y=455, w=40, h=26), **changes)
        assert (await plan("click 135 468"))[0].verb == "click", changes
    print("PASS exact matching nested label, other overlays still require normal assessment")
    table.elements[2] = {**field, "role": "button", "title": "Send"}
    assert (await plan("click 135 468"))[0].verb == "click"
    del table.elements[2]
    for obj, k, value in (
        (table, "truncated", True),
        (table, "frame_seq", 55),
        (s, "owner", False),
        (s, "private_capture", False),
        (s, "mode", "background"),
        (s, "platform", "macos"),
        (s, "state", {"held": ["ctrl"]}),
        (gate, "fast_path", False),
    ):
        with patch.object(obj, k, value):
            assert (await plan("click 135 468"))[0].verb == "click"
    for line in ("click 135 468 right", "click 135 468 x2", "click 125 10"):
        assert (await plan(line))[0].verb == "click"
    print("PASS ambiguous, stale, protected, nonempty, disabled, background and held-key targets")

    click, v = await plan("click 679 367", task="删除这个文件")

    async def post_dialog_capture():
        await asyncio.sleep(0.01)
        ring.push(replace(live, meta={**live.meta, "meta_received": True}), seq=60)

    capture = asyncio.create_task(post_dialog_capture())
    assert v.action == "confirm" and await gate.ask(click, v)
    await capture
    assert s.desktop.send.call_args.args[0] == "preview"
    assert "点击位置" in s.request.call_args.kwargs["summary"]
    s.request = AsyncMock(return_value={"ok": True})
    result = await b.executor.execute(click, old)
    assert not result.error and s.request.await_count == 1
    assert s.request.call_args.kwargs["cmds"][0]["frame_seq"] == 60
    assert s.desktop_approval is None
    for changed in (
        replace(live, jpeg=b"changed"),
        replace(live, t=41),
        replace(live, meta={**live.meta, "display": 2}),
        replace(live, meta={**live.meta, "region": [20, 80, 900, 600]}),
    ):
        assert _approved_frame(old, changed, 59) is None
    s.desktop_approval = ("c_2", old)
    s.cmd_id = "c_2"
    ring.push(replace(live, meta={**live.meta, "region": [20, 80, 900, 600]}))
    result = await b.executor.execute(click, old)
    assert result.error == "approval_stale" and s.request.await_count == 1
    assert s.desktop.send.call_args.kwargs["cause"] == "geometry"
    with patch.object(s, "request", AsyncMock(return_value=False)):
        assert not await gate.ask(click, v) and s.desktop_approval is None
    with (
        patch.object(ring, "wait_for", AsyncMock(return_value=None)),
        patch.object(s, "request", AsyncMock(return_value=True)),
    ):
        assert not await gate.ask(click, v) and s.desktop_approval is None
    print("PASS delayed approval beyond 16 frames, changed target rejected, single dispatch")

    for code, reason in [(6, "approved"), (7, "declined"), (32000, "approval_timeout"), (0, "approval_error")]:
        with patch.object(bridge.u, "MessageBoxTimeoutW", return_value=code) as modal:
            assert bridge.operation_prompt("Sample", "click 135 468", 10) == reason
            assert modal.call_args.args[3] & 0x100
    with patch.object(windows_ui, "send") as events:
        assert not await windows_ui.ask_ui(s, "approve", 0.005)
        assert [c.args[0] for c in events.call_args_list] == ["approve", "approval_timeout", "dismiss"]
    print("PASS default No, native refusal, timeout, native error and late reply cleanup")


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("assertions are required")
    os.environ["STARDIVE_PACE"] = "2"
    asyncio.run(speech_hold_trace())
    asyncio.run(test())
