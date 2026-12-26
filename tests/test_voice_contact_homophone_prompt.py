"""Tests for spoken Chinese contact/person homophone fuzzy lookup prompt rules."""

from __future__ import annotations

import asyncio
import io
import json
from typing import AsyncIterator

from PIL import Image
import brain_host

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER, Session
from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.skydive.context import DEFAULT_SYSTEM_PROMPT


def _jpeg(w: int = 1280, h: int = 800, color: tuple[int, int, int] = (240, 240, 240)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


class _StubAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:qwen-direct"

    def __init__(self, replies: list[str]) -> None:
        super().__init__()
        self._replies = list(replies)

    async def stream_turn(
        self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None
    ) -> AsyncIterator[str]:
        txt = self._replies.pop(0) if self._replies else "done ok\n"
        self.last_telemetry = TurnTelemetry(
            model=self.model, arch=self.arch, audio_mode="pcm_stream", ttft_ms=10.0, raw_text=txt
        )
        yield txt


class _FakeWS:
    def __init__(self, holder: list[Session | None]) -> None:
        self.messages: list[dict] = []
        self._holder = holder

    async def send(self, raw) -> None:
        msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
        self.messages.append(msg)
        if msg.get("type") == "computer.commands":
            session = self._holder[0]
            if session is not None:
                for item in (msg.get("data") or {}).get("cmds") or []:
                    session.resolve(item["cmd_id"], {"ok": True})
                    seq = session.ring.seq + 1
                    image = _jpeg(color=((seq * 40) % 250, 120, 200))
                    asyncio.get_running_loop().call_soon(session.media, HEADER.pack(1, float(seq), seq) + image)


def test_default_system_prompt_includes_voice_homophone_pinyin_lookup_rules():
    prompt = DEFAULT_SYSTEM_PROMPT
    lower = prompt.lower()

    # Core voice ASR homophone awareness & matching criteria
    assert "[Active voice goal]" in prompt
    assert "voice ASR" in prompt
    assert "homophone" in lower
    assert "pronunciation" in lower
    assert "王洪波" in prompt

    # Pinyin-first search strategy & safe fallbacks
    assert "full pinyin" in lower
    assert "without spaces" in lower
    assert "z/zh" in lower and "n/ng" in lower
    assert "[Active text goal]" in prompt
    assert "message body" in lower

    # Candidate filtering (contacts only) & 1-vs-many + near-homophone policy
    assert "group chats" in lower
    assert "1 same-pinyin" in lower
    assert "2 or more" in lower
    assert "near-homophone" in lower
    assert "ask" in lower

    # Preserve 1..8 sequential numbering ending on rule 8 so open APP_NAME appends rule 9 cleanly
    for idx in range(1, 9):
        assert f"\n{idx}. " in prompt
    assert "\n9. " not in prompt
    assert prompt.rstrip().endswith("End with `done`.")


def test_qwen_direct_prompt_and_pinyin_search_disambiguation_flow(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        # Case 1: single homophone match after pinyin search -> select & done
        holder1: list[Session | None] = [None]
        ws1 = _FakeWS(holder1)
        session1 = Session(Config(stt="none", live_silence_ms=650), ws1)
        holder1[0] = session1
        session1.local = False
        session1.platform = "macos"
        session1.mode = "drive"
        session1.modes.add("drive")
        session1.consent = True
        session1.capture_mode = "screen"
        session1.media(HEADER.pack(1, 1.0, 1) + _jpeg(color=(240, 240, 240)))

        adapter1 = _StubAdapter(
            [
                "type hongbo\n",
                "click 300 400\n",
                "done 已打开洪波的聊天窗口\n",
            ]
        )
        agent1 = QwenDirectLiveAgent(
            session1,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter1,
            db_path=":memory:",
        )
        try:
            # Ensure open-mode rule 9 appends cleanly right after rule 8 with no duplicate numbering.
            assert "\n8. " in agent1.context.system_prompt
            assert agent1.context.system_prompt.count("\n9. ") == 1
            assert "full pinyin" in agent1.context.system_prompt.lower()

            await agent1._run_utterance(b"\x01\x00" * 1600, user_note="")
            dispatched1 = [
                cmd["line"]
                for m in ws1.messages
                if m.get("type") == "computer.commands"
                for cmd in (m.get("data") or {}).get("cmds") or []
            ]
            assert dispatched1[0] == 'type "hongbo"'
            assert any(line.startswith("click ") for line in dispatched1)
            assert any(
                m.get("type") == "live.transcript"
                and (m.get("data") or {}).get("role") == "agent"
                and "洪波" in str((m.get("data") or {}).get("text", ""))
                for m in ws1.messages
            )
        finally:
            await agent1.close()

        # Case 2: multiple homophone candidates -> ask user to confirm without guessing
        holder2: list[Session | None] = [None]
        ws2 = _FakeWS(holder2)
        session2 = Session(Config(stt="none", live_silence_ms=650), ws2)
        holder2[0] = session2
        session2.mode = "drive"
        session2.modes.add("drive")
        session2.consent = True
        session2.capture_mode = "screen"
        session2.media(HEADER.pack(1, 1.0, 1) + _jpeg(color=(240, 240, 240)))

        adapter2 = _StubAdapter(
            [
                "type hongbo\n",
                "ask 找到两位同音联系人：王洪波（研发）、李宏博（产品），请问您要找哪一位？\n",
            ]
        )
        agent2 = QwenDirectLiveAgent(
            session2,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter2,
            db_path=":memory:",
        )
        try:
            await agent2._run_utterance(b"\x01\x00" * 1600, user_note="")
            dispatched2 = [
                cmd["line"]
                for m in ws2.messages
                if m.get("type") == "computer.commands"
                for cmd in (m.get("data") or {}).get("cmds") or []
            ]
            assert dispatched2 == ['type "hongbo"']
            assert any(
                m.get("type") == "live.transcript"
                and (m.get("data") or {}).get("role") == "agent"
                and "王洪波" in str((m.get("data") or {}).get("text", ""))
                and "李宏博" in str((m.get("data") or {}).get("text", ""))
                for m in ws2.messages
            )
        finally:
            await agent2.close()

    asyncio.run(run())
