"""Architecture B: Volcano Ark Responses API adapter (Doubao Seed 2.1 Lite / 2.2 Turbo).

Supports:
- Native multimodal input (`input_image` with explicit `detail="high"` +
  `input_audio` with `audio_url: "data:audio/wav;base64,..."`).
- Thinking disabled (`thinking: {"type": "disabled"}`) to keep decoding fast.
- Stateful `previous_response_id` Append-Only chaining and automatic fallback
  when Ark CacheService is not activated on the account.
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


def _format_responses_input(raw_messages: list[dict[str, Any]], *, image_detail: str = "high") -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for msg in raw_messages:
        role = msg["role"]
        content = msg["content"]
        if isinstance(content, str):
            items.append({"role": role, "content": content})
            continue
        parts: list[dict[str, Any]] = []
        for item in content:
            kind = item["type"]
            if kind == "image":
                frame: ScaledFrame = item["frame"]
                parts.append({"type": "input_image", "image_url": frame.data_url(), "detail": image_detail})
            elif kind == "audio_wav":
                b64 = base64.b64encode(item["wav"]).decode("ascii")
                parts.append({"type": "input_audio", "audio_url": f"data:audio/wav;base64,{b64}"})
            elif kind == "text":
                if item.get("text"):
                    parts.append({"type": "input_text", "text": item["text"]})
        items.append({"role": role, "content": parts})
    return items


class ArkSeedAdapter(ModelSessionAdapter):
    arch = "multimodal_http"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "doubao-seed-2-1-lite-260915",
        base_url: str = "https://ark.cn-beijing.volces.com/api/v3",
        image_detail: str = "high",
        use_previous_response_id: bool = True,
        enable_explicit_cache: bool = False,
        max_tokens: int = 128,
        timeout_s: float = 30.0,
    ) -> None:
        self.api_key = api_key.strip()
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.image_detail = image_detail
        self.use_previous_response_id = use_previous_response_id
        self.enable_explicit_cache = enable_explicit_cache
        self.max_tokens = max_tokens
        self.timeout_s = timeout_s
        self.name = f"ark_seed:{model}"
        super().__init__()
        self._client: httpx.AsyncClient | None = None
        self._prev_response_id: str | None = None
        self._last_compactions: int = 0

    async def open(self, system_prompt: str) -> None:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout_s, http2=False)
        self._prev_response_id = None
        self._last_compactions = 0

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        self._prev_response_id = None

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

        # Break server chain when context compaction rolled a clean new window.
        if context.compactions != self._last_compactions:
            self._prev_response_id = None
            self._last_compactions = context.compactions

        raw_msgs = context.build_messages(include_audio=True)
        if wav and raw_msgs and isinstance(raw_msgs[-1]["content"], list):
            if not any(p.get("type") == "audio_wav" for p in raw_msgs[-1]["content"]):
                raw_msgs[-1]["content"].insert(0, {"type": "audio_wav", "wav": wav})

        if self.use_previous_response_id and self._prev_response_id:
            # Delta-only input chained to previous_response_id.
            send_msgs = [raw_msgs[-1]]
        else:
            send_msgs = raw_msgs

        payload: dict[str, Any] = {
            "model": self.model,
            "input": _format_responses_input(send_msgs, image_detail=self.image_detail),
            "thinking": {"type": "disabled"},
            "max_output_tokens": self.max_tokens,
            "stream": True,
            "store": self.use_previous_response_id,
        }
        if self.use_previous_response_id and self._prev_response_id:
            payload["previous_response_id"] = self._prev_response_id
        if self.enable_explicit_cache:
            payload["caching"] = {"type": "enabled"}

        t0 = time.monotonic()
        first_tok_at: float | None = None
        acc: list[str] = []

        for attempt in range(2):
            async with self._client.stream(
                "POST",
                f"{self.base_url}/responses",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json=payload,
            ) as resp:
                if resp.status_code != 200:
                    body = (await resp.aread()).decode("utf-8", errors="replace")[:350]
                    if attempt == 0 and "PreviousResponseNotFound" in body and "previous_response_id" in payload:
                        self._prev_response_id = None
                        payload.pop("previous_response_id", None)
                        payload["input"] = _format_responses_input(raw_msgs, image_detail=self.image_detail)
                        continue
                    tel.error = f"HTTP {resp.status_code}: {body}"
                    tel.total_ms = (time.monotonic() - t0) * 1000.0
                    self._prev_response_id = None
                    return

                # A failed or interrupted turn cannot anchor the next request.
                self._prev_response_id = None
                completed = False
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
                    et = ev.get("type", "")
                    if et in ("response.incomplete", "response.failed", "error"):
                        tel.error = et
                        break
                    if et == "response.output_text.delta":
                        tok = ev.get("delta") or ""
                        if tok:
                            if first_tok_at is None:
                                first_tok_at = time.monotonic()
                                tel.ttft_ms = (first_tok_at - t0) * 1000.0
                            acc.append(tok)
                            yield tok
                    elif et == "response.completed":
                        done = ev.get("response") or {}
                        if done.get("status", "completed") != "completed":
                            break
                        completed = True
                        if self.use_previous_response_id and isinstance(done.get("id"), str):
                            self._prev_response_id = done["id"]
                        usage = done.get("usage") or {}
                        tel.input_tokens = int(usage.get("input_tokens") or 0)
                        tel.output_tokens = int(usage.get("output_tokens") or 0)
                        det = usage.get("input_tokens_details") or {}
                        tel.cached_tokens = int(det.get("cached_tokens") or 0)
                        break
                if not completed and not tel.cancelled and not tel.error:
                    tel.error = "missing_response_completed"
            break

        end = time.monotonic()
        tel.total_ms = (end - t0) * 1000.0
        tel.decode_ms = (end - first_tok_at) * 1000.0 if first_tok_at is not None else 0.0
        tel.raw_text = "".join(acc)
