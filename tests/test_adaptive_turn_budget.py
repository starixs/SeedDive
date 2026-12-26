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


@pytest.mark.parametrize("turns", [1, 4, 8, 25])
def test_explicit_user_max_turns_caps_both_soft_and_hard_in_every_mode(turns):
    cfg = Config(max_turns=turns)
    for mode in ("drive", "background"):
        assert cfg.turn_limits_for(mode) == (turns, turns)


@pytest.mark.parametrize(
    ("mode", "private", "cfg", "expected"),
    [
        ("drive", False, {}, (10, 16)),
        ("drive", True, {}, (10, 16)),
        ("background", False, {}, (6, 10)),
        ("background", True, {}, (6, 10)),
        ("drive", False, {"max_turns": 7}, (7, 7)),
        ("background", True, {"max_turns": 12}, (12, 12)),
    ],
)
def test_session_wires_soft_and_hard_turn_limits_across_modes_and_scopes(mode, private, cfg, expected):
    async def run():
        s = Session(Config(provider="fake", decider="fake", **cfg))
        s.local = False
        s.mode, s.modes = mode, {"background", "drive"}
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


@pytest.mark.parametrize("stop", [False, True])
def test_deadline_retains_the_budget_of_an_extended_run(monkeypatch, stop):
    events = []

    def expire(brain, turn):
        if turn == 1:
            brain._log = lambda kind, **fields: events.append((kind, fields))
        if turn == 3:
            deadline = brain._deadline
            assert deadline is not None
            monkeypatch.setattr(brain.clock, "now", lambda: deadline)
            if stop:
                brain.killswitch.trigger("manual stop")

    result, _, backend, _ = _run_with_frames(
        "click 670 475\n",
        after_action=lambda _b, tick: _jpeg(tick, page=tick),
        during_plan=expire,
        max_turns=2,
        max_turns_hard=6,
        early_done_threshold=None,
    )
    assert result.status == ("stopped" if stop else "timeout")
    assert result.turns == 3 and _clicks(backend) == result.commands == 2
    assert sum(kind == "turn_extended" for kind, _ in events) == 1
    assert (result.base_max_turns, result.extensions) == (2, 1)
    [done] = [fields for kind, fields in events if kind == "run_done"]
    assert (done["base_max_turns"], done["extensions"]) == (2, 1)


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
                SimpleNamespace(run=fake_run, cfg=SimpleNamespace(mode="drive"), said=[]),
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


def _ax_table(seq: int, title: str, *, with_button: bool = False) -> dict:
    els = [{"n": 1, "role": "AXStaticText", "title": title, "x": 100, "y": 50, "w": 200, "h": 24}]
    if with_button:
        els.append({"n": 2, "role": "AXButton", "title": "Next", "x": 620, "y": 450, "w": 100, "h": 50})
    return {"table": f"t{seq}", "frame_seq": seq, "frame": [W, H], "elements": els}


def _spy_wait_for(elements: ElementStore) -> list[tuple[int, float]]:
    waits: list[tuple[int, float]] = []
    orig = elements.wait_for

    async def tracked(seq, width, height, timeout=0.3, *, wait_first=False):
        waits.append((seq, timeout))
        return await orig(seq, width, height, timeout=timeout, wait_first=wait_first)

    elements.wait_for = tracked
    return waits


class _AxStepDecider(FakeDecider):
    def __init__(self, match: str | None = None, *, default: float = 0.2, matched: float = 0.92):
        super().__init__({"risk": 0, "step_done": default})
        self.match = match
        self.default = default
        self.matched = matched
        self.seen_texts: list[str] = []

    async def decide(self, questions, *, text="", images=()):
        if "step_done" in [q.name for q in questions]:
            self.seen_texts.append(text)
            self.answers["step_done"] = self.matched if self.match and self.match in text else self.default
        return await super().decide(questions, text=text, images=images)


@pytest.mark.parametrize(("seq_offset", "expected_status"), [(0, "done"), (1, "max_turns")])
def test_fixed_turn_budget_last_turn_early_done_waits_for_matching_late_elements(
    monkeypatch, seq_offset, expected_status
):
    """Fixed-budget final turn waits briefly for late ax.elements of that frame
    without reverting #329, and ignores tables belonging to a later frame."""
    elements = ElementStore()
    front_calls = 0

    def front():
        nonlocal front_calls
        front_calls += 1
        return "Notes"

    opened = []
    original_open = Image.open
    monkeypatch.setattr(Image, "open", lambda *a, **kw: (opened.append(True), original_open(*a, **kw))[1])

    async def run():
        decider = _AxStepDecider("Saved")
        brain, planner, backend, _ = _live(
            ["click 200 200\n", "click 670 475\n"],
            decider=decider,
            max_turns=2,
            max_turns_hard=None,
            early_done_threshold=0.8,
        )
        brain.elements, brain.frontmost_app = elements, front
        f0 = _push(brain, _jpeg(0, page=0))
        elements.receive(_ax_table(f0.seq, "Draft"))
        opened.clear()
        orig_execute, ticks, tasks = brain.executor.execute, iter(range(1, 10)), []

        async def execute(cmd, frame):
            res = await orig_execute(cmd, frame)
            tick = next(ticks)
            f = _push(brain, _jpeg(tick, page=tick))
            if tick == 1:
                elements.receive(_ax_table(f.seq, "Working"))
            else:

                async def deliver(seq: int) -> None:
                    await asyncio.sleep(0.03)
                    elements.receive(_ax_table(seq + seq_offset, "Saved"))

                tasks.append(asyncio.create_task(deliver(f.seq)))
            return res

        brain.executor.execute = execute
        try:
            result = await brain.run("save the document")
            await asyncio.gather(*tasks, return_exceptions=True)
            return result, planner, backend, decider
        finally:
            brain.tasks.close()

    result, planner, backend, decider = asyncio.run(run())
    assert result.status == expected_status
    assert (result.turns, result.extensions, len(planner.calls), _clicks(backend)) == (2, 0, 2, 2)
    assert any("Saved" in text for text in decider.seen_texts) is (seq_offset == 0)
    assert front_calls == 0
    assert not opened


@pytest.mark.parametrize(
    ("script", "cfg", "clear_decider", "held_after_action"),
    [
        (["click 670 475\n"], {"early_done_threshold": None}, False, False),
        (["click 670 475\n"], {"early_done_threshold": 0.8}, True, False),
        (["wait 10\n"], {"early_done_threshold": 0.8}, False, False),
        (["click 670 475\n"], {"early_done_threshold": 0.8}, False, True),
        (['open "Safari"\n'], {"app_client": True, "early_done_threshold": 0.8}, False, False),
    ],
)
def test_fixed_turn_budget_skips_elements_wait_without_last_turn_verification(
    script, cfg, clear_decider, held_after_action
):
    """Skip the 200 ms final-turn AX wait when _early_done will not call the decider."""
    elements = ElementStore()
    waits = _spy_wait_for(elements)

    async def run():
        held = False
        kw = dict(max_turns=1, max_turns_hard=None, **cfg)
        brain, _, _, _ = _live(script, **kw)
        if clear_decider:
            brain.decider = None
        brain.elements = elements
        brain.frontmost_app = lambda: "Notes"
        if held_after_action:
            brain.frames_held = lambda: ("password", 0.0) if held else None
        f0 = _push(brain, _jpeg(0, page=0))
        elements.receive(_ax_table(f0.seq, "Draft"))
        orig_execute, final_seq = brain.executor.execute, f0.seq

        async def execute(cmd, frame):
            nonlocal final_seq, held
            res = await orig_execute(cmd, frame)
            final_seq = _push(brain, _jpeg(1, page=1)).seq
            held = held_after_action
            return res

        brain.executor.execute = execute
        try:
            await brain.run("finish task")
            return f0.seq, final_seq
        finally:
            brain.tasks.close()

    initial_seq, final_seq = asyncio.run(run())
    assert final_seq > initial_seq
    assert final_seq not in [seq for seq, _ in waits]


def test_adaptive_turn_budget_waits_for_late_elements_once_and_extends():
    """Adaptive turns wait at most once per settled frame across extension and
    _early_done, and still extend when late ax.elements prove structural progress."""
    elements = ElementStore()
    waits = _spy_wait_for(elements)
    brain, _, _, _ = _live(
        ["click 670 475\n", 'done "ok"\n'],
        decider=FakeDecider({"risk": 0, "step_done": 0.2}),
        max_turns=1,
        max_turns_hard=3,
        early_done_threshold=0.8,
    )
    brain.elements = elements
    f0 = _push(brain, _jpeg(0, page=0))
    elements.receive(_ax_table(f0.seq, "Step 1", with_button=True))
    orig_exec, turn1_seq = brain.executor.execute, 0

    async def exec_once(cmd, frame):
        nonlocal turn1_seq
        res = await orig_exec(cmd, frame)
        if cmd.verb == "click":
            turn1_seq = _push(brain, _jpeg(1, page=1)).seq
        return res

    brain.executor.execute = exec_once
    try:
        res1 = asyncio.run(brain.run("finish wizard"))
    finally:
        brain.tasks.close()
    assert res1.extensions == 1 and turn1_seq > f0.seq
    assert [(s, t) for s, t in waits if s == turn1_seq and t == 0.2] == [(turn1_seq, 0.2)]

    async def run_late_extension():
        el2, tasks = ElementStore(), []
        b2, _, _, _ = _live(
            ["click 670 475\n", 'done "finished"\n'],
            decider=FakeDecider({"risk": 0, "step_done": 0.9}),
            max_turns=1,
            max_turns_hard=3,
            early_done_threshold=None,
        )
        b2.elements = el2
        f0_2 = _push(b2, _jpeg(0, page=0, video=True))
        el2.receive(_ax_table(f0_2.seq, "Step 1", with_button=True))
        orig_stream, ticks = b2.provider.stream, iter(range(1, 20))
        b2.provider.stream = lambda *a, **kw: (
            _push(b2, _jpeg(100 + next(ticks), page=0, video=True)),
            orig_stream(*a, **kw),
        )[1]
        orig_exec2 = b2.executor.execute

        async def exec2(cmd, frame):
            res = await orig_exec2(cmd, frame)
            f = _push(b2, _jpeg(1, page=0, video=True))

            async def deliver(seq: int) -> None:
                await asyncio.sleep(0.03)
                el2.receive(_ax_table(seq, "Step 2", with_button=True))

            tasks.append(asyncio.create_task(deliver(f.seq)))
            return res

        b2.executor.execute = exec2
        try:
            res = await b2.run("finish wizard")
            await asyncio.gather(*tasks, return_exceptions=True)
            return res
        finally:
            b2.tasks.close()

    res2 = asyncio.run(run_late_extension())
    assert (res2.status, res2.turns, res2.extensions) == ("done", 2, 1)


@pytest.mark.parametrize("kind", ["takeover", "killswitch"])
def test_last_turn_elements_wait_stops_on_takeover_and_killswitch(kind):
    """User takeover cancels the final-turn wait promptly and neither takeover
    nor kill switch lets _early_done query the decider."""
    elements = ElementStore()

    async def run():
        decider = _AxStepDecider(default=0.95)
        brain, _, _, _ = _live(
            ["click 670 475\n"],
            decider=decider,
            max_turns=1,
            max_turns_hard=None,
            early_done_threshold=0.8,
        )
        brain.elements = elements
        f0 = _push(brain, _jpeg(0, page=0))
        elements.receive(_ax_table(f0.seq, "Draft"))
        orig_wait, tasks = elements.wait_for, []

        async def tracked(seq, width, height, timeout=0.3, *, wait_first=False):
            if seq > f0.seq:

                async def trigger() -> None:
                    await asyncio.sleep(0.015)
                    if kind == "takeover":
                        brain.interrupt("user key_down")
                    else:
                        brain.killswitch.trigger("Esc pressed twice")

                tasks.append(asyncio.create_task(trigger()))
            return await orig_wait(seq, width, height, timeout=timeout, wait_first=wait_first)

        elements.wait_for = tracked
        orig_exec = brain.executor.execute

        async def execute(cmd, frame):
            res = await orig_exec(cmd, frame)
            _push(brain, _jpeg(1, page=1))
            return res

        brain.executor.execute = execute
        try:
            t0 = asyncio.get_running_loop().time()
            result = await brain.run("save the document")
            elapsed = asyncio.get_running_loop().time() - t0
            await asyncio.gather(*tasks, return_exceptions=True)
            return result, decider, elapsed
        finally:
            brain.tasks.close()

    result, decider, elapsed = asyncio.run(run())
    assert not decider.seen_texts
    assert result.status == ("stopped" if kind == "killswitch" else "max_turns")
    if kind == "takeover":
        assert elapsed < 0.15
