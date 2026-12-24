"""Local processing for the Windows WebView's PCM16 microphone. No audio is saved."""

from __future__ import annotations

import hashlib
import os
import ssl
import threading
from collections import deque
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import URLError
from urllib.request import Request, urlopen

import numpy as np
import sherpa_onnx as so

from ..raixis_auth import _windows_session_bytes
from . import _bundled_audio_dir

RATE = 24_000
PACKET = 2048
OSS_VOICE_MODEL_BASE = "https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/models/windows-voice"
MODELS = {
    "silero_vad.onnx": (
        "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx",
        "9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6",
    ),
    "cam.onnx": (
        "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/"
        "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx",
        "53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b",
    ),
    "turns.onnx": (
        "https://huggingface.co/csukuangfj/sherpa-onnx-pyannote-segmentation-3-0/resolve/main/model.int8.onnx",
        "d582f4b4c6b48205de7e0643c57df0df5615a3c176189be3fc461e9d18827b5d",
    ),
}
MODEL_FALLBACKS = {
    "silero_vad.onnx": (f"{OSS_VOICE_MODEL_BASE}/silero_vad.onnx",),
    "cam.onnx": (f"{OSS_VOICE_MODEL_BASE}/cam.onnx",),
    "turns.onnx": (
        f"{OSS_VOICE_MODEL_BASE}/turns.onnx",
        "https://hf-mirror.com/csukuangfj/sherpa-onnx-pyannote-segmentation-3-0/resolve/main/model.int8.onnx",
    ),
}
HOME = Path.home() / ".stardive" / "voice-filter-v1"
BUNDLED = _bundled_audio_dir() / "voice_assets"


def _tls_context() -> ssl.SSLContext:
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def model_urls(name: str, environ: dict[str, str] | None = None) -> list[str]:
    """Ordered download URLs for `name`: China/official mirror fallbacks plus upstream (always SHA-256 verified)."""
    env = os.environ if environ is None else environ
    upstream = MODELS[name][0]
    urls: list[str] = []
    override_base = (env.get("FREEFALL_VOICE_MODEL_BASE") or "").strip().rstrip("/")
    if override_base:
        urls.append(f"{override_base}/{name}")
    hf_override = (env.get("FREEFALL_HF_ENDPOINT") or env.get("HF_ENDPOINT") or "").strip().rstrip("/")
    if hf_override and upstream.startswith("https://huggingface.co/"):
        urls.append(hf_override + upstream[len("https://huggingface.co") :])
    urls.extend(MODEL_FALLBACKS.get(name, ()))
    urls.append(upstream)
    return list(dict.fromkeys(urls))


class AudioError(Exception):
    pass


def atomic_write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with temp:
            temp.write(content)
        os.replace(temp.name, path)
    finally:
        Path(temp.name).unlink(missing_ok=True)


def model(folder, name, *, download=False):
    _, digest = MODELS[name]
    path = folder / name
    if path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() == digest:
        return str(path)
    if not download:
        raise AudioError("本地音频模型缺失或校验失败，请重新安装或重新准备声纹模型。")
    ctx = _tls_context()
    last_err: Exception | None = None
    saw_mismatch = False
    for url in model_urls(name):
        try:
            req = Request(url, headers={"User-Agent": "StarDive-model-fetch"})
            with urlopen(req, timeout=40, context=ctx) as response:
                data = response.read(32_000_001)
        except (OSError, URLError) as exc:
            last_err = exc
            continue
        if hashlib.sha256(data).hexdigest() != digest:
            saw_mismatch = True
            continue
        atomic_write(path, data)
        return str(path)
    if saw_mismatch and last_err is None:
        raise AudioError("音频模型校验失败，未使用下载内容。")
    raise AudioError("无法下载本地音频模型，请检查网络连接后重试。") from last_err


def profile(action, pcm=None, enabled=None):
    path = HOME / "profile.bin"
    if action == "prepare":
        for name in ("cam.onnx", "turns.onnx"):
            model(HOME, name, download=True)
    elif action == "delete":
        path.unlink(missing_ok=True)
    elif action == "enroll":
        if not pcm or len(pcm) % 2 or not 6 * RATE * 2 <= len(pcm) <= 15 * RATE * 2:
            raise AudioError("请在安静环境中连续朗读 8 至 12 秒。")
        vector = Microphone(enrolling=True).enroll(pcm)
        # Enrollment never enables filtering implicitly. Keep a single protected template.
        save(False, vector)
    elif action == "toggle" and type(enabled) is bool:
        _, vector = load()
        if vector is None:
            raise AudioError("请先录制个人声纹。")
        if enabled:
            Speakers()
        save(enabled, vector)
    elif action != "status":
        raise AudioError("无效的声纹操作。")
    try:
        active, vector = load()
    except Exception:
        return dict(enrolled=True, enabled=False, broken=True)
    return dict(enrolled=vector is not None, enabled=active)


def save(enabled, vector):
    payload = bytes([int(enabled)]) + vector.astype("<f4").tobytes()
    atomic_write(HOME / "profile.bin", _windows_session_bytes(payload, protect=True))


def load():
    try:
        encrypted = (HOME / "profile.bin").read_bytes()
    except FileNotFoundError:
        return False, None
    raw = _windows_session_bytes(encrypted, protect=False)
    vector = np.frombuffer(raw[1:], dtype="<f4")
    if raw[:1] not in (b"\x00", b"\x01") or vector.size != 192 or not np.isclose(np.linalg.norm(vector), 1):
        raise AudioError("声纹档案损坏，请删除后重新录制。")
    return bool(raw[0]), vector


def enhance(pcm):
    # Leave ordinary speech alone. A single impulse must not determine mic gain.
    x = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
    peak = np.percentile(np.abs(x), 99.9)
    if 0 < peak < 0.08:
        x *= min(32, 0.25 / peak)
    return x


def mono16(x):
    # Low-pass then convert 24 kHz to 16 kHz, keeping the original samples for ASR.
    p = np.pad(x, (1, 2 + (-len(x)) % 3))
    smooth = (p[:-2] + 2 * p[1:-1] + p[2:]) / 4
    return np.column_stack((smooth[:-1:3], (smooth[1::3] + smooth[2::3]) * 0.5)).ravel()[: len(x) * 2 // 3]


class Speakers:
    def __init__(self):
        emb = so.SpeakerEmbeddingExtractorConfig(model=model(HOME, "cam.onnx"), num_threads=2)
        self.encoder = so.SpeakerEmbeddingExtractor(emb)
        self.turns = so.OfflineSpeakerDiarization(
            so.OfflineSpeakerDiarizationConfig(
                segmentation=so.OfflineSpeakerSegmentationModelConfig(
                    pyannote=so.OfflineSpeakerSegmentationPyannoteModelConfig(model=model(HOME, "turns.onnx")),
                    num_threads=2,
                ),
                embedding=emb,
                min_duration_on=0.5,
                clustering=so.FastClusteringConfig(num_clusters=-1, threshold=0.5),
            )
        )

    def vector(self, speech):
        stream = self.encoder.create_stream()
        stream.accept_waveform(16000, speech)
        stream.input_finished()
        if not self.encoder.is_ready(stream):
            return None
        value = np.asarray(self.encoder.compute(stream), dtype=np.float32)
        norm = np.linalg.norm(value)
        if not np.isfinite(norm) or norm < 1e-6 or value.size != 192:
            return None
        return value / norm

    def single(self, x, owner=None):
        # Clustering can split one voice into multiple overlapping labels.
        # Require an independent match for every cluster or reject the whole phrase.
        turns = self.turns.process(x).sort_by_start_time()
        labels = {t.speaker for t in turns}
        if len(labels) <= 1 or owner is None:
            return len(labels) == 1
        for label in labels:
            parts = [x[int(t.start * 16000) : int(t.end * 16000)] for t in turns if t.speaker == label]
            samples = np.concatenate(parts)
            if len(samples) < 8000:
                return False
            vector = self.vector(samples)
            if vector is None or float(owner @ vector) < 0.5:
                return False
        return True


class Microphone:
    def __init__(self, *, enrolling=False):
        self.lock = threading.Lock()
        # Gateway calls have their own session/saved/off policy and model.
        gateway = os.environ.get("STARDIVE_GATEWAY_MIC") == "1"
        active, vector = (False, None) if enrolling or gateway else load()
        self.owner = vector if active else None
        self.speakers = Speakers() if enrolling or active else None
        self.config = so.VadModelConfig()
        self.config.silero_vad.model = model(BUNDLED, "silero_vad.onnx")
        self.config.silero_vad.threshold = 0.45
        self.config.silero_vad.min_silence_duration = 0.30
        self.config.silero_vad.min_speech_duration = 0.20
        self.config.silero_vad.max_speech_duration = 30
        self.config.sample_rate = 16000
        self.config.num_threads = 1
        self.vad = so.VoiceActivityDetector(self.config, buffer_size_in_seconds=40)

    def speech(self, samples):
        self.vad.reset()
        for i in range(0, len(samples), 512):
            self.vad.accept_waveform(samples[i : i + 512])
        self.vad.flush()
        pieces = []
        while not self.vad.empty():
            pieces.append(np.asarray(self.vad.front.samples, dtype=np.float32))
            self.vad.pop()
        return np.concatenate(pieces) if pieces else np.empty(0, np.float32)

    def enroll(self, pcm):
        x = mono16(enhance(pcm))
        speech = self.speech(x)
        if len(speech) < 6 * 16000 or not self.speakers.single(x):
            raise AudioError("请保持一个人说话，至少录到 6 秒清晰人声。")
        vector = self.speakers.vector(speech)
        if vector is None:
            raise AudioError("无法提取声纹，请重录。")
        return vector

    def process(self, pcm):
        # Confirmation and transcription can overlap. Never share ONNX state concurrently.
        with self.lock:
            return self._process(pcm)

    def _process(self, pcm):
        x = enhance(pcm)
        samples = mono16(x)
        speech = self.speech(samples)
        if not len(speech):
            return b""
        if self.owner is not None:
            if len(speech) < 8000 or not self.speakers.single(samples, self.owner):
                return b""
            current = self.speakers.vector(speech)
            if current is None or float(self.owner @ current) < 0.35:
                return b""
        return np.clip(x * 32768, -32768, 32767).astype("<i2").tobytes()


class LiveInput:
    """Sliding context across packet boundaries. Output each central block only once."""

    def __init__(self, mic, *, speaker=None, notify=None):
        self.mic = mic
        self.speaker = speaker
        self.notify = notify
        self.last_notice = None
        self.silence = bytes(PACKET)
        self.pending = []
        self.ready = deque()
        self.window = 12 if mic.owner is not None or speaker is not None else 6
        self.context = 18 if mic.owner is not None or speaker is not None else 6
        self.history = [self.silence] * max(12, self.context)

    def push(self, packet):
        if len(packet) != PACKET:
            raise AudioError("无效的麦克风数据。")
        self.pending.append(packet)
        if len(self.pending) == self.window + self.context:
            raw = b"".join(self.history + self.pending)
            audio = self.mic.process(raw) or bytes(len(raw))
            start = len(self.history) * PACKET
            stop = start + self.window * PACKET
            if self.speaker is not None and any(audio[start:stop]):
                # Hosted audio never enters ArkConversation._check_clip. Check
                # each central block locally before feeding the wake detector.
                first = self.speaker.reference is None
                vector = self.speaker.extract(audio, minimum=0.85 if first else 0.32)
                if not self.speaker.accepts(vector):
                    audio = bytes(len(raw))
                    notice = "short" if vector is None else "other"
                elif first:
                    self.speaker.reference = vector
                    notice = "locked"
                else:
                    notice = "matched"
                if self.notify and self.last_notice != notice:
                    self.notify("speaker", state=notice)
                self.last_notice = notice
            self.ready.extend(audio[i : i + PACKET] for i in range(start, stop, PACKET))
            self.history = (self.history + self.pending[: self.window])[-len(self.history) :]
            del self.pending[: self.window]
        return self.ready.popleft() if self.ready else self.silence
