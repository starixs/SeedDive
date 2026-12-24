"""OpenAI-compatible Chat Completions streaming: Ollama, LM Studio, vLLM, any
server that speaks /v1/chat/completions. OpenRouter subclasses this."""

from __future__ import annotations

import os
from typing import AsyncIterator, Sequence
from urllib.parse import urlsplit

from ..commands import model_space
from ..config import _is_loopback
from ..redact import redact_provider_text
from ._http import sse_json
from .base import Frame, Message, ProviderError, StreamTiming, ToolSpec, label_views

OLLAMA_PORT = 11434
# Thinking off on Ollama. /v1/chat/completions reads `reasoning_effort`
# ("none" turns thinking off; GPT-OSS maps it to "low"); the native /api/chat
# reads `think`. Ollama ignores fields it does not know, so both are sent and
# whichever this Ollama version reads takes effect.
OLLAMA_THINK_OFF = {"reasoning_effort": "none", "think": False}


def _chat_completions_url(base_url: str) -> str:
    """Accept an API base or a full gateway route, keeping the query intact."""
    parts = urlsplit(base_url)
    path = parts.path.rstrip("/")
    if not path.endswith("/chat/completions"):
        path += "/chat/completions"
    return parts._replace(path=path).geturl()


def build_payload(model: str, messages: list[Message], images: Sequence[Frame], max_tokens: int) -> dict:
    out: list[dict] = [{"role": m.role, "content": m.content} for m in messages]
    if images:
        if not out or out[-1]["role"] != "user":
            out.append({"role": "user", "content": ""})
        text = out[-1]["content"]
        parts: list[dict] = [{"type": "image_url", "image_url": {"url": f.data_url()}} for f in images]
        parts = label_views(images, parts, type="text")
        if text:
            parts.append({"type": "text", "text": text})
        out[-1]["content"] = parts
    return {
        "model": model,
        "messages": out,
        "stream": True,
        "max_tokens": max_tokens,
        "temperature": 0.2,
        "stream_options": {"include_usage": True},
    }


def delta_text(delta: dict) -> str:
    """Keep only visible text from a chat-completions delta, in wire order."""
    content = delta.get("content")
    if isinstance(content, list):
        return "".join(
            part["text"]
            for part in content
            if isinstance(part, dict)
            and part.get("type") == "text"
            and not part.get("thought")
            and not part.get("thinking")
            and isinstance(part.get("text"), str)
        )
    return content if isinstance(content, str) else ""


class OpenAICompatibleProvider:
    supports_images = True
    supports_audio_in = False
    vendor = "openai-compatible"

    def __init__(
        self,
        model: str,
        api_key: str | None,
        base_url: str,
        vendor: str | None = None,
        think_off: bool = False,
        reasoning_effort: str = "",
    ):
        if vendor:
            self.vendor = vendor
        # Ollama thinking models spend seconds thinking before the first
        # command line; off unless config keeps it on (is_ollama, create).
        self.think_off = think_off
        # Config reasoning_effort, only from create() below: the OpenRouter,
        # DeepSeek and Vercel subclasses build their own and never send it.
        self.reasoning_effort = reasoning_effort.strip()
        self.model = model
        self.name = f"{self.vendor}:{model}"
        self._key = api_key
        self.base_url = base_url
        self.timing = StreamTiming()
        self.coordinate_space = model_space(model)

    def headers(self) -> dict[str, str]:
        h = {"content-type": "application/json"}
        if self._key:
            h["authorization"] = f"Bearer {self._key}"
        return h

    def payload(self, messages: list[Message], images: Sequence[Frame], max_tokens: int) -> dict:
        p = build_payload(self.model, messages, images, max_tokens)
        if self.think_off:
            p.update(OLLAMA_THINK_OFF)
        elif self.reasoning_effort:
            p["reasoning_effort"] = self.reasoning_effort
        return p

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        if not self.base_url:
            raise ProviderError(f"no base URL for {self.vendor}")
        desktop_deepseek = self.vendor == "deepseek" and os.environ.get("STARDIVE_DESKTOP_UI") == "1"
        truncated = False
        self.timing = StreamTiming()
        received = False
        async for ev in sse_json(
            _chat_completions_url(self.base_url),
            headers=self.headers(),
            payload=self.payload(messages, images, max_tokens),
            timing=self.timing,
            finish="finish_reason",
            base_url=self.base_url,
            model_spec=self.name,
            map_http_error=_deepseek_error if desktop_deepseek else None,
        ):
            # Even a tool fragment or an unfinished line is already output.
            received = received or bool(ev.get("choices") or ev.get("usage"))
            if "error" in ev:
                err = ev["error"]
                if desktop_deepseek:
                    message = "DeepSeek stream failed"
                else:
                    msg = err.get("message", "") if isinstance(err, dict) else str(err)
                    message = f"{self.vendor} error: {redact_provider_text(msg)[:200]}"
                raise ProviderError.from_stream(
                    message,
                    err.get("code") if isinstance(err, dict) else None,
                    received=received,
                )
            for choice in ev.get("choices") or []:
                text = delta_text(choice.get("delta") or {})
                if text:
                    self.timing.mark_token()
                    yield text
                if choice.get("finish_reason") in ("length", "max_tokens"):
                    truncated = True
            usage = ev.get("usage")
            if usage:
                self.timing.input_tokens = usage.get("prompt_tokens")
                self.timing.output_tokens = usage.get("completion_tokens")
        self.timing.truncated = truncated
        self.timing.mark_done()


def _deepseek_error(response) -> ProviderError:
    # Upstream errors can quote the user's key, task or image.
    host = getattr(getattr(response, "url", None), "host", None) or "api.deepseek.com"
    return ProviderError(f"HTTP {response.status_code} from {host}", status=response.status_code)


def is_ollama(vendor: str, base_url: str) -> bool:
    """The `ollama:` spec, or any compatible spec at Ollama's port on this Mac."""
    if vendor == "ollama":
        return True
    try:
        parts = urlsplit(base_url)
        return parts.port == OLLAMA_PORT and _is_loopback(parts.hostname)
    except ValueError:
        return False


def create(model: str, config, vendor: str = "openai-compatible") -> OpenAICompatibleProvider:
    key_vendor = vendor if vendor in config.key_envs else "openai-compatible"
    base_url = config.base_url(vendor)
    think_off = is_ollama(vendor, base_url) and not config.ollama_think(model)
    return OpenAICompatibleProvider(
        model,
        config.api_key(key_vendor),
        base_url,
        vendor=vendor,
        think_off=think_off,
        reasoning_effort=config.reasoning_effort,
    )
