"""On-device Windows speaker matching. Never serialize audio or temporary references."""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path

import numpy as np
import sherpa_onnx as sherpa

from ..raixis_auth import _windows_session_bytes
from . import _bundled_audio_dir
from .vad import EnergyVAD

MODELS = _bundled_audio_dir() / "speaker_models"
CAM = "3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"
DIGESTS = {
    CAM: "e6af4d4c444f3dab01d991bb9b7d5af98eb979e329f6c8880a19d5553561ed25",
    "silero_vad.onnx": "2623a2953f6ff3d2c1e61740c6cdb7168133479b267dfef114a4a3cc5bdd788f",
}
RATE = 16000
DIM = 192
THRESHOLD = 0.45
VAD_THRESHOLD = 0.70


def checked(name):
    path = MODELS / name
    if hashlib.sha256(path.read_bytes()).hexdigest() != DIGESTS[name]:
        raise ValueError("Invalid speaker model")
    return str(path)


def resample(pcm):
    # 24 kHz capture -> 16 kHz mono, preserving the original clip for ASR.
    data = np.frombuffer(pcm, dtype="<i2").astype("float32") / 32768
    x = data[: len(data) // 3 * 3].reshape(-1, 3)
    return np.column_stack(((2 * x[:, 0] + x[:, 1]) / 3, (x[:, 1] + 2 * x[:, 2]) / 3)).ravel()


def detector():
    cfg = sherpa.VadModelConfig()
    cfg.silero_vad.model = checked("silero_vad.onnx")
    cfg.silero_vad.threshold = VAD_THRESHOLD
    cfg.silero_vad.min_speech_duration = 0.096
    cfg.silero_vad.min_silence_duration = 0.32
    cfg.silero_vad.max_speech_duration = 35
    cfg.num_threads = 1
    return sherpa.VoiceActivityDetector(cfg, buffer_size_in_seconds=40)


class SpeechGate(EnergyVAD):
    """Keep only verified speech onsets. Never interrupt on energy alone."""

    def __init__(self, original):
        super().__init__(rate=original.rate, hangover_ms=original.hangover_ms, max_utterance_s=original.max_utterance_s)
        self.model = detector()
        self.tail = b""
        self.unvoiced = 0

    @property
    def in_utterance(self):
        return self._active

    def _onset_ready(self, db):
        return self.model.is_speech_detected() and super()._onset_ready(db)

    @property
    def clip_samples(self):
        return len(self._buf) // 2

    @property
    def quiet_tail(self):
        # A possible endpoint can start local work, never commit a phrase.
        return self._active and self.unvoiced > 0 and self._silent_samples * 1000 >= 360 * self.rate

    def drop_background(self, checked_bytes):
        """End only a rejected clip. Keep the overlap so a new onset isn't clipped."""
        if not self._active or not 0 <= len(self._buf) - checked_bytes <= self.rate * 2 // 5:
            return False
        block = self.rate * 2 // 25
        tail = self._buf[-block * self.pre_blocks :]
        self.clear_utterance()
        for i in range(0, len(tail), block):
            packet = bytes(tail[i : i + block])
            self._pre.append(packet)
            self.model.accept_waveform(resample(packet))
        return True

    def feed(self, pcm, **kwargs):
        raw = self.tail + pcm
        self.tail = raw[len(raw) // 6 * 6 :]
        if len(raw) >= 6:
            self.model.accept_waveform(resample(raw))
        while not self.model.empty():
            self.model.pop()
        events = super().feed(pcm, **kwargs)
        if self._active and not self.model.is_speech_detected():
            self.unvoiced += len(pcm) // 2
            if self.unvoiced * 1000 >= max(120, self.hangover_ms - 320) * self.rate:
                events.extend(self.flush())
                self.clear_utterance()
        else:
            self.unvoiced = 0
        return events

    def clear_utterance(self):
        super().clear_utterance()
        self.model.reset()
        self.tail = b""
        self.unvoiced = 0


def profile_path():
    return Path.home() / ".stardive" / "speaker-cam-v1.bin"


def read_profile():
    raw = _windows_session_bytes(profile_path().read_bytes(), protect=False)
    v = np.frombuffer(raw, "<f4").copy()
    if v.size != DIM or not np.isclose(np.linalg.norm(v), 1.0, atol=0.001):
        raise ValueError("Invalid speaker profile")
    return v


def save_profile(vector):
    path = profile_path()
    path.parent.mkdir(exist_ok=True)
    protected = _windows_session_bytes(vector.astype("<f4").tobytes(), protect=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temp.write(protected)
    try:
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


class Speaker:
    def __init__(self, saved=False):
        self.engine = sherpa.SpeakerEmbeddingExtractor(
            sherpa.SpeakerEmbeddingExtractorConfig(model=checked(CAM), num_threads=2)
        )
        self.reference = read_profile() if saved else None

    def extract(self, pcm, *, minimum):
        samples = resample(pcm)
        # Trim quiet edges. Never pad short commands to fake sufficient evidence.
        active = np.flatnonzero(np.abs(samples) > 0.006)
        if not len(active):
            return None
        x = samples[active[0] : active[-1] + 1]
        if len(x) < RATE * minimum:
            return None
        stream = self.engine.create_stream()
        stream.accept_waveform(sample_rate=RATE, waveform=x)
        stream.input_finished()
        if not self.engine.is_ready(stream):
            return None
        v = np.asarray(self.engine.compute(stream), dtype="float32")
        norm = np.linalg.norm(v)
        if v.size != DIM or not np.isfinite(norm) or norm <= 0:
            return None
        return v / norm

    def similarity(self, vector):
        return None if self.reference is None or vector is None else float(self.reference @ vector)

    def accepts(self, vector):
        score = self.similarity(vector)
        return vector is not None and (score is None or score >= THRESHOLD)

    def clear(self):
        if self.reference is not None:
            self.reference.fill(0)
            self.reference = None


def enroll(pcm):
    if not 4 * 48000 <= len(pcm) <= 15 * 48000 or len(pcm) % 2:
        raise ValueError("Invalid enrollment duration")
    vad = detector()
    samples = resample(pcm)
    # Feed one Silero window at a time so the detector records both endpoints.
    for start in range(0, len(samples), 512):
        vad.accept_waveform(samples[start : start + 512])
    vad.flush()
    voiced = 0
    while not vad.empty():
        voiced += len(vad.front.samples)
        vad.pop()
    if voiced < RATE * 2:
        raise ValueError("Insufficient speech")
    vector = Speaker().extract(pcm, minimum=2.0)
    if vector is None:
        raise ValueError("Insufficient speech")
    save_profile(vector)
