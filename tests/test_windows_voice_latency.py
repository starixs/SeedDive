"""Local speech scheduling. No microphone, model weights, gateway or desktop."""

import threading
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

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
