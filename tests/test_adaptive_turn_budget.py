"""Adaptive turn budgets, last-turn read-only verification, anti-oscillation,
anti-video-noise, high-risk no-auto-extend, and safe continuation context."""

from __future__ import annotations

import asyncio
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw

from freefall.brain import RunResult
from freefall.config import (
    BACKGROUND_MAX_TURNS_HARD,
    DEFAULT_MAX_TURNS,
    DRIVE_MAX_TURNS,
    DRIVE_MAX_TURNS_HARD,
    RAIXIS_SEED,
    Config,
)
from freefall.decide.fake import FakeDecider
from freefall.elements import ElementStore
from freefall.providers.fake import FakeProvider
from freefall.server.session import Session, failure_message
from freefall.types import Frame
from test_brain import DISPLAY, _clicks, _live, make

W, H = 1280, 831
BUTTON = (620, 450, 720, 500)


def _jpeg(
    tick: int = 0,
    *,
    page: int | None = None,
    corner: bool = False,
    video: bool = False,
    button: bool = False,
) -> bytes:
    """Synthetic JPEG with controllable page content, corner clock, video box, or button reaction."""
    img = Image.new("RGB", (W, H), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle(BUTTON, fill="navy")
    if page is not None:
        # Distinct visual states per page step
        r = (40 + page * 53) % 220
        g = (80 + page * 37) % 220
        b = (140 + page * 29) % 220
        draw.rectangle((100, 80, 1100, 380), fill=(r, g, b))
        draw.rectangle((120 + (page % 8) * 100, 120, 200 + (page % 8) * 100, 320), fill="white")
    if corner:
        draw.rectangle((1230, 8, 1267, 45), fill=(30 + (tick * 29) % 200, 90, 40))
    if video:
        # Large area (> 2% of 1280x831 = ~21k px): 400x260 = 104k px (~10% of frame)
        draw.rectangle((120, 420, 520, 680), fill=(20 + (tick * 41) % 200, 60 + (tick * 19) % 180, 160))
    if button:
        draw.rectangle((640, 465, 650 + (tick % 5) * 10, 485), fill="yellow")
    buf = BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def _push(brain, jpeg: bytes, **meta) -> Frame:
    newest = brain.ring.newest()
    t = newest.t if newest else brain.clock.now()
    return brain.ring.push(Frame(jpeg, W, H, t, display=DISPLAY, meta=meta))


def _run_with_frames(
    script,
    *,
    task: str = "finish the multi-step form",
    after_action,
    during_plan=None,
    decider=None,
    elements: ElementStore | None = None,
    **cfg,
):
    brain, planner, backend, dec = _live(script, decider=decider, **cfg)
    if elements is not None:
        brain.elements = elements
    _push(brain, after_action(brain, 0))

    orig_execute = brain.executor.execute
    action_ticks = iter(range(1, 200))
    plan_turns = iter(range(1, 200))

    async def execute(cmd, frame):
        res = await orig_execute(cmd, frame)
        img = after_action(brain, next(action_ticks))
        if img is not None:
            _push(brain, img)
        return res

    brain.executor.execute = execute
    if during_plan is not None:
        orig_stream = planner.stream

        def stream(*args, **kwargs):
            during_plan(brain, next(plan_turns))
            return orig_stream(*args, **kwargs)

        planner.stream = stream

    try:
        result = asyncio.run(brain.run(task))
        return result, planner, backend, dec
    finally:
        brain.tasks.close()


# ------------------------------------------------------------------ config & session limits


def test_mode_turn_limits_define_soft_and_hard_budgets():
    cfg = Config()
    assert (DEFAULT_MAX_TURNS, DRIVE_MAX_TURNS) == (6, 10)
    assert (BACKGROUND_MAX_TURNS_HARD, DRIVE_MAX_TURNS_HARD) == (10, 16)
    assert cfg.turn_limits_for("drive") == (10, 16)
    assert cfg.turn_limits_for("background") == (6, 10)
    assert cfg.turn_limits_for("guide") == (6, 6)
    assert cfg.turn_limits_for("dry-run") == (6, 6)


@pytest.mark.parametrize("turns", [1, 4, 8, 25])
def test_explicit_user_max_turns_caps_both_soft_and_hard_in_every_mode(turns):
    cfg = Config(max_turns=turns)
    for mode in ("drive", "background", "guide", "dry-run"):
        assert cfg.turn_limits_for(mode) == (turns, turns)


@pytest.mark.parametrize(
    ("mode", "private", "cfg", "expected"),
    [
        ("drive", False, {}, (10, 16)),
        ("drive", True, {}, (10, 16)),
        ("background", False, {}, (6, 10)),
        ("background", True, {}, (6, 10)),
        ("guide", False, {}, (6, 6)),
        ("dry-run", False, {}, (6, 6)),
        ("drive", False, {"max_turns": 7}, (7, 7)),
        ("background", True, {"max_turns": 12}, (12, 12)),
    ],
)
def test_session_wires_soft_and_hard_turn_limits_across_modes_and_scopes(mode, private, cfg, expected):
    async def run():
        s = Session(Config(provider="fake", decider="fake", **cfg))
        s.local = False
        s.mode, s.consent, s.modes = mode, True, {"dry-run", "background", "drive", "guide"}
        if private:
            s.capture_mode = "app"
            s.target_app = "Finder"
        assert s.private_capture == private
        s.ring.push(Frame(b"test", 80, 60, 0))
        try:
            b = s.brain(model=FakeProvider(script='done "x"\n'))
            return (b.cfg.max_turns, b.cfg.max_turns_hard)
        finally:
            await s.close()

    assert asyncio.run(run()) == expected


# ------------------------------------------------------------------ last-turn read-only verification


def test_last_turn_action_verified_complete_returns_done_without_extra_planner_call():
    """Prompt tells the planner to end the turn after a major screen change.
    If the final turn completes the task without emitting `done`, read-only
    verification marks it `done` instead of falsely reporting `max_turns`."""
    script = ["click 200 200\n", "click 670 475\n"]

    class SequencedDecider(FakeDecider):
        def __init__(self):
            super().__init__({"risk": 0, "step_done": 0.1})
            self.step_scores = iter([0.2, 0.92])

        async def decide(self, questions, *, text="", images=()):
            if "step_done" in [q.name for q in questions]:
                self.answers["step_done"] = next(self.step_scores, 0.92)
            return await super().decide(questions, text=text, images=images)

    result, planner, backend, _ = _run_with_frames(
        script,
        after_action=lambda _b, tick: _jpeg(tick, page=tick),
        decider=SequencedDecider(),
        max_turns=2,
        max_turns_hard=5,
        early_done_threshold=0.8,
    )
    assert result.status == "done"
    assert result.turns == 2
    assert result.extensions == 0
    assert len(planner.calls) == 2
    assert _clicks(backend) == 2


# ------------------------------------------------------------------ progress-gated extension


def test_genuine_progress_extends_past_soft_limit_and_finishes():
    script = [f"click {200 + i * 20} 475\n" for i in range(5)] + ['done "all steps complete"\n']
    result, planner, backend, _ = _run_with_frames(
        script,
        after_action=lambda _b, tick: _jpeg(tick, page=tick),
        decider=FakeDecider({"risk": 0, "step_done": 0.9}),
        max_turns=3,
        max_turns_hard=7,
        early_done_threshold=None,
    )
    assert result.status == "done"
    assert result.turns == 6
    assert result.base_max_turns == 3
    assert result.extensions == 3
    assert _clicks(backend) == 5
    assert len(planner.calls) == 6


def test_endless_genuine_progress_caps_strictly_at_hard_limit():
    result, planner, backend, _ = _run_with_frames(
        "click 670 475\n",
        after_action=lambda _b, tick: _jpeg(tick, page=tick),
        max_turns=3,
        max_turns_hard=5,
        early_done_threshold=None,
    )
    assert result.status == "max_turns"
    assert result.turns == 5
    assert result.base_max_turns == 3
    assert result.extensions == 2
    assert result.stop_detail == "hard_limit"
    assert _clicks(backend) == 5
    assert len(planner.calls) == 5


@pytest.mark.parametrize("mode_kw", [{"guide": True}, {"dry_run": True}])
def test_guide_and_dry_run_never_auto_extend(mode_kw):
    script = "inspect 10 10 100 100\n" if mode_kw.get("guide") else [f"click {100 + i * 20} 100\n" for i in range(6)]
    brain, _, _, _ = make(script, max_turns=3, max_turns_hard=6, early_done_threshold=None, **mode_kw)
    result = asyncio.run(brain.run("check screen"))
    assert result.status == "max_turns"
    assert result.turns == 3
    assert result.extensions == 0


# ------------------------------------------------------------------ anti-stall / noise / oscillation


def test_unrelated_corner_animation_with_slightly_shifted_clicks_does_not_extend():
    """Even when click coordinates drift by a few pixels (bypassing exact repeat),
    only a ticking corner clock changing is NOT real progress."""
    script = [f"click {670 + i * 2} {475 + (i % 2)}\n" for i in range(10)]
    result, _, backend, _ = _run_with_frames(
        script,
        after_action=lambda _b, tick: _jpeg(tick, page=0, corner=True),
        during_plan=lambda b, n: _push(b, _jpeg(100 + n, page=0, corner=True)),
        max_turns=3,
        max_turns_hard=6,
        early_done_threshold=None,
    )
    assert result.status == "max_turns"
    assert result.turns == 3
    assert result.extensions == 0
    assert result.stop_detail == "unrelated_change_only"
    assert _clicks(backend) == 3


def test_large_autonomous_video_without_structural_progress_does_not_extend():
    """A playing video changes > 2% of pixels on its own while the planner thinks.
    Pixel changes alone must NOT grant extra turns and burn credits."""
    script = [f"click {670 + i * 25} 475\n" for i in range(10)]
    result, _, backend, _ = _run_with_frames(
        script,
        after_action=lambda _b, tick: _jpeg(tick, page=0, video=True),
        during_plan=lambda b, n: _push(b, _jpeg(100 + n, page=0, video=True)),
        max_turns=3,
        max_turns_hard=6,
        early_done_threshold=None,
    )
    assert result.status == "max_turns"
    assert result.turns == 3
    assert result.extensions == 0
    assert result.stop_detail == "autonomous_large_change"
    assert _clicks(backend) == 3


def test_structural_element_progress_extends_even_while_video_plays():
    """When accessibility elements genuinely change (e.g., new step/form controls),
    structural progress overrides background video noise."""
    elements = ElementStore()
    script = [f"click {670 + i * 25} 475\n" for i in range(4)] + ['done "finished"\n']

    def after_action(brain, tick):
        jpeg = _jpeg(tick, page=0, video=True)
        # Push matching element table right after frame sequence advances
        next_seq = brain.ring.seq + 1
        elements.receive(
            {
                "table": f"t{next_seq}",
                "frame_seq": next_seq,
                "frame": [W, H],
                "elements": [
                    {
                        "n": 1,
                        "role": "AXStaticText",
                        "title": f"Step {tick + 1} of 5",
                        "x": 100,
                        "y": 50,
                        "w": 200,
                        "h": 24,
                    },
                    {"n": 2, "role": "AXButton", "title": "Next", "x": 620, "y": 450, "w": 100, "h": 50},
                ],
            }
        )
        return jpeg

    result, _, _, _ = _run_with_frames(
        script,
        after_action=after_action,
        during_plan=lambda b, n: _push(b, _jpeg(100 + n, page=0, video=True)),
        decider=FakeDecider({"risk": 0, "step_done": 0.9}),
        elements=elements,
        max_turns=3,
        max_turns_hard=6,
        early_done_threshold=None,
    )
    assert result.status == "done"
    assert result.turns == 5
    assert result.extensions == 2


def test_ab_oscillation_returning_to_earlier_screen_state_blocks_extension():
    """Alternating between page 0 and page 1 (A -> B -> A -> B) is oscillation,
    not forward progress, and must not extend beyond the soft limit."""
    script = ["click 200 200\n", "click 300 200\n"] * 5
    result, _, backend, _ = _run_with_frames(
        script,
        after_action=lambda _b, tick: _jpeg(tick, page=tick % 2),
        max_turns=4,
        max_turns_hard=7,
        early_done_threshold=None,
    )
    assert result.status == "max_turns"
    assert result.turns == 4
    assert result.extensions == 0
    assert result.stop_detail == "oscillation"
    assert _clicks(backend) == 4


def test_wait_only_turn_at_soft_limit_does_not_extend():
    script = ["click 200 200\n", "wait 10\n", "click 300 200\n"]
    result, _, backend, _ = _run_with_frames(
        script,
        after_action=lambda _b, tick: _jpeg(tick, page=tick),
        max_turns=2,
        max_turns_hard=5,
        early_done_threshold=None,
    )
    assert result.status == "max_turns"
    assert result.turns == 2
    assert result.extensions == 0
    assert result.stop_detail == "no_action"
    assert _clicks(backend) == 1


def test_low_remaining_time_blocks_extension():
    result, _, _, _ = _run_with_frames(
        "click 670 475\n",
        after_action=lambda _b, tick: _jpeg(tick, page=tick),
        max_turns=2,
        max_turns_hard=5,
        max_seconds=10.0,
        extend_min_remaining_s=15.0,
        early_done_threshold=None,
    )
    assert result.status == "max_turns"
    assert result.turns == 2
    assert result.extensions == 0
    assert result.stop_detail == "low_time"


# ------------------------------------------------------------------ high-risk anti-duplicate redline


@pytest.mark.parametrize(
    ("task_text", "command"),
    [
        ("付款 100 元", "click 670 475\n"),
        ("删除这个文件", "press delete\n"),
        ("发送消息给产品群", "click 670 475\n"),
    ],
)
def test_irreversible_or_high_risk_action_at_soft_limit_never_auto_extends(task_text, command):
    """If the soft-limit turn executed a pay/delete/send action and completion
    is not verified, never auto-extend so the action cannot be duplicated."""
    brain, planner, backend, _ = _live(
        ["click 200 200\n", command, command],
        max_turns=2,
        max_turns_hard=5,
        early_done_threshold=None,
    )
    brain.gate.confirmations = False
    _push(brain, _jpeg(0, page=0))
    orig_exec = brain.executor.execute
    ticks = iter(range(1, 20))

    async def execute(cmd, frame):
        res = await orig_exec(cmd, frame)
        _push(brain, _jpeg(next(ticks), page=next(ticks)))
        return res

    brain.executor.execute = execute
    result = asyncio.run(brain.run(task_text))
    assert result.status == "max_turns"
    assert result.turns == 2
    assert result.extensions == 0
    assert result.stop_detail == "high_risk_action"
    assert len(planner.calls) == 2


# ------------------------------------------------------------------ stop & takeover during extension


def test_esc_twice_stops_an_extended_run_immediately():
    brain, _, backend, _ = _live(
        "click 670 475\n",
        max_turns=2,
        max_turns_hard=6,
        early_done_threshold=None,
    )
    _push(brain, _jpeg(0, page=0))
    orig_exec = brain.executor.execute
    ticks = iter(range(1, 20))

    async def execute(cmd, frame):
        res = await orig_exec(cmd, frame)
        _push(brain, _jpeg(next(ticks), page=next(ticks)))
        return res

    brain.executor.execute = execute

    async def go():
        async def press_esc_in_extension():
            while _clicks(backend) < 3:
                await asyncio.sleep(0)
            assert not brain.killswitch.on_escape(100.0)
            assert brain.killswitch.on_escape(100.3)

        esc = asyncio.create_task(press_esc_in_extension())
        result = await brain.run("finish the multi-step wizard")
        await esc
        return result

    result = asyncio.run(go())
    assert result.status == "stopped"
    assert 3 <= result.turns < 6
    assert brain.killswitch.reason == "Esc pressed twice"


# ------------------------------------------------------------------ failure message & continuation context


def test_failure_message_preserves_plain_turns_and_reports_extensions():
    assert failure_message(RunResult("max_turns", turns=6)) == "Stopped after 6 turns without finishing"
    assert (
        failure_message(RunResult("max_turns", turns=16, base_max_turns=10, extensions=6))
        == "Stopped after 16 turns (extended 6) without finishing"
    )


def test_session_records_sanitized_continuation_context_on_max_turns():
    async def run():
        session = Session(Config(provider=RAIXIS_SEED))
        session.emit = AsyncMock()
        session.set_memory("prefer concise Chinese replies")
        task = session.tasks.add("整理周报并填写表单", activate=True)
        session.current = task.id

        res = RunResult(
            "max_turns",
            turns=12,
            base_max_turns=10,
            extensions=2,
            stop_detail="no_progress",
            progress_actions=['open "Notes"', "click 200 300", "type [redacted]"],
        )

        async def fake_run(_):
            return res

        try:
            await session.plan(
                SimpleNamespace(run=fake_run, cfg=SimpleNamespace(guide=False), said=[]),
                task,
            )
            return session.history, [c.kwargs for c in session.emit.await_args_list if c.args == ("error",)]
        finally:
            await session.close()

    history, errors = asyncio.run(run())
    assert errors == [{"code": "max_turns", "message": "Stopped after 12 turns (extended 2) without finishing"}]
    assert len(history) == 1
    outcome = history[0][1]
    assert "max_turns" in outcome
    assert "12 turns" in outcome
    assert "type [redacted]" in outcome
    assert "do not repeat" in outcome.lower()


def test_fixed_turn_budget_skips_extension_snapshots(monkeypatch):
    brain, _, _, _ = make(["click 200 200\n", 'done "ok"\n'])
    _push(brain, _jpeg(0, page=0))
    front_calls = 0

    def front():
        nonlocal front_calls
        front_calls += 1
        return "Mail"

    opened = []
    original = Image.open
    monkeypatch.setattr(Image, "open", lambda *a, **kw: (opened.append(True), original(*a, **kw))[1])
    brain.frontmost_app = front
    result = asyncio.run(brain.run("reply to Anna"))
    assert result.status == "done"
    assert front_calls == 0
    assert not opened
