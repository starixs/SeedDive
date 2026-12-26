"""Pinned ERes2NetV2. Installation is explicit and never runs on the audio path."""

from __future__ import annotations

import hashlib
import os
from http.client import HTTPException
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Protocol
from urllib.request import urlopen

if TYPE_CHECKING:
    import numpy as np

RATE = 16000
DIM = 192
THRESHOLD = 0.45
SPEAKER = "3dspeaker_speech_eres2netv2_sv_zh-cn_16k-common.onnx"


def default_threshold() -> float:
    raw = os.getenv("SKYDIVE_SPEAKER_THRESHOLD", "").strip()
    if raw:
        try:
            val = float(raw)
        except ValueError:
            pass
        else:
            if 0.25 <= val <= 0.95:
                return val
    return THRESHOLD


VAD = "silero_vad.onnx"
MODEL_SHA256 = "eda0bf86422a9725a3523d5a1d3d75dedf340664e0ba65cfc1c7b2a78b6cf0b5"
FIRERED = "firered_vad.onnx"
CMVN = "cmvn.json"
BUNDLED_FIRERED_DIR = "firered-vad"
FIRERED_BASE = "https://huggingface.co/Mazino0/fire-red-streaming-vad-onnx/resolve/main/"
MODELS = {
    SPEAKER: (
        MODEL_SHA256,
        "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/" + SPEAKER,
    ),
    VAD: (
        "2623a2953f6ff3d2c1e61740c6cdb7168133479b267dfef114a4a3cc5bdd788f",
        "https://raw.githubusercontent.com/snakers4/silero-vad/v5.1.2/src/silero_vad/data/" + VAD,
    ),
    FIRERED: ("e91eb229a5f7c91d76976b186d89fa0798141abd473bcc06113a67ccfcf401f6", FIRERED_BASE + FIRERED),
    CMVN: ("f3dabbc5d611fd2d73edadb0730909b4f03ac93538cff75c6a43c23f4cd771b4", FIRERED_BASE + CMVN),
}
MIRROR = "https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/models/windows-speaker"


class SpeakerModelUnavailableError(RuntimeError):
    pass


def model_urls(name: str) -> list[str]:
    base = os.getenv("FREEFALL_VOICE_MODEL_BASE", "").strip().rstrip("/")
    urls = [f"{base}/{name}"] if base else []
    upstream = MODELS[name][1]
    mirror = upstream.replace("huggingface.co", "hf-mirror.com") if name in (FIRERED, CMVN) else f"{MIRROR}/{name}"
    return list(dict.fromkeys([*urls, mirror, upstream]))


def model_dir(root: Path) -> Path:
    return root / "speaker-eres2netv2-v1"


def checked(root: Path, name: str) -> Path:
    return checked_file(model_dir(root), name)


def checked_file(directory: Path, name: str) -> Path:
    digest, _ = MODELS[name]
    path = directory / name
    try:
        with path.open("rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() == digest:
                return path
    except OSError as exc:
        raise SpeakerModelUnavailableError(f"Cannot open {name}") from exc
    raise SpeakerModelUnavailableError(f"SHA-256 mismatch: {name}")


def default_speaker_models_root() -> Path:
    from ..config import Config

    override = os.getenv("FREEFALL_MODELS_DIR")
    return Path(override) if override else Path(Config().data_dir) / "models"


def bundled_vad_dirs() -> list[Path]:
    """Candidate FireRedVAD directories shipped inside Contents/Resources/brain/models/."""
    import sys

    models = Path(sys.prefix).parent / "models"
    return [models / BUNDLED_FIRERED_DIR, models / "speaker-eres2netv2-v1"]


def firered_dir(root: Path | None = None) -> Path | None:
    """Return the first directory containing verified FireRedVAD weights (`firered_vad.onnx` + `cmvn.json`)."""
    override = os.getenv("SKYDIVE_FIRERED_VAD_DIR")
    candidates: list[Path] = []
    raw = [
        *([Path(override)] if override else []),
        *bundled_vad_dirs(),
        model_dir(root or default_speaker_models_root()),
    ]
    for cand in raw:
        if cand not in candidates:
            candidates.append(cand)
    for cand in candidates:
        try:
            checked_file(cand, FIRERED)
            checked_file(cand, CMVN)
            return cand
        except SpeakerModelUnavailableError:
            continue
    return None


def models_ready(root: Path) -> bool:
    try:
        checked(root, SPEAKER)
    except SpeakerModelUnavailableError:
        return False
    if firered_dir(root) is not None:
        return True
    try:
        checked(root, VAD)
    except SpeakerModelUnavailableError:
        return False
    return True


def prepare_models(
    root: Path,
    progress: Callable[[float], None] | None = None,
    *,
    names: tuple[str, ...] | None = None,
    on_download: Callable[[str, int, int | None], None] | None = None,
) -> None:
    directory = model_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    selected = [(name, MODELS[name]) for name in names] if names is not None else list(MODELS.items())
    total_models = max(1, len(selected))
    for index, (name, (digest, _)) in enumerate(selected):
        if progress:
            progress(index / total_models)
        try:
            checked(root, name)
            continue
        except SpeakerModelUnavailableError:
            pass
        for url in model_urls(name):
            try:
                with tempfile.TemporaryDirectory(dir=directory) as tmp:
                    path = Path(tmp) / name
                    sha = hashlib.sha256()
                    with urlopen(url, timeout=30) as response, path.open("wb") as out:
                        # HTTPResponse.length counts remaining bytes, so snapshot it before reading.
                        size = getattr(response, "length", None)
                        while chunk := response.read(1 << 20):
                            if out.tell() + len(chunk) > 128 << 20:
                                raise ValueError("Oversized model")
                            sha.update(chunk)
                            out.write(chunk)
                            if on_download:
                                on_download(name, out.tell(), size)
                            if progress and size:
                                fraction = min(out.tell() / size, 0.999)
                                progress((index + fraction) / total_models)
                    if sha.hexdigest() == digest:
                        path.replace(directory / name)
                        break
            except (OSError, ValueError, HTTPException):
                continue
        else:
            raise SpeakerModelUnavailableError(f"No verified download for {name}")
    if progress:
        progress(1.0)


class Extractor(Protocol):
    def __call__(self, samples: np.ndarray) -> np.ndarray | None: ...


def _numpy():
    try:
        import numpy as np
    except ImportError as exc:
        raise SpeakerModelUnavailableError("numpy is required for speaker verification") from exc
    return np


def _samples(pcm: bytes | np.ndarray) -> np.ndarray:
    np = _numpy()
    if isinstance(pcm, bytes):
        return np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
    if pcm.dtype != np.float32 or pcm.ndim != 1 or not np.isfinite(pcm).all():
        raise ValueError("Expected mono float32 or PCM16")
    return pcm


def _unit(vector: np.ndarray) -> np.ndarray:
    np = _numpy()
    v = np.asarray(vector, dtype=np.float32)
    norm = np.linalg.norm(v)
    if v.shape != (DIM,) or not np.isfinite(norm) or norm <= 0:
        raise ValueError("Invalid speaker embedding")
    return v / norm


def cosine_similarity(a: np.ndarray, b: np.ndarray) -> float:
    np = _numpy()
    return float(np.clip(_unit(a) @ _unit(b), -1, 1))


def _sherpa():
    try:
        import sherpa_onnx
    except (ImportError, OSError) as exc:
        raise SpeakerModelUnavailableError("sherpa_onnx is required for speaker verification") from exc
    return sherpa_onnx


class SpeakerEncoder:
    cosine_similarity = staticmethod(cosine_similarity)

    def __init__(
        self,
        root: Path | None = None,
        *,
        extractor: Extractor | None = None,
        voiced_samples: Callable[[np.ndarray], int] | None = None,
    ):
        self.root = root or default_speaker_models_root()
        self._extract = extractor or self._compute
        self._voiced = voiced_samples or self._count_speech
        self._engine = None

    def _compute(self, samples):
        if self._engine is None:
            sherpa = _sherpa()
            model = str(checked(self.root, SPEAKER))
            self._engine = sherpa.SpeakerEmbeddingExtractor(
                sherpa.SpeakerEmbeddingExtractorConfig(model=model, num_threads=2)
            )
        stream = self._engine.create_stream()
        stream.accept_waveform(sample_rate=RATE, waveform=samples)
        stream.input_finished()
        return self._engine.compute(stream) if self._engine.is_ready(stream) else None

    def _count_speech(self, samples):
        cand = firered_dir(self.root)
        if cand is not None:
            from .firered_vad import FireRedVAD

            np = _numpy()
            pcm16 = (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
            vad = FireRedVAD(cand)
            count = 0
            for start in range(0, len(pcm16) - 639, 640):
                if vad.feed(pcm16[start : start + 640]) >= 0.5:
                    count += 320
            return count
        sherpa = _sherpa()
        cfg = sherpa.VadModelConfig()
        cfg.silero_vad.model = str(checked(self.root, VAD))
        cfg.silero_vad.threshold = 0.70
        cfg.silero_vad.min_speech_duration = 0.096
        cfg.silero_vad.min_silence_duration = 0.32
        cfg.silero_vad.max_speech_duration = 35
        cfg.num_threads = 1
        vad = sherpa.VoiceActivityDetector(cfg, buffer_size_in_seconds=40)
        for start in range(0, len(samples), 512):
            vad.accept_waveform(samples[start : start + 512])
        vad.flush()
        count = 0
        while not vad.empty():
            count += len(vad.front.samples)
            vad.pop()
        return count

    def extract_16k(
        self, pcm16: bytes | np.ndarray, *, minimum_s: float = 0.85, allow_untrimmed_short: bool = False
    ) -> np.ndarray | None:
        np = _numpy()
        samples = _samples(pcm16)
        minimum = minimum_s * RATE
        if not 0 < minimum <= len(samples):
            return None
        active = np.flatnonzero(np.abs(samples) > 0.003)
        if not active.size:
            return None
        speech = samples[active[0] : active[-1] + 1]
        if len(speech) < minimum:
            # Keep quiet consonants in short VAD-gated segments without allowing zero-padded noise.
            if not allow_untrimmed_short:
                return None
            nz = np.flatnonzero(samples)
            if not nz.size or (nz[-1] - nz[0] + 1) < minimum:
                return None
            speech = samples[nz[0] : nz[-1] + 1]
        vector = self._extract(speech)
        if vector is None:
            return None
        try:
            return _unit(vector)
        except ValueError:
            return None

    def enroll_16k(
        self,
        pcm16: bytes | np.ndarray,
        *,
        min_duration_s: float = 4.0,
        max_duration_s: float = 15.0,
        min_voiced_s: float = 2.0,
    ) -> np.ndarray:
        samples = _samples(pcm16)
        if not min_duration_s <= len(samples) / RATE <= max_duration_s:
            raise ValueError("Invalid enrollment duration")
        if not 0 < min_voiced_s * RATE <= self._voiced(samples):
            raise ValueError("Insufficient speech")
        vector = self.extract_16k(samples, minimum_s=min_voiced_s)
        if vector is None:
            raise ValueError("Invalid enrollment speech")
        return vector
