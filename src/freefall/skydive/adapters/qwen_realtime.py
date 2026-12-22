"""Architecture A: True Realtime WebSocket adapter (Qwen3.8-Omni-Flash-Realtime).

Streams 16kHz mono PCM16 uplink audio + event-driven JPEG frames over a single
persistent WebSocket while disabling audio output (`modalities: ["text"]`),
devoting 100% of decoding budget to plain-text DSL commands.
"""

from __future__ import annotations

import asyncio
import base64
import json
import ssl
import time
from typing import AsyncIterator

import certifi
from websockets.asyncio.client import connect as ws_connect

from ..audio import CHUNK_BYTES
from ..context import ContextManager
from ..vision import ScaledFrame
from .base import ModelSessionAdapter, TurnTelemetry


class QwenRealtimeAdapter(ModelSessionAdapter):
    arch = "realtime_ws"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "qwen3.8-omni-flash-realtime",
        host: str = "dashscope.aliyuncs.com",
        timeout_s: float = 20.0,
    ) -> None:
        self.api_key = api_key.strip()
        self.model = model
        self.host = host
        self.timeout_s = timeout_s
        self.name = f"qwen_realtime:{model}"
        super().__init__()
        self._ws = None
        self._system_prompt = ""
        self._sent_any_audio = False

    async def open(self, system_prompt: str) -> None:
        if self._ws is not None:
            return
        self._system_prompt = system_prompt
        self._sent_any_audio = False
        url = f"wss://{self.host}/api-ws/v1/realtime?model={self.model}"
        ssl_ctx = ssl.create_default_context(cafile=certifi.where())
        self._ws = await ws_connect(
            url,
            additional_headers={"Authorization": f"Bearer {self.api_key}"},
            ssl=ssl_ctx,
            open_timeout=10,
            max_size=16 * 1024 * 1024,
        )
        await asyncio.wait_for(self._ws.recv(), timeout=10)  # session.created
        await self._ws.send(
            json.dumps(
                {
                    "type": "session.update",
                    "session": {
                        "modalities": ["text"],
                        "instructions": system_prompt,
                        "input_audio_format": "pcm16",
                        "turn_detection": None,
                    },
                }
            )
        )
        # Drain until session.updated
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            ev = json.loads(await asyncio.wait_for(self._ws.recv(), timeout=8))
            if ev.get("type") == "session.updated":
                break
            if ev.get("type") == "error":
                raise RuntimeError(f"QwenRealtime session.update error: {ev.get('error')}")

    async def close(self) -> None:
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
            self._sent_any_audio = False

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
        if self._ws is None:
            await self.open(context.system_prompt)
        assert self._ws is not None

        has_audio = bool(audio_pcm)
        tel = TurnTelemetry(
            model=self.model,
            arch=self.arch,
            audio_mode="pcm_stream" if has_audio else "text",
        )
        self.last_telemetry = tel

        # DashScope requires at least one input_audio_buffer.append before input_image_buffer.append.
        if has_audio and audio_pcm:
            first_slice = audio_pcm[:CHUNK_BYTES]
            await self._ws.send(
                json.dumps({"type": "input_audio_buffer.append", "audio": base64.b64encode(first_slice).decode("ascii")})
            )
            self._sent_any_audio = True
            if frame is not None:
                await self._ws.send(json.dumps({"type": "input_image_buffer.append", "image": frame.b64()}))
            # Stream remaining audio in 200ms frames (6400B) to avoid frame flood while staying real streaming.
            step = CHUNK_BYTES * 10
            for off in range(CHUNK_BYTES, len(audio_pcm), step):
                if cancel_event is not None and cancel_event.is_set():
                    tel.cancelled = True
                    return
                await self._ws.send(
                    json.dumps(
                        {"type": "input_audio_buffer.append", "audio": base64.b64encode(audio_pcm[off : off + step]).decode("ascii")}
                    )
                )
            if user_text:
                await self._ws.send(
                    json.dumps(
                        {
                            "type": "conversation.item.create",
                            "item": {
                                "type": "message",
                                "role": "user",
                                "content": [{"type": "input_text", "text": user_text}],
                            },
                        }
                    )
                )
            t0 = time.monotonic()
            await self._ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
            await self._ws.send(json.dumps({"type": "response.create"}))
        else:
            # Pure visual + text turn: seed a 40ms silent PCM packet once so image append is accepted.
            silence = b"\x00" * (CHUNK_BYTES * 2)
            await self._ws.send(
                json.dumps({"type": "input_audio_buffer.append", "audio": base64.b64encode(silence).decode("ascii")})
            )
            self._sent_any_audio = True
            if frame is not None:
                await self._ws.send(json.dumps({"type": "input_image_buffer.append", "image": frame.b64()}))
            turn_text = user_text or context.latest_turn_text() or "Inspect the latest screen and act."
            await self._ws.send(
                json.dumps(
                    {
                        "type": "conversation.item.create",
                        "item": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": turn_text}],
                        },
                    }
                )
            )
            t0 = time.monotonic()
            await self._ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
            await self._ws.send(json.dumps({"type": "response.create"}))

        first_tok_at: float | None = None
        acc: list[str] = []
        deadline = t0 + self.timeout_s

        while True:
            if cancel_event is not None and cancel_event.is_set():
                tel.cancelled = True
                try:
                    await self._ws.send(json.dumps({"type": "response.cancel"}))
                except Exception:
                    pass
                break

            rem = max(0.1, deadline - time.monotonic())
            try:
                raw = await asyncio.wait_for(self._ws.recv(), timeout=rem)
            except asyncio.TimeoutError:
                tel.error = "realtime_timeout"
                break

            ev = json.loads(raw)
            et = ev.get("type", "")
            if et == "response.text.delta":
                delta = ev.get("delta") or ""
                if delta:
                    if first_tok_at is None:
                        first_tok_at = time.monotonic()
                        tel.ttft_ms = (first_tok_at - t0) * 1000.0
                    acc.append(delta)
                    yield delta
            elif et == "conversation.item.input_audio_transcription.completed":
                tel.transcript = (ev.get("transcript") or "").strip()
            elif et == "response.done":
                resp = ev.get("response") or {}
                usage = resp.get("usage") or {}
                tel.input_tokens = int(usage.get("input_tokens") or 0)
                tel.output_tokens = int(usage.get("output_tokens") or 0)
                in_det = usage.get("input_tokens_details") or {}
                tel.audio_tokens = int(in_det.get("audio_tokens") or 0)
                tel.image_tokens = int(in_det.get("video_tokens") or in_det.get("image_tokens") or 0)
                tel.cached_tokens = int(in_det.get("cached_tokens") or 0)
                break
            elif et == "error":
                tel.error = str(ev.get("error") or "realtime_error")
                break

        end = time.monotonic()
        tel.total_ms = (end - t0) * 1000.0
        tel.decode_ms = (end - first_tok_at) * 1000.0 if first_tok_at is not None else 0.0
        tel.raw_text = "".join(acc)
