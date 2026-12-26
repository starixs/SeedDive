"""Audio: sources (WAV, mic), energy VAD, pluggable STT, voice pipeline."""

from importlib import import_module
from typing import TYPE_CHECKING

from .sources import mic_chunks, read_wav, wav_chunks, write_wav
from .vad import EnergyVAD, rms_dbfs

if TYPE_CHECKING:
    from .stt import FakeSTT, make_stt
    from .voice import VoiceEvent, VoicePipeline

__all__ = [
    "EnergyVAD",
    "FakeSTT",
    "VoiceEvent",
    "VoicePipeline",
    "make_stt",
    "mic_chunks",
    "read_wav",
    "rms_dbfs",
    "wav_chunks",
    "write_wav",
]


# Keep the existing module attributes and re-exports available without loading
# the transcription stack for a model status check.
_MODULES = ("early", "local_speech", "stt", "utterance", "voice")


def __getattr__(name: str):
    if name in _MODULES:
        return import_module(f".{name}", __name__)
    if name in ("FakeSTT", "make_stt"):
        return getattr(import_module(".stt", __name__), name)
    if name in ("VoiceEvent", "VoicePipeline"):
        return getattr(import_module(".voice", __name__), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__) | set(_MODULES))
