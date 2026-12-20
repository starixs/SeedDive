"""Regression tests for preserving a completely parsed answer or clarification
when an overlapped early step_done check reaches the threshold (#2033).

Adapted from Freefall #2352 by 1rayhan-r (900d8f7, MIT).
"""

import asyncio

import pytest

from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.decide.base import Answer
from freefall.decide.fake import FakeDecider
from freefall.providers.base import Provider, StreamTiming
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.types import DisplayGeometry, Frame

DISPLAY = DisplayGeometry(1, 0, 0, 1512, 982, 2.0)


class SignallingProvider(Provider):
    """Streams scripted turns and sets an event once turn 2 finishes streaming."""

    name = "fake:signalling"

    def __init__(
        self,
        scripts: list[str],
        turn2_done: asyncio.Event | None = None,
        hold_turn2: asyncio.Event | None = None,
        turn2_truncated: bool = False,
    ):
        self._scripts = list(scripts)
        self._turn2_done = turn2_done
        self._hold_turn2 = hold_turn2
        self._turn2_truncated = turn2_truncated
        self.calls: list[dict] = []
        self.timing = StreamTiming()

    async def stream(self, messages, *, images=(), max_tokens=256):
        turn_idx = len(self.calls)
        self.calls.append({"messages": messages, "images": list(images)})
        self.timing = StreamTiming()
        script = self._scripts[turn_idx] if turn_idx < len(self._scripts) else 'done "ok"\n'
        for line in script.splitlines(keepends=True):
            if turn_idx == 1 and self._hold_turn2 is not None:
                await self._hold_turn2.wait()
            yield line
            await asyncio.sleep(0)
        if turn_idx == 1 and self._turn2_truncated:
            self.timing.truncated = True
        if turn_idx == 1 and self._turn2_done is not None:
            self._turn2_done.set()


class HeldStepDoneDecider(FakeDecider):
    """Holds the first step_done verdict until turn 2 has finished streaming."""

    def __init__(self, score: float, release: asyncio.Event, *, before_release=None):
        super().__init__({"risk": 0, "step_done": score})
        self._score = score
        self._release = release
        self._before_release = before_release
        self.step_done_calls = 0

    async def decide(self, questions, *, text="", images=()):
        if questions[0].name == "step_done":
            self.step_done_calls += 1
            if self.step_done_calls == 1:
                await self._release.wait()
                # Yield once so Brain._turn finishes flushing and hits disp_task.
                await asyncio.sleep(0)
                if self._before_release is not None:
                    self._before_release()
            self.calls.append({"questions": [q.name for q in questions], "text": text})
            return [Answer("step_done", "predicate", probability=self._score, backend="fake")]
        return await super().decide(questions, text=text, images=images)


def _run_case(
    turn2_script: str,
    score: float,
    *,
    wait_for_stream_end: bool = True,
    stop_before_release: bool = False,
    takeover_before_release: bool = False,
    turn2_truncated: bool = False,
):
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, clock.now(), display=DISPLAY))
    backend = DryRunBackend()
    ks = KillSwitch()
    turn2_done = asyncio.Event()
    hold_turn2 = None if wait_for_stream_end else asyncio.Event()
    release = turn2_done if wait_for_stream_end else asyncio.Event()
    if not wait_for_stream_end:
        release.set()

    provider = SignallingProvider(
        ["scroll 30 20 0 32\n", turn2_script, 'say "Which new list?"\n'],
        turn2_done=turn2_done,
        hold_turn2=hold_turn2,
        turn2_truncated=turn2_truncated,
    )

    def _before_release():
        if stop_before_release:
            ks.on_escape(0.0)
            ks.on_escape(0.1)
        if takeover_before_release:
            brain.interrupt("user takeover")

    decider = HeldStepDoneDecider(
        score,
        release,
        before_release=_before_release,
    )
    brain = Brain(
        provider=provider,
        decider=decider,
        ring=ring,
        executor=Executor(backend, clock, ks),
        gate=SafetyGate(decider),
        clock=clock,
        killswitch=ks,
        config=BrainConfig(
            max_turns=3,
            dry_run=False,
            early_done_threshold=0.80,
            app_response_timeout_s=0.01,
        ),
        printer=lambda msg: None,
    )
    try:
        result = asyncio.run(brain.run("How many entries?"))
        task_titles = [t.title for t in brain.tasks.list()]
        task_notes = brain.tasks.notes()
    finally:
        brain.tasks.close()
    return result, brain, backend, decider, task_titles, task_notes


def _scrolls(backend: DryRunBackend) -> list:
    return [e for e in backend.posted if e.kind == "scroll"]


@pytest.mark.parametrize("score", [0.79, 0.80, 1.00])
def test_early_done_preserves_parsed_answer_and_done(score):
    result, brain, backend, decider, _, _ = _run_case('answer "Two entries"\ndone "Checked the list"\n', score)
    assert result.status == "done"
    assert result.summary == "Checked the list"
    assert result.verified_p == score
    assert brain.said == ["Two entries"]
    assert [t.command for t in result.timings] == [
        "scroll 30 20 0 32",
        'answer "Two entries"',
        'done "Checked the list"',
    ]
    assert len(_scrolls(backend)) == 1
    if score >= 0.80:
        assert decider.step_done_calls == 1


@pytest.mark.parametrize("score", [0.79, 0.80, 1.00])
def test_early_done_preserves_parsed_clarification_question(score):
    result, brain, backend, *_ = _run_case('say "Which list?"\n', score)
    assert result.status == "asked"
    assert result.summary == "Which list?"
    assert result.verified_p is None
    assert brain.said == ["Which list?"]
    assert [t.command for t in result.timings] == [
        "scroll 30 20 0 32",
        'say "Which list?"',
    ]
    assert len(_scrolls(backend)) == 1


@pytest.mark.parametrize("score", [0.80, 1.00])
@pytest.mark.parametrize(
    "turn2_script",
    [
        'scroll 30 20 0 32\ndone "Checked the list"\n',
        'scroll 30 20 0 32\nanswer "Two entries"\ndone "Checked the list"\n',
        'scroll 30 20 0 32\nsay "Which list?"\n',
    ],
)
def test_early_done_still_blocks_second_action_and_mixed_replies(score, turn2_script):
    result, brain, backend, *_ = _run_case(turn2_script, score)
    assert result.status == "done"
    assert result.verified_p == score
    assert result.turns == 1
    assert brain.said == []
    assert [t.command for t in result.timings] == ["scroll 30 20 0 32"]
    assert len(_scrolls(backend)) == 1


def test_early_done_cancels_unfinished_answer_stream():
    result, brain, backend, *_ = _run_case(
        'answer "Two entries"\ndone "Checked the list"\n',
        0.80,
        wait_for_stream_end=False,
    )
    assert result.status == "done"
    assert result.verified_p == 0.80
    assert result.turns == 1
    assert brain.said == []
    assert [t.command for t in result.timings] == ["scroll 30 20 0 32"]
    assert len(_scrolls(backend)) == 1


def test_early_done_does_not_deliver_held_answer_after_stop():
    result, brain, backend, *_ = _run_case(
        'answer "Two entries"\ndone "Checked the list"\n',
        0.80,
        stop_before_release=True,
    )
    assert result.status == "stopped" and result.verified_p is None
    assert brain.said == []
    assert [t.command for t in result.timings] == ["scroll 30 20 0 32"]
    assert len(_scrolls(backend)) == 1


@pytest.mark.parametrize(
    "turn2_script",
    [
        'task add "follow-up"\nanswer "Two entries"\ndone "Checked the list"\n',
        'task add "follow-up"\nsay "Which list?"\n',
        'note "remember this"\nanswer "Two entries"\ndone "Checked the list"\n',
    ],
)
def test_early_done_blocks_held_task_and_note_commands(turn2_script):
    result, brain, backend, _, task_titles, task_notes = _run_case(turn2_script, 0.80)
    assert result.status == "done"
    assert result.verified_p == 0.80
    assert result.turns == 1
    assert brain.said == []
    assert task_titles == ["How many entries?"]
    assert task_notes == []
    assert [t.command for t in result.timings] == ["scroll 30 20 0 32"]
    assert len(_scrolls(backend)) == 1


@pytest.mark.parametrize(
    "turn2_script",
    [
        'say "Which list?"\n',
        'answer "Two entries"\ndone "Checked the list"\n',
    ],
)
def test_early_done_cancels_reply_truncated_right_after_newline(turn2_script):
    result, brain, backend, *_ = _run_case(turn2_script, 0.80, turn2_truncated=True)
    assert result.status == "done"
    assert result.verified_p == 0.80
    assert result.turns == 1
    assert brain.said == []
    assert [t.command for t in result.timings] == ["scroll 30 20 0 32"]
    assert len(_scrolls(backend)) == 1


def test_early_verdict_during_takeover_does_not_complete_the_task():
    result, brain, backend, *_ = _run_case('say "Which list?"\n', 0.80, takeover_before_release=True)
    assert result.status == "asked" and result.verified_p is None
    assert brain.said == ["Which new list?"]
    assert len(_scrolls(backend)) == 1
