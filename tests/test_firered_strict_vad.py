"""Regression tests for strict FireRedVAD (zero degradation) and ORT C API bridge."""

from __future__ import annotations

import pytest

from freefall.audio import speaker_embedding as se
from freefall.audio.silero import SileroDetector
from freefall.config import Config
from freefall.server.session import LiveStartError, Session
from freefall.skydive.audio_gate import AudioGate


class _FakeWS:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, raw) -> None:
        if isinstance(raw, str):
            self.sent.append(raw)


def test_firered_strict_no_degradation_forbids_silero_and_energy(tmp_path, monkeypatch):
    """Scheme A: strict FireRedVAD must never degrade to Silero v5 or RMS/ZCR energy heuristics."""
    # 1. Missing FireRedVAD weights -> unavailable, never falls back to Silero even if silero_vad.onnx exists.
    only_silero = tmp_path / "only-silero"
    only_silero.mkdir()
    (only_silero / se.VAD).write_bytes(b"fake-silero")
    monkeypatch.setenv("SKYDIVE_FIRERED_VAD_DIR", str(only_silero))
    monkeypatch.setenv("SKYDIVE_SILERO_ONNX", str(only_silero / se.VAD))
    monkeypatch.setattr(se, "bundled_vad_dirs", lambda: [tmp_path / "no-bundled"])
    det = SileroDetector(require_firered=True)
    assert not det.available and det.backend == "unavailable" and "FireRed" in det.reason

    # 2. AudioGate(allow_fallback=False) refuses unavailable detector at construction.
    with pytest.raises(RuntimeError, match="FireRedVAD required"):
        AudioGate(det, allow_fallback=False)

    # 3. AudioGate(allow_fallback=False) refuses runtime degradation when inference fails.
    def boom(_samples):
        raise ValueError("boom")

    failing_det = SileroDetector(probability=boom)
    strict_gate = AudioGate(failing_det, clock=lambda: 0.04, allow_fallback=False)
    with pytest.raises(RuntimeError):
        strict_gate.feed_packet(bytes(640), 0.02)
        strict_gate.feed_packet(bytes(640), 0.04)

    # 4. Production Session._real_make_macos_audio_gate and _real_make_windows_audio_gate
    # both fail closed with LiveStartError (zero degradation on both platforms).
    ws = _FakeWS()
    s = Session(Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), ws)
    s.owner = True
    s.platform = "macos"
    with pytest.raises(LiveStartError, match="FireRedVAD"):
        s._real_make_macos_audio_gate(None)
    s.platform = "windows"
    with pytest.raises(LiveStartError, match="FireRedVAD"):
        s._real_make_windows_audio_gate(None)


def test_bundled_vad_dirs_targets_models_firered_dir():
    """bundled_vad_dirs searches Contents/Resources/brain/models/firered-vad first."""
    dirs = se.bundled_vad_dirs()
    assert len(dirs) == 2
    assert dirs[0].name == se.BUNDLED_FIRERED_DIR
    assert dirs[0].parent.name == "models"


def test_windows_ort_c_bridge_registers_and_closes_dll_directory(tmp_path, monkeypatch):
    """On Windows, _OrtCBridgeSession adds the DLL parent dir before CDLL and closes the cookie."""
    import ctypes
    import os
    import sys

    from freefall.audio import firered_vad as fv

    fake_dll = tmp_path / "onnxruntime.dll"
    fake_dll.write_bytes(b"")
    events: list[tuple[str, str]] = []

    class _Cookie:
        def close(self):
            events.append(("close", str(tmp_path)))

    def fake_add_dll_directory(path: str):
        events.append(("add", path))
        return _Cookie()

    def fake_cdll(path: str):
        events.append(("cdll", path))
        raise OSError("synthetic load failure")

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(os, "add_dll_directory", fake_add_dll_directory, raising=False)
    monkeypatch.setattr(ctypes, "CDLL", fake_cdll)
    with pytest.raises(OSError, match="synthetic load failure"):
        fv._OrtCBridgeSession(b"model", lib_path=fake_dll)
    assert events == [("add", str(tmp_path)), ("cdll", str(fake_dll)), ("close", str(tmp_path))]
