"""Behavior tests for structured failure memory and 16px anti-loop protection."""

from __future__ import annotations

import asyncio
import json

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER, Session
from freefall.skydive.dsl import ActionCommand
from freefall.skydive.progress import TaskProgress
from test_qwen_direct_session import _StubAdapter, _jpeg
from test_qwen_live_control import Client


def test_task_progress_16px_pixel_boundary_and_screen_change_reset():
    """Clicks <=16px apart on an unchanged frame trigger inspect on hit 2 and block hit 3; 17px or changed screen allowed."""
    progress = TaskProgress()
    frame_a = _jpeg(1000, 1000, (120, 120, 120))
    frame_b = _jpeg(1000, 1000, (20, 220, 40))

    c1 = ActionCommand("click", {"x": 500, "y": 500}, raw="click 500 500")
    c2_inside = ActionCommand("click", {"x": 516, "y": 500}, raw="click 516 500")  # exactly 16px
    c3_dbl = ActionCommand("double_click", {"x": 500, "y": 515}, raw="double_click 500 515")  # 15px
    c_outside = ActionCommand("click", {"x": 517, "y": 500}, raw="click 517 500")  # 17px

    progress.observe_click(c1, frame_jpeg=frame_a, frame_w=1000, frame_h=1000, receipt="effect_unknown", failed=True)
    assert not progress.consume_inspect_flag()
    assert progress.should_block_click(c2_inside, frame_jpeg=frame_a, frame_w=1000, frame_h=1000) is None

    # 2nd hit within 16px triggers inspect and anti-loop hint (model hint uses 0..1000 only, no px units).
    progress.observe_click(
        c2_inside, frame_jpeg=frame_a, frame_w=1000, frame_h=1000, receipt="effect_unknown", failed=True
    )
    assert progress.consume_inspect_flag() == ("click_loop", (500, 500))
    hint = progress.next_hint(frame_a)
    assert "(500, 500)" in hint and "effect_unknown" in hint and "px" not in hint

    # 3rd hit within 16px (even with double_click variant) is blocked; 17px adjacent control stays allowed.
    assert progress.should_block_click(c3_dbl, frame_jpeg=frame_a, frame_w=1000, frame_h=1000) is not None
    assert progress.should_block_click(c_outside, frame_jpeg=frame_a, frame_w=1000, frame_h=1000) is None

    # Genuine screen progression clears the stale dead zone.
    assert progress.should_block_click(c3_dbl, frame_jpeg=frame_b, frame_w=1000, frame_h=1000) is None


def test_dead_button_hits_same_16px_zone_at_most_twice_and_triggers_inspect():
    """Simulates a stubborn popup / unresponsive button where the model jitters coordinates by 2-8px."""

    class StubbornPopupClient:
        """Accepts commands with ok=True and emits nearly identical frames (popup never closes)."""

        def __init__(self) -> None:
            self.commands: list[str] = []
            self.answers: list[str] = []
            self.session = Session(Config(provider="fake:scripted", decider="local", stt="none"), self)
            self.session.modes = {"drive"}
            self.session.mode = "drive"
            self.session.consent = True
            self._base_jpeg = _jpeg(1000, 1000, (80, 80, 80))

        def frame(self, seq: int) -> None:
            # Simulates a stubborn popup whose close button flashes on click (passing click-ROI
            # visibility checks) while the popup itself never closes (<8% tiles changed).
            import io
            from PIL import Image, ImageDraw

            im = Image.new("RGB", (1000, 1000), (80, 80, 80))
            draw = ImageDraw.Draw(im)
            draw.rectangle([420, 420, 580, 580], fill=(230, 230, 230))  # stubborn popup
            btn_color = (40, 110, 240) if seq % 2 else (210, 60, 60)
            draw.rectangle([490, 490, 510, 510], fill=btn_color)  # button press highlight inside click ROI
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=80)
            self.session.media(HEADER.pack(1, float(seq), seq) + buf.getvalue())

        async def send(self, raw: str) -> None:
            msg = json.loads(raw)
            if msg["type"] == "live.transcript":
                self.answers.append(msg["data"]["text"])
            if msg["type"] != "computer.commands":
                return
            for item in msg["data"]["cmds"]:
                self.commands.append(item["line"])
                await self.session.receive(
                    json.dumps(
                        {
                            "type": "computer.command.results",
                            "data": {"results": [{"cmd_id": item["cmd_id"], "ok": True}]},
                        }
                    )
                )
                asyncio.get_running_loop().call_soon(self.frame, self.session.ring.seq + 1)

    async def run():
        client = StubbornPopupClient()
        s = client.session
        # Model stubbornly retries the same dead close-button area with slight jitter (500->505->496).
        replies = [
            "click 500 500\n",
            "click 505 504\n",  # 2nd hit within 16px -> triggers inspect + anti-loop hint
            "click 496 502\n",  # 3rd hit within 16px -> MUST be blocked before desktop dispatch!
            "click 502 498\n",
        ]
        adapter = _StubAdapter(replies)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, max_steps=16, heartbeat_s=0.1, idle_disconnect_s=None)
        await agent.start()
        client.frame(1)
        try:
            await agent._run_utterance(bytes(640))
            # Strictly <= 2 desktop clicks in the same 16px region (never spins to 16 steps!).
            assert len(client.commands) == 2
            assert agent.stats["steps"] == 3
            assert any("tier=inspect" in txt and "(500, 500)" in txt and "px" not in txt for txt in adapter.turn_texts)
            assert any(f.reason == "loop_blocked_same_zone" for f in agent.context.failures)
            assert any("同一区域连续点击无进展" in ans for ans in client.answers)

            # Follow-up "继续" on the SAME stubborn popup must STILL block a 3rd desktop click!
            adapter._replies = ["click 501 501\n"]
            await agent._run_utterance(None, "继续", text_input=True)
            assert len(client.commands) == 2

            # Switching to a genuinely different screen clears the stale avoid zone (zero false block!).
            s.media(HEADER.pack(1, 99.0, 99) + _jpeg(1000, 1000, (15, 220, 40)))
            adapter._replies = ["click 500 500\n", "done 新画面成功\n"]
            await agent._run_utterance(None, "点新页面按钮", text_input=True)
            assert len(client.commands) == 3

            # Cross-utterance single clicks ("关闭新弹窗" 1 click -> "继续" 1 click -> "继续" 1 click) also cap at 2!
            client.commands.clear()
            client.frame(101)
            for prompt in ("关闭新弹窗", "继续", "继续"):
                adapter._replies = ["click 500 500\n", "ask 继续吗\n"]
                await agent._run_utterance(None, prompt, text_input=True)
            assert len(client.commands) == 2
        finally:
            await agent.close()

    asyncio.run(run())


def test_structured_failures_recorded_for_roi_stale_and_effect_unknown():
    """effect_unknown, stale_target, and skipped_roi_mutated all write structured avoid zones into ContextManager."""

    async def run():
        # 1. stale_target refusal
        c_refused = Client("refused")
        s1 = c_refused.session
        a1 = s1.live = QwenDirectLiveAgent(
            s1, adapter=_StubAdapter(["click 400 300\n"]), heartbeat_s=0.08, idle_disconnect_s=None
        )
        await a1.start()
        c_refused.frame(1)
        try:
            await a1._run_utterance(bytes(640))
            assert any(f.reason == "stale_target" and (f.x_norm, f.y_norm) == (400, 300) for f in a1.context.failures)
            snap = a1.context.build_recovery_packet()
            assert "stale_target" in snap and "avoid=(400,300)" in snap and "px" not in snap
        finally:
            await a1.close()

        # 2. effect_unknown (frozen screen)
        c_frozen = Client("frozen")
        s2 = c_frozen.session
        a2 = s2.live = QwenDirectLiveAgent(
            s2, adapter=_StubAdapter(["click 250 750\n"]), heartbeat_s=0.08, idle_disconnect_s=None
        )
        await a2.start()
        c_frozen.frame(1)
        try:
            await a2._run_utterance(bytes(640))
            assert any(f.reason == "effect_unknown" and (f.x_norm, f.y_norm) == (250, 750) for f in a2.context.failures)
            # The 320x200 crop covers the lower-left quarter. Keep targeting
            # the same global zone (252,751 then 251,749) in crop coordinates.
            a2.adapter._replies.append("click 504 502\n")
            await a2._run_utterance(bytes(640))
            a2.adapter._replies.append("click 502 498\n")
            await a2._run_utterance(bytes(640))
            assert len(c_frozen.commands) <= 2
            assert a2.stats["last_error"] == "loop_blocked_same_zone"
        finally:
            await a2.close()

    asyncio.run(run())
