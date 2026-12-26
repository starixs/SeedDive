"""Streaming FireRed or Silero VAD, with optional native runtimes loaded on demand."""

from __future__ import annotations

import hashlib
import math
import os
import struct
from pathlib import Path
from typing import TYPE_CHECKING, Callable

if TYPE_CHECKING:
    from numpy import ndarray

# Same release as audio/windows_speaker.py, without importing the Windows runtime.
SHA256 = "2623a2953f6ff3d2c1e61740c6cdb7168133479b267dfef114a4a3cc5bdd788f"


class _Sherpa:
    def __init__(self, path: Path):
        import sherpa_onnx as sherpa

        cfg = sherpa.VadModelConfig()
        cfg.silero_vad.model = str(path)
        cfg.silero_vad.min_speech_duration = 0.064
        cfg.silero_vad.min_silence_duration = 0.032
        cfg.silero_vad.max_speech_duration = 3600
        cfg.num_threads = 1
        self.vad = sherpa.VoiceActivityDetector(cfg, buffer_size_in_seconds=40)

    def __call__(self, samples):
        self.vad.accept_waveform(samples)
        while not self.vad.empty():
            self.vad.pop()
        return float(self.vad.is_speech_detected())

    def reset(self):
        self.vad.reset()


class _Ort:
    def __init__(self, model: bytes):
        import numpy as np
        import onnxruntime as ort

        self.session = ort.InferenceSession(model, providers=["CPUExecutionProvider"])
        inputs = {x.name: x.shape for x in self.session.get_inputs()}
        outputs = {x.name for x in self.session.get_outputs()}
        if inputs.keys() == {"input", "state", "sr"} and outputs == {"output", "stateN"}:
            self.states = {"state": "stateN"}
        elif inputs.keys() == {"input", "h", "c", "sr"} and outputs == {"output", "hn", "cn"}:
            self.states = {"h": "hn", "c": "cn"}
        else:
            raise ValueError("unsupported Silero signature")
        self.sr = np.array([16000] if inputs["sr"] else 16000, dtype=np.int64)
        self.hidden = {k: np.zeros((2, 1, inputs[k][-1]), np.float32) for k in self.states}
        self.context = np.zeros(64 if "state" in self.states else 0, np.float32)

    def reset(self):
        self.context.fill(0)
        for state in self.hidden.values():
            state.fill(0)

    def __call__(self, samples):
        import numpy as np

        audio = np.concatenate((self.context, samples))[None, :]
        prob, *states = self.session.run(
            ["output", *self.states.values()], {"input": audio, "sr": self.sr, **self.hidden}
        )
        self.hidden.update(zip(self.states, states, strict=True))
        if self.context.size:
            self.context[:] = samples[-64:]
        return float(prob.item())


class SileroDetector:
    def __init__(
        self,
        model_path: str | Path | None = None,
        *,
        probability: Callable | None = None,
        require_firered: bool = False,
    ):
        self.backend = "unavailable"
        self.reason = ""
        self._buffer = bytearray()
        self._last = 0.0
        self._infer = probability
        if probability is not None:
            self.backend = "injected"
            return
        errors = []
        if model_path is None:
            from .firered_vad import FireRedVAD
            from .speaker_embedding import VAD, bundled_vad_dirs, default_speaker_models_root, model_dir

            directory = model_dir(default_speaker_models_root())
            override = os.getenv("SKYDIVE_FIRERED_VAD_DIR")
            raw_candidates = [
                *([Path(override)] if override else []),
                *bundled_vad_dirs(),
                directory,
            ]
            candidates: list[Path] = []
            for cand in raw_candidates:
                if cand not in candidates:
                    candidates.append(cand)
            for candidate in candidates:
                try:
                    self._infer = FireRedVAD(candidate)
                    self.backend = "firered"
                    return
                except Exception as exc:
                    errors.append(f"FireRed: {type(exc).__name__}")
            if require_firered:
                self.reason = ", ".join(errors) or "FireRedVAD unavailable"
                return
            paths = [directory / VAD, Path.home() / ".local/share/stardive" / VAD]
            if override := os.getenv("SKYDIVE_SILERO_ONNX"):
                paths.insert(0, Path(override))
        elif require_firered:
            from .firered_vad import FireRedVAD

            cand = Path(model_path)
            try:
                self._infer = FireRedVAD(cand)
                self.backend = "firered"
                return
            except Exception as exc:
                self.reason = f"FireRed: {type(exc).__name__}"
                return
        else:
            paths = [Path(model_path)]
        for path in paths:
            try:
                model = path.read_bytes()
            except OSError as exc:
                errors.append(type(exc).__name__)
                continue
            if hashlib.sha256(model).hexdigest() != SHA256:
                errors.append("Silero SHA-256 mismatch")
                continue
            for name, factory, source in (("sherpa_onnx", _Sherpa, path), ("onnxruntime", _Ort, model)):
                try:
                    self._infer = factory(source)
                    self.backend = name
                    return
                except Exception as exc:
                    errors.append(f"{name}: {type(exc).__name__}")
        self.reason = ", ".join(errors)

    @property
    def available(self) -> bool:
        return self.backend != "unavailable"

    def reset(self):
        self._buffer.clear()
        self._last = 0.0
        if hasattr(self._infer, "reset"):
            self._infer.reset()

    def feed(self, pcm16: bytes) -> float:
        if not self.available:
            raise RuntimeError(self.reason)
        self._buffer.extend(pcm16)
        try:
            step = 640 if self.backend == "firered" else 1024
            while len(self._buffer) >= step:
                packet = bytes(self._buffer[:step])
                del self._buffer[:step]
                if self.backend == "firered":
                    self._last = self._infer.feed(packet)
                else:
                    samples: list[float] | ndarray
                    try:
                        import numpy as np
                    except ImportError:
                        if self.backend != "injected":
                            raise
                        # Injected detectors are plain callables; keep them
                        # usable with the base install, which has no numpy.
                        samples = [v / 32768 for v in struct.unpack(f"<{len(packet) // 2}h", packet)]
                    else:
                        samples = np.frombuffer(packet, dtype="<i2").astype(np.float32) / 32768
                    self._last = float(self._infer(samples))
                if not math.isfinite(self._last) or not 0 <= self._last <= 1:
                    raise ValueError("invalid probability")
        except Exception as exc:
            self.reason = f"{self.backend} inference: {type(exc).__name__}"
            self.backend = "unavailable"
            self._infer = None
            raise RuntimeError(self.reason) from None
        return self._last
