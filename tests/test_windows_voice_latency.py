"""Local speech scheduling. No microphone, model weights, gateway or desktop."""

import asyncio
import threading
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import pytest

from freefall.audio import windows_asr
from freefall.server import windows_ui


def test_prepare_local_only_once_and_match_language(monkeypatch):
    ready = threading.Event()
    model = NS(warm=AsyncMock(side_effect=ready.set))
    factory = Mock(side_effect=[model, object(), object()])
    monkeypatch.setattr(windows_asr, "recognizer", factory)
    monkeypatch.setattr(windows_ui, "_prepared_asr", None)
    monkeypatch.setenv("STARDIVE_LIVE", "1")
    monkeypatch.delenv("STARDIVE_WINDOWS_ASR", raising=False)
    windows_ui.prepare_asr()
    factory.assert_not_called()
    monkeypatch.setenv("STARDIVE_WINDOWS_ASR", windows_asr.SMALL)
    monkeypatch.setenv("STARDIVE_SPEECH_LANGUAGE", "zh")
    windows_ui.prepare_asr()
    assert ready.wait(3)
    assert windows_ui.take_asr(windows_asr.SMALL, "zh") is model
    assert windows_ui.take_asr(windows_asr.SMALL, "zh") is not model
    monkeypatch.setattr(windows_ui, "_prepared_asr", (windows_asr.SMALL, "zh", model))
    assert windows_ui.take_asr(windows_asr.SMALL, "en") is not model


def conversation():
    # No native models are needed for the scheduling checks.
    from freefall import live

    with (
        patch.dict("sys.modules", {"freefall.audio.windows_speaker": Mock()}),
        patch.object(live, "windows_speaker", None, create=True),
    ):
        from freefall.live.windows_speaker import SpeakerConversation

    agent = SpeakerConversation.__new__(SpeakerConversation)
    agent.ready = 1
    agent.generation = 5
    agent._serial = asyncio.Lock()
    agent._batch = True
    agent.s = NS(
        live=agent,
        mode="drive",
        target_app=None,
        capture_mode="screen",
        display=1,
        stopping=False,
        guard_tripped=lambda: False,
        job=None,
        turn_busy=lambda: False,
    )
    agent.scope = agent._scope()
    agent.closed = False
    agent.previous_job = agent.confirmation = None
    agent.speaker = NS(reference=object(), extract=Mock(), accepts=Mock(return_value=True))
    agent.vad = NS(in_utterance=True, quiet_tail=True, utterance=lambda: bytes(960))
    return agent


@pytest.mark.parametrize(("peak", "reuse"), [(0, True), (-64, True), (65, False), (-32768, False)])
def test_resumed_audio_never_uses_early_transcript(peak, reuse):
    agent = conversation()

    async def run():
        prefix = bytes(800)
        pcm = prefix + peak.to_bytes(2, "little", signed=True)
        agent._early = (3, prefix, asyncio.create_task(asyncio.sleep(0, result="early")))
        agent._recognize = AsyncMock(return_value="full")
        assert await agent._final_text(3, pcm) == ("early" if reuse else "full")
        assert agent._recognize.await_count == int(not reuse)
        assert agent._early is None

    asyncio.run(run())


@pytest.mark.parametrize(
    ("scores", "latest", "release"),
    [
        ([0.12, 0.2, 0.1], 1, True),
        ([0.12, 0.25, 0.1], 1, False),
        ([0.12, 0.1, 0.45], 1, False),
        ([None], 1, False),
        ([0.1, 0.1, 0.2], 2, False),
    ],
)
def test_background_requires_stable_negative_and_current_clip(scores, latest, release):
    agent = conversation()
    agent.ready = latest
    agent._notice = Mock()
    agent.speaker.similarity = Mock(side_effect=scores)
    agent.vad.drop_background = Mock(return_value=True)
    agent._submit_checked = AsyncMock()
    asyncio.run(agent._check_background(1, bytes(96000)))
    assert agent._submit_checked.await_count == int(release)
    assert agent.vad.drop_background.call_count == int(release)


@pytest.mark.parametrize("change", [None, "clip", "scope", "confirmation", "closed"])
def test_speaker_preview_keeps_the_original_scope_and_rechecks_the_clip(change):
    async def run():
        agent = conversation()
        agent._preview = agent._early = agent._probe = None
        agent._pause_samples = agent._preview_samples = agent.rate
        agent._pause_left = 0
        agent._pause_preview = agent._tested_pause = False
        agent._caption_seq = 3
        agent._spawn = asyncio.create_task
        agent._local_preview = AsyncMock()
        agent.local_asr = NS(transcribe=AsyncMock(return_value="draft"))
        scope = agent._preview_scope()
        agent._maybe_preview(960, scope)
        agent._maybe_preview(960, scope)
        if change == "clip":
            agent.ready += 1
        elif change == "scope":
            agent.s.display += 1
        elif change == "confirmation":
            agent.confirmation = "pending"
        elif change == "closed":
            agent.closed = True
        await asyncio.gather(agent._preview, agent._probe)
        agent._local_preview.assert_awaited_once_with(bytes(960), 3, scope)
        if change:
            assert agent._early is None
            agent.local_asr.transcribe.assert_not_called()
        else:
            assert await agent._early[2] == "draft"
            agent.local_asr.transcribe.assert_awaited_once()

    asyncio.run(run())
