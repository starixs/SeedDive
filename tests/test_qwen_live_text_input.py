"""Tests for routing typed commands (`input.text.append`) through QwenDirectLiveAgent."""

from __future__ import annotations

import asyncio
import io
import json
from typing import AsyncIterator

import httpx
import pytest
from PIL import Image

from freefall import raixis_auth as auth
from freefall.config import RAIXIS_SEED, RAIXIS_SKYDIVE, Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER, Session
from freefall.skydive.adapters import qwen_realtime as wire
from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry


def _jpeg(w: int = 1280, h: int = 800, color=(235, 235, 235)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


class _StubAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:qwen-direct"

    def __init__(self, replies: list[str], delay_s: float = 0.0) -> None:
        super().__init__()
        self._replies = list(replies)
        self._delay_s = delay_s
        self.turn_texts: list[str] = []
        self.audio_pcms: list[bytes | None] = []
        self.opens = 0
        self.closes = 0
        self.is_open = False

    async def open(self, system_prompt: str) -> None:
        self.opens += 1
        self.is_open = True

    async def close(self, *, abort: bool = False) -> None:
        self.closes += 1
        self.is_open = False

    async def stream_turn(
        self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None
    ) -> AsyncIterator[str]:
        if not self.is_open:
            await self.open(context.system_prompt)
        self.turn_texts.append(user_text or context.latest_turn_text())
        self.audio_pcms.append(audio_pcm)
        txt = self._replies.pop(0) if self._replies else "done ok\n"
        self.last_telemetry = TurnTelemetry(
            model=self.model, arch=self.arch, audio_mode="text", ttft_ms=8.0, raw_text=txt
        )
        for ch in txt:
            if cancel_event is not None and cancel_event.is_set():
                self.last_telemetry.cancelled = True
                return
            if self._delay_s:
                await asyncio.sleep(self._delay_s)
            yield ch


class _FakeWS:
    def __init__(self, session_holder: list[Session | None]) -> None:
        self.messages: list[dict] = []
        self._session_holder = session_holder

    async def send(self, raw) -> None:
        msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
        self.messages.append(msg)
        if msg.get("type") == "computer.commands":
            s = self._session_holder[0]
            if s is not None:
                for item in (msg.get("data") or {}).get("cmds") or []:
                    s.resolve(item["cmd_id"], {"ok": True})
                    seq = s.ring.seq + 1
                    image = _jpeg(color=((seq * 29) % 255, 30, 30))
                    asyncio.get_running_loop().call_soon(s.media, HEADER.pack(1, float(seq), seq) + image)


def _make_session(monkeypatch, *, mode: str = "drive") -> tuple[Session, _FakeWS]:
    monkeypatch.setattr(auth, "is_official_build", lambda: False)
    holder: list[Session | None] = [None]
    ws = _FakeWS(holder)
    cfg = Config(stt="none", provider="fake:scripted", decider="local")
    s = Session(cfg, ws)
    holder[0] = s
    s.owner = True
    s.mode = mode
    s.modes.update({"dry-run", "guide", "drive"})
    s.consent = True
    s.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
    return s, ws


async def _send(s: Session, kind: str, **data) -> None:
    await s.receive(json.dumps({"type": kind, "data": data}))


def test_typed_command_uses_active_qwen_live_and_shares_context(monkeypatch):
    async def _run():
        s, ws = _make_session(monkeypatch)
        adapter = _StubAdapter(["done 语音已核对\n", "click 500 500\n", "done 已点击中间按钮\n"])
        agent = QwenDirectLiveAgent(s, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter, max_steps=3)
        s.live = agent
        await agent.start()

        async def _forbid_legacy(*args, **kwargs):
            raise AssertionError("legacy Session.start must not run for active QwenDirectLiveAgent")

        monkeypatch.setattr(s, "start", _forbid_legacy)

        try:
            # First run a voice turn so context already has step 1
            await agent._run_utterance(bytes(960))
            assert agent.context.step_count == 1

            # Now send a typed command over the normal client protocol
            await _send(s, "input.text.append", text="点击中间的按钮")

            for _ in range(80):
                says = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
                if says:
                    break
                await asyncio.sleep(0.02)

            cmds = [
                c["line"]
                for m in ws.messages
                if m.get("type") == "computer.commands"
                for c in (m.get("data") or {}).get("cmds", [])
            ]
            says = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
            assert cmds == ["click 640 400"]
            assert says == ["已点击中间按钮"]
            # Typed command ran with audio_pcm=None and shared the same ContextManager
            assert adapter.audio_pcms[1] is None
            assert "点击中间的按钮" in adapter.turn_texts[1]
            assert agent.context.step_count == 3
        finally:
            await agent.close()

    asyncio.run(_run())


def test_paused_typed_command_runs_qwen_live_without_mic_and_closes_socket(monkeypatch):
    async def _run():
        s, ws = _make_session(monkeypatch)
        adapter = _StubAdapter(["click 250 500\n", "done 第一轮完成\n", "done 第二轮记住上下文\n"])
        created: list[QwenDirectLiveAgent] = []

        orig_init = QwenDirectLiveAgent.__init__

        def _patched_init(self, session, spec="qwen-direct:qwen3.8-omni-flash-realtime", **kw):
            kw.setdefault("adapter", adapter)
            orig_init(self, session, spec, **kw)
            created.append(self)

        monkeypatch.setattr(QwenDirectLiveAgent, "__init__", _patched_init)

        async def _forbid_legacy(*args, **kwargs):
            raise AssertionError("legacy Session.start must not run when live_provider is qwen-direct")

        monkeypatch.setattr(s, "start", _forbid_legacy)

        # Paused: s.live is None
        assert s.live is None
        await _send(s, "input.text.append", text="点左侧按钮", live_provider="qwen-direct:qwen3.8-omni-flash-realtime")
        assert s.job is not None
        await s.job

        # Never flipped client live.state to on=True, never left WebSocket open while paused
        assert not [m for m in ws.messages if m.get("type") == "live.state" and m["data"].get("on")]
        assert s.live is None
        assert adapter.is_open is False
        assert adapter.closes == 1
        cmds = [
            c["line"]
            for m in ws.messages
            if m.get("type") == "computer.commands"
            for c in (m.get("data") or {}).get("cmds", [])
        ]
        says = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
        assert cmds == ["click 320 400"]
        assert says == ["第一轮完成"]

        # Second paused typed turn reuses context memory and again closes socket immediately after
        await _send(
            s, "input.text.append", text="接着确认一下", live_provider="qwen-direct:qwen3.8-omni-flash-realtime"
        )
        assert s.job is not None
        await s.job
        assert len(created) == 1
        assert created[0].context.step_count == 3
        assert adapter.is_open is False
        assert adapter.closes == 2
        assert [m["data"]["text"] for m in ws.messages if m.get("type") == "say"] == ["第一轮完成", "第二轮记住上下文"]

        await s.close()

    asyncio.run(_run())


def test_paused_typed_command_readonly_and_stop_cancellation(monkeypatch):
    async def _run():
        s, ws = _make_session(monkeypatch)
        adapter = _StubAdapter(["click 500 500\ndone 屏幕上显示的是设置页\n"])
        orig_init = QwenDirectLiveAgent.__init__

        def _patched_init(self, session, spec="qwen-direct:qwen3.8-omni-flash-realtime", **kw):
            kw.setdefault("adapter", adapter)
            orig_init(self, session, spec, **kw)

        monkeypatch.setattr(QwenDirectLiveAgent, "__init__", _patched_init)

        # Readonly typed question must block mutating click immediately
        await _send(
            s, "input.text.append", text="屏幕上有什么？", live_provider="qwen-direct:qwen3.8-omni-flash-realtime"
        )
        assert s.job is not None
        await s.job
        assert not [m for m in ws.messages if m.get("type") == "computer.commands"]
        says = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
        assert any("未执行键鼠操作" in text for text in says)
        assert adapter.is_open is False

        # Mid-turn stop cancels promptly and closes socket
        slow_adapter = _StubAdapter(["click 500 500\nclick 600 600\n"], delay_s=0.05)

        def _patched_slow(self, session, spec="qwen-direct:qwen3.8-omni-flash-realtime", **kw):
            kw.setdefault("adapter", slow_adapter)
            orig_init(self, session, spec, **kw)

        monkeypatch.setattr(QwenDirectLiveAgent, "__init__", _patched_slow)
        await s.close()

        s2, ws2 = _make_session(monkeypatch)
        await _send(
            s2, "input.text.append", text="连续点击两次", live_provider="qwen-direct:qwen3.8-omni-flash-realtime"
        )
        await asyncio.sleep(0.03)
        await s2.stop()
        assert slow_adapter.is_open is False
        assert not [m for m in ws2.messages if m.get("type") == "computer.commands"]
        labels = [m["data"]["label"] for m in ws2.messages if m.get("type") == "computer.label.updated"]
        assert labels == ["Working", "Paused"]
        await s2.close()

    asyncio.run(_run())


def test_typed_command_exceptions_and_official_boundary(monkeypatch):
    async def _run():
        # 1. replay=True still goes to Session.start even if QwenDirectLiveAgent is live
        s, ws = _make_session(monkeypatch)
        adapter = _StubAdapter(["done should not run\n"])
        agent = QwenDirectLiveAgent(s, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter)
        s.live = agent
        await agent.start()
        started: list[tuple[str, bool]] = []

        async def _record_start(text, **kw):
            started.append((text, kw.get("user", False)))

        monkeypatch.setattr(s, "start", _record_start)
        try:
            await _send(s, "input.text.append", text="重放任务", replay=True)
            assert started == [("重放任务", False)]
            assert adapter.turn_texts == []
        finally:
            await agent.close()

        # 2. Official build rejects BYOK qwen-direct live_provider on input.text.append
        s2, ws2 = _make_session(monkeypatch)
        monkeypatch.setattr(auth, "is_official_build", lambda: True)
        with pytest.raises(ValueError):
            await _send(s2, "input.text.append", text="点按钮", live_provider="qwen-direct:qwen3.8-omni-flash-realtime")
        await s2.close()

        # 3. Hosted official Raixis Qwen Live opens hosted WS with auth header, runs text turn, then closes WS
        s3, ws3 = _make_session(monkeypatch)
        monkeypatch.setattr(auth, "is_official_build", lambda: True)
        monkeypatch.setattr(auth, "api_base", lambda *a: "https://gateway.invalid")
        monkeypatch.setattr(auth, "get_access_token", lambda **kw: "test-bearer")
        s3.cfg.provider = RAIXIS_SEED

        def account(request):
            return httpx.Response(200, json={"realtime_models": ["qwen3.8-omni-flash-realtime"]})

        sockets = []

        class _Socket:
            def __init__(self):
                self.events = [
                    {"type": "session.created"},
                    {"type": "session.updated"},
                    {"type": "response.text.delta", "delta": "done 锐识文本已完成\n"},
                    {"type": "response.done", "response": {"status": "completed"}},
                ]
                self.sent = []
                self.closed = False

            async def recv(self):
                return json.dumps(self.events.pop(0))

            async def send(self, raw):
                self.sent.append(json.loads(raw))

            async def close(self):
                self.closed = True

        async def fake_hosted_connect(url, **kw):
            sock = _Socket()
            sockets.append((url, kw["additional_headers"], sock))
            return sock

        monkeypatch.setattr(auth, "_http_client", lambda *a, **kw: httpx.Client(transport=httpx.MockTransport(account)))
        monkeypatch.setattr(wire, "hosted_connect", fake_hosted_connect, raising=False)

        await _send(s3, "input.text.append", text="检查界面", live_provider=RAIXIS_SKYDIVE)
        assert s3.job is not None
        await s3.job

        assert len(sockets) == 1
        assert sockets[0][2].closed is True
        assert any(
            ev.get("type") == "conversation.item.create" and "检查界面" in str(ev.get("item", {}).get("content", ""))
            for ev in sockets[0][2].sent
        )
        assert [m["data"]["text"] for m in ws3.messages if m.get("type") == "say"] == ["锐识文本已完成"]
        await s3.close()

    asyncio.run(_run())


def test_submit_text_advances_interrupt_seq_and_clears_stale_barge_in(monkeypatch):
    async def _run():
        s, ws = _make_session(monkeypatch)
        adapter = _StubAdapter(["done 文字指令完成\n", "done 语音指令完成\n"])
        agent = QwenDirectLiveAgent(
            s, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter, speak=False, stream_audio_live=False
        )
        s.live = agent
        await agent.start()
        try:
            # Simulate a voice barge-in queued right before a typed instruction arrives.
            agent._interrupt_for_voice(stop=False)
            seq_after_voice = agent._interrupt_seq
            agent.submit_text("帮我总结一下")
            assert agent._interrupt_seq > seq_after_voice
            for _ in range(80):
                if len(adapter.turn_texts) >= 1:
                    break
                await asyncio.sleep(0.02)
            assert len(adapter.turn_texts) == 1

            # A subsequent normal voice utterance must not inherit the stale barge-in note.
            agent._queue.put_nowait(("utterance", (b"\x01\x02" * 160, False, None, None, None, None, "你好")))
            for _ in range(80):
                if len(adapter.turn_texts) >= 2:
                    break
                await asyncio.sleep(0.02)
            assert len(adapter.turn_texts) == 2
            assert "[VOICE BARGE-IN:" not in adapter.turn_texts[1]
        finally:
            await agent.stop_stream()
            await s.close()

    asyncio.run(_run())


def test_windows_hosted_qwen_text_click_survives_ambient_pixel_change(monkeypatch):
    from unittest.mock import Mock
    import brain_host
    from freefall.server import windows_click

    brain_host.as_brain_host(monkeypatch, "windows")

    async def _run():
        monkeypatch.setattr(auth, "is_official_build", lambda: False)
        monkeypatch.setattr(windows_click, "foreground", lambda point=None: (100, 200, 0, 0, 1280, 800))

        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        cfg = Config(stt="none", provider=RAIXIS_SEED, decider="local")
        s = Session(cfg, ws)
        holder[0] = s
        s.owner = True
        s.desktop = Mock()
        s.platform = "windows"
        s.mode = "drive"
        s.capture_mode = "screen"
        s.modes.update({"dry-run", "guide", "drive"})
        s.consent = True
        s.displays[1] = {"origin": [0, 0], "width_pt": 1280, "height_pt": 800}

        def push_frame(seq: int, color: tuple[int, int, int], corner_dot: tuple[int, int, int] | None = None) -> None:
            im = Image.new("RGB", (1280, 800), color)
            if corner_dot is not None:
                for x in range(1240, 1275):
                    for y in range(760, 795):
                        im.putpixel((x, y), corner_dot)
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=85)
            s.media(HEADER.pack(1, float(seq), seq) + buf.getvalue())

        async def push_meta(seq: int) -> None:
            await _send(
                s,
                "media.frame.meta",
                seq=seq,
                display=1,
                scale=1.0,
                region=[0, 0, 1280, 800],
                mapping_floor=1,
                captured=float(seq),
            )

        class _PixelDriftAdapter(_StubAdapter):
            async def open(self, system_prompt: str) -> None:
                await super().open(system_prompt)
                # Fresh frame arrives after _qwen_text_agent is created (like runner.rs during WS dial).
                push_frame(2, (235, 235, 235))
                await push_meta(2)

            async def stream_turn(
                self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None
            ) -> AsyncIterator[str]:
                if len(self.turn_texts) == 0:
                    # Ambient taskbar/clock pixel change far from click point (640, 400) before click dispatches.
                    push_frame(3, (235, 235, 235), corner_dot=(10, 10, 10))
                    await push_meta(3)
                async for ch in super().stream_turn(
                    context=context,
                    frame=frame,
                    user_text=user_text,
                    audio_pcm=audio_pcm,
                    audio_wav=audio_wav,
                    cancel_event=cancel_event,
                ):
                    yield ch

        adapter = _PixelDriftAdapter(["click 500 500\n", "done 已点击目标按钮\n"])
        orig_init = QwenDirectLiveAgent.__init__

        def _patched_init(self, session, spec=RAIXIS_SKYDIVE, **kw):
            orig_init(self, session, spec, **kw)
            self.adapter = adapter

        monkeypatch.setattr(QwenDirectLiveAgent, "__init__", _patched_init)

        # Initial frame before text input arrives.
        push_frame(1, (235, 235, 235))
        await push_meta(1)
        assert s.live is None
        assert s.click_history is None

        await _send(s, "input.text.append", text="点击中间按钮", live_provider=RAIXIS_SKYDIVE)
        assert s.job is not None
        await s.job

        cmds = [
            c["line"]
            for m in ws.messages
            if m.get("type") == "computer.commands"
            for c in (m.get("data") or {}).get("cmds", [])
        ]
        says = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
        assert cmds == ["click 640 400"]
        assert says == ["已点击目标按钮"]
        assert s.click_history is not None
        await s.close()

    asyncio.run(_run())
