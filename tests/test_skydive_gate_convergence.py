"""Regression and adversarial tests for macOS fast-brain gate convergence,
non-blocking multi-step continuation, and Codex-style voice/click single-gate confirmation.
"""

from __future__ import annotations

import asyncio
import json
from io import BytesIO

import pytest
from PIL import Image
import brain_host

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.dispatch import LiveStep
from freefall.server.session import HEADER, Session
from freefall.skydive.adapters import qwen_realtime


@pytest.fixture(autouse=True)
def _pin_macos_brain_host(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")


def _jpeg(
    w: int, h: int, color: tuple[int, int, int], box: tuple[int, int, int, int, tuple[int, int, int]] | None = None
) -> bytes:
    img = Image.new("RGB", (w, h), color)
    if box is not None:
        x0, y0, x1, y1, bc = box
        for x in range(max(0, x0), min(w, x1)):
            for y in range(max(0, y0), min(h, y1)):
                img.putpixel((x, y), bc)
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=75)
    return buf.getvalue()


def _push_frame(s: Session, seq: int, w: int, h: int, jpeg: bytes, *, ts: float | None = None, display: int = 1):
    t = s.clock.now() if ts is None else ts
    s.media(HEADER.pack(1, t, seq) + jpeg)
    f = s.ring.newest()
    assert f is not None and f.seq == seq
    f.meta.update({"display": display, "scale": 2, "meta_received": True, "captured": t})
    s.ring.notify()
    return f


class _ScriptedAdapter:
    arch = "realtime_ws"
    max_hot_ws_turns = 4

    def __init__(self, replies: list[str], on_turn=None):
        self.replies = list(replies)
        self.idx = 0
        self.on_turn = on_turn
        self.seen_texts: list[str] = []
        self._ws = object()
        self.last_telemetry = qwen_realtime.TurnTelemetry(model="offline", arch="realtime_ws", audio_mode="native")

    async def open(self, system_prompt: str) -> None:
        pass

    async def close(self, abort: bool = False) -> None:
        pass

    async def retire_socket(self, abort: bool = False, preserve_goal: bool = True) -> None:
        pass

    def retire_active_goal(self) -> None:
        pass

    async def stream_turn(self, **kwargs):
        self.seen_texts.append(kwargs.get("user_text", ""))
        if self.on_turn:
            self.on_turn(self.idx)
        text = self.replies[min(self.idx, len(self.replies) - 1)]
        self.idx += 1
        self.last_telemetry = qwen_realtime.TurnTelemetry(model="offline", arch="realtime_ws", audio_mode="native")
        yield text + "\n"


class _FakeMacWS:
    def __init__(self, holder, *, on_command=None):
        self.holder = holder
        self.on_command = on_command
        self.commands: list[dict] = []
        self.answers: list[dict] = []
        self.confirm_requests: list[dict] = []
        self.seq = 10

    async def send(self, raw):
        if isinstance(raw, (bytes, bytearray)):
            return
        env = json.loads(raw)
        typ = env.get("type")
        data = env.get("data") or {}
        if typ == "say":
            self.answers.append(data)
        elif typ == "live.transcript" and data.get("role") == "agent" and data.get("final"):
            self.answers.append(data)
        elif typ == "confirm.request":
            self.confirm_requests.append(data)
        elif typ == "computer.commands":
            s = self.holder[0]
            for cmd in data.get("cmds", []):
                self.commands.append(cmd)
                if self.on_command:
                    self.on_command(self, s, cmd)


def _make_mac_session(ws, *, platform="macos"):
    cfg = Config(stt="none", provider="fake:scripted", decider="local")
    s = Session(cfg, ws)
    s.owner = True
    s.platform = platform
    s.modes = {"drive", "background"}
    s.mode = "drive"
    s.capture_mode = "screen"
    s.capabilities.update({"seed.direct", "frame.inspect", "ink.norm1000", "open", "open.app"})
    s.state["frontmost_app"] = "Google Chrome"
    s.state["frontmost_bundle"] = "com.google.Chrome"
    return s


@pytest.mark.parametrize("verb", ["click", "move"])
def test_inspect_hires_then_cruise_frame_dispatches_without_not_dispatched(verb):
    """Reproduces the 2048 inspect->cruise kill (sid=cc8f1b11 step=124): a 2048x1330 inspect frame
    followed by a 1280x831 cruise frame must dispatch cleanly without server Pillow JPEG decoding."""

    async def run():
        holder: list[Session | None] = [None]

        def on_cmd(ws, s, cmd):
            now = s.clock.now()
            s.resolve(
                cmd["cmd_id"], {"cmd_id": cmd["cmd_id"], "ok": True, "at": now, "observed": {"via": "hid-events"}}
            )
            ws.seq += 1
            # A nonblocking move may be followed immediately by a key. Do not
            # future-date its frame past the next command's dispatch time.
            shade = 140 if cmd["line"].startswith(verb) else 200
            _push_frame(s, ws.seq, 1280, 831, _jpeg(1280, 831, (shade, shade, shade)))

        ws = _FakeMacWS(holder, on_command=on_cmd)
        s = _make_mac_session(ws)
        holder[0] = s

        def on_turn(idx):
            if idx == 1:
                # Cruise 1280x831 frame arrives while model thinks on 2048x1330 inspect frame
                _push_frame(s, 3, 1280, 831, _jpeg(1280, 831, (22, 22, 22)))

        adapter = _ScriptedAdapter(["inspect 250 750", f"{verb} 900 900", "key right", "done ok"], on_turn=on_turn)
        agent = s.live = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=6,
            heartbeat_s=0.15,
            db_path=":memory:",
        )
        await agent.start()
        try:
            _push_frame(s, 1, 1280, 831, _jpeg(1280, 831, (20, 20, 20)))
            orig_emit = s.emit

            async def intercept_emit(kind, **data):
                await orig_emit(kind, **data)
                if kind == "frame.request":
                    _push_frame(s, 2, 2048, 1330, _jpeg(2048, 1330, (20, 20, 20)))

            s.emit = intercept_emit
            await agent._run_utterance(bytes(640))
            assert [c["line"] for c in ws.commands] == [f"{verb} 1843 1197", "press right"]
            assert ws.commands[0]["frame_seq"] == 2
            assert agent.stats["last_error"] == ""
            assert [a["text"] for a in ws.answers] == ["ok"]
            assert not ws.confirm_requests
        finally:
            await agent.close()

    asyncio.run(run())


def test_realtime_key_watchdog_does_not_request_fullscreen_inspect(capsys):
    from test_progress_driven_autonomy import _distinct_jpeg, _new_session, _SteppingWS

    async def run():
        ws = _SteppingWS(lambda step, _line: _distinct_jpeg(step % 2))
        s = _new_session(ws)
        s.capabilities.add("frame.inspect")
        adapter = _ScriptedAdapter(["key right", "key left", "key right", "done ok"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, max_steps=8, stall_limit=6, db_path=":memory:")
        await agent.start()
        try:
            await agent._run_utterance(None, "移动方块", text_input=True)
            assert agent.stats["watchdog_fires"] >= 1
            assert not any(msg.get("type") == "frame.request" for msg in ws.messages)
            assert agent.stats["auto_inspect_steps"] == 0
        finally:
            await agent.close()

    asyncio.run(run())
    assert "inspect_src=click_loop" not in capsys.readouterr().err


def test_macos_pre_click_roi_mutated_reobserves_then_completes():
    """Reproduces sid=8316c5db turn=2,9 and sid=52c253a1: macOS pre-click ROI mutation posts 0 OS input
    and re-observes on the fresh frame instead of aborting the turn."""

    async def run():
        holder: list[Session | None] = [None]

        def on_cmd(ws, s, cmd):
            now = s.clock.now()
            s.resolve(
                cmd["cmd_id"], {"cmd_id": cmd["cmd_id"], "ok": True, "at": now, "observed": {"via": "hid-events"}}
            )
            ws.seq += 1
            _push_frame(s, ws.seq, 1280, 831, _jpeg(1280, 831, (160, 160, 160)), ts=now + 0.02)

        ws = _FakeMacWS(holder, on_command=on_cmd)
        s = _make_mac_session(ws)
        holder[0] = s

        def on_turn(idx):
            if idx == 0:
                _push_frame(s, 2, 1280, 831, _jpeg(1280, 831, (20, 20, 20), box=(600, 380, 680, 460, (240, 50, 50))))

        adapter = _ScriptedAdapter(["click 500 500", "click 500 500", "done ok"], on_turn=on_turn)
        agent = s.live = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=6,
            heartbeat_s=0.15,
            db_path=":memory:",
        )
        await agent.start()
        try:
            _push_frame(s, 1, 1280, 831, _jpeg(1280, 831, (20, 20, 20)))
            await agent._run_utterance(bytes(640))
            assert agent.stats["roi_blocks"] == 1
            assert [c["line"] for c in ws.commands] == ["click 640 416"]
            assert [a["text"] for a in ws.answers] == ["ok"]
        finally:
            await agent.close()

    asyncio.run(run())


def test_proven_no_visual_change_observes_twice_then_pauses_with_resume_and_keeps_anti_replay():
    """Reproduces 2048 blocked key & Baidu already-focused click: client-clock proven post-action
    unchanged frames allow up to 2 observe steps (with anti-replay lock), then pause cleanly with 继续."""

    async def run():
        holder: list[Session | None] = [None]
        same_img = _jpeg(1280, 831, (20, 20, 20))

        def on_cmd(ws, s, cmd):
            now = s.clock.now()
            s.resolve(
                cmd["cmd_id"], {"cmd_id": cmd["cmd_id"], "ok": True, "at": now, "observed": {"via": "hid-events"}}
            )
            ws.seq += 1
            _push_frame(s, ws.seq, 1280, 831, same_img, ts=now + 0.02)

        ws = _FakeMacWS(holder, on_command=on_cmd)
        s = _make_mac_session(ws)
        holder[0] = s

        # 3 distinct commands with zero visual change: first 2 observe, 3rd pauses with ["继续"]
        adapter = _ScriptedAdapter(["key up", "key down", "key left", "done should_not_reach"])
        agent = s.live = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=8,
            heartbeat_s=0.08,
            db_path=":memory:",
        )
        await agent.start()
        try:
            _push_frame(s, 1, 1280, 831, same_img)
            await agent._run_utterance(bytes(640))
            assert [c["line"] for c in ws.commands] == ["press up", "press down", "press left"]
            assert agent._checkpoint_paused is True
            assert agent._pending_ask_options == ["继续"]
            assert ws.answers[-1]["kind"] == "question"
            assert ws.answers[-1]["options"] == ["继续"]
            assert "未见明显变化" in ws.answers[-1]["text"]
            assert "press up" in agent._unknown_lines
        finally:
            await agent.close()

    asyncio.run(run())


def test_macos_open_already_frontmost_and_barge_in_clears_stale_unknown_lines():
    """macOS open on an already-frontmost app accepts foreground proof without pixel diff;
    barge-in steering without an active unconfirmed fault clears stale _unknown_lines (turn=23 79ms bug)."""

    async def run():
        holder: list[Session | None] = [None]
        same_img = _jpeg(1280, 831, (20, 20, 20))

        def on_cmd(ws, s, cmd):
            now = s.clock.now()
            obs = {"via": "hid-events"}
            if cmd["line"].startswith("open "):
                obs = {
                    "via": "workspace",
                    "open": "app",
                    "opened_app": "Google Chrome",
                    "opened_bundle": "com.google.Chrome",
                }
            s.resolve(cmd["cmd_id"], {"cmd_id": cmd["cmd_id"], "ok": True, "at": now, "observed": obs})
            ws.seq += 1
            img = same_img if cmd["line"].startswith("open ") else _jpeg(1280, 831, (150, 150, 150))
            _push_frame(s, ws.seq, 1280, 831, img, ts=now + 0.02)

        ws = _FakeMacWS(holder, on_command=on_cmd)
        s = _make_mac_session(ws)
        holder[0] = s

        adapter = _ScriptedAdapter(
            ["open Google Chrome", "open Google Chrome", "click 500 400", "done ok", "type hello", "done typed"]
        )
        agent = s.live = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=8,
            heartbeat_s=0.1,
            db_path=":memory:",
        )
        await agent.start()
        try:
            _push_frame(s, 1, 1280, 831, same_img)
            await agent._run_utterance(bytes(640))
            assert [c["line"] for c in ws.commands] == ['open "Google Chrome"', "click 640 332"]
            assert [a["text"] for a in ws.answers] == ["ok"]

            # Simulate stale _unknown_lines from prior completed turn + steering/interrupted=True
            agent._unknown_lines.add('type "hello"')
            assert agent._unconfirmed == ""
            await agent._run_utterance(bytes(640), interrupted=True)
            assert ws.commands[-1]["line"] == 'type "hello"'
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "approval_mode", ["click_option", "voice_transcript", "pure_audio_confirm_allow", "cancel", "toctou_changed"]
)
def test_codex_style_high_risk_confirm_handoff_voice_click_and_toctou(approval_mode):
    """Single lightweight high-risk gate: client returns local_ax_guard_confirm -> screen question
    with [允许本次, 取消] -> voice or click executes 1-shot via confirm_token with TOCTOU guard."""

    async def run():
        holder: list[Session | None] = [None]
        token = "cfm_send_once_001"
        summary = "要点击含「发送」的控件吗？"

        def on_cmd(ws, s, cmd):
            now = s.clock.now()
            if cmd.get("confirm_token") == token:
                if approval_mode == "toctou_changed":
                    s.resolve(
                        cmd["cmd_id"],
                        {
                            "cmd_id": cmd["cmd_id"],
                            "ok": False,
                            "at": now,
                            "error": "stale_target",
                            "observed": {"via": "none", "posted": "0"},
                        },
                    )
                    return
                s.resolve(
                    cmd["cmd_id"], {"cmd_id": cmd["cmd_id"], "ok": True, "at": now, "observed": {"via": "hid-events"}}
                )
                ws.seq += 1
                _push_frame(s, ws.seq, 1280, 831, _jpeg(1280, 831, (190, 190, 190)), ts=now + 0.02)
                return
            assert cmd.get("confirm_handoff") is True
            s.resolve(
                cmd["cmd_id"],
                {
                    "cmd_id": cmd["cmd_id"],
                    "ok": False,
                    "at": now,
                    "error": "local_ax_guard_confirm",
                    "observed": {"via": "none", "posted": "0", "confirm_token": token, "confirm_summary": summary},
                },
            )

        ws = _FakeMacWS(holder, on_command=on_cmd)
        s = _make_mac_session(ws)
        holder[0] = s

        replies = (
            ["click 800 900", "confirm_allow", "done 已发送"]
            if approval_mode == "pure_audio_confirm_allow"
            else ["click 800 900", "done 已发送"]
        )
        adapter = _ScriptedAdapter(replies)
        agent = s.live = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=6,
            heartbeat_s=0.1,
            db_path=":memory:",
        )
        await agent.start()
        try:
            _push_frame(s, 1, 1280, 831, _jpeg(1280, 831, (20, 20, 20)))
            await agent._run_utterance(bytes(640))

            # Turn 1 paused cleanly with Codex-style question & capsule options; zero server confirm.request!
            assert not ws.confirm_requests
            assert agent._pending_confirm is not None and agent._pending_confirm.token == token
            assert agent._checkpoint_paused is True
            assert ws.answers[-1]["kind"] == "question"
            assert ws.answers[-1]["options"] == ["允许本次", "取消"]
            assert summary in ws.answers[-1]["text"]
            assert len(ws.commands) == 1

            # Turn 2: user responds via click, local-ASR voice, pure-audio voice, or cancel
            if approval_mode == "click_option":
                await agent._run_utterance(None, "允许本次", text_input=True)
            elif approval_mode == "voice_transcript":
                await agent._run_utterance(bytes(640), local_transcript="发吧")
            elif approval_mode == "pure_audio_confirm_allow":
                await agent._run_utterance(bytes(640), local_transcript="")
            elif approval_mode == "cancel":
                await agent._run_utterance(bytes(640), local_transcript="别发了")
            elif approval_mode == "toctou_changed":
                await agent._run_utterance(bytes(640), local_transcript="允许")

            assert agent._pending_confirm is None
            if approval_mode == "cancel":
                assert len(ws.commands) == 1
                assert ws.answers[-1]["text"] == "已取消该操作。"
            elif approval_mode == "toctou_changed":
                assert len(ws.commands) == 2 and ws.commands[1].get("confirm_token") == token
                assert "目标窗口或控件已变化" in ws.answers[-1]["text"]
            else:
                assert len(ws.commands) == 2 and ws.commands[1].get("confirm_token") == token
                assert ws.answers[-1]["text"] == "已发送"
        finally:
            await agent.close()

    asyncio.run(run())


def test_model_cannot_self_approve_without_pending_confirm():
    """confirm_allow emitted by the model without a real pending confirmation is ignored."""

    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeMacWS(holder)
        s = _make_mac_session(ws)
        holder[0] = s
        adapter = _ScriptedAdapter(["confirm_allow", "done noop"])
        agent = s.live = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=4,
            heartbeat_s=0.1,
            db_path=":memory:",
        )
        await agent.start()
        try:
            _push_frame(s, 1, 1280, 831, _jpeg(1280, 831, (20, 20, 20)))
            await agent._run_utterance(bytes(640))
            assert ws.commands == []
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "partial",
        "no-via",
        "no-posted",
        "wrong-via",
        "unsolicited",
        "resubmitted",
        "empty-token",
        "blank-token",
        "long-token",
        "limit-token",
        "blank-summary",
        "missing-summary",
        "legacy",
    ],
)
def test_only_explicit_zero_delivery_can_offer_local_confirmation(case):
    async def run():
        holder = [None]

        def reply(ws, s, item):
            observed = {"via": "none", "posted": "0", "confirm_token": "fixture", "confirm_summary": "继续吗？"}
            error = "local_ax_guard_confirm"
            if case == "partial":
                observed["posted"] = "1"
            elif case == "wrong-via":
                observed["via"] = "hid-events"
            elif case == "no-via":
                del observed["via"]
            elif case == "no-posted":
                del observed["posted"]
            elif case == "empty-token":
                observed["confirm_token"] = ""
            elif case == "blank-token":
                observed["confirm_token"] = "  "
            elif case in ("long-token", "limit-token"):
                observed["confirm_token"] = "a" * (129 if case == "long-token" else 128)
            elif case == "blank-summary":
                observed["confirm_summary"] = "  "
            elif case == "missing-summary":
                del observed["confirm_summary"]
            elif case == "legacy":
                observed = {"via": "none"}
                error = "skipped:readonly_mode"
            s.resolve(item["cmd_id"], {"ok": False, "error": error, "observed": observed})

        ws = _FakeMacWS(holder, on_command=reply)
        s = holder[0] = _make_mac_session(ws)
        frame = _push_frame(s, 1, 640, 400, _jpeg(640, 400, (20, 20, 20)))
        step = LiveStep(
            frame,
            "drive",
            confirm_handoff=True if case not in ("unsolicited", "resubmitted") else None,
            confirm_token="previous" if case == "resubmitted" else None,
        )
        try:
            await s.live_act(["press cmd+return"], step=step)
            assert step.not_executed == (case not in ("partial", "wrong-via", "no-via"))
            valid_token = {"valid": "fixture", "limit-token": "a" * 128}.get(case)
            assert step.confirm_pending == ((valid_token, "继续吗？") if valid_token else None)
            if case == "legacy":
                assert step.error == "readonly_mode"
            if case == "valid":
                await s.live_act(["press tab", "press enter"], step=step)
                assert step.confirm_pending is None
            assert len(ws.commands) == 1
        finally:
            await s.close()

    asyncio.run(run())


def test_live_act_populates_step_error_on_pre_send_refusal():
    """Pre-send refusals in live_act must populate step.error rather than leaving not_dispatched."""

    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeMacWS(holder)
        s = _make_mac_session(ws)
        holder[0] = s
        f1 = _push_frame(s, 1, 1280, 831, _jpeg(1280, 831, (20, 20, 20)))
        # Different display invalidates LiveStep.valid() before dispatch
        _push_frame(s, 2, 1280, 831, _jpeg(1280, 831, (30, 30, 30)), display=2)
        step = LiveStep(f1, "drive")
        res = await s.live_act(["click 100 100"], step=step)
        assert res == ["denied: stale_view"]
        assert step.error == "stale_target"
        assert step.sent is False

    asyncio.run(run())


def test_pre_prompt_queued_speech_cannot_approve_later_confirm_handoff(monkeypatch):
    """P0-2: Speech spoken before local_ax_guard_confirm arrives must never approve that confirmation,
    while a fresh utterance spoken AFTER the prompt appears still approves normally."""
    from test_fastbrain_full_duplex_e2e import Client, _Peer, _Turn, live, until

    class _DelayedConfirmClient(Client):
        def __init__(self):
            super().__init__("success")
            self.session.platform = "macos"
            self.session.owner = True
            self.session.capture_mode = "screen"
            self.session.capabilities.update({"seed.direct", "frame.inspect"})
            self.waiting = asyncio.Event()
            self.release = asyncio.Event()
            self.rows: list[dict] = []

        def frame(self, seq):
            _push_frame(self.session, seq, 640, 400, _jpeg(640, 400, (seq * 30, 20, 20)))

        async def send(self, raw):
            e = json.loads(raw)
            d = e.get("data", {})
            if e["type"] == "computer.commands":
                for x in d["cmds"]:
                    self.rows.append(x)
                    if not x.get("confirm_token"):
                        self.waiting.set()
                        await self.release.wait()
                        res = {
                            "cmd_id": x["cmd_id"],
                            "ok": False,
                            "at": self.session.clock.now(),
                            "error": "local_ax_guard_confirm",
                            "observed": {
                                "via": "none",
                                "posted": "0",
                                "confirm_token": "cfm_race",
                                "confirm_summary": "确认发送？",
                            },
                        }
                    else:
                        res = {
                            "cmd_id": x["cmd_id"],
                            "ok": True,
                            "at": self.session.clock.now(),
                            "observed": {"via": "hid-events"},
                        }
                        asyncio.get_running_loop().call_soon(self.frame, 2)
                    await self.session.receive(
                        json.dumps({"type": "computer.command.results", "data": {"results": [res]}})
                    )
            elif e["type"] in ("live.transcript", "say") and d.get("role") != "user":
                self.answers.append(d["text"])

    async def run():
        client = _DelayedConfirmClient()
        peer = _Peer([_Turn("click 500 500", "发送给团队"), _Turn("done 已发送")])
        async with live(monkeypatch, [peer], client=client) as (a, c, m, _dial):
            await m.say("发送给团队")
            await asyncio.wait_for(client.waiting.wait(), 3)
            # User speaks "允许" BEFORE the confirmation prompt exists
            await m.say("允许")
            client.release.set()
            await until(lambda: a._pending_confirm is not None and not a._busy)
            await asyncio.sleep(0.15)
            # The pre-prompt "允许" must NOT have executed the confirm_token
            assert a._pending_confirm is not None
            assert [r.get("confirm_token") for r in client.rows] == [None]

            # A fresh utterance AFTER the prompt appears DOES approve cleanly
            await m.say("允许")
            await until(lambda: a._pending_confirm is None and not a._busy)
            assert [r.get("confirm_token") for r in client.rows] == [None, "cfm_race"]
            assert client.answers[-1] == "已发送"

    asyncio.run(run())


@pytest.mark.parametrize("phrase", ["允许", "发吧", "取消", "native_pause"])
def test_duplex_voice_confirm_cancel_and_native_pure_audio_preview_suppression(monkeypatch, phrase):
    """P1-5, P1-6, P1-7:
    - Local-ASR '允许'/'发吧' clears pre-streamed audio on the warm WS without inactive-turn errors.
    - Pure-audio (no local ASR) suppresses speculative preview while _pending_confirm is active so
      the confirmation anchor reaches the model and confirm_allow approves cleanly.
    - Spoken '取消' emits a clear non-question reply '已取消该操作。' to dismiss Agent Island options.
    """
    from test_fastbrain_full_duplex_e2e import SILENCE, Client, _Peer, _Turn, live, until

    class _ConfirmClient(Client):
        def __init__(self):
            super().__init__("success")
            self.session.platform = "macos"
            self.session.owner = True
            self.session.capture_mode = "screen"
            self.session.capabilities.update({"seed.direct", "frame.inspect"})
            self.rows: list[dict] = []
            self.ui_events: list[dict] = []

        def frame(self, seq):
            _push_frame(self.session, seq, 640, 400, _jpeg(640, 400, (seq * 30, 20, 20)))

        async def send(self, raw):
            e = json.loads(raw)
            d = e.get("data", {})
            if e["type"] != "computer.commands":
                self.ui_events.append(e)
            if e["type"] == "computer.commands":
                for x in d["cmds"]:
                    self.rows.append(x)
                    if x.get("confirm_token"):
                        res = {
                            "cmd_id": x["cmd_id"],
                            "ok": True,
                            "at": self.session.clock.now(),
                            "observed": {"via": "hid-events"},
                        }
                        asyncio.get_running_loop().call_soon(self.frame, 2)
                    else:
                        res = {
                            "cmd_id": x["cmd_id"],
                            "ok": False,
                            "at": self.session.clock.now(),
                            "error": "local_ax_guard_confirm",
                            "observed": {
                                "via": "none",
                                "posted": "0",
                                "confirm_token": "cfm_duplex",
                                "confirm_summary": "确认发送？",
                            },
                        }
                    await self.session.receive(
                        json.dumps({"type": "computer.command.results", "data": {"results": [res]}})
                    )
            elif e["type"] in ("live.transcript", "say") and d.get("role") != "user":
                self.answers.append(d["text"])

    async def run():
        client = _ConfirmClient()
        is_native = phrase == "native_pause"
        turns = (
            [_Turn("click 500 500", "发送给团队"), _Turn("confirm_allow"), _Turn("done 已发送")]
            if is_native
            else [_Turn("click 500 500", "发送给团队"), _Turn("done 已发送")]
        )
        peer = _Peer(turns)
        async with live(monkeypatch, [peer], client=client) as (a, c, m, dial):
            await m.say("发送给团队")
            await until(lambda: a.turn and a.turn.done() and not a._busy)
            assert a._pending_confirm is not None
            before_turn = a.turn
            sent_before = len(peer.sent)

            if is_native:
                a.duplex.recognizer = None
                a.duplex.has_bundled_speech = lambda: False
                m.text = None
                # Mid-utterance pause must NOT spawn speculative preview while _pending_confirm is set
                await m.feed(12)
                await m.feed(15, SILENCE)
                cur = a.duplex.current
                assert not (cur and cur.preview)
                await m.feed(25, SILENCE)
            else:
                await m.say(phrase)

            await a.duplex.events.join()
            if a._queue.qsize() or a.turn is not before_turn or a._busy:
                await until(lambda: a.turn is not before_turn and a.turn.done() and not a._busy)

            assert a._pending_confirm is None
            assert a.stats["last_error"] == ""
            new_events = peer.sent[sent_before:]
            if phrase == "取消":
                assert [r.get("confirm_token") for r in client.rows] == [None]
                assert client.answers[-1] == "已取消该操作。"
                final_agent_msgs = [
                    e["data"]
                    for e in client.ui_events
                    if e["type"] == "live.transcript" and e["data"].get("role") == "agent" and e["data"].get("final")
                ]
                assert final_agent_msgs[-1].get("kind") is None
                assert final_agent_msgs[-1].get("text") == "已取消该操作。"
            elif is_native:
                assert [r.get("confirm_token") for r in client.rows] == [None, "cfm_duplex"]
                assert any("高危操作待用户语音确认" in json.dumps(e, ensure_ascii=False) for e in new_events)
                assert client.answers[-1] == "已发送"
            else:
                assert [r.get("confirm_token") for r in client.rows] == [None, "cfm_duplex"]
                assert sum(e["type"] == "input_audio_buffer.commit" for e in new_events) == 1
                assert dial.await_count == 1  # Warm WS preserved, no extra reconnect dial
                assert client.answers[-1] == "已发送"

    asyncio.run(run())


def test_fast_lane_handoff_off_topic_clear_and_zero_delivery_confirm_fail_closed():
    """P1-8, P1-9, P1-10:
    - Local fast-lane attaches confirm_handoff=True and hands off local_ax_guard_confirm.
    - Typing an unrelated command clears _pending_confirm before execution.
    - A confirm_token refusal (stale_context, zero delivery) never retries or claims execution.
    """

    async def run():
        holder: list[Session | None] = [None]
        reject_token = False

        def on_cmd(ws, s, cmd):
            now = s.clock.now()
            if cmd.get("confirm_token"):
                if reject_token:
                    s.resolve(
                        cmd["cmd_id"],
                        {
                            "cmd_id": cmd["cmd_id"],
                            "ok": False,
                            "at": now,
                            "error": "stale_context",
                            "observed": {"via": "none", "posted": "0"},
                        },
                    )
                    return
                s.resolve(
                    cmd["cmd_id"], {"cmd_id": cmd["cmd_id"], "ok": True, "at": now, "observed": {"via": "hid-events"}}
                )
                return
            if cmd["line"] == "press cmd+return":
                assert cmd.get("confirm_handoff") is True
                s.resolve(
                    cmd["cmd_id"],
                    {
                        "cmd_id": cmd["cmd_id"],
                        "ok": False,
                        "at": now,
                        "error": "local_ax_guard_confirm",
                        "observed": {
                            "via": "none",
                            "posted": "0",
                            "confirm_token": "cfm_fl",
                            "confirm_summary": "要发送吗？",
                        },
                    },
                )
                return
            s.resolve(
                cmd["cmd_id"], {"cmd_id": cmd["cmd_id"], "ok": True, "at": now, "observed": {"via": "hid-events"}}
            )

        ws = _FakeMacWS(holder, on_command=on_cmd)
        s = _make_mac_session(ws)
        holder[0] = s
        _push_frame(s, 1, 1280, 800, _jpeg(1280, 800, (20, 20, 20)))

        adapter = _ScriptedAdapter(["done 完成", "done 完成"])
        agent = s.live = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=4,
            heartbeat_s=0.08,
            db_path=":memory:",
        )
        await agent.start()
        try:
            # 1. Fast-lane hands off local_ax_guard_confirm with confirm_handoff=True
            await agent.run_text_once("press cmd+return")
            assert ws.commands[-1]["confirm_handoff"] is True
            assert agent._pending_confirm is not None and agent._pending_confirm.token == "cfm_fl"
            assert ws.answers[-1]["options"] == ["允许本次", "取消"]

            # 2. Unrelated typed command clears _pending_confirm
            await agent.run_text_once("刷新页面")
            assert agent._pending_confirm is None
            cmd_count = len(ws.commands)

            # 3. Re-arm confirm and simulate zero-delivery stale_context on confirm_token
            await agent.run_text_once("press cmd+return")
            assert agent._pending_confirm is not None
            reject_token = True
            seen_before = len(adapter.seen_texts)
            await agent.run_text_once("允许本次")
            assert agent._pending_confirm is None
            # Must NOT retry or claim "已确认并执行" to the model
            assert len(ws.commands) == cmd_count + 2
            assert len(adapter.seen_texts) == seen_before
            assert "中断过期" in ws.answers[-1]["text"]
        finally:
            await agent.close()

    asyncio.run(run())


def test_unknown_lines_replay_lock_across_inspect_resume_confirm_and_early_trace(capsys):
    """P1-13, P1-14, P2-16:
    - Normalized replay lock blocks re-clicking the same normalized target after inspect resolution change.
    - Resuming from checkpoint ('继续') and approving confirm ('允许本次') preserve _unknown_lines.
    - Early confirm_token dispatch failure records ev=step and turn verbs/err in agent.trace.
    """

    async def run():
        holder: list[Session | None] = [None]
        same_img = _jpeg(1280, 800, (20, 20, 20))
        hires_img = _jpeg(2048, 1280, (20, 20, 20))
        fail_confirm_token = False

        def on_cmd(ws, s, cmd):
            now = s.clock.now()
            if cmd.get("confirm_token"):
                if fail_confirm_token:
                    s.resolve(
                        cmd["cmd_id"],
                        {
                            "cmd_id": cmd["cmd_id"],
                            "ok": False,
                            "at": now,
                            "error": "stale_target",
                            "observed": {"via": "none", "posted": "0"},
                        },
                    )
                    return
                s.resolve(
                    cmd["cmd_id"], {"cmd_id": cmd["cmd_id"], "ok": True, "at": now, "observed": {"via": "hid-events"}}
                )
                ws.seq += 1
                _push_frame(s, ws.seq, 1280, 800, same_img, ts=now + 0.01)
                return
            if cmd["line"].startswith("click ") and cmd["line"] == "click 1024 720":
                s.resolve(
                    cmd["cmd_id"],
                    {
                        "cmd_id": cmd["cmd_id"],
                        "ok": False,
                        "at": now,
                        "error": "local_ax_guard_confirm",
                        "observed": {
                            "via": "none",
                            "posted": "0",
                            "confirm_token": "cfm_trace",
                            "confirm_summary": "确认发送？",
                        },
                    },
                )
                return
            s.resolve(
                cmd["cmd_id"], {"cmd_id": cmd["cmd_id"], "ok": True, "at": now, "observed": {"via": "hid-events"}}
            )
            ws.seq += 1
            _push_frame(s, ws.seq, 1280, 800, same_img, ts=now + 0.01)

        ws = _FakeMacWS(holder, on_command=on_cmd)
        s = _make_mac_session(ws)
        holder[0] = s
        _push_frame(s, 1, 1280, 800, same_img)
        orig_emit = s.emit

        async def emit_hires(event_type, **data):
            await orig_emit(event_type, **data)
            if event_type == "frame.request":
                ws.seq += 1
                _push_frame(s, ws.seq, 2048, 1280, hires_img)

        s.emit = emit_hires

        # Case A (P1-13): click 500 500 at 1280x800 -> inspect (2048x1280) -> click 500 500 blocked
        ad_a = _ScriptedAdapter(["click 500 500", "inspect", "click 500 500", "done ok"])
        agent_a = s.live = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=ad_a,
            max_steps=6,
            heartbeat_s=0.06,
            db_path=":memory:",
        )
        await agent_a.start()
        try:
            await agent_a._run_utterance(bytes(640))
            assert [c["line"] for c in ws.commands] == ["click 640 400"]
            assert "norm:click:500,500" in agent_a._unknown_norm_keys
        finally:
            await agent_a.close()

        # Case B (P1-14 resume): checkpoint pause -> 继续 preserves _unknown_lines
        ws.commands.clear()
        ws.answers.clear()
        ws.seq += 1
        _push_frame(s, ws.seq, 1280, 800, same_img)
        ad_b = _ScriptedAdapter(["key up", "key down", "key left", "key left", "done ok"])
        agent_b = s.live = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=ad_b,
            max_steps=6,
            heartbeat_s=0.06,
            db_path=":memory:",
        )
        await agent_b.start()
        try:
            await agent_b._run_utterance(bytes(640))
            assert agent_b._checkpoint_paused is True
            assert "press left" in agent_b._unknown_lines
            await agent_b._run_utterance(None, "继续", text_input=True)
            assert [c["line"] for c in ws.commands] == ["press up", "press down", "press left"]
        finally:
            await agent_b.close()

        # Case C (P1-14 confirm + P2-16 trace): confirm preserves _unknown_lines; early failure traces ev=step & verbs
        ws.commands.clear()
        ws.answers.clear()
        ad_c = _ScriptedAdapter(["type hello", "click 800 900", "type hello", "done ok"])
        agent_c = s.live = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=ad_c,
            max_steps=6,
            heartbeat_s=0.06,
            db_path=":memory:",
        )
        await agent_c.start()
        try:
            await agent_c._run_utterance(bytes(640))
            assert agent_c._pending_confirm is not None
            assert 'type "hello"' in agent_c._unknown_lines
            await agent_c._run_utterance(None, "允许本次", text_input=True)
            # type "hello" must NOT be replayed after confirming click 800 900
            assert [c["line"] for c in ws.commands].count('type "hello"') == 1
        finally:
            await agent_c.close()

        ws.commands.clear()
        ws.answers.clear()
        fail_confirm_token = True
        capsys.readouterr()
        ad_d = _ScriptedAdapter(["click 800 900", "done ok"])
        agent_d = s.live = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=ad_d,
            max_steps=4,
            heartbeat_s=0.06,
            db_path=":memory:",
        )
        await agent_d.start()
        try:
            await agent_d._run_utterance(bytes(640))
            await agent_d._run_utterance(None, "允许本次", text_input=True)
        finally:
            await agent_d.close()
        err_out = capsys.readouterr().err
        trace_lines = [line for line in err_out.splitlines() if "turn=2 " in line]
        assert any(
            "ev=step" in line and "rcpt=confirm_target_changed" in line and "verbs=click" in line
            for line in trace_lines
        )
        assert any(
            "ev=turn_end" in line and "verbs=click" in line and "err=confirm_target_changed" in line
            for line in trace_lines
        )

    asyncio.run(run())
