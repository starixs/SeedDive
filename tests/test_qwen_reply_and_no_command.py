"""Regression tests for Mac Qwen Live `no_command` recovery and zero-action prose outcomes."""

from __future__ import annotations

import asyncio
import json
from io import BytesIO
from typing import Any

import pytest
from PIL import Image

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import Session
from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter
from freefall.types import Frame


def _jpeg(w: int = 1280, h: int = 800, color=(235, 238, 242)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def _frame(seq: int = 1, t: float = 10.0, w: int = 1280, h: int = 800) -> Frame:
    return Frame(
        seq=seq,
        t=t,
        jpeg=_jpeg(w, h),
        width=w,
        height=h,
        meta={"display": 1, "scale": 1, "meta_received": True},
    )


class _ScriptedAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:scripted"

    def __init__(self, turns: list[tuple[str, str]]) -> None:
        super().__init__()
        self._turns = list(turns)
        self.calls: list[str] = []

    async def stream_turn(
        self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None, **_extra
    ):
        self.calls.append(user_text)
        text, transcript = self._turns.pop(0) if self._turns else ("", "")
        self.last_telemetry = TurnTelemetry(
            model=self.model,
            arch=self.arch,
            audio_mode="pcm_stream" if audio_pcm else "text",
            raw_text=text,
            transcript=transcript,
        )
        if text:
            yield text


class _OfflineRealtimeAdapter(_ScriptedAdapter, QwenRealtimeAdapter):
    """Offline QwenRealtimeAdapter double verifying goal & pinned-audio retirement without network I/O."""

    def __init__(self, turns: list[tuple[str, str]]) -> None:
        QwenRealtimeAdapter.__init__(self, api_key="test-key", model="test-model")
        self._turns = list(turns)
        self.calls: list[str] = []
        self._ws = None
        self.retire_calls = 0

    async def open(self, system_prompt: str = "") -> None:
        return None

    async def close(self, *, abort: bool = False) -> None:
        return None

    async def retire_socket(self, *, abort: bool = False, preserve_goal: bool = False) -> None:
        if not preserve_goal:
            self.retire_active_goal()

    def retire_active_goal(self) -> None:
        self.retire_calls += 1
        super().retire_active_goal()


class _RecordingWS:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.session: Session | None = None

    async def send(self, raw) -> None:
        msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
        self.messages.append(msg)
        if msg.get("type") == "computer.commands" and self.session is not None:
            for item in (msg.get("data") or {}).get("cmds") or []:
                now = self.session.clock.now()
                self.session.resolve(item["cmd_id"], {"ok": True, "at": now})
                prev = self.session.ring.newest()
                seq = self.session.ring.seq + 1
                self.session.ring.push(
                    Frame(
                        seq=seq,
                        t=max(now, prev.t if prev is not None else 0.0) + 0.05,
                        jpeg=_jpeg(color=((seq * 37) % 255, 130, 190)),
                        width=1280,
                        height=800,
                        meta={"display": 1, "scale": 1, "meta_received": True},
                    )
                )

    def agent_replies(self) -> list[str]:
        out: list[str] = []
        for m in self.messages:
            t = m.get("type")
            d = m.get("data") or {}
            if t == "say":
                out.append(str(d.get("text", "")))
            elif t == "live.transcript" and d.get("role") == "agent":
                out.append(str(d.get("text", "")))
        return out

    def task_updates(self) -> list[dict[str, Any]]:
        return [m["data"] for m in self.messages if m.get("type") == "task.updated"]


def _new_session(monkeypatch: pytest.MonkeyPatch, ws: _RecordingWS, *, mode: str = "drive") -> Session:
    import brain_host

    brain_host.as_brain_host(monkeypatch, "macos")
    s = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
    ws.session = s
    s.owner = True
    s.platform = "macos"
    s.mode = mode
    s.modes = ["background", "drive"]
    s.consent = True
    s.ring.push(_frame(seq=1, t=s.clock.now()))
    return s


def test_macos_mid_task_and_local_transcript_step0_no_command_retry_and_recover(monkeypatch, capsys):
    """On macOS, both mid-task (`index > 0`) and step-0 turns with local transcript/text retry once on `no_command`."""

    async def run():
        # 1. macOS mid-task (`index > 0`) unparseable DSL retries once and recovers.
        ws_mid = _RecordingWS()
        s_mid = _new_session(monkeypatch, ws_mid, mode="drive")
        adapter_mid = _ScriptedAdapter(
            [
                ("click 430 420\n", ""),
                ("```click 1200 500```\n", ""),
                ("click 500 500\n", ""),
                ("done 已点击黄金矿工\n", ""),
            ]
        )
        agent_mid = s_mid.live = QwenDirectLiveAgent(s_mid, adapter=adapter_mid, max_steps=6)
        try:
            await agent_mid._run_utterance(bytes(640))
            assert len(adapter_mid.calls) == 4
            assert "未输出有效操作" in adapter_mid.calls[2]
            assert agent_mid.stats["commands_dispatched"] == 2
            assert "已点击黄金矿工" in ws_mid.agent_replies()
        finally:
            await agent_mid.close()

        # 2. macOS step-0 turn with local_transcript retries once and recovers.
        ws_loc = _RecordingWS()
        s_loc = _new_session(monkeypatch, ws_loc, mode="drive")
        adapter_loc = _ScriptedAdapter(
            [
                ("```click 1200 500```\n", ""),
                ("click 430 420\n", ""),
                ("done 已打开页面\n", ""),
            ]
        )
        agent_loc = s_loc.live = QwenDirectLiveAgent(s_loc, adapter=adapter_loc, max_steps=4)
        try:
            await agent_loc._run_utterance(bytes(640), local_transcript="打开黄金矿工")
            assert len(adapter_loc.calls) == 3
            assert "未输出有效操作" in adapter_loc.calls[1]
            assert agent_loc.stats["commands_dispatched"] == 1
            assert "已打开页面" in ws_loc.agent_replies()
        finally:
            await agent_loc.close()

    asyncio.run(run())
    err = capsys.readouterr().err
    assert "ev=turn_end" in err and "outcome=done" in err


def test_macos_persistent_no_command_emits_fallback_reply(monkeypatch, capsys):
    """If both initial step and its retry produce no valid command, user sees clear feedback instead of silent Listening."""

    async def run():
        ws = _RecordingWS()
        s = _new_session(monkeypatch, ws, mode="drive")
        adapter = _ScriptedAdapter(
            [
                ("click 9999 9999\n", ""),
                ("```json\n{}\n```\n", ""),
            ]
        )
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, max_steps=4)
        try:
            await agent._run_utterance(None, "打开黄金矿工", text_input=True)
            assert len(adapter.calls) == 2
            assert "未输出有效操作" in adapter.calls[1]
            assert any("未能识别有效操作" in text for text in ws.agent_replies())
            assert not [t for t in ws.task_updates() if t.get("state") == "done"]
        finally:
            await agent.close()

    asyncio.run(run())
    err = capsys.readouterr().err
    assert "ev=turn_end" in err and "outcome=incomplete" in err


def test_silent_ambient_audio_and_screen_wake_stay_quiet(monkeypatch):
    """Empty audio responses and screen_wake turns must NOT retry or spam fallback replies."""

    async def run():
        # 1. Silent ambient audio returning empty output stays quiet.
        ws_amb = _RecordingWS()
        s_amb = _new_session(monkeypatch, ws_amb, mode="drive")
        a_amb = s_amb.live = QwenDirectLiveAgent(s_amb, adapter=_ScriptedAdapter([("", "")]), max_steps=4)
        try:
            await a_amb._run_utterance(bytes(640))
            assert len(a_amb.adapter.calls) == 1
            assert ws_amb.agent_replies() == []
            assert ws_amb.task_updates() == []
        finally:
            await a_amb.close()

        # 2. screen_wake (no audio, no text_input) stays quiet even if model emits a comment line.
        ws_wake = _RecordingWS()
        s_wake = _new_session(monkeypatch, ws_wake, mode="drive")
        a_wake = s_wake.live = QwenDirectLiveAgent(s_wake, adapter=_ScriptedAdapter([("# idle\n", "")]), max_steps=4)
        try:
            await a_wake._run_utterance(None)
            assert len(a_wake.adapter.calls) == 1
            assert ws_wake.agent_replies() == []
            assert ws_wake.task_updates() == []
        finally:
            await a_wake.close()

    asyncio.run(run())


def test_typed_step0_empty_output_retries_and_recovers(monkeypatch):
    """Explicit typed input returning empty output at step 0 retries once and recovers."""

    async def run():
        ws = _RecordingWS()
        s = _new_session(monkeypatch, ws, mode="drive")
        adapter = _ScriptedAdapter(
            [
                ("", ""),
                ("click 430 420\n", ""),
                ("done 已点击黄金矿工\n", ""),
            ]
        )
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, max_steps=4)
        try:
            await agent._run_utterance(None, "打开黄金矿工", text_input=True)
            assert len(adapter.calls) == 3
            assert "未输出有效操作" in adapter.calls[1]
            assert agent.stats["commands_dispatched"] == 1
            done_tasks = [t for t in ws.task_updates() if t.get("state") == "done"]
            assert len(done_tasks) == 1
            assert done_tasks[0].get("title") == "打开黄金矿工"
        finally:
            await agent.close()

    asyncio.run(run())


def test_zero_action_plain_reply_skips_fake_done_and_retires_active_goal_and_audio_pin(monkeypatch, capsys):
    """Plain prose fallback with 0 actions in drive mode shows reply, skips fake `done` history, and retires active goals."""

    async def run():
        # 1. Typed drive turn: reply visible, no fake `done` task, primary_goal closed, next turn clean.
        ws = _RecordingWS()
        s = _new_session(monkeypatch, ws, mode="drive")
        adapter = _OfflineRealtimeAdapter(
            [
                ("当前是 4399 游戏列表，我无法替你实时操作并玩通关小游戏。", ""),
                ("click 500 500\n", ""),
                ("done 已打开设置\n", ""),
            ]
        )
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, max_steps=4)
        agent.duplex = None
        try:
            await agent._run_utterance(None, "去玩黄金矿工，并且把它通关。", text_input=True)
            assert ws.agent_replies() == ["当前是 4399 游戏列表，我无法替你实时操作并玩通关小游戏。"]
            assert not [t for t in ws.task_updates() if t.get("state") == "done"]
            assert agent.context.active_primary_goal_text == ""
            assert adapter._active_voice_goal == ""
            assert adapter.retire_calls == 1

            # Next turn runs cleanly under its own goal without inheriting the refused turn's goal.
            await agent._run_utterance(None, "帮我打开设置", text_input=True)
            done_tasks = [t for t in ws.task_updates() if t.get("state") == "done"]
            assert len(done_tasks) == 1
            assert done_tasks[0].get("title") == "帮我打开设置"
            assert "黄金矿工" not in adapter.calls[1]
        finally:
            await agent.close()

        # 2. Pure-audio voice turn: also retires pinned audio item `aud_1` on 0-action plain prose.
        ws_v = _RecordingWS()
        s_v = _new_session(monkeypatch, ws_v, mode="drive")
        adapter_v = _OfflineRealtimeAdapter([("这个网页小游戏需要实时手动操作。", "")])
        agent_v = s_v.live = QwenDirectLiveAgent(s_v, adapter=adapter_v, max_steps=4)
        agent_v.duplex = None
        try:
            adapter_v._pinned_audio_item_id = "aud_1"
            await agent_v._run_utterance(bytes(640))
            assert ws_v.agent_replies() == ["这个网页小游戏需要实时手动操作。"]
            assert adapter_v.retire_calls == 1
            assert adapter_v._pinned_audio_item_id is None
        finally:
            await agent_v.close()

    asyncio.run(run())
    err = capsys.readouterr().err
    assert "ev=turn_end" in err and "outcome=incomplete" in err


def test_readonly_and_post_action_plain_reply_still_completes_as_done(monkeypatch):
    """Read-only plain prose and post-action summary prose still mark the task done."""

    async def run():
        # 1. Read-only typed plain prose -> done + recorded
        ws_ro = _RecordingWS()
        s_ro = _new_session(monkeypatch, ws_ro, mode="drive")
        a_ro = s_ro.live = QwenDirectLiveAgent(
            s_ro,
            adapter=_ScriptedAdapter([("这段英文的意思是系统已就绪。", "")]),
        )
        try:
            await a_ro._run_utterance(None, "帮我翻译一下这段英文", text_input=True)
            assert ws_ro.agent_replies() == ["这段英文的意思是系统已就绪。"]
            assert [t for t in ws_ro.task_updates() if t.get("state") == "done"]
        finally:
            await a_ro.close()

        # 2. Drive turn that actually executed an action and finishes with plain prose -> done + recorded
        ws_act = _RecordingWS()
        s_act = _new_session(monkeypatch, ws_act, mode="drive")
        a_act = s_act.live = QwenDirectLiveAgent(
            s_act,
            adapter=_ScriptedAdapter(
                [
                    ("click 430 420\n", ""),
                    ("已经为你点击进入了黄金矿工页面。", ""),
                ]
            ),
        )
        try:
            await a_act._run_utterance(None, "打开黄金矿工", text_input=True)
            assert a_act.stats["commands_dispatched"] == 1
            assert ws_act.agent_replies() == ["已经为你点击进入了黄金矿工页面。"]
            assert [t for t in ws_act.task_updates() if t.get("state") == "done"]
        finally:
            await a_act.close()

    asyncio.run(run())
