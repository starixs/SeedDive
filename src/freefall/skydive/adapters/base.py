"""Base interface and telemetry types for orthogonal Skydive model adapters."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from ..context import ContextManager
from ..vision import ScaledFrame


@dataclass
class TurnTelemetry:
    model: str
    arch: str  # "realtime_ws" | "multimodal_http" | "simulated_video_vlm"
    audio_mode: str  # "pcm_stream" | "wav_direct" | "asr_stream" | "text"
    asr_ms: float = 0.0
    ttft_ms: float = 0.0
    decode_ms: float = 0.0
    total_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    audio_tokens: int = 0
    image_tokens: int = 0
    transcript: str = ""
    raw_text: str = ""
    cancelled: bool = False
    error: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


class ModelSessionAdapter(ABC):
    """Unified decoupled contract between Skydive media/execution base and any model."""

    arch: str = "base"
    model: str = ""
    name: str = ""

    def __init__(self) -> None:
        self.last_telemetry = TurnTelemetry(model=self.model, arch=self.arch, audio_mode="text")

    async def open(self, system_prompt: str) -> None:
        return None

    async def close(self) -> None:
        return None

    async def reset_session(self, system_prompt: str) -> None:
        await self.close()
        await self.open(system_prompt)

    @abstractmethod
    async def stream_turn(
        self,
        *,
        context: ContextManager,
        frame: ScaledFrame | None,
        user_text: str,
        audio_pcm: bytes | None = None,
        audio_wav: bytes | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> AsyncIterator[str]:
        """Yield incremental text deltas for the current turn and populate `last_telemetry`."""
        if False:  # pragma: no cover
            yield ""
