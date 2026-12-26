"""One explicit turn per WebSocket. Audio chunks are raw mono PCM16LE at 24 kHz."""

import asyncio
import base64
import json
import os
import re
import ssl
from dataclasses import asdict
from urllib.parse import urlencode, urlsplit, urlunsplit

import certifi

from freefall.config import _is_loopback, ws_proxy
from freefall.providers._http import WS_SEND_TIMEOUT_S, no_redirect_ws_connect as connect, ws_send_bounded
from freefall.providers.base import ProviderError, StreamTiming
from freefall.providers.openai_responses import image_part


def _validated_ws_url(base_url: str, model: str) -> str:
    try:
        parts = urlsplit(base_url)
        host = parts.hostname
        _ = parts.port
    except ValueError:
        raise ProviderError("OpenAI Realtime base URL is not a valid URL") from None
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ProviderError("OpenAI Realtime base URL must not contain credentials")
    if not host:
        raise ProviderError("OpenAI Realtime base URL must include a hostname")
    if parts.query or parts.fragment:
        raise ProviderError("OpenAI Realtime base URL must not contain query or fragment")
    scheme = parts.scheme.lower()
    if scheme in ("https", "wss"):
        ws_scheme = "wss"
    elif scheme in ("http", "ws") and _is_loopback(host):
        ws_scheme = "ws"
    else:
        raise ProviderError(
            f"OpenAI Realtime base URL must use https:// or wss:// for non-loopback host {host!r}"
        )
    path = parts.path.rstrip("/") + "/realtime"
    return urlunsplit((ws_scheme, parts.netloc, path, urlencode({"model": model}), ""))


class OpenAIRealtime:
    supports_images = True
    supports_audio_in = True

    def __init__(
        self,
        model="gpt-realtime-2.1",
        *,
        api_key=None,
        base_url="https://api.openai.com/v1",
    ):
        self.model = model
        self.name = f"openai-realtime:{model}"
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")

    async def stream(self, messages, *, images=(), tools=(), max_tokens=800, audio=None):
        """Supply a finite async iterable of PCM chunks via audio to stream an utterance."""
        self.timing = StreamTiming()
        key = self.api_key or os.environ.get("OPENAI_API_KEY")
        if not isinstance(key, str) or not key.strip():
            raise ProviderError("no OpenAI API key (set OPENAI_API_KEY)")
        url = _validated_ws_url(self.base_url, self.model)
        ssl_ctx = ssl.create_default_context(cafile=certifi.where()) if url.startswith("wss://") else None
        async with connect(
            url,
            ssl=ssl_ctx,
            additional_headers={"Authorization": f"Bearer {key}"},
            proxy=ws_proxy(url),
        ) as ws:
            self.timing.mark_headers()

            async def send(kind, **fields):
                await ws_send_bounded(ws, json.dumps({"type": kind, **fields}), timeout_s=WS_SEND_TIMEOUT_S)

            session = {
                "type": "realtime",
                "output_modalities": ["text"],
                "max_output_tokens": max_tokens,
                "audio": {
                    "input": {
                        "turn_detection": None,
                        "format": {"type": "audio/pcm", "rate": 24000},
                    }
                },
            }
            if tools:
                session["tools"] = [{"type": "function", **asdict(t)} for t in tools]
            instructions = [m.content for m in messages if m.role in ("system", "developer")]
            if instructions:
                session["instructions"] = "\n".join(instructions)
            await send("session.update", session=session)
            for message in messages:
                if message.role in ("system", "developer"):
                    continue
                kind = "output_text" if message.role == "assistant" else "input_text"
                await send(
                    "conversation.item.create",
                    item={
                        "type": "message",
                        "role": message.role,
                        "content": [{"type": kind, "text": message.content}],
                    },
                )
            for frame in images:
                await send(
                    "conversation.item.create",
                    item={
                        "type": "message",
                        "role": "user",
                        "content": [image_part(frame)],
                    },
                )
            size = 0
            if audio is not None:
                async for chunk in audio:
                    if chunk:
                        size += len(chunk)
                        await send(
                            "input_audio_buffer.append",
                            audio=base64.b64encode(chunk).decode("ascii"),
                        )
            if size:
                await send("input_audio_buffer.commit")
            await send("response.create")
            while True:
                # asyncio.timeout around the read only (never the yield), not
                # wait_for: on Python 3.11 wait_for drops a cancel that lands
                # as a message arrives.
                async with asyncio.timeout(60):
                    raw = await ws.recv()
                try:
                    event = json.loads(raw)
                except ValueError:
                    raise ProviderError("Realtime sent a message that is not JSON") from None
                kind = event.get("type") if isinstance(event, dict) else None
                if not isinstance(kind, str) or not kind.strip():
                    raise ProviderError("Realtime sent an event without a type")
                if kind == "response.output_text.delta":
                    delta = event.get("delta")
                    if not isinstance(delta, str):
                        raise ProviderError("Realtime sent a text delta without text")
                    if not delta:
                        continue  # a blank delta carries no text; keep reading
                    self.timing.mark_token()
                    yield delta
                elif kind == "error":
                    # Free text can contain private data or an old HTTP status that
                    # the planner would treat as a reason to retry this request.
                    err = event.get("error")
                    code = err.get("code") if isinstance(err, dict) else None
                    if isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", code):
                        raise ProviderError(f"Realtime error: {code}")
                    raise ProviderError("Realtime returned an error")
                elif kind == "response.done":
                    response = event.get("response")
                    status = response.get("status") if isinstance(response, dict) else None
                    if not isinstance(status, str) or not status.strip():
                        raise ProviderError("Realtime sent a done event without a status")
                    self.timing.mark_done()
                    if status != "completed":
                        if status in ("cancelled", "failed", "incomplete"):
                            raise ProviderError(f"Realtime response: {status}")
                        raise ProviderError("Realtime response did not complete")
                    return


def create(model, config):
    return OpenAIRealtime(
        model,
        api_key=config.api_key("openai"),
        base_url=config.base_url("openai") or "https://api.openai.com/v1",
    )
