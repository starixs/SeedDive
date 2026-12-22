"""Windows live gateway tests use fake frame receipts, no microphone, user input or remote services."""

import asyncio
import base64
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

from freefall.live.seed_realtime import SeedRealtimeBackend
from freefall.server.dispatch import _refresh_windows_mapping


def test_voice_output_is_text_only_and_waits_for_audio_end():
    async def run():
        b = SeedRealtimeBackend(api_key="placeholder")
        b.connect = AsyncMock()
        b._send = AsyncMock()
        b.close = AsyncMock()
        pcm = bytes([0, 1, 2, 3])
        b._receive = AsyncMock(
            side_effect=[
                {"type": "response.created"},
                {"type": "response.output_audio.delta", "delta": base64.b64encode(pcm).decode()},
                {"type": "response.output_audio.done"},
            ]
        )
        assert await b.render_reply("计算器已清零。") == pcm
        assert [c.args[0] for c in b._send.await_args_list] == [
            {"type": "input_audio_mute.commit"},
            {"type": "speech_text_buffer.commit", "text": "计算器已清零。"},
        ]
        b.close.assert_awaited_once()

    asyncio.run(run())


def test_expired_mapping_requires_a_complete_identical_image():
    original = NS(seq=1, jpeg=b"same", width=600, height=400, meta={"display": 1})
    latest = NS(seq=30, jpeg=b"same", width=600, height=400, meta={"display": 1}, t=5)
    s = NS(
        mapping_floor=15,
        ring=NS(newest=lambda: latest),
        desktop=Mock(),
        clock=NS(now=lambda: 5.2),
        frame_hold=lambda f: None,
    )
    item = {"seq": 1, "frame_seq": 1}
    assert _refresh_windows_mapping(s, original, item)
    assert item == {"seq": 30, "frame_seq": 30}
    for diff in ({"jpeg": b"changed"}, {"meta": {"display": 2}}, {"t": 0}, {"seq": 13}, {"width": 300}):
        s.ring.newest = lambda diff=diff: NS(**{**vars(latest), **diff})
        item = {"seq": 1, "frame_seq": 1}
        assert not _refresh_windows_mapping(s, original, item)
        assert item["frame_seq"] == 1


def test_only_single_activation_then_observation_is_read_only():
    from freefall.server.dispatch import _click_then_observe

    for task in ("请点击画面中间的按钮，然后告诉我背景变成了什么颜色。", "Click Start then tell me the result"):
        assert _click_then_observe(task)
    for task in (
        "点击两次，再告诉我",
        "点击输入框，输入内容再回答",
        "依次点击两处，查看结果",
        "Click twice then report",
    ):
        assert not _click_then_observe(task)


def test_readback_rejects_cross_channel_replays_and_old_answers_before_dispatch():
    from freefall.server.dispatch import SessionBrain

    async def run():
        for verb, seq in (("click", 11), ("el_press", 12), ("press", 12), ("done", 10), ("type", 11)):
            brain = NS(
                _observe_seq=10,
                _releasing=False,
                _lets_go=lambda c: False,
                _not_run=Mock(),
                executor=NS(s=NS(desktop=Mock())),
                feedback=[],
                interrupt=Mock(),
            )
            assessment = Mock()
            await SessionBrain._dispatch(brain, NS(verb=verb), None, NS(seq=seq), assessment)
            assessment.cancel.assert_called_once()
            brain.interrupt.assert_called_once_with("readback only")
            brain.executor.s.desktop.send.assert_called_once_with("readback_only")

    asyncio.run(run())


def test_readback_stops_after_one_correction_without_dispatch():
    from freefall.server.dispatch import SessionBrain

    brain = NS(_observe_seq=20, _readback_turns=2, killswitch=Mock())
    assert asyncio.run(SessionBrain._turn(brain, 4)) == (0, True)
    brain.killswitch.trigger.assert_called_once_with("no readback after click")


def test_late_old_capture_cannot_verify_a_windows_click():
    from freefall.server.dispatch import _after_input

    session = NS(frame_hold=lambda f: None)
    executor = NS(last_input_clock=(12, 6))
    frame = NS(seq=11, t=13, meta={"captured": 5})
    assert not _after_input(session, executor, frame, 10)
    frame.meta["captured"] = 7
    assert _after_input(session, executor, frame, 10)
    assert not _after_input(session, executor, frame, 11)
    session.frame_hold = lambda f: "stale"
    assert not _after_input(session, executor, frame, 10)
