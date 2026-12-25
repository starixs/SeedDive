"""Live feedback must explain the real failure reason, without echoing raw commands."""

import asyncio
from types import SimpleNamespace

import pytest

from freefall.live.seed_agent import (
    _ActionFeedback,
    _MAX_PREFLIGHT_RETRIES,
    _UNCONFIRMED,
    _UNVERIFIED_HINT,
    _annotate_effect,
    _failure_reason,
    SeedRealtimeAgent,
)
from freefall.live.seed_trace import reply_hint


@pytest.mark.parametrize(
    "result, expected",
    [
        ({"ok": False, "error": "no_target_app", "done": []}, "点击位置没有可操作的窗口"),
        (
            {"ok": False, "error": "click 145 147 (failed: no_target_app)", "done": ["click 145 147 (failed: no_target_app)"]},
            "点击位置没有可操作的窗口",
        ),
        ({"ok": False, "error": "stale_view"}, "画面已更新"),
        ({"ok": False, "error": "invalid_cua_program", "done": []}, "操作脚本格式有误"),
        ({"ok": False, "error": "read_only_display"}, "目标屏幕为只读"),
        ({"ok": False, "error": "unknown_future_code"}, "未能确认操作结果"),
        (None, "未能确认操作结果"),
    ],
)
def test_failure_reason_maps_known_codes(result, expected):
    assert expected in _failure_reason(result)


def test_failure_reason_never_echoes_raw_command_text():
    reason = _failure_reason({"ok": False, "error": "click 901 233 (failed: something secret)"})
    assert "901" not in reason
    assert "secret" not in reason
    assert reason == _UNCONFIRMED


def test_unconfirmed_notifies_once_and_blocks_further_replies():
    fb = _ActionFeedback()
    first = fb.unconfirmed({"ok": False, "done": ["click 1 2 (failed: no_target_app)"], "error": "click 1 2 (failed: no_target_app)"})
    assert "点击位置没有可操作的窗口" in first
    assert fb.wait_for_user is True
    assert fb.unconfirmed({"ok": False, "error": "stale_view"}) == ""


def _fake_agent():
    emitted = []
    records = []

    async def emit(kind, **data):
        emitted.append((kind, data))

    agent = SimpleNamespace(
        backend=SimpleNamespace(response_id="r1"),
        closed=False,
        _superseded=False,
        _mode="drive",
        _native=False,
        playing_until=0,
        _feedback=_ActionFeedback(pending=set()),
        _record=lambda name, **kw: records.append((name, kw)),
        s=SimpleNamespace(live=None, emit=emit, clock=SimpleNamespace(now=lambda: 0)),
    )
    agent.s.live = agent
    return agent, emitted, records


def test_preflight_rejections_let_model_self_correct_before_canned_notice():
    agent, emitted, records = _fake_agent()
    result = {"ok": False, "done": [], "error": "invalid_cua_program"}
    for attempt in range(_MAX_PREFLIGHT_RETRIES):
        asyncio.run(SeedRealtimeAgent._report_unconfirmed(agent, result))
        assert emitted == []
        assert agent._feedback.notified is False
        assert agent._feedback.withhold is False
        assert records[-1] == ("preflight_retry", {"error": "invalid_cua_program", "attempt": attempt + 1})

    asyncio.run(SeedRealtimeAgent._report_unconfirmed(agent, result))
    assert len(emitted) == 1
    assert emitted[0][0] == "live.transcript"
    assert "操作脚本格式有误" in emitted[0][1]["text"]
    assert agent._feedback.notified is True
    assert agent._feedback.withhold is True


def test_dispatched_failure_is_not_deferred():
    agent, emitted, _ = _fake_agent()
    result = {"ok": False, "done": ["click 145 147 (failed: no_target_app)"], "error": "no_target_app"}
    asyncio.run(SeedRealtimeAgent._report_unconfirmed(agent, result))
    assert len(emitted) == 1
    assert "点击位置没有可操作的窗口" in emitted[0][1]["text"]
    assert agent._feedback.wait_for_user is True


@pytest.mark.parametrize(
    "status, effect",
    [
        ("press cmd q (ok, window closed)", "observed"),
        ("click 1 2 (ok, window changed)", "unknown"),
        ("click 1 2 (ok, window unchanged)", "unknown"),
    ],
)
def test_ok_receipt_carries_window_evidence(status, effect):
    result = _annotate_effect({"ok": True, "done": [status]})
    assert result["effect"] == effect
    assert result["hint"]
    if status.endswith("(ok, window unchanged)"):
        assert result["window_unchanged"] is True
    if status.endswith("(ok, window changed)"):
        assert result["window_changed"] is True


def test_plain_ok_is_not_checked_and_says_what_it_proves():
    result = _annotate_effect({"ok": True, "done": ["click 1 2 (ok)"]})
    assert result["effect"] == "not_checked"
    assert result["hint"] == _UNVERIFIED_HINT
    assert "未核对" in result["hint"] and "已关闭" in result["hint"] and "不要" in result["hint"]


def test_existing_effect_or_hint_is_never_overwritten():
    kept = {"ok": True, "effect": "observed", "done": ["click 1 2 (ok)"]}
    assert _annotate_effect(kept) is kept and kept["effect"] == "observed"
    hinted = {"ok": True, "hint": "只根据像素变化核对", "done": ["click 1 2 (ok)"]}
    assert _annotate_effect(hinted)["hint"] == "只根据像素变化核对"
    failed = {"ok": False, "error": "no_target_app", "done": []}
    assert _annotate_effect(failed) == failed


def test_unchanged_window_reason_blocks_retry():
    result = _annotate_effect({"ok": True, "done": ["click 1 2 (ok, window unchanged)"]})
    assert "没有检测到窗口关闭" in _failure_reason(result)
    fb = _ActionFeedback()
    assert "没有检测到窗口关闭" in fb.unconfirmed(result)
    assert fb.wait_for_user is True


def test_changed_window_reason_blocks_retry():
    result = _annotate_effect({"ok": True, "done": ["press cmd w (ok, window changed)"]})
    assert "标题或布局有变化" in _failure_reason(result)
    fb = _ActionFeedback()
    assert "标题或布局有变化" in fb.unconfirmed(result)
    assert fb.wait_for_user is True


def test_claim_hint_covers_close_and_open_claims():
    assert reply_hint("已经帮你关掉了。")
    assert reply_hint("窗口已关闭，标签页也关了。")
    assert reply_hint("I have closed the window.")
    assert reply_hint("已经打开了计算器")
    assert not reply_hint("好的，正在关闭。")


def test_blocked_repeat_is_deferred_then_explained_not_generic():
    from freefall.live.seed_agent import _REPEATED_HINT

    result = {
        "ok": False,
        "done": [],
        "not_repeated": True,
        "error": "Already acknowledged. Check the visible result before trying again.",
    }
    assert _failure_reason(result) == _REPEATED_HINT
    assert _REPEATED_HINT != _UNCONFIRMED and "没有再执行" in _REPEATED_HINT
    agent, emitted, _ = _fake_agent()
    for _ in range(_MAX_PREFLIGHT_RETRIES):
        asyncio.run(SeedRealtimeAgent._report_unconfirmed(agent, result))
    assert emitted == []
    asyncio.run(SeedRealtimeAgent._report_unconfirmed(agent, result))
    assert len(emitted) == 1 and emitted[0][1]["text"] == _REPEATED_HINT
    assert agent._feedback.notified is True


def test_prefixed_stale_error_counts_as_preflight_and_maps_reason():
    result = {"ok": False, "error": "stale_view: frame 9 expired", "done": []}
    assert "画面已更新" in _failure_reason(result)
    agent, emitted, records = _fake_agent()
    for attempt in range(_MAX_PREFLIGHT_RETRIES):
        asyncio.run(SeedRealtimeAgent._report_unconfirmed(agent, result))
        assert records[-1] == ("preflight_retry", {"error": result["error"], "attempt": attempt + 1})
    assert emitted == []
    asyncio.run(SeedRealtimeAgent._report_unconfirmed(agent, result))
    assert len(emitted) == 1
    assert "画面已更新" in emitted[0][1]["text"]
    # A preflight miss posted nothing: after a fresh VIEW the same response may continue.
    assert agent._feedback.wait_for_user is False


def test_invalid_cua_program_carries_model_facing_hint():
    from freefall.live.seed_agent import _INVALID_CUA_HINT

    assert "cua.open" in _INVALID_CUA_HINT and "未执行" in _INVALID_CUA_HINT
