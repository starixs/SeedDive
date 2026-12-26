"""Regression tests for FinalReviewGate P0/P1 backend contracts:
- Legacy `skipped:readonly_mode` compatibility & canonical `readonly_mode` receipts
- Clear zero-delivery refusal classification (`not_executed` & `_command_not_dispatched`)
- Gate 5 `elapsed_credit_ms` wire population on `wait` commands
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from freefall.brain.loop import Brain
from freefall.commands import parse_line
from freefall.live.qwen_direct import _failure_reply_message
from freefall.live.seed_trace import error_code
from freefall.server.dispatch import LiveStep, WireSink
from freefall.types import Frame


class _FakeClock:
    def __init__(self, now: float) -> None:
        self._now = now

    def now(self) -> float:
        return self._now


class _FakeRing:
    def __init__(self, frame: Frame) -> None:
        self._frame = frame
        self.seq = frame.seq

    def newest(self) -> Frame:
        return self._frame


class _FakeSession:
    def __init__(self, frame: Frame, now: float, reply: dict) -> None:
        self.local = False
        self.owner = False
        self.stopping = False
        self.job = None
        self.capabilities = ()
        self.mode = "drive"
        self.platform = "windows"
        self.direct_live_client = False
        self.private_capture = False
        self.private_click_negotiated = False
        self.clock = _FakeClock(now)
        self.ring = _FakeRing(frame)
        self.desktop = None
        self.elements = SimpleNamespace(for_frame=lambda *a, **kw: None)
        self.serial = 0
        self.cmd_id = ""
        self.sent_cmd_id = ""
        self.target_app = None
        self.live = None
        self.display_inbox = None
        self.cfg = SimpleNamespace(frames_per_turn=1)
        self.sent_batches: list[list[dict]] = []
        self._reply = reply

    def validate_mode(self, mode: str) -> None:
        assert mode in ("drive", "background")

    def frame_hold(self, _frame: Frame):
        return None

    async def label(self, _text: str) -> None:
        return None

    async def request(self, _cmd_id: str, _ev: str, _timeout: float, *, cmds: list[dict]):
        self.sent_batches.append(cmds)
        return self._reply


def test_error_code_normalizes_legacy_skipped_readonly_mode():
    assert error_code("readonly_mode") == "readonly_mode"
    assert error_code("skipped:readonly_mode") == "readonly_mode"
    assert error_code("local_ax_guard_cancelled:user_declined") == "local_ax_guard_cancelled"
    assert error_code("local_ax_guard_timeout") == "local_ax_guard_timeout"
    assert error_code("stale_context") == "stale_context"


def test_brain_not_dispatched_recognizes_final_gate_vetoes_and_legacy_readonly():
    from freefall.act.executor import ExecResult

    cmd = parse_line("click 100 100")
    for err in (
        "readonly_mode",
        "skipped:readonly_mode",
        "stale_context",
        "local_ax_guard_cancelled",
        "local_ax_guard_timeout",
    ):
        assert Brain._command_not_dispatched(ExecResult(cmd, error=err), None), err
    assert not Brain._command_not_dispatched(ExecResult(cmd, error="no acknowledgement"), None)


def test_failure_reply_messages_cover_readonly_and_local_ax_guard():
    assert "只读" in _failure_reply_message("readonly_mode")
    assert "只读" in _failure_reply_message("skipped:readonly_mode")
    assert "安全确认" in _failure_reply_message("local_ax_guard_cancelled")
    assert "超时" in _failure_reply_message("local_ax_guard_timeout")


def test_dispatcher_populates_elapsed_credit_ms_for_wait_and_marks_zero_delivery_vetoes():
    from freefall.types import DisplayGeometry

    geom = DisplayGeometry(display_id=1, x=0.0, y=0.0, width_pt=1280.0, height_pt=720.0, scale=1.0)
    frame = Frame(jpeg=b"\xff\xd8\xff\xd9", width=1280, height=720, t=10.0, seq=1, display=geom)
    frame.meta["meta_received"] = True
    frame.meta["display"] = 1
    frame.meta["region"] = [0, 0, 1280, 720]

    # 1. Slow-brain / wire wait populates elapsed_credit_ms = (now - frame.t) * 1000
    s_wait = _FakeSession(frame, now=10.425, reply={"ok": True, "at": 10.43, "observed": {"via": "noop"}})
    disp = WireSink(s_wait)
    wait_cmd = parse_line("wait 1000")
    res = asyncio.run(disp.execute(wait_cmd, frame))
    assert res.error is None
    assert len(s_wait.sent_batches) == 1
    sent_item = s_wait.sent_batches[0][0]
    assert sent_item["elapsed_credit_ms"] == 425.0

    # 2. Legacy `skipped:readonly_mode` without `observed` still normalizes to
    #    canonical `readonly_mode` and marks `step.not_executed = True`.
    for raw_err, expected_code in (
        ("skipped:readonly_mode", "readonly_mode"),
        ("readonly_mode", "readonly_mode"),
        ("local_ax_guard_cancelled", "local_ax_guard_cancelled"),
        ("local_ax_guard_timeout", "local_ax_guard_timeout"),
        ("stale_context", "stale_context"),
    ):
        s_veto = _FakeSession(frame, now=10.2, reply={"ok": False, "at": 10.21, "error": raw_err})
        step = LiveStep(frame, "drive")
        disp_v = WireSink(s_veto)
        disp_v.live_step = step
        click_cmd = parse_line("press a")
        asyncio.run(disp_v.execute(click_cmd, frame))
        assert step.error == expected_code
        assert step.not_executed is True


def test_automatic_wait_credit_starts_at_the_later_of_frame_and_last_success():
    async def run(previous):
        frame = Frame(jpeg=b"synthetic", width=1280, height=720, t=10.0, seq=1, meta={"meta_received": True})
        # The client's posted time is on a different clock from the session.
        s = _FakeSession(frame, now=10.8, reply={"ok": True, "at": 9000.0})
        s.acted, s.action_times = [], []
        sink = WireSink(s)
        assert not (await sink.execute(parse_line(previous), frame)).error
        wait = parse_line("wait 500")
        assert not (await sink.execute(wait, frame)).error
        assert "elapsed_credit_ms" not in s.sent_batches[-1][0]
        s.clock._now += 0.125
        assert not (await sink.execute(wait, frame)).error
        assert s.sent_batches[-1][0]["elapsed_credit_ms"] == 125
        newer = Frame(jpeg=b"synthetic", width=1280, height=720, t=11.0, seq=2, meta={"meta_received": True})
        s.ring = _FakeRing(newer)
        s.clock._now = 11.025
        assert not (await sink.execute(wait, newer)).error
        assert s.sent_batches[-1][0]["elapsed_credit_ms"] == 25

    for line in ("click 10 10", "move 10 10", "box 5 5 50 50", "wait 500"):
        asyncio.run(run(line))


def test_refused_input_does_not_consume_wait_credit():
    async def run():
        frame = Frame(jpeg=b"synthetic", width=1280, height=720, t=10.0, seq=1, meta={"meta_received": True})
        s = _FakeSession(frame, now=10.425, reply={"ok": False, "error": "stale_target"})
        sink = WireSink(s)
        assert (await sink.execute(parse_line("press a"), frame)).error == "stale_target"
        s._reply = {"ok": True, "at": 20.0}
        assert not (await sink.execute(parse_line("wait 1000"), frame)).error
        assert s.sent_batches[-1][0]["elapsed_credit_ms"] == 425

    asyncio.run(run())
