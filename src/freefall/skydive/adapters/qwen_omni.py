"""Architecture B: Native Multimodal HTTP streaming adapter (Qwen3.8-Omni-Flash).

Sends full-screen 32x32 scaled JPEG frames + in-memory 44-byte WAV audio clips
directly to DashScope compatible-mode Chat Completions with `modalities: ["text"]`
and `enable_thinking: False` over an Append-Only conversation prefix.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from typing import Any, AsyncIterator

import httpx

from ..audio import pcm16_to_wav
from ..context import ContextManager
from ..vision import ScaledFrame
from .base import ModelSessionAdapter, TurnTelemetry


def _format_messages(raw_messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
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
            elif kind == "audio_wav":
                b64 = base64.b64encode(item["wav"]).decode("ascii")
                parts.append({"type": "input_audio", "input_audio": {"data": f"data:audio/wav;base64,{b64}", "format": "wav"}})
            elif kind == "text":
                if item.get("text"):
                    parts.append({"type": "text", "text": item["text"]})
        formatted.append({"role": role, "content": parts})
    return formatted


class QwenOmniHttpAdapter(ModelSessionAdapter):
    arch = "multimodal_http"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "qwen3.8-omni-flash",
        base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1",
        max_tokens: int = 128,
        timeout_s: float = 30.0,
    ) -> None:
        self.api_key = api_key.strip()
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.max_tokens = max_tokens
        self.timeout_s = timeout_s
        self.name = f"qwen_omni:{model}"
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

        wav = audio_wav or (pcm16_to_wav(audio_pcm) if audio_pcm else None)
        tel = TurnTelemetry(
            model=self.model,
            arch=self.arch,
            audio_mode="wav_direct" if wav else "text",
        )
        self.last_telemetry = tel

        raw_msgs = context.build_messages(include_audio=True)
        # Ensure wav is attached if caller provided audio_pcm not yet stored on TurnRecord.
        if wav and raw_msgs and isinstance(raw_msgs[-1]["content"], list):
            has_wav = any(p.get("type") == "audio_wav" for p in raw_msgs[-1]["content"])
            if not has_wav:
                raw_msgs[-1]["content"].insert(0, {"type": "audio_wav", "wav": wav})

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": _format_messages(raw_msgs),
            "modalities": ["text"],
            "enable_thinking": False,
            "temperature": 0.0,
            "max_tokens": self.max_tokens,
            "stream": True,
            "stream_options": {"include_usage": True},
        }

        t0 = time.monotonic()
        first_tok_at: float | None = None
        acc: list[str] = []

        retry_delays = (2.5, 6.0, 12.0)
        for attempt in range(len(retry_delays) + 1):
            async with self._client.stream(
                "POST",
                f"{self.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json=payload,
            ) as resp:
                if resp.status_code == 429 and attempt < len(retry_delays):
                    await resp.aread()
                    if cancel_event is not None and cancel_event.is_set():
                        tel.cancelled = True
                        return
                    await asyncio.sleep(retry_delays[attempt])
                    t0 = time.monotonic()
                    continue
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
                        tel.cached_tokens = int(det.get("cached_tokens") or 0)
                        tel.audio_tokens = int(det.get("audio_tokens") or 0)
                        tel.image_tokens = int(det.get("image_tokens") or 0)
                    choices = ev.get("choices") or []
                    if choices:
                        tok = (choices[0].get("delta") or {}).get("content") or ""
                        if tok:
                            if first_tok_at is None:
                                first_tok_at = time.monotonic()
                                tel.ttft_ms = (first_tok_at - t0) * 1000.0
                            acc.append(tok)
                            yield tok
                break

        end = time.monotonic()
        tel.total_ms = (end - t0) * 1000.0
        tel.decode_ms = (end - first_tok_at) * 1000.0 if first_tok_at is not None else 0.0
        tel.raw_text = "".join(acc)
