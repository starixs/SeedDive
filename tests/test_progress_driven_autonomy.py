"""End-to-end offline tests for Progress-Driven Bounded Autonomy & Fast-Brain 2048 Strategy Handoff.

Covers:
1. Prompt countdown hiding (no `Turn N of M` / `最后一步` horizon anxiety leaks).
2. Long-horizon 24-step research & production workflow exceeding old 16-step cap with milestone checkpoints.
3. Hub-and-spoke research (revisiting hub after novel VFS notes) allowed vs empty A->B->A oscillation halted.
4. Anti-pseudo-progress defenses: monotonic scroll decay, duplicate/spam internal `note` loop,
   slow-cycle page revisit frequency, and pure-observation (`inspect`/`load_history`) loop vs budget separation.
5. Resource guardrails (token budget & wall-clock timeout) -> graceful Checkpoint Suspend + `"继续"` resume.
6. `Brain.run` early A->B->A oscillation circuit breaker when `max_turns` is configured high (e.g. 40).
7. Fast-brain (`QwenDirectLiveAgent`) typed-text & live-voice handoff of `"帮我玩到2048"` to `merge_2048`
   (strictly preserving ADR 0001 text-only Raixis confirmation and `single_window=True` local execution).
8. `SkydiveRuntime` opt-in `stall_limit` early halt.
"""

from __future__ import annotations

import asyncio
import json
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw

import brain_host
from freefall.brain.prompt import build_context
from freefall.config import LIVE_DEFAULT_MAX_STEPS, Config
from freefall.decide.fake import FakeDecider
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.providers.raixis import RaixisProvider
from freefall.server import strategy
from freefall.server.session import HEADER, Session
from freefall.skydive.adapters import qwen_realtime
from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.skydive.dsl import ActionCommand
from freefall.skydive.progress import TaskProgress
from freefall.skydive.runtime import ExecReceipt, SkydiveRuntime
from freefall.skydive.vision import ScaledFrame
from freefall.strategies.merge import MERGE
from freefall.types import Frame
from test_brain import _live
from test_merge_board import sample as sample_2048
from test_routines import App
from test_skydive_wire_observer import CREATED, UPDATED, Socket


def _distinct_jpeg(page_idx: int, w: int = 640, h: int = 400) -> bytes:
    """Create visually distinct frames whose 32x32 luma grids differ cleanly."""
    im = Image.new("RGB", (w, h), ((page_idx * 47 + 30) % 230, (page_idx * 73 + 50) % 230, (page_idx * 29 + 90) % 230))
    d = ImageDraw.Draw(im)
    x0 = 40 + (page_idx % 6) * 80
    y0 = 40 + ((page_idx // 6) % 4) * 70
    d.rectangle((x0, y0, x0 + 140, y0 + 90), fill=(250, 250, 250))
    d.rectangle((x0 + 20, y0 + 20, x0 + 100, y0 + 60), fill=(20, 20, 20))
    buf = BytesIO()
    im.save(buf, format="JPEG", quality=80)
    return buf.getvalue()


class _ScriptedAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:autonomy"

    def __init__(
        self,
        replies: list[str],
        *,
        tokens_per_step: int = 120,
        transcript_on_audio: str = "",
        delay_s: float = 0.0,
    ) -> None:
        super().__init__()
        self._replies = list(replies)
        self.tokens_per_step = tokens_per_step
        self.transcript_on_audio = transcript_on_audio
        self.delay_s = delay_s
        self.open_calls = 0
        self.seen_texts: list[str] = []
        self.seen_tiers: list[str] = []

    async def open(self, system_prompt: str) -> None:
        self.open_calls += 1

    async def stream_turn(self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None):
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)
        self.seen_texts.append(user_text)
        self.seen_tiers.append(frame.tier if frame else "none")
        txt = self._replies.pop(0) if self._replies else "done ok\n"
        tel = TurnTelemetry(
            model=self.model,
            arch=self.arch,
            audio_mode="pcm_stream" if audio_pcm else "text",
            raw_text=txt,
            input_tokens=self.tokens_per_step,
            output_tokens=20,
            transcript=self.transcript_on_audio if audio_pcm else "",
        )
        if audio_pcm:
            tel.extra["transcript_received"] = True
        self.last_telemetry = tel
        yield txt


class _SteppingWS:
    """Simulated client WS that pushes a supplied frame sequence after each command."""

    def __init__(self, frame_factory) -> None:
        self.messages: list[dict] = []
        self.commands: list[str] = []
        self.session: Session | None = None
        self._frame_factory = frame_factory
        self._step = 0

    async def send(self, raw) -> None:
        msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
        self.messages.append(msg)
        if msg.get("type") == "computer.commands" and self.session is not None:
            for item in (msg.get("data") or {}).get("cmds") or []:
                self.commands.append(item["line"])
                await self.session.receive(
                    json.dumps(
                        {
                            "type": "computer.command.results",
                            "data": {"results": [{"cmd_id": item["cmd_id"], "ok": True}]},
                        }
                    )
                )
                self._step += 1
                img_bytes = self._frame_factory(self._step, item["line"])
                if img_bytes is not None:
                    sess = self.session

                    def _deliver(img=img_bytes, s=sess) -> None:
                        seq = s.ring.seq + 1
                        s.media(HEADER.pack(1, float(seq), seq) + img)

                    asyncio.get_running_loop().call_soon(_deliver)


def _new_session(ws: _SteppingWS, *, cfg: Config | None = None) -> Session:
    s = ws.session = Session(cfg or Config(provider="fake:scripted", decider="local", stt="none"), ws)
    s.owner = True
    s.mode = "drive"
    s.modes.add("drive")
    s.platform = "macos"
    s.media(HEADER.pack(1, 1.0, 1) + _distinct_jpeg(0))
    return s


# ---------------------------------------------------------------------------
# 1. Prompt countdown hiding (no horizon anxiety leaks)
# ---------------------------------------------------------------------------


def test_prompt_hides_turn_ceiling_from_planner_and_fastbrain(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")
    frame = Frame(seq=1, t=1.0, jpeg=b"x", width=640, height=400, meta={})
    ctx = build_context(
        task="调研五个竞品并输出总结",
        frame=frame,
        turn=5,
        max_turns=6,
        held="none",
        confirmed=[],
        feedback=[],
    )
    assert "Turn 5. Reply with command lines only." in ctx
    assert "Turn 5 of 6" not in ctx
    assert " of 6" not in ctx

    # Fast-brain never injects "最后一步" even on the final action step before ceiling.
    async def run():
        ws = _SteppingWS(lambda step, _line: _distinct_jpeg(step))
        s = _new_session(ws)
        adapter = _ScriptedAdapter([f"click {100 + i * 20} 200\n" for i in range(6)])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, max_steps=5, stall_limit=0.0, milestone_interval=0)
        await agent.start()
        try:
            await agent._run_utterance(None, "连续多步调研测试", text_input=True)
            assert len(adapter.seen_texts) == 5
            assert all("最后一步" not in txt for txt in adapter.seen_texts)
            say_msgs = [m["data"] for m in ws.messages if m.get("type") == "say"]
            assert len(say_msgs) == 1
            assert say_msgs[0].get("kind") == "question"
            assert say_msgs[0].get("options") == ["继续"]
            assert "说「继续」" in say_msgs[0]["text"]
        finally:
            await agent.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 2. Long-horizon 24-step research workflow (> old 16-step ceiling) + milestones
# ---------------------------------------------------------------------------


def test_long_horizon_24_step_research_workflow_completes_with_milestones(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        ws = _SteppingWS(lambda step, _line: _distinct_jpeg(step))
        s = _new_session(ws)
        # 22 real research actions + 1 inspect + 1 final done = 24 steps (> old 16 hard limit!)
        replies = [
            f"note 来源 {i + 1} 核心数据：增长 {10 + i}%\nclick {120 + (i % 8) * 90} {150 + (i // 8) * 80}\n"
            for i in range(11)
        ]
        replies.append("inspect\n")  # pure observe step does not steal action steps
        replies.extend(
            f"note 来源 {i + 12} 竞品定价：{99 + i}元\nclick {120 + (i % 8) * 90} {200 + (i // 8) * 80}\n"
            for i in range(11)
        )
        replies.append("done 已完成 22 个来源的调研并整理输出。\n")

        adapter = _ScriptedAdapter(replies)
        # Production default (max_steps=None -> LIVE_DEFAULT_MAX_STEPS=64, milestone_interval=12)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter)
        assert agent.max_steps == LIVE_DEFAULT_MAX_STEPS
        await agent.start()
        try:
            await agent._run_utterance(None, "搜索调研 22 个竞品来源并汇总报告", text_input=True)
            assert agent.stats["stall_halts"] == 0
            assert agent.stats["observe_steps"] == 1
            assert agent.stats["milestones_saved"] >= 1
            assert len(ws.commands) == 22
            assert all("最后一步" not in txt for txt in adapter.seen_texts)
            # Soft milestone notice emitted as non-final live.transcript
            milestones = [
                m["data"] for m in ws.messages if m.get("type") == "live.transcript" and m["data"].get("final") is False
            ]
            assert len(milestones) >= 1 and "进展同步" in milestones[0]["text"]
            say_msgs = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
            assert any("已完成 22 个来源" in t for t in say_msgs)
        finally:
            await agent.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 3. Hub-and-spoke research allowed vs empty A -> B -> A oscillation halted
# ---------------------------------------------------------------------------


def test_hub_and_spoke_research_allowed_when_novel_notes_recorded(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        # Page sequence: Hub(0) -> Art1(1) -> Hub(0) -> Art2(2) -> Hub(0) -> Art3(3) -> Hub(0)
        seq_pages = [1, 0, 2, 0, 3, 0]
        ws = _SteppingWS(lambda step, _line: _distinct_jpeg(seq_pages[step - 1] if step - 1 < len(seq_pages) else step))
        s = _new_session(ws)
        replies = [
            "click 200 200\n",  # open Art1(1)
            "note 文章1结论：A产品采用订阅制年付299元\nclick 50 50\n",  # record finding & back to Hub(0) -> legitimate!
            "click 200 300\n",  # open Art2(2)
            "note 文章2结论：B产品按用量计费每千次5元\nclick 50 50\n",  # record finding & back to Hub(0) -> legitimate!
            "click 200 400\n",  # open Art3(3)
            "note 文章3结论：C产品企业版按席位报价\nclick 50 50\n",  # record finding & back to Hub(0) -> legitimate!
            "done 已完成三篇资料对比总结。\n",
        ]
        adapter = _ScriptedAdapter(replies)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, milestone_interval=0)
        await agent.start()
        try:
            await agent._run_utterance(None, "依次点开三篇资料做对比调研", text_input=True)
            assert agent.stats["stall_halts"] == 0
            assert agent.stats["watchdog_fires"] == 0
            say_msgs = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
            assert say_msgs == ["已完成三篇资料对比总结。"]
        finally:
            await agent.close()

    asyncio.run(run())


def test_empty_ab_oscillation_keeps_watchdog_full_screen_then_halts_early(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        # Empty A(0) -> B(1) -> A(0) -> B(1) -> A(0) -> B(1) with ZERO notes/artifacts
        ws = _SteppingWS(lambda step, _line: _distinct_jpeg(step % 2))
        s = _new_session(ws)
        replies = ["click 200 200\n", "click 400 200\n"] * 10
        adapter = _ScriptedAdapter(replies)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, max_steps=64, stall_limit=5.0, milestone_interval=0)
        await agent.start()
        try:
            await agent._run_utterance(None, "找到导出报表页面", text_input=True)
            # Must halt far before 64 steps! (step 1->B ok, step 2->A +2 watchdog, step 3->B +2, step 4->A +2=6>=5 halt)
            assert len(adapter.seen_texts) <= 5
            assert agent.stats["watchdog_fires"] >= 1
            assert agent.stats["stall_halts"] == 1
            assert any("[Watchdog]" in txt and "震荡" in txt for txt in adapter.seen_texts)
            assert adapter.seen_tiers[2] == "inspect"
            assert agent.stats["auto_inspect_steps"] == 1
            say_msgs = [m["data"] for m in ws.messages if m.get("type") == "say"]
            assert len(say_msgs) == 1
            assert "停滞" in say_msgs[0]["text"] and "循环" in say_msgs[0]["text"]
            assert say_msgs[0].get("options") == ["继续"]
        finally:
            await agent.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 4. Anti-pseudo-progress defenses: scroll decay, note spam, page revisit, observe loop
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("moving", [False, True], ids=["repaint", "translated"])
def test_anti_pseudo_progress_monotonic_scroll_decay_halts_infinite_feed(monkeypatch, moving):
    from random import Random

    brain_host.as_brain_host(monkeypatch, "macos")

    # In the scrolling feed, the same content moves up by 25 px (two
    # grid rows) per step. The original fixture just repaints the screen.
    bands = Random(17).sample(range(256), 48)

    def image(step):
        if not moving:
            return _distinct_jpeg(step)
        page = Image.new("RGB", (640, 400))
        draw = ImageDraw.Draw(page)
        for i, shade in enumerate(bands[step : step + 16]):
            draw.rectangle((0, i * 25, 639, i * 25 + 24), fill=(shade,) * 3)
        out = BytesIO()
        page.save(out, format="JPEG", quality=80)
        return out.getvalue()

    async def run():
        ws = _SteppingWS(lambda step, _line: image(step))
        s = _new_session(ws)
        if moving:
            s.media(HEADER.pack(1, 2.0, 2) + image(0))
        adapter = _ScriptedAdapter(["scroll 500 500 0 360\n"] * 25)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, max_steps=64, stall_limit=5.0, milestone_interval=0)
        await agent.start()
        try:
            await agent._run_utterance(None, "往下找目标条目", text_input=True)
            # Keep both budgets and the watchdog inspection before pausing.
            expected = 17 if moving else 11
            assert len(adapter.seen_texts) == expected
            assert adapter.seen_tiers[expected - 2] == "inspect"
            assert agent.stats["stall_halts"] == 1
            assert any("[Watchdog]" in t and "连续滚动" in t for t in adapter.seen_texts)
            say_msgs = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
            assert len(say_msgs) == 1 and "停滞" in say_msgs[0] and "滚动" in say_msgs[0]
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("dx,dy", [(0, 240), (0, -240), (240, 0), (-240, 0)])
def test_scroll_budget_requires_displacement_but_remains_bounded(dx, dy):
    from random import Random

    action = ActionCommand("scroll", {"x": 500, "y": 500, "dx": dx, "dy": dy})
    bands = Random(17).sample(range(256), 72)

    def grid(step):
        # Move the same document content against the requested scroll.
        delta = step * (1 if dx + dy > 0 else -1)
        return bytes(bands[20 + (x if dx else y) + delta] for y in range(32) for x in range(32))

    def advance(progress, before, after):
        progress.observe(action, b"", frame_luma=before)
        return progress.evaluate_step(verbs=["scroll"], before_luma=before, after_luma=after)

    moving, repainting = TaskProgress(), TaskProgress()
    for i in range(11):
        moved = advance(moving, grid(i), grid(i + 1))
        assert moved.stall_score == 0 and not moved.should_halt
        repaint = advance(repainting, bytes([12 * i]) * 1024, bytes([12 * (i + 1)]) * 1024)
    assert repaint.should_halt and repainting.stall_reason == "scroll_no_progress"
    for i in range(11, 17):
        moved = advance(moving, grid(i), grid(i + 1))
    assert moved.should_halt and moving.stall_reason == "scroll_no_progress"


@pytest.mark.parametrize("dividers", [False, True])
@pytest.mark.parametrize("dx,dy", [(0, 240), (0, -240), (240, 0), (-240, 0)])
@pytest.mark.parametrize(
    "before,after,progressed",
    [(17, 14, True), (14, 17, False), (None, 30, False), (None, None, False)],
)
def test_scroll_alignment_needs_visible_content_in_the_overlap(dx, dy, before, after, progressed, dividers):
    def grid(marker):
        def pixel(x, y):
            pos, cross = (x, y) if dx else (y, x)
            if dx + dy < 0:
                pos = 31 - pos
            if cross < 6:  # Fixed sidebar alongside an otherwise blank page.
                return 190 if dividers and cross == 0 and pos % 4 == 0 else 55
            return 90 if pos == marker else 240

        return bytes(pixel(x, y) for y in range(32) for x in range(32))

    action = ActionCommand("scroll", {"x": 500, "y": 500, "dx": dx, "dy": dy})
    progress = TaskProgress()
    for _ in range(7):
        progress.observe(action, b"")
    verdict = progress.evaluate_step(verbs=["scroll"], before_luma=grid(before), after_luma=grid(after))
    assert verdict.progressed is progressed


@pytest.mark.parametrize("scene", ["still", "banner", "moving"])
def test_duplicate_notes_do_not_change_the_scroll_budget(scene):
    from random import Random

    bands = Random(17).sample(range(256), 72)

    def grid(step):
        if scene == "still":
            return bytes(bands[y] for y in range(32) for _ in range(32))
        if scene == "moving":
            return bytes(bands[step + y] for y in range(32) for _ in range(32))
        # A top banner repaints while the list below stays at its end.
        return bytes(20 + step * 12 if 2 <= y < 5 else bands[y] for y in range(32) for _ in range(32))

    action = ActionCommand("scroll", {"x": 500, "y": 500, "dx": 0, "dy": 240})
    plain, annotated = TaskProgress(), TaskProgress()
    note = "Looking for the requested entry"
    assert annotated.record_note_output(note)
    for step in range(1, 12):
        before, after = grid(step - 1), grid(step)
        assert not annotated.record_note_output(note)
        plain.observe(action, b"", frame_luma=before)
        annotated.observe(action, b"", frame_luma=before)
        expected = plain.evaluate_step(verbs=["scroll"], before_luma=before, after_luma=after)
        actual = annotated.evaluate_step(verbs=["note", "scroll"], before_luma=before, after_luma=after)
        assert actual == expected
        if actual.should_halt:
            break
    assert (step if actual.should_halt else None) == {"still": 4, "banner": 11, "moving": None}[scene]


@pytest.mark.parametrize("dx,dy", [(0, 24), (0, -24), (24, 0), (-24, 0)])
def test_scroll_keeps_equal_width_cards_moving_in_the_requested_direction(dx, dy):
    from random import Random

    # Same width, different positions. Row sums are constant throughout.
    offsets = Random(17).sample(range(120), 64)

    def grid(step):
        def pixel(x, y):
            pos, cross = (x, y) if dx else (y, x)
            if dx + dy < 0:
                pos = 31 - pos
            left = offsets[pos + step] % 16
            return 55 if left <= cross < left + 12 else 240

        return bytes(pixel(x, y) for y in range(32) for x in range(32))

    action = ActionCommand("scroll", {"x": 500, "y": 500, "dx": dx, "dy": dy})
    moving, reversed_motion = TaskProgress(), TaskProgress()
    for step in range(1, 12):
        before, after = grid(step - 1), grid(step)
        moving.observe(action, b"", frame_luma=before)
        reversed_motion.observe(action, b"", frame_luma=after)
        moved = moving.evaluate_step(verbs=["scroll"], before_luma=before, after_luma=after)
        opposite = reversed_motion.evaluate_step(verbs=["scroll"], before_luma=after, after_luma=before)
        assert moved.progressed and not moved.should_halt
    assert opposite.should_halt


@pytest.mark.parametrize("dx,dy", [(0, 24), (0, -24), (24, 0), (-24, 0)])
@pytest.mark.parametrize("banner", [False, True])
@pytest.mark.parametrize("sidebar", [False, True])
def test_equal_width_scroll_needs_motion_across_the_matched_rows(dx, dy, banner, sidebar):
    from random import Random

    # An animated rail on a motionless page, or cards moving through the viewport.
    bands = Random(17).sample(range(256), 64)

    def grid(step):
        def pixel(x, y):
            pos, cross = (x, y) if dx else (y, x)
            if dx + dy < 0:
                pos = 31 - pos
            if banner and pos < 2:
                return 100 + 20 * step
            left = bands[pos + step] % (5 if sidebar else 21)
            return 55 if left <= cross < left + (2 if sidebar else 12) else 240

        return bytes(pixel(x, y) for y in range(32) for x in range(32))

    action = ActionCommand("scroll", {"x": 500, "y": 500, "dx": dx, "dy": dy})
    progress = TaskProgress()
    for _ in range(7):
        progress.observe(action, b"")
    verdict = progress.evaluate_step(verbs=["scroll"], before_luma=grid(0), after_luma=grid(1))
    assert verdict.progressed is not sidebar


def test_anti_pseudo_progress_duplicate_and_pure_internal_note_loop_halts():
    progress = TaskProgress(stall_limit=5.0)
    assert progress.record_note_output("调研发现：星跃方案支持本地离线推理与实时语音") is True
    # Near-identical / duplicate note must NOT count as novel artifact!
    assert progress.record_note_output("调研发现：星跃方案支持本地离线推理与实时语音！") is False

    # Pure internal loop: 1st novel note after external observation is allowed; subsequent internal steps stall.
    v1 = progress.evaluate_step(verbs=["note"], novel_note_written=True)
    assert v1.progressed is True and v1.stall_score == 0.0

    v2 = progress.evaluate_step(verbs=["note"], novel_note_written=True)
    assert v2.progressed is False and v2.stall_score == pytest.approx(1.5)

    v3 = progress.evaluate_step(verbs=["note"], novel_note_written=False)
    assert v3.progressed is False and v3.stall_score == pytest.approx(3.0)
    assert "[Watchdog]" in v3.watchdog_hint and "笔记" in v3.watchdog_hint

    v4 = progress.evaluate_step(verbs=["note"], novel_note_written=False)
    assert not v4.should_halt and v4.stall_score == pytest.approx(4.5)
    v5 = progress.evaluate_step(verbs=["note"], novel_note_written=False)
    assert v5.should_halt is True and v5.halt_reason == "internal_loop"


def test_anti_pseudo_progress_slow_cycle_page_revisit_and_observe_separation(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")
    # A. Slow-cycle revisit across distinct pages with same page_key returning 3 times
    p = TaskProgress(stall_limit=4.0, max_revisits_without_artifact=3)
    # Build 4 distinct frames where luma differs; revisit page A via longer path
    f0 = _distinct_jpeg(0)
    f1 = _distinct_jpeg(1)
    f2 = _distinct_jpeg(2)
    f3 = _distinct_jpeg(3)
    p.seed_initial_state(f0, page_key=("Chrome", "SearchHub"))
    assert p.evaluate_step(verbs=["click"], before_jpeg=f0, after_jpeg=f1, page_key=("Chrome", "Doc1")).progressed
    assert p.evaluate_step(verbs=["click"], before_jpeg=f1, after_jpeg=f2, page_key=("Chrome", "Doc2")).progressed
    # Return to f0 -> caught as cycle/oscillation immediately (+2.0)!
    v_cyc = p.evaluate_step(verbs=["click"], before_jpeg=f2, after_jpeg=f0, page_key=("Chrome", "SearchHub"))
    assert v_cyc.is_cycle is True and v_cyc.stall_score == pytest.approx(2.0)
    assert (
        p.evaluate_step(verbs=["click"], before_jpeg=f0, after_jpeg=f3, page_key=("Chrome", "Doc3")).progressed is True
    )

    # B. Pure observe steps (`inspect`, `load_history`) do NOT consume action budget,
    #    but >2 consecutive observe steps penalize stall_score!
    async def run_obs():
        ws = _SteppingWS(lambda step, _line: _distinct_jpeg(step))
        s = _new_session(ws)
        # 5 real actions + 3 interspersed `inspect` steps = 8 total steps with max_steps=5 -> ALL succeed!
        replies = [
            "inspect\n",
            "click 150 150\n",
            "inspect\n",
            "click 250 150\n",
            "click 350 150\n",
            "inspect\n",
            "click 450 150\n",
            "done 全部完成\n",
        ]
        adapter = _ScriptedAdapter(replies)
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=adapter, max_steps=5, max_observe_steps=6, stall_limit=5.0, milestone_interval=0
        )
        await agent.start()
        try:
            await agent._run_utterance(None, "仔细看清再点四处", text_input=True)
            assert agent.stats["observe_steps"] == 3
            assert len(ws.commands) == 4
            assert [m["data"]["text"] for m in ws.messages if m.get("type") == "say"] == ["全部完成"]
        finally:
            await agent.close()

    asyncio.run(run_obs())

    # C. Endless consecutive `inspect` triggers pure_observe_loop stall halt!
    async def run_obs_loop():
        ws = _SteppingWS(lambda step, _line: _distinct_jpeg(step))
        s = _new_session(ws)
        adapter = _ScriptedAdapter(["inspect\n"] * 12)
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=adapter, max_steps=20, max_observe_steps=12, stall_limit=4.5, milestone_interval=0
        )
        await agent.start()
        try:
            await agent._run_utterance(None, "看看这个界面", text_input=True)
            # 2 allowed + 3 penalized (4.5 >= 4.5) -> halts at step 5!
            assert len(adapter.seen_texts) == 5
            assert agent.stats["stall_halts"] == 1
            assert any("[Watchdog]" in t and "inspect" in t for t in adapter.seen_texts)
        finally:
            await agent.close()

    asyncio.run(run_obs_loop())


# ---------------------------------------------------------------------------
# 5. Resource guardrails (token & wall-clock) -> Checkpoint Suspend + "继续" resume
# ---------------------------------------------------------------------------


def test_token_guardrail_suspends_at_checkpoint_and_resumes_cleanly_on_continue(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        ws = _SteppingWS(lambda step, _line: _distinct_jpeg(step))
        s = _new_session(ws)
        replies = [
            "note 阶段1完成：收集了首批数据\nclick 150 200\n",
            "note 阶段2完成：完成竞品对比\nclick 250 200\n",
            "note 阶段3完成：撰写结论段落\nclick 350 200\n",
            "done 已从断点续跑并完成整份调研报告。\n",
        ]
        # Each step reports 480 + 20 = 500 tokens -> budget 900 triggers suspend right after step 2!
        adapter = _ScriptedAdapter(replies, tokens_per_step=480)
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=adapter, max_steps=64, max_turn_tokens=900, stall_limit=5.0, milestone_interval=0
        )
        await agent.start()
        try:
            await agent._run_utterance(None, "整理竞品调研长报告", text_input=True)
            assert agent.stats["checkpoint_pauses"] == 1
            assert agent._checkpoint_paused is True
            assert agent.context.active_primary_goal_text == "整理竞品调研长报告"
            say_msgs = [m["data"] for m in ws.messages if m.get("type") == "say"]
            assert len(say_msgs) == 1
            assert "资源护栏" in say_msgs[0]["text"]
            assert say_msgs[0].get("options") == ["继续"]

            # User clicks or says "继续" -> resumes from checkpoint with fresh token budget & preserved PrimaryGoal!
            await agent._run_utterance(None, "继续", text_input=True)
            assert agent._checkpoint_paused is False
            assert agent.context.primary_goal is not None
            assert agent.context.primary_goal.text == "整理竞品调研长报告"
            assert agent.context.primary_goal.status == "done"
            assert any("从上次检查点续跑" in txt for txt in adapter.seen_texts)
            say_texts = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
            assert say_texts[-1] == "已从断点续跑并完成整份调研报告。"
        finally:
            await agent.close()

    asyncio.run(run())


def test_wall_clock_guardrail_suspends_cleanly_at_checkpoint(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        ws = _SteppingWS(lambda step, _line: _distinct_jpeg(step))
        s = _new_session(ws)
        adapter = _ScriptedAdapter([f"click {120 + i * 20} 200\n" for i in range(10)], delay_s=0.03)
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=adapter, max_steps=64, max_turn_seconds=0.05, stall_limit=5.0, milestone_interval=0
        )
        await agent.start()
        try:
            await agent._run_utterance(None, "执行长时间调研任务", text_input=True)
            assert len(adapter.seen_texts) <= 3
            assert agent.stats["checkpoint_pauses"] == 1
            assert agent._checkpoint_paused is True
            say_msgs = [m["data"] for m in ws.messages if m.get("type") == "say"]
            assert len(say_msgs) == 1
            assert "阶段检查点" in say_msgs[0]["text"]
            assert say_msgs[0].get("options") == ["继续"]
        finally:
            await agent.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 6. Brain.run early oscillation circuit breaker for high max_turns (> 10)
# ---------------------------------------------------------------------------


def test_brain_run_early_oscillation_breaker_halts_long_budget_loop():
    script = ["click 200 200\n", "click 300 200\n"] * 20
    brain, planner, backend, _ = _live(
        script,
        decider=FakeDecider({"risk": 0, "step_done": 0.1}),
        max_turns=40,
        max_turns_hard=None,
        early_done_threshold=None,
    )
    W, H = 640, 400
    f0 = Frame(_distinct_jpeg(0, W, H), W, H, 0.0)
    brain.ring.push(f0)
    orig_exec = brain.executor.execute
    tick = 0

    async def exec_osc(cmd, frame):
        nonlocal tick
        res = await orig_exec(cmd, frame)
        tick += 1
        brain.ring.push(Frame(_distinct_jpeg(tick % 2, W, H), W, H, float(tick)))
        return res

    brain.executor.execute = exec_osc
    try:
        result = asyncio.run(brain.run("完成复杂长程任务"))
    finally:
        brain.tasks.close()

    assert result.status == "stuck"
    assert result.stop_detail == "oscillation"
    # Halted far earlier than max_turns=40!
    assert result.turns <= 6
    assert len(planner.calls) <= 6


# ---------------------------------------------------------------------------
# 7. Fast-brain 2048 local strategy handoff (typed text + live voice + guards)
# ---------------------------------------------------------------------------

START_2048 = (1024, 0, 1024, 0) + (0,) * 12
END_2048 = (2048, 0, 0, 2) + (0,) * 12
GOAL_2048 = "帮我玩到2048"


def _show_2048(app_client: App, cells, score: int, *, captured: float = 1.0, won: bool = False) -> None:
    f, t = sample_2048(cells, score=score, overlay=won, left=84)
    s = app_client.session
    f.t = s.clock.now()
    f.meta = dict(meta_received=True, client_ts=captured, captured=captured, windows=2)
    s.ring.push(f)
    t.frame_seq = f.seq
    s.elements.put(t)


def test_fastbrain_typed_text_hands_off_2048_to_local_strategy_with_zero_vision_calls(tmp_path, monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")
    app = App(tmp_path)
    s = app.session
    raixis = RaixisProvider("doubao-seed-2-2-turbo", s.cfg)
    route = AsyncMock(return_value=MERGE.name)
    monkeypatch.setattr(raixis, "select_strategy", route)
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: raixis)
    monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: FakeDecider({"risk": 0}))
    monkeypatch.setattr(strategy, "READBACK_SECONDS", 0.35)
    monkeypatch.setattr("freefall.strategies.merge.merge_search.choose", lambda cells: "left")

    async def run():
        await s.create(
            dict(
                mode="background",
                modes=["background"],
                platform="macos",
                capture="app",
                target_app="FixtureApp",
                capabilities=["routines", "input.single_window"],
            )
        )
        _show_2048(app, START_2048, 0)
        app.after = lambda c: _show_2048(c, END_2048, 2048, won=True)

        adapter = _ScriptedAdapter(["key up\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter)
        try:
            await agent.run_text_once(GOAL_2048)
            assert adapter.open_calls == 0
            assert adapter.seen_texts == []
            assert agent.stats["strategy_handoffs"] == 1
            route.assert_awaited_once_with(GOAL_2048, [MERGE.name])
            assert app.lines == ["press left"]
            assert app.commands[0]["single_window"] is True
            assert "得分 2048" in app.data("say")[-1]["text"]
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_fastbrain_live_voice_hands_off_2048_without_upstream_asr_or_vision_key(tmp_path, monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")
    app = App(tmp_path)
    s = app.session
    raixis = RaixisProvider("doubao-seed-2-2-turbo", s.cfg)
    route = AsyncMock(return_value=MERGE.name)
    monkeypatch.setattr(raixis, "select_strategy", route)
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: raixis)
    monkeypatch.setattr("freefall.server.session.get_decider", lambda *_: FakeDecider({"risk": 0}))
    monkeypatch.setattr(strategy, "READBACK_SECONDS", 0.35)
    monkeypatch.setattr("freefall.strategies.merge.merge_search.choose", lambda cells: "left")

    ws_rt = Socket(CREATED, UPDATED)
    dial = AsyncMock(return_value=ws_rt)
    monkeypatch.setattr(qwen_realtime, "ws_connect", dial)

    async def run():
        await s.create(
            dict(
                mode="background",
                modes=["background"],
                platform="macos",
                capture="app",
                target_app="FixtureApp",
                capabilities=["routines", "input.single_window"],
            )
        )
        app.after = lambda c: _show_2048(c, END_2048, 2048, won=True)

        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.1, db_path=":memory:")
        await agent.start()
        try:
            # Publish the only pre-action frame and its table after voice startup.
            _show_2048(app, START_2048, 0)
            await agent._run_utterance(bytes(640), local_transcript=GOAL_2048)
            assert agent.stats["strategy_handoffs"] == 1
            route.assert_awaited_once_with(GOAL_2048, [MERGE.name])
            dial.assert_not_called()
            assert app.lines == ["press left"]
            assert app.commands[0]["single_window"] is True
            assert not [d for d in app.data("live.transcript") if d.get("role") == "user"]
            agent_replies = [
                d["text"] for d in app.data("live.transcript") if d.get("role") == "agent" and d.get("final") is True
            ]
            assert any("得分 2048" in txt for txt in agent_replies)
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_fastbrain_2048_non_raixis_provider_does_not_bypass_adr_boundary(tmp_path, monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")
    app = App(tmp_path)
    s = app.session

    async def run():
        await s.create(
            dict(
                mode="background",
                modes=["background"],
                platform="macos",
                capture="app",
                target_app="FixtureApp",
                capabilities=["routines", "input.single_window"],
            )
        )
        _show_2048(app, START_2048, 0)
        adapter = _ScriptedAdapter(["done 由普通模型接管\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter)
        try:
            await agent.run_text_once(GOAL_2048)
            assert agent.stats["strategy_handoffs"] == 0
            assert adapter.open_calls == 1
            assert "由普通模型接管" in app.data("say")[-1]["text"]
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 8. SkydiveRuntime opt-in stall_limit halts loop early
# ---------------------------------------------------------------------------


def test_skydive_runtime_opt_in_stall_limit_halts_empty_loop():
    static_jpg = _distinct_jpeg(0)

    class _StaticEnv:
        async def capture_frame(self, *, tier: str = "cruise") -> ScaledFrame:
            return ScaledFrame(
                jpeg=static_jpg,
                width=640,
                height=400,
                src_width=640,
                src_height=400,
                frame_ts=1.0,
                seq=1,
                tiles=273,
                tier=tier,
            )

        def current_cursor_norm(self):
            return None

        def visible_control_boxes_norm(self):
            return ()

        async def execute(self, cmd: ActionCommand, *, x_norm=None, y_norm=None) -> ExecReceipt:
            return ExecReceipt(ok=True, status="ok")

        def on_stream_event(self, event) -> None:
            return None

    async def run():
        adapter = _ScriptedAdapter(["wait 0\n"] * 20)
        rt = SkydiveRuntime(adapter, _StaticEnv(), max_steps=20, stall_limit=4.0, settle_delay_s=0.0)
        ep = await rt.run_episode(user_text="等待加载完成")
        assert ep.final_status == "stuck"
        assert len(ep.steps) == 4
        assert "停滞" in ep.final_text

    asyncio.run(run())
