"""Independent Skydive-style experimental mode for StarDive.

Decouples media/vision, cache-first context & SQLite cold memory, real audio
streaming, and pluggable model adapters (Realtime WS / Native Multimodal HTTP /
Simulated Video Stream VLM + Streaming ASR) with zero server-side safety
interception for raw accuracy and latency benchmarking.
"""

from .audio import (
    EnergyVAD,
    QwenRealtimeASR,
    SpectralSileroVAD,
    SpeechOnsetGate,
    is_filler_transcript,
    pcm16_to_wav,
    synthesize_mandarin_pcm,
)
from .context import ColdMemoryStore, CompactionPolicy, ContextManager, open_local_bytes, seal_local_bytes
from .dsl import (
    ActionCommand,
    DSLStreamParser,
    StreamActionEvent,
    parse_dsl_line,
    parse_dsl_text,
)
from .flywheel import FlywheelRecorder
from .runtime import RuntimeEvent, SkydiveEventLoop, SkydiveRuntime
from .vision import (
    CRUISE_TOKEN_BUDGET,
    INSPECT_REALTIME_TOKEN_BUDGET,
    INSPECT_TOKEN_BUDGET,
    REALTIME_MAX_IMAGE_BYTES,
    ROI_CROP_FRACTION,
    ROI_CROP_TOKEN_BUDGET,
    ClickCalibration,
    PixelDiffTracker,
    ScaledFrame,
    TileDiffDetector,
    check_roi_mutation,
    compute_roi_crop_box,
    decode_tile_grid_rgb,
    ensure_realtime_image_cap,
    frame_diff_tiles,
    frame_tile_grid_luma,
    frame_tile_grid_rgb,
    logical_to_norm,
    map_crop_norm_to_global_norm,
    norm_to_logical,
    remap_dsl_command_from_crop,
    rgb_grid_to_luma,
    scale_frame,
    validate_diff_tiles,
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
    "FlywheelRecorder",
    "INSPECT_REALTIME_TOKEN_BUDGET",
    "INSPECT_TOKEN_BUDGET",
    "PixelDiffTracker",
    "QwenRealtimeASR",
    "REALTIME_MAX_IMAGE_BYTES",
    "ROI_CROP_FRACTION",
    "ROI_CROP_TOKEN_BUDGET",
    "RuntimeEvent",
    "ScaledFrame",
    "SkydiveEventLoop",
    "SkydiveRuntime",
    "SpectralSileroVAD",
    "SpeechOnsetGate",
    "StreamActionEvent",
    "TileDiffDetector",
    "check_roi_mutation",
    "compute_roi_crop_box",
    "decode_tile_grid_rgb",
    "ensure_realtime_image_cap",
    "frame_diff_tiles",
    "frame_tile_grid_luma",
    "frame_tile_grid_rgb",
    "is_filler_transcript",
    "logical_to_norm",
    "map_crop_norm_to_global_norm",
    "norm_to_logical",
    "open_local_bytes",
    "parse_dsl_line",
    "parse_dsl_text",
    "pcm16_to_wav",
    "remap_dsl_command_from_crop",
    "rgb_grid_to_luma",
    "scale_frame",
    "seal_local_bytes",
    "synthesize_mandarin_pcm",
    "validate_diff_tiles",
]
