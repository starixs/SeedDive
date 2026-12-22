"""Regression tests for Windows task completion, independent of installed apps."""

import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

from freefall.server.dispatch import SessionBrain
from freefall.server.windows_outcome import activation_goal


@pytest.mark.parametrize(
    "task",
    [
        "打开测试工具并输入 abc",
        "打开测试工具，接着计算三加四",
        "打开测试工具后发消息",
        "打开测试工具，打开后点击保存",
        "打开下载文件夹",
        "打开 https://example.org",
        "不要打开测试工具",
        "open Example and type hello",
        "open Example, then launch Other",
        "切到日历，查看日程",
    ],
)
def test_workflows_are_not_terminal_on_activation(task):
    assert activation_goal(task) is None


@pytest.mark.parametrize(
    ("task", "expected"),
    [
        ("请只启动系统自带的画图，打开后立即结束，不要点击或输入。", "画图"),
        ("请启动应用「试验台」，应用名用中文「试验台」。保持它在前台，打开成功就结束。", "试验台"),
        ("把编辑器调到前台", "编辑器"),
        ("Please launch Test Tool.", "Test Tool"),
    ],
)
def test_only_activation(task, expected):
    assert activation_goal(task) == expected


def brain(states):
    b = object.__new__(SessionBrain)
    b._stopping = lambda: False
    b._frames_held_now = lambda: False
    b._activation = "Fixture"
    b._activation_sent = True
    b._releasing = False
    b.cfg = NS(language="zh")
    ring = NS(seq=10)

    async def next_frame(predicate, timeout):
        assert not predicate(NS(seq=ring.seq))
        ring.seq += 1
        frame = NS(seq=ring.seq)
        assert predicate(frame)
        return frame

    ring.wait_for = next_frame
    s = NS(ring=ring, frame_hold=lambda frame: None, capabilities={"ax.query"})
    s.request = AsyncMock(side_effect=[{"open_state": state} for state in states])
    b.executor = NS(s=s, last_input_seq=10, open_receipt="c_000000000003", locate_open=False)
    return b


@pytest.mark.parametrize(
    ("states", "status"),
    [
        (["foreground"], "done"),
        (["unknown", "foreground"], "done"),
        (["foreground ", "unknown"], "unverified"),
        (["hidden", "background"], "unverified"),
        (["minimized", "minimized"], "unverified"),
        ([None, None], "unverified"),
    ],
)
def test_reobserve_only(states, status):
    b = brain(states)
    result = NS()
    assert asyncio.run(b._turn_outcome(result))
    assert result.status == status
    calls = b.executor.s.request.await_args_list
    assert len(calls) == len(states)
    assert all(c.args[1] == "ax.query" and c.kwargs["open_cmd_id"] == b.executor.open_receipt for c in calls)


def test_missing_frame_never_reopens():
    b = brain([])
    b.executor.s.ring.wait_for = AsyncMock(return_value=None)
    result = NS()
    assert asyncio.run(b._turn_outcome(result))
    assert result.status == "unverified"
    b.executor.s.request.assert_not_called()


def test_compound_open_only_proves_first_step():
    b = brain(["foreground"])
    b._workflow_open = b.executor.open_receipt
    b._activation = None
    b.feedback = []
    b._done_summary = "too early"
    assert not asyncio.run(b._turn_outcome(NS()))
    assert b._done_summary is None and b._workflow_open is None
    assert "remaining steps" in b.feedback[-1]


@pytest.mark.parametrize("answer", ["confirmed", "unknown", "incomplete", "confirmed\nclick 1 2"])
def test_visual_review_cannot_dispatch_commands(answer):
    async def stream(*args, **kwargs):
        assert len(kwargs["images"]) == 1
        yield answer

    b = brain([])
    b.task = "Open the tool"
    b.provider = NS(supports_images=True, stream=stream)
    assert asyncio.run(b._visual_outcome(NS())) == (answer if "\n" not in answer else "unknown")
    b.executor.s.request.assert_not_called()


@pytest.mark.parametrize("verb", ["open", "click", "press", "point", "wait", "say", "done"])
def test_extra_streamed_commands_do_not_leave_the_dispatcher(verb):
    b = brain([])
    assessment = Mock()
    timing = NS(extra={})
    b._not_run = Mock()
    asyncio.run(b._dispatch(NS(verb=verb, args={"text": "Fixture"}), timing, None, assessment))
    assessment.cancel.assert_called_once()
    assert timing.extra["skipped"]
    b.executor.s.request.assert_not_called()
