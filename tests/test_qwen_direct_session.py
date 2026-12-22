"""Offline integration tests for QwenDirectLiveAgent inside real StarDive Session."""

from __future__ import annotations

import asyncio
import io
import math
import struct
from typing import AsyncIterator

from PIL import Image

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent, dsl_to_stardive_line
from freefall.server.session import HEADER, Session
from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.skydive.dsl import ActionCommand


def _jpeg(w: int = 1280, h: int = 800, color=(240, 240, 240)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def _pcm24k_tone(ms: int = 400, amp: int = 5000) -> bytes:
    n = int(24000 * ms / 1000)
    return struct.pack(f"<{n}h", *[int(amp * math.sin(2 * math.pi * 440 * i / 24000)) for i in range(n)])


class _StubAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:qwen-direct"

    def __init__(self, replies: list[str], delay_s: float = 0.0) -> None:
        super().__init__()
        self._replies = list(replies)
        self._delay_s = delay_s

    async def stream_turn(self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None) -> AsyncIterator[str]:
        txt = self._replies.pop(0) if self._replies else "done ok\n"
        self.last_telemetry = TurnTelemetry(model=self.model, arch=self.arch, audio_mode="pcm_stream", ttft_ms=12.0, raw_text=txt)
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
        import json

        msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
        self.messages.append(msg)
        if msg.get("type") == "computer.commands":
            s = self._session_holder[0]
            if s is not None:
                for item in (msg.get("data") or {}).get("cmds") or []:
                    s.resolve(item["cmd_id"], {"ok": True})


def test_dsl_to_stardive_line_translation():
    assert dsl_to_stardive_line(ActionCommand("click", {"x": 500, "y": 500}), 1280, 800) == "click 640 400"
    assert dsl_to_stardive_line(ActionCommand("double_click", {"x": 250, "y": 500}), 1000, 1000) == "double 250 500"
    assert dsl_to_stardive_line(ActionCommand("key", {"combo": "ArrowRight"}), 1280, 800) == "press right"
    assert dsl_to_stardive_line(ActionCommand("type", {"text": "湖心厅"}), 1280, 800) == 'type "湖心厅"'
    assert dsl_to_stardive_line(ActionCommand("draw_box", {"x": 100, "y": 200, "w": 50, "h": 40, "label": "保存"}), 1000, 1000) == 'box 100 200 50 40 "保存"'


def test_qwen_direct_inside_real_stardive_session_drive_guide_and_takeover():
    async def _run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        cfg = Config(stt="none", live_silence_ms=650)
        s = Session(cfg, ws)
        holder[0] = s
        s.mode = "drive"

        # 1. Drive mode: binary frame + binary 24kHz audio -> click + press right + ink.draw + done
        adapter = _StubAdapter(["click 500 500\nkey ArrowRight\ndraw_box 100 200 100 50 按钮\ndone 完成\n"])
        agent = QwenDirectLiveAgent(s, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter, max_steps=3)
        s.live = agent
        await agent.start()

        s.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
        pcm = _pcm24k_tone(400) + bytes(24000 * 2)  # 400ms tone + 1s silence -> triggers 650ms VAD
        step = 960  # 20ms @ 24kHz
        for i in range(0, len(pcm), step):
            s.media(HEADER.pack(2, 0.2 + i / 48000.0, i // step + 1) + pcm[i : i + step])

        for _ in range(50):
            if agent.stats["commands_dispatched"] >= 2 and agent.stats["draws_emitted"] >= 1:
                break
            await asyncio.sleep(0.02)

        cmd_lines = [c["line"] for m in ws.messages if m.get("type") == "computer.commands" for c in (m.get("data") or {}).get("cmds", [])]
        draw_msgs = [m.get("data") or {} for m in ws.messages if m.get("type") == "ink.draw"]
        assert "click 640 400" in cmd_lines
        assert "press right" in cmd_lines
        assert any(d.get("shape") == "rect" for d in draw_msgs)
        assert any(
            m.get("type") == "live.transcript" and (m.get("data") or {}).get("role") == "agent"
            for m in ws.messages
        )
        await agent.close()

        # 2. Guide mode: MUST block mutating clicks while STILL allowing ink.draw overlays!
        ws2 = _FakeWS(holder)
        s2 = Session(cfg, ws2)
        holder[0] = s2
        s2.mode = "guide"
        adapter2 = _StubAdapter(["click 500 500\ndraw_label 300 400 点这里\ndone 仅标注\n"])
        agent2 = QwenDirectLiveAgent(s2, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter2, max_steps=2)
        s2.live = agent2
        await agent2.start()
        s2.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
        for i in range(0, len(pcm), step):
            s2.media(HEADER.pack(2, 0.2 + i / 48000.0, i // step + 1) + pcm[i : i + step])
        for _ in range(50):
            if agent2.stats["draws_emitted"] >= 1:
                break
            await asyncio.sleep(0.02)
        assert not [m for m in ws2.messages if m.get("type") == "computer.commands"]
        assert any(m.get("type") == "ink.draw" and (m.get("data") or {}).get("shape") == "text" for m in ws2.messages)
        await agent2.close()

        # 3. Takeover NACK aborts mid-stream without posting commands
        ws3 = _FakeWS(holder)
        s3 = Session(cfg, ws3)
        holder[0] = s3
        s3.mode = "drive"
        adapter3 = _StubAdapter(["click 500 500\nclick 600 600\n"], delay_s=0.01)
        agent3 = QwenDirectLiveAgent(s3, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter3, max_steps=2)
        s3.live = agent3
        await agent3.start()
        s3.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
        for i in range(0, len(pcm), step):
            s3.media(HEADER.pack(2, 0.2 + i / 48000.0, i // step + 1) + pcm[i : i + step])
        await asyncio.sleep(0.03)
        await agent3.takeover("escape")
        assert agent3.stats["takeovers"] == 1
        assert not [m for m in ws3.messages if m.get("type") == "computer.commands"]
        await agent3.close()

    asyncio.run(_run())
