from types import SimpleNamespace

import pytest

from freefall.skydive.eou import EOUController, EOUState, evaluate_semantic_closure


def frame(c, pcm=b"", ms=20, epoch=1):
    return c.on_frame(voiced=bool(pcm), chunk_ms=ms, pcm_chunk=pcm or b"_", now_ts=2.0, epoch=epoch, frame_ts=1.5)


@pytest.mark.parametrize(
    "text",
    [
        "点确定",
        "关闭这个窗口",
        "往下滑",
        "发给张三",
        "请帮我发送给张三",
        "屏幕上写了什么",
        "行！",
        "click OK",
        "What is this?",
    ],
)
def test_complete(text):
    c = EOUController()
    frame(c, b"a")
    [probe] = frame(c, ms=200)
    assert probe.kind == "probe_asr"
    assert not c.on_semantic_probe(probe.utterance_id, evaluate_semantic_closure(text))
    assert not frame(c, ms=80)
    start, commit = frame(c)
    assert (start.kind, commit.kind) == ("start_speculation", "commit_utterance")
    assert c.state == EOUState.COMMITTED


@pytest.mark.parametrize(
    "text",
    [
        "帮我打开飞书，然后…",
        "我想发给张三但是…",
        "打开然后",
        "帮我",
        "打开",
        "点一下那个",
        "发送，",
        "打开（文档",
        "输入“文字",
        "open notes and",
        "click but",
        "then",
        "so",
        "because",
        "帮我把",
        "发送给",
        "帮我发送给",
        "请帮我发送给",
        "转发给",
        "请帮我分享给",
        "复制到",
        "please send to",
    ],
)
def test_extend(text):
    c = EOUController()
    frame(c, b"a")
    [probe] = frame(c, ms=200)
    closure = evaluate_semantic_closure(text)
    assert (closure.tier, closure.target_silence_ms) == ("extend", 900)
    assert not c.on_semantic_probe(probe.utterance_id, closure)
    assert not frame(c, ms=680)
    [commit] = frame(c)
    assert commit.kind == "commit_utterance" and commit.spec_id is None


def speculate(c):
    [probe] = frame(c, ms=200)
    assert not c.on_semantic_probe(probe.utterance_id, evaluate_semantic_closure("这份文件"))
    [start] = frame(c, ms=100)
    assert start.kind == "start_speculation"
    return start


def test_release_once_only_for_matching_run():
    c = EOUController()
    frame(c, b"a")
    start = speculate(c)
    assert c.hold_mutating_action("write")
    assert c.hold_mutating_action("dangerous click")
    assert c.hold_mutating_action(SimpleNamespace(spec_id=start.spec_id + 1))
    assert c.hold_mutating_action(SimpleNamespace(epoch=0))
    assert not frame(c, ms=280)
    [commit] = frame(c)
    assert commit.released_actions == ("write", "dangerous click")
    assert not c.hold_mutating_action("next")
    assert not frame(c)


def test_resume_then_late_probe_and_action():
    c = EOUController()
    frame(c, b"first")
    first = speculate(c)
    old = c.run
    assert c.hold_mutating_action("click")
    [cancel] = frame(c, b"second")
    assert cancel.kind == "cancel_speculation_and_merge" and cancel.spec_id == first.spec_id
    assert old.status == "cancelled_for_resume" and not old.held_actions
    second = speculate(c)
    assert not c.on_semantic_probe(first.utterance_id, evaluate_semantic_closure("停"))
    assert c.hold_mutating_action(first)
    [commit] = frame(c, ms=300)
    assert commit.spec_id == second.spec_id != first.spec_id
    assert commit.pcm16 == b"first__second___" and not commit.released_actions
    assert not frame(c)


@pytest.mark.parametrize("text", ["住手", "停一下别点", "停，别点", "Stop clicking", "别点了算了"])
def test_fast_stop_drops_writes(text):
    c = EOUController()
    frame(c, b"x")
    start = speculate(c)
    assert c.hold_mutating_action("delete")
    [commit] = c.on_semantic_probe(start.utterance_id, evaluate_semantic_closure(text))
    assert not commit.released_actions and c.run.status == "aborted"


def test_hard_cap_and_epoch_change():
    c = EOUController(max_utterance_ms=25_000)
    frame(c, b"x")
    start = speculate(c)
    assert c.hold_mutating_action("delete")
    assert not frame(c, b"new", epoch=2)
    assert not frame(c, b"old", epoch=1)
    assert not c.on_semantic_probe(start.utterance_id, evaluate_semantic_closure("stop"))
    for _ in range(1248):
        assert not frame(c, b"a", epoch=2)
    [commit] = frame(c, b"b", epoch=2)
    assert commit.pcm16 == b"new" + b"a" * 1248 + b"b"
    assert not commit.released_actions


def test_no_transcript_and_pre_probe_hold():
    c = EOUController()
    frame(c, b"a")
    assert c.hold_mutating_action("write")
    assert c.hold_mutating_action({"epoch": 0})
    [probe] = frame(c, ms=200)
    assert not c.on_semantic_probe(probe.utterance_id, evaluate_semantic_closure(""))
    [start] = frame(c, ms=100)
    assert not frame(c, ms=280)
    [commit] = frame(c)
    assert commit.released_actions == ("write",)
    assert c.hold_mutating_action({"spec_id": start.spec_id + 1})


@pytest.mark.parametrize("text,target", [("打开照片", 1100), ("这份文件", 1100), ("然后", 1600), ("先别", 1600)])
def test_long_pause_and_resume(text, target):
    c = EOUController()
    assert not frame(c, b"a", ms=3500)
    [probe] = frame(c, ms=200)
    assert not frame(c, ms=600)
    assert not frame(c, b"b", ms=60000)
    assert c.voiced_ms == 63500
    assert not c.on_semantic_probe(probe.utterance_id, evaluate_semantic_closure("停"))
    [probe] = frame(c, ms=200)
    assert not c.on_semantic_probe(probe.utterance_id, evaluate_semantic_closure(text))
    assert not frame(c, ms=target - 220)
    [commit] = frame(c)
    assert commit.kind == "commit_utterance" and commit.spec_id is None
    assert commit.pcm16 == b"a__b___"
    frame(c, b"x")
    assert c.voiced_ms == 20


@pytest.mark.parametrize("ending", ["不对", "不是", "改成", "换成", "或者说", "先别"])
def test_correction(ending):
    c = EOUController()
    frame(c, b"a", ms=2000)
    [probe] = frame(c, ms=200)
    assert not frame(c, ms=120)  # ASR is still pending at the speculative deadline.
    closure = evaluate_semantic_closure("帮我打开第二张，" + ending)
    assert closure.tier == "extend"
    assert not c.on_semantic_probe(probe.utterance_id, closure)
    assert not frame(c, ms=480)
    assert not frame(c, b"b", ms=2000)
    [probe] = frame(c, ms=200)
    full = evaluate_semantic_closure("帮我打开第二张，不对，第三张照片，先别收藏")
    assert full.tier == "complete"
    assert not c.on_semantic_probe(probe.utterance_id, full)
    [commit] = frame(c, ms=900)
    assert commit.pcm16 == b"a___b__"


def test_long_stop():
    c = EOUController()
    frame(c, b"x", ms=4000)
    [probe] = frame(c, ms=200)
    [commit] = c.on_semantic_probe(probe.utterance_id, evaluate_semantic_closure("别动"))
    assert commit.kind == "commit_utterance" and c.closure.is_stop_fastpath
