import pytest

from freefall.skydive.arbiter import BargeInArbiter
from freefall.skydive.mailbox import IntentMailbox, QueuedIntent, TemporalAnchor


def decide(text, busy=True, options=()):
    return BargeInArbiter().decide(
        text, is_busy=busy, has_active_goal=busy, pending_ask_options=options, epoch=3, speech_ts=2, frame_ts=1
    )


@pytest.mark.parametrize("text", ["停", "别点", "住手", "别动了", "取消任务", "算了不弄了", "stop!", "cancel"])
def test_abort(text):
    d = decide(text)
    assert d.branch == "abort" and d.cancel_inflight_step and d.clear_mailbox
    assert not d.keep_live_connection and not d.enqueue_mailbox
    assert decide(text, False).branch == "abort"


@pytest.mark.parametrize("text", [
    "不对点右边", "不是这个", "改发李总", "换第二个", "等一下点上面", "no, click the right one", "not that",
    "第二个", "second", "李总",
])
def test_steer(text):
    d = decide(text, options=("张三", "李总"))
    assert d.branch == "steer" and d.force_steering and d.cancel_inflight_step
    assert not d.clear_mailbox and d.keep_live_connection and not d.enqueue_mailbox
    assert d.anchor == TemporalAnchor(1, 2, 3, 1)


@pytest.mark.parametrize("text,slot", [
    ("顺便发给张三", "recipient"), ("待会再打开飞书", "open"), ("弄完帮我保存", "save"),
    ("然后再点一下提交", None), ("also send it to John", "recipient"), ("then save it", "save"),
])
def test_follow_up(text, slot):
    d = decide(text)
    assert d.branch == "follow_up" and d.enqueue_mailbox and d.slot_key == slot
    assert d.keep_live_connection and not d.cancel_inflight_step and not d.clear_mailbox


@pytest.mark.parametrize("text", ["嗯", "好", "干得不错", "挺快的", "可以继续", "good job", "uh", ""])
def test_silent(text):
    d = decide(text)
    assert d.branch == "absorb" and d.observer_reply_hint is None
    assert not d.cancel_inflight_step and not d.enqueue_mailbox and d.keep_live_connection


@pytest.mark.parametrize("text", ["屏幕上有什么", "做到哪了", "现在在干嘛", "还要多久", "how much longer?", "what are you doing?"])
def test_observer(text):
    d = decide(text)
    assert d.branch == "absorb" and d.observer_reply_hint == "status_progress"
    assert not d.cancel_inflight_step and not d.enqueue_mailbox and d.keep_live_connection


def test_idle():
    assert decide("嗯", False).branch == "absorb"
    for text in ("打开飞书", "click OK", "屏幕上写了什么", "可以继续"):
        d = decide(text, False)
        assert d.branch == "follow_up" and not d.enqueue_mailbox and not d.cancel_inflight_step


def intent(i, slot=None, epoch=1):
    return QueuedIntent(TemporalAnchor(1, i, epoch, i), str(i), bytes([i]), slot, "follow_up")


def test_pending_slots_only():
    m = IntentMailbox()
    m.enqueue(intent(1, "open"))
    active = m.pop_next(1)
    for q in (intent(2, "open"), intent(3, "save"), intent(4, "open"), intent(5), intent(6)):
        m.enqueue(q)
    assert active == intent(1, "open")
    assert [m.pop_next(1) for _ in range(4)] == [intent(4, "open"), intent(3, "save"), intent(5), intent(6)]
    assert m.pop_next(1) is None


def test_stale_abort_and_rebind():
    m = IntentMailbox()
    m.enqueue(intent(1))
    m.enqueue(intent(2, "save", 2))
    m.enqueue(intent(3, "save"))
    assert m.pop_next(2) == intent(2, "save", 2)
    m.enqueue(intent(4, epoch=2))
    m.clear_all()
    assert m.pop_next(2) is None
    m.clear_stale(3)
    m.enqueue(intent(5, epoch=2))
    m.enqueue(intent(6, epoch=3))
    m.rebind_after_nack(10, 4)
    q = m.pop_next(4)
    assert q.anchor == TemporalAnchor(10, 6, 4, 6) and q.nack_rebound
    assert q.text == "6" and q.pcm16 == bytes([6])
    assert m.pop_next(4) is None
