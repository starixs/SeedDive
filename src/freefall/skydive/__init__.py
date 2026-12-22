"""Independent Skydive-style experimental mode for StarDive.

Decouples media/vision, cache-first context & SQLite cold memory, real audio
streaming, and pluggable model adapters (Realtime WS / Native Multimodal HTTP /
Simulated Video Stream VLM + Streaming ASR) with zero server-side safety
interception for raw accuracy and latency benchmarking.
"""

from .audio import EnergyVAD, QwenRealtimeASR, pcm16_to_wav, synthesize_mandarin_pcm
from .context import CompactionPolicy, ContextManager, ColdMemoryStore
from .dsl import (
    ActionCommand,
    DSLStreamParser,
    StreamActionEvent,
    parse_dsl_line,
    parse_dsl_text,
)
from .vision import (
    CRUISE_TOKEN_BUDGET,
    INSPECT_TOKEN_BUDGET,
    ClickCalibration,
    ScaledFrame,
    TileDiffDetector,
    check_roi_mutation,
    logical_to_norm,
    norm_to_logical,
    scale_frame,
)

__all__ = [
    "ActionCommand",
    "CRUISE_TOKEN_BUDGET",
    "ClickCalibration",
    "ColdMemoryStore",
    "CompactionPolicy",
    "ContextManager",
    "DSLStreamParser",
    "EnergyVAD",
    "INSPECT_TOKEN_BUDGET",
    "QwenRealtimeASR",
    "ScaledFrame",
    "StreamActionEvent",
    "TileDiffDetector",
    "check_roi_mutation",
    "logical_to_norm",
    "norm_to_logical",
    "parse_dsl_line",
    "parse_dsl_text",
    "pcm16_to_wav",
    "scale_frame",
    "synthesize_mandarin_pcm",
]
