"""Offline model views and client deliveries for the fast-brain inspect/replan path."""

import asyncio
import time

import pytest

import brain_host
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.skydive.dsl import parse_dsl_line
from freefall.skydive.progress import TaskProgress
from test_qwen_direct_session import _StubAdapter
from test_qwen_live_control import Client
from test_realtime_inspect_roi import _RecordingRealtimeAdapter
from test_skydive_gate_convergence import _FakeMacWS, _jpeg, _make_mac_session, _push_frame, _ScriptedAdapter


@pytest.fixture(autouse=True)
def mac_host(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")


def test_early_inspect_rule_reaches_the_model():
    agent = QwenDirectLiveAgent(Client("success").session, adapter=_StubAdapter([]), db_path=":memory:")
    rule = next(line for line in agent.context.system_prompt.splitlines() if "第 1 步或第 2 步" in line)
    assert all(term in rule for term in ("巡航帧", "主动输出 inspect", "全屏高清", "inspect X Y", "局部高清"))


def test_automatic_inspect_keeps_full_screen_and_only_explicit_focus_crops(monkeypatch):
    async def run():
        client = Client("frozen")
        s = client.session
        adapter = _RecordingRealtimeAdapter(
            monkeypatch, ["click 500 500", "click 500 500", "inspect 500 500", "done ok"]
        )
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.05, db_path=":memory:")
        await agent.start()
        try:
            _push_frame(s, 1, 2048, 1330, _jpeg(2048, 1330, (20, 30, 40)))
            await agent._run_utterance(None, "点击中间按钮", text_input=True)
            assert client.commands == ["click 1024 665"] * 2
            assert "inspect" in adapter.texts[1] and "全屏高清" in adapter.texts[1]
            _, _, full, zoom = adapter.frames
            assert full.tier == "inspect" and full.crop_box is None
            assert (full.width, full.height, full.tiles) == (1376, 896, 1204)
            assert zoom.tier == "inspect" and zoom.crop_box is not None
            assert "局部高清放大视图" in adapter.texts[3]
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "command,line", [("click 500 500", "click 320 200"), ("type abc", 'type "abc"'), ("key left", "press left")]
)
@pytest.mark.parametrize("outcome", ["frozen", "success"])
def test_ack_permits_another_model_decision_without_claiming_verification(command, line, outcome):
    async def run():
        client = Client(outcome)
        s = client.session
        adapter = _StubAdapter([command + "\n"] * 3 + ["done ok\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.04, db_path=":memory:")
        await agent.start()
        try:
            client.frame(1)
            await agent._run_utterance(bytes(640))
            assert client.commands == [line] * 3
            assert len(adapter.turn_texts) == 4
            if outcome == "frozen":
                assert all("dispatched_no_visual_change" in t for t in adapter.turn_texts[1:])
            if command.startswith("type"):
                assert "未能核实文字" in client.answers[-1]
        finally:
            await agent.close()

    asyncio.run(run())


def test_repeated_button_does_not_stall_or_poison_first_click_of_later_turns():
    async def run():
        client = Client("frozen")
        s = client.session
        replies = ["click 500 500\n"] * 8 + ["done ok\n"] + ["click 500 500\n", "done ok\n"] * 3
        adapter = _StubAdapter(replies)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.03, db_path=":memory:")
        await agent.start()
        try:
            client.frame(1)
            await agent._run_utterance(bytes(640))
            assert client.commands == ["click 320 200"] * 8
            assert agent.stats["auto_inspect_steps"] >= 1
            for count in range(9, 12):
                await agent._run_utterance(bytes(640))
                assert len(client.commands) == count
                assert "同一区域" not in adapter.turn_texts[-2]
            assert client.answers == ["ok"] * 4
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("reason", ["click_cycle", "oscillation", "no_progress"])
def test_old_failed_zone_does_not_mask_stalls_elsewhere(reason):
    progress = TaskProgress()
    frame = _jpeg(1000, 1000, (20, 20, 20))
    for _ in range(2):
        progress.observe_click(
            parse_dsl_line("click 100 100"),
            frame_jpeg=frame,
            frame_w=1000,
            frame_h=1000,
            receipt="effect_unknown",
            failed=True,
        )
    assert progress.consume_inspect_flag() == ("click_loop", None)
    dark, light = bytes(1024), bytes([200]) * 1024
    progress.seed_initial_state(frame, frame_luma=dark)
    for i, point in enumerate([(800, 800), (900, 900)] * 3):
        before, after = (dark, light) if i % 2 == 0 else (light, dark)
        verdict = progress.evaluate_step(
            verbs=["click"],
            click_points=[point],
            before_luma=before if reason == "oscillation" else None,
            after_luma=after if reason == "oscillation" else None,
            verified_pixel_change=reason == "click_cycle",
        )
        assert progress.consume_inspect_flag() != ("click_loop", None)
        if verdict.should_halt:
            break
    assert verdict.should_halt and verdict.halt_reason == reason
    assert "同一区域" not in progress.limit_message()


def test_distinct_unresponsive_points_do_not_report_a_repeated_button():
    progress = TaskProgress()
    frame = _jpeg(2000, 1000, (20, 20, 20))
    # 10 normalized units are 20 physical pixels, outside the 16px button radius.
    for x in (100, 110, 120, 130, 140):
        progress.observe_click(
            parse_dsl_line(f"click {x} 500"),
            frame_jpeg=frame,
            frame_w=2000,
            frame_h=1000,
            receipt="dispatched_no_visual_change",
            failed=False,
        )
        verdict = progress.evaluate_step(verbs=["click"], click_points=[(x, 500)], click_frame_size=(2000, 1000))
        assert progress.consume_inspect_flag() != ("click_loop", None)
    assert verdict.should_halt and verdict.halt_reason == "no_progress"
    assert "同一区域" not in progress.limit_message(f"stall:{verdict.halt_reason}")


@pytest.mark.parametrize("case", ["animation", "stale_target", "stale_context"])
def test_replans_on_fresh_frame_without_charging_click_failures(case):
    async def run():
        holder = []
        images = [_jpeg(640, 400, (v, v, v)) for v in (20, 230)]

        def advance():
            seq = s.ring.seq + 1
            _push_frame(s, seq, 640, 400, images[seq % 2])

        def on_cmd(ws, session, cmd):
            if case != "animation" and len(ws.commands) <= 7:
                session.resolve(cmd["cmd_id"], {"ok": False, "error": case, "observed": {"via": "none", "posted": "0"}})
                advance()
            else:
                session.resolve(cmd["cmd_id"], {"ok": True})

        ws = _FakeMacWS(holder, on_command=on_cmd)
        s = _make_mac_session(ws)
        s.capabilities.discard("frame.inspect")
        holder.append(s)
        adapter = _ScriptedAdapter(
            ["click 500 500"] * 8 + ["done ok"], on_turn=lambda i: advance() if case == "animation" and i < 8 else None
        )
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.04, db_path=":memory:")
        await agent.start()
        try:
            advance()
            await agent._run_utterance(None, "点击按钮", text_input=True)
            assert ws.answers[-1]["text"] == "ok"
            if case == "animation":
                assert agent.stats["roi_blocks"] == 1
                assert [c["frame_seq"] for c in ws.commands] == list(range(2, 9))
            else:
                assert [c["frame_seq"] for c in ws.commands] == list(range(1, 9))
                assert all("同一区域" not in t for t in adapter.seen_texts)
            assert not agent.context.failures
        finally:
            await agent.close()

    asyncio.run(run())


def test_missing_ack_locks_same_turn_but_new_interrupted_request_starts_clean():
    async def run():
        client = Client("missing")
        s = client.session
        adapter = _StubAdapter(["click 500 500\n", "done ok\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.04, db_path=":memory:")
        await agent.start()
        try:
            client.frame(1)
            cmd = parse_dsl_line("click 500 500")
            assert await agent._dispatch_dsl(cmd, s.ring.newest(), time.monotonic()) == ("no_ack", "failed")
            client.outcome = "success"
            _push_frame(s, 2, 1280, 800, _jpeg(1280, 800, (40, 20, 20)))
            assert await agent._dispatch_dsl(cmd, s.ring.newest(), time.monotonic()) == ("effect_unknown", "failed")
            assert len(client.commands) == 1
            await agent._run_utterance(bytes(640), interrupted=True)
            assert client.commands == ["click 320 200", "click 640 400"]
            assert "prev_receipt:" not in adapter.turn_texts[0]
        finally:
            await agent.close()

    asyncio.run(run())


def test_new_audio_request_supersedes_pending_confirmation_and_can_retry_previous_open():
    async def run():
        holder = []

        def on_cmd(ws, session, cmd):
            observed = {"via": "none", "posted": "0"}
            if len(ws.commands) == 1:
                session.resolve(cmd["cmd_id"], {"ok": False, "error": "open_not_found", "observed": observed})
            elif cmd["line"].startswith("click "):
                observed.update(confirm_token="once", confirm_summary="确认发送？")
                session.resolve(cmd["cmd_id"], {"ok": False, "error": "local_ax_guard_confirm", "observed": observed})
            else:
                session.state.update(frontmost_app="FakeApp", frontmost_bundle="org.test.FakeApp")
                opened = {"open": "app", "opened_app": "FakeApp", "opened_bundle": "org.test.FakeApp"}
                session.resolve(cmd["cmd_id"], {"ok": True, "observed": opened})
                asyncio.get_running_loop().call_soon(_push_frame, session, 2, 640, 400, _jpeg(640, 400, (90, 90, 90)))

        ws = _FakeMacWS(holder, on_command=on_cmd)
        s = _make_mac_session(ws)
        holder.append(s)
        adapter = _ScriptedAdapter(["open FakeApp", "click 500 500", "open FakeApp", "done ok"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.05, db_path=":memory:")
        await agent.start()
        try:
            _push_frame(s, 1, 640, 400, _jpeg(640, 400, (40, 20, 20)))
            await agent._run_utterance(None, "请帮我检查", text_input=True, skip_fast_lane=True)
            assert ws.answers[-1]["options"] == ["允许本次", "取消"]
            await agent._run_utterance(bytes(640))
            assert "confirm_allow" in adapter.seen_texts[2]
            assert [cmd["line"] for cmd in ws.commands] == ['open "FakeApp"', "click 320 200", 'open "FakeApp"']
            assert "confirm_token" not in ws.commands[-1]
            assert ws.answers[-1]["text"] == "ok"
        finally:
            await agent.close()

    asyncio.run(run())


def test_readonly_confirmation_and_held_frame_never_authorize_a_retry():
    async def run():
        holder = []

        def on_cmd(ws, session, cmd):
            error = "stale_target" if cmd.get("confirm_token") else "local_ax_guard_confirm"
            observed = {"via": "none", "posted": "0", "confirm_token": "once", "confirm_summary": "确认发送？"}
            session.resolve(cmd["cmd_id"], {"ok": False, "error": error, "observed": observed})

        ws = _FakeMacWS(holder, on_command=on_cmd)
        s = _make_mac_session(ws)
        holder.append(s)
        adapter = _ScriptedAdapter(["click 500 500", "done 不应执行"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.04, db_path=":memory:")
        await agent.start()
        try:
            frame = _push_frame(s, 1, 640, 400, _jpeg(640, 400, (40, 20, 20)))
            cmd = parse_dsl_line("click 500 500")
            assert await agent._dispatch_dsl(cmd, frame, time.monotonic(), readonly=True) == (
                "blocked_readonly",
                "blocked",
            )
            assert not ws.commands
            await agent._run_utterance(None, "发送", text_input=True)
            assert len(ws.commands) == 1 and ws.answers[-1]["options"] == ["允许本次", "取消"]
            await agent._run_utterance(None, "允许本次", text_input=True)
            assert ws.commands[-1]["confirm_token"] == "once"
            assert agent.stats["last_error"] == "confirm_target_changed"
            s.note_frames_held("paused")
            await agent._run_utterance(bytes(640))
            assert agent.stats["last_error"] == "frame_held"
            assert len(ws.commands) == 2 and adapter.idx == 1
        finally:
            await agent.close()

    asyncio.run(run())


def test_aligned_speech_frame_forwards_the_cursor_to_vision(monkeypatch):
    from freefall.live import qwen_direct

    seen = []
    scale = qwen_direct.scale_frame

    def record_cursor(image, **options):
        seen.append(options["cursor_norm"])
        return scale(image, **options)

    async def run():
        client = Client("success")
        s = client.session
        s.capture_mode = "screen"
        adapter = _StubAdapter(["done ok\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:")
        await agent.start()
        try:
            _push_frame(s, 1, 1088, 672, _jpeg(1088, 672, (20, 30, 40)))
            await agent._run_utterance(bytes(640), speech_cursor=(1, None, (250, 500)))
            assert "cursor=(250,500)" in adapter.turn_texts[0]
            assert seen == [(250, 500)]
        finally:
            await agent.close()

    monkeypatch.setattr(qwen_direct, "scale_frame", record_cursor)
    asyncio.run(run())


@pytest.mark.parametrize(
    "error", ["readonly_mode", "local_ax_guard_cancelled", "local_ax_guard_timeout", "bad_command", "mode_unavailable"]
)
def test_client_hard_refusal_ends_the_turn_even_when_a_fresh_frame_arrives(error):
    async def run():
        holder = []

        def reject(ws, session, cmd):
            session.resolve(cmd["cmd_id"], {"ok": False, "error": error, "observed": {"via": "none", "posted": "0"}})
            _push_frame(session, 2, 640, 400, _jpeg(640, 400, (50, 80, 20)))

        ws = _FakeMacWS(holder, on_command=reject)
        s = _make_mac_session(ws)
        holder.append(s)
        adapter = _ScriptedAdapter(["click 500 500", "done 不应执行"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.04, db_path=":memory:")
        await agent.start()
        try:
            _push_frame(s, 1, 640, 400, _jpeg(640, 400, (40, 20, 20)))
            await agent._run_utterance(bytes(640))
            assert agent.stats["last_error"] == error
            assert len(ws.commands) == 1 and adapter.idx == 1
        finally:
            await agent.close()

    asyncio.run(run())
