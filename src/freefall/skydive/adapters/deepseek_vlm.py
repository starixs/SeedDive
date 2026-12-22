"""Architecture C: Pure-vision VLM + engineering-simulated video stream + Streaming ASR.

Primary target: DeepSeek-V4.1-Flash (`deepseek-flash`), which has native
image vision, 1M context, automatic prefix caching (`prompt_cache_hit_tokens`),
and sub-second latency with `thinking: {"type": "disabled"}`.
Audio streams are transcribed in real time via `QwenRealtimeASR` (or injected
directly as text in text-mode runs) and interleaved with event-driven frames.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, AsyncIterator

import httpx

from ..audio import QwenRealtimeASR
from ..context import ContextManager
from ..vision import ScaledFrame
from .base import ModelSessionAdapter, TurnTelemetry


def _format_openai_messages(raw_messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    formatted: list[dict[str, Any]] = []
    for msg in raw_messages:
        role = msg["role"]
        content = msg["content"]
        if isinstance(content, str):
            formatted.append({"role": role, "content": content})
            continue
        parts: list[dict[str, Any]] = []
        for item in content:
            kind = item["type"]
            if kind == "image":
                frame: ScaledFrame = item["frame"]
                parts.append({"type": "image_url", "image_url": {"url": frame.data_url()}})
            elif kind == "text":
                if item.get("text"):
                    parts.append({"type": "text", "text": item["text"]})
        formatted.append({"role": role, "content": parts})
    return formatted


class DeepSeekVLMAdapter(ModelSessionAdapter):
    arch = "simulated_video_vlm"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "deepseek-flash",
        base_url: str = "https://api.deepseek.com",
        asr: QwenRealtimeASR | None = None,
        max_tokens: int = 128,
        timeout_s: float = 30.0,
        thinking_param: str = "deepseek",
    ) -> None:
        self.api_key = api_key.strip()
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.asr = asr
        self.max_tokens = max_tokens
        self.timeout_s = timeout_s
        self.thinking_param = thinking_param
        prefix = "dashscope_vlm" if thinking_param == "dashscope" else "deepseek_vlm"
        self.name = f"{prefix}:{model}"
        super().__init__()
        self._client: httpx.AsyncClient | None = None

    async def open(self, system_prompt: str) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout_s, http2=False)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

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
        if self._client is None:
            await self.open(context.system_prompt)
        assert self._client is not None

        tel = TurnTelemetry(
            model=self.model,
            arch=self.arch,
            audio_mode="asr_stream" if (audio_pcm and self.asr) else "text",
        )
        self.last_telemetry = tel

        asr_transcript = ""
        if audio_pcm and self.asr is not None:
            asr_res = await self.asr.transcribe_stream(audio_pcm)
            tel.asr_ms = asr_res.final_ms
            tel.transcript = asr_res.transcript
            asr_transcript = asr_res.transcript

        if cancel_event is not None and cancel_event.is_set():
            tel.cancelled = True
            return

        if asr_transcript:
            context.append_turn_user_text(f"User said: {asr_transcript}")

        raw_msgs = context.build_messages(include_audio=False)

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": _format_openai_messages(raw_msgs),
            "temperature": 0.0,
            "max_tokens": self.max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if self.thinking_param == "deepseek":
            payload["thinking"] = {"type": "disabled"}
        elif self.thinking_param == "dashscope":
            payload["enable_thinking"] = False

        t0 = time.monotonic()
        first_tok_at: float | None = None
        acc: list[str] = []

        async with self._client.stream(
            "POST",
            f"{self.base_url}/chat/completions",
            headers={"Authorization": f"Bearer {self.api_key}"},
            json=payload,
        ) as resp:
            if resp.status_code != 200:
                body = (await resp.aread()).decode("utf-8", errors="replace")[:300]
                tel.error = f"HTTP {resp.status_code}: {body}"
                tel.total_ms = (time.monotonic() - t0) * 1000.0
                return

            async for line in resp.aiter_lines():
                if cancel_event is not None and cancel_event.is_set():
                    tel.cancelled = True
                    break
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data or data == "[DONE]":
                    if data == "[DONE]":
                        break
                    continue
                ev = json.loads(data)
                if ev.get("usage"):
                    u = ev["usage"]
                    tel.input_tokens = int(u.get("prompt_tokens") or 0)
                    tel.output_tokens = int(u.get("completion_tokens") or 0)
                    det = u.get("prompt_tokens_details") or {}
                    tel.cached_tokens = int(
                        u.get("prompt_cache_hit_tokens")
                        or det.get("cached_tokens")
                        or 0
                    )
                choices = ev.get("choices") or []
                if choices:
                    tok = (choices[0].get("delta") or {}).get("content") or ""
                    if tok:
                        if first_tok_at is None:
                            first_tok_at = time.monotonic()
                            tel.ttft_ms = (first_tok_at - t0) * 1000.0
                        acc.append(tok)
                        yield tok

        end = time.monotonic()
        tel.total_ms = (end - t0) * 1000.0
        tel.decode_ms = (end - first_tok_at) * 1000.0 if first_tok_at is not None else 0.0
        tel.raw_text = "".join(acc)
