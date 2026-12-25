"""Streaming FireRedVAD with Kaldi-compatible 16 kHz log mel features."""

from functools import lru_cache
import json
from pathlib import Path

from .speaker_embedding import CMVN, FIRERED, checked_file


def _numpy():
    import numpy as np

    return np


@lru_cache(maxsize=1)
def _tables():
    np = _numpy()
    bins = 1127 * np.log1p(np.arange(257) * (16000 / 512) / 700)
    edges = np.linspace(1127 * np.log1p(20 / 700), bins[-1], 82)
    distance = np.abs(bins[:, None] - edges[1:-1]) / (edges[1] - edges[0])
    filters = np.maximum(0, 1 - distance).astype(np.float32)
    window = (np.hanning(400) ** 0.85).astype(np.float32)
    return window, filters


def _fbank(samples):
    np = _numpy()
    window, filters = _tables()
    frames = np.lib.stride_tricks.sliding_window_view(samples, 400)[::160].copy()
    frames -= frames.mean(axis=1, keepdims=True)
    frames[:, 1:] -= 0.97 * frames[:, :-1]
    frames[:, 0] *= 0.03
    spectrum = np.fft.rfft(frames * window, n=512)
    power = (spectrum.real**2 + spectrum.imag**2).astype(np.float32)
    return np.log(np.maximum(power @ filters, np.finfo(np.float32).eps))


class FireRedVAD:
    def __init__(self, directory: Path):
        np = _numpy()
        model = checked_file(directory, FIRERED)
        stats = json.loads(checked_file(directory, CMVN).read_bytes())
        import onnxruntime as ort

        self.means = np.array(stats["means"], np.float32)
        self.scale = np.array(stats["inv_stddevs"], np.float32)
        options = ort.SessionOptions()
        options.intra_op_num_threads = options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(str(model), options, providers=["CPUExecutionProvider"])
        self.reset()

    def reset(self):
        np = _numpy()
        # Left padding makes both 10 ms steps causal from the first packet.
        self.overlap = np.zeros(240, np.float32)
        self.cache = {f"cache_{i}": np.zeros((1, 128, 10), np.float32) for i in range(8)}

    def feed(self, pcm16: bytes) -> float:
        np = _numpy()
        if len(pcm16) != 640:
            raise ValueError("expected 20 ms of 16 kHz PCM16")
        samples = np.concatenate((self.overlap, np.frombuffer(pcm16, "<i2")))
        features = (_fbank(samples) - self.means) * self.scale
        probs, *states = self.session.run(None, {"feat": features[None], **self.cache})
        self.cache = dict(zip(self.cache, states, strict=True))
        self.overlap[:] = samples[-240:]
        return float(probs[0, -1, 0])
