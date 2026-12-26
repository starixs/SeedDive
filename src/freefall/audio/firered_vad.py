"""Streaming FireRedVAD with Kaldi-compatible 16 kHz log mel features.

Runs on Python `onnxruntime` when installed, or directly through the standard
ONNX Runtime C API v17 exposed by `sherpa_onnx`'s bundled `libonnxruntime`
shared library (zero duplicate DMG wheels, zero degradation).
"""

from __future__ import annotations

import ctypes
from functools import lru_cache
import importlib.util
import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from .speaker_embedding import CMVN, FIRERED, checked_file

if TYPE_CHECKING:
    import numpy as np


def _numpy():
    import numpy as np

    return np


_ORT_API_VERSION = 17
_ORT_LOGGING_LEVEL_ERROR = 3
_ORT_ARENA_ALLOCATOR = 1
_ORT_MEM_TYPE_DEFAULT = 0
_ONNX_TENSOR_FLOAT = 1

# Exact append-only slot indices in `struct OrtApi` (ONNX Runtime C API v17+).
_SLOT_GET_ERROR_MESSAGE = 2
_SLOT_CREATE_ENV = 3
_SLOT_CREATE_SESSION_FROM_ARRAY = 8
_SLOT_RUN = 9
_SLOT_CREATE_SESSION_OPTIONS = 10
_SLOT_SET_INTRA_OP_NUM_THREADS = 24
_SLOT_SET_INTER_OP_NUM_THREADS = 25
_SLOT_CREATE_TENSOR_WITH_DATA = 49
_SLOT_GET_TENSOR_MUTABLE_DATA = 51
_SLOT_GET_DIMENSIONS_COUNT = 61
_SLOT_GET_DIMENSIONS = 62
_SLOT_GET_TENSOR_TYPE_AND_SHAPE = 65
_SLOT_CREATE_CPU_MEMORY_INFO = 69
_SLOT_RELEASE_ENV = 92
_SLOT_RELEASE_STATUS = 93
_SLOT_RELEASE_MEMORY_INFO = 94
_SLOT_RELEASE_SESSION = 95
_SLOT_RELEASE_VALUE = 96
_SLOT_RELEASE_TENSOR_TYPE_AND_SHAPE_INFO = 99
_SLOT_RELEASE_SESSION_OPTIONS = 100

_INPUT_NAMES = (b"feat", *(f"cache_{i}".encode("ascii") for i in range(8)))
_OUTPUT_NAMES = (b"probs", *(f"new_cache_{i}".encode("ascii") for i in range(8)))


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


def _find_ort_shared_library() -> Path | None:
    """Locate bundled `libonnxruntime` inside `sherpa_onnx` or `onnxruntime`."""
    patterns = (
        ("onnxruntime.dll",)
        if sys.platform == "win32"
        else ("libonnxruntime*.dylib",)
        if sys.platform == "darwin"
        else ("libonnxruntime.so*",)
    )
    for pkg in ("sherpa_onnx", "onnxruntime"):
        spec = importlib.util.find_spec(pkg)
        if spec is None:
            continue
        roots: list[Path] = []
        if spec.submodule_search_locations:
            roots.extend(Path(loc) for loc in spec.submodule_search_locations)
        elif spec.origin:
            roots.append(Path(spec.origin).parent)
        for root in roots:
            for pattern in patterns:
                for candidate in sorted(root.rglob(pattern)):
                    if candidate.is_file() and not candidate.name.endswith(".dSYM"):
                        return candidate
    return None


class _OrtApiBase(ctypes.Structure):
    _fields_ = [
        ("GetApi", ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_uint32)),
        ("GetVersionString", ctypes.CFUNCTYPE(ctypes.c_char_p)),
    ]


class _OrtCBridgeSession:
    """Minimal ONNX Runtime C API v17 session for FireRedVAD over `libonnxruntime`."""

    def __init__(self, model_bytes: bytes, *, lib_path: Path | None = None):
        resolved = lib_path or _find_ort_shared_library()
        if resolved is None:
            raise RuntimeError("No bundled libonnxruntime shared library available for FireRedVAD")
        dll_dir = None
        if sys.platform == "win32" and hasattr(os, "add_dll_directory"):
            dll_dir = os.add_dll_directory(str(resolved.parent))
        try:
            lib = ctypes.CDLL(str(resolved))
        finally:
            if dll_dir is not None:
                dll_dir.close()
        lib.OrtGetApiBase.restype = ctypes.POINTER(_OrtApiBase)
        base_ptr = lib.OrtGetApiBase()
        if not base_ptr:
            raise RuntimeError("OrtGetApiBase returned NULL")
        api_ptr = base_ptr.contents.GetApi(_ORT_API_VERSION)
        if not api_ptr:
            raise RuntimeError(f"ONNX Runtime C API v{_ORT_API_VERSION} unavailable")
        table = (ctypes.c_void_p * 104).from_address(api_ptr)

        def fn(slot: int, restype, *argtypes):
            return ctypes.CFUNCTYPE(restype, *argtypes)(table[slot])

        self._lib = lib
        self._get_err_msg = fn(_SLOT_GET_ERROR_MESSAGE, ctypes.c_char_p, ctypes.c_void_p)
        self._create_env = fn(
            _SLOT_CREATE_ENV, ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)
        )
        self._create_session_from_array = fn(
            _SLOT_CREATE_SESSION_FROM_ARRAY,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )
        self._run = fn(
            _SLOT_RUN,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_char_p),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_char_p),
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_void_p),
        )
        self._create_opts = fn(_SLOT_CREATE_SESSION_OPTIONS, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
        self._set_intra = fn(_SLOT_SET_INTRA_OP_NUM_THREADS, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int)
        self._set_inter = fn(_SLOT_SET_INTER_OP_NUM_THREADS, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int)
        self._create_tensor = fn(
            _SLOT_CREATE_TENSOR_WITH_DATA,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.POINTER(ctypes.c_int64),
            ctypes.c_size_t,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p),
        )
        self._get_tensor_data = fn(
            _SLOT_GET_TENSOR_MUTABLE_DATA,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )
        self._get_type_and_shape = fn(
            _SLOT_GET_TENSOR_TYPE_AND_SHAPE,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )
        self._get_dims_count = fn(
            _SLOT_GET_DIMENSIONS_COUNT,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
        )
        self._get_dims = fn(
            _SLOT_GET_DIMENSIONS,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_int64),
            ctypes.c_size_t,
        )
        self._create_mem_info = fn(
            _SLOT_CREATE_CPU_MEMORY_INFO,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_void_p),
        )
        self._release_env = fn(_SLOT_RELEASE_ENV, None, ctypes.c_void_p)
        self._release_status = fn(_SLOT_RELEASE_STATUS, None, ctypes.c_void_p)
        self._release_mem_info = fn(_SLOT_RELEASE_MEMORY_INFO, None, ctypes.c_void_p)
        self._release_session = fn(_SLOT_RELEASE_SESSION, None, ctypes.c_void_p)
        self._release_value = fn(_SLOT_RELEASE_VALUE, None, ctypes.c_void_p)
        self._release_type_and_shape = fn(_SLOT_RELEASE_TENSOR_TYPE_AND_SHAPE_INFO, None, ctypes.c_void_p)
        self._release_opts = fn(_SLOT_RELEASE_SESSION_OPTIONS, None, ctypes.c_void_p)

        self._env = ctypes.c_void_p()
        self._opts = ctypes.c_void_p()
        self._session = ctypes.c_void_p()
        self._mem_info = ctypes.c_void_p()
        self._in_names = (ctypes.c_char_p * len(_INPUT_NAMES))(*_INPUT_NAMES)
        self._out_names = (ctypes.c_char_p * len(_OUTPUT_NAMES))(*_OUTPUT_NAMES)

        try:
            self._check(self._create_env(_ORT_LOGGING_LEVEL_ERROR, b"stardive-firered", ctypes.byref(self._env)))
            self._check(self._create_opts(ctypes.byref(self._opts)))
            self._check(self._set_intra(self._opts, 1))
            self._check(self._set_inter(self._opts, 1))
            buf = ctypes.create_string_buffer(model_bytes, len(model_bytes))
            self._check(
                self._create_session_from_array(
                    self._env,
                    ctypes.cast(buf, ctypes.c_void_p),
                    len(model_bytes),
                    self._opts,
                    ctypes.byref(self._session),
                )
            )
            self._check(
                self._create_mem_info(_ORT_ARENA_ALLOCATOR, _ORT_MEM_TYPE_DEFAULT, ctypes.byref(self._mem_info))
            )
        except Exception:
            self.close()
            raise

    def _check(self, status: int | None) -> None:
        if not status:
            return
        try:
            raw = self._get_err_msg(status)
            msg = raw.decode("utf-8", errors="replace") if raw else "unknown ORT error"
        finally:
            self._release_status(status)
        raise RuntimeError(f"ONNX Runtime C API error: {msg}")

    def run(self, _outputs, feed: dict[str, np.ndarray]) -> list[np.ndarray]:
        np = _numpy()
        if not self._session:
            raise RuntimeError("FireRedVAD ORT session is closed")
        in_vals = (ctypes.c_void_p * len(_INPUT_NAMES))()
        out_vals = (ctypes.c_void_p * len(_OUTPUT_NAMES))()
        keep_alive: list[tuple[np.ndarray, ctypes.Array]] = []
        try:
            for idx, name_bytes in enumerate(_INPUT_NAMES):
                arr = np.ascontiguousarray(feed[name_bytes.decode("ascii")], dtype=np.float32)
                shape = (ctypes.c_int64 * arr.ndim)(*arr.shape)
                keep_alive.append((arr, shape))
                val = ctypes.c_void_p()
                self._check(
                    self._create_tensor(
                        self._mem_info,
                        arr.ctypes.data_as(ctypes.c_void_p),
                        arr.nbytes,
                        shape,
                        arr.ndim,
                        _ONNX_TENSOR_FLOAT,
                        ctypes.byref(val),
                    )
                )
                in_vals[idx] = val
            self._check(
                self._run(
                    self._session,
                    None,
                    self._in_names,
                    in_vals,
                    len(_INPUT_NAMES),
                    self._out_names,
                    len(_OUTPUT_NAMES),
                    out_vals,
                )
            )
            results: list[np.ndarray] = []
            for idx in range(len(_OUTPUT_NAMES)):
                shape_info = ctypes.c_void_p()
                self._check(self._get_type_and_shape(out_vals[idx], ctypes.byref(shape_info)))
                try:
                    ndim = ctypes.c_size_t()
                    self._check(self._get_dims_count(shape_info, ctypes.byref(ndim)))
                    dims_buf = (ctypes.c_int64 * ndim.value)()
                    self._check(self._get_dims(shape_info, dims_buf, ndim.value))
                    out_shape = tuple(int(dims_buf[i]) for i in range(ndim.value))
                finally:
                    if shape_info:
                        self._release_type_and_shape(shape_info)
                data_ptr = ctypes.c_void_p()
                self._check(self._get_tensor_data(out_vals[idx], ctypes.byref(data_ptr)))
                count = int(np.prod(out_shape))
                raw_buf = (ctypes.c_float * count).from_address(data_ptr.value)
                results.append(np.ctypeslib.as_array(raw_buf).copy().reshape(out_shape))
            return results
        finally:
            for ptr in in_vals:
                if ptr:
                    self._release_value(ptr)
            for ptr in out_vals:
                if ptr:
                    self._release_value(ptr)

    def close(self) -> None:
        if getattr(self, "_session", None):
            self._release_session(self._session)
            self._session = ctypes.c_void_p()
        if getattr(self, "_mem_info", None):
            self._release_mem_info(self._mem_info)
            self._mem_info = ctypes.c_void_p()
        if getattr(self, "_opts", None):
            self._release_opts(self._opts)
            self._opts = ctypes.c_void_p()
        if getattr(self, "_env", None):
            self._release_env(self._env)
            self._env = ctypes.c_void_p()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


class FireRedVAD:
    def __init__(self, directory: Path, *, prefer_c_api: bool = False):
        np = _numpy()
        model = checked_file(directory, FIRERED)
        stats = json.loads(checked_file(directory, CMVN).read_bytes())
        self.means = np.array(stats["means"], np.float32)
        self.scale = np.array(stats["inv_stddevs"], np.float32)
        self.runtime = "onnxruntime"
        if not prefer_c_api:
            try:
                import onnxruntime as ort
            except ImportError:
                self.session = _OrtCBridgeSession(model.read_bytes())
                self.runtime = "ort_c_api"
            else:
                options = ort.SessionOptions()
                options.intra_op_num_threads = options.inter_op_num_threads = 1
                self.session = ort.InferenceSession(str(model), options, providers=["CPUExecutionProvider"])
        else:
            self.session = _OrtCBridgeSession(model.read_bytes())
            self.runtime = "ort_c_api"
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
