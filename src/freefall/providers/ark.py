"""Doubao Seed on Volcengine Ark's Responses API (Beijing)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence
from hashlib import sha256
import os
from typing import Any, TypedDict

import httpx

from ..commands import NORM1000
from ..windows_timing import mark as timeline_mark, request_number
from ..config import Config
from ._http import WINDOWS_PLANNER_TIMEOUT, sse_json
from .base import Frame, Message, ProviderError, StreamTiming, ToolSpec
from .openai_responses import inputs


class _JournalArgs(TypedDict, total=False):
    journal_request: tuple[str, int]


class _TextPart:
    """The active block of planner text. A text.done event confirms only that block."""

    def __init__(self) -> None:
        self.output: int | None = None
        self.content: int | None = None
        self.item_id: str | None = None
        self.checksum = sha256()
        self.done = False

    def select(self, event: dict) -> bool:
        # Missing coordinates can continue the active block. Only an explicit
        # advance can start a new one or change the output item's identity.
        output = event.get("output_index", self.output)
        new_item = self.output is not None and output != self.output
        content = event.get("content_index", None if new_item else self.content)
        item_id = event.get("item_id", None if new_item else self.item_id)
        if any(i is not None and (type(i) is not int or i < 0) for i in (output, content)):
            return False
        if item_id is not None and (not isinstance(item_id, str) or not item_id):
            return False
        if new_item:
            if output is None or output < self.output or (item_id is not None and item_id == self.item_id):
                return False
        elif self.item_id is not None and item_id != self.item_id:
            return False
        elif self.content is not None and (content is None or content < self.content):
            return False
        if new_item or (self.content is not None and content != self.content):
            if event["type"] != "response.output_text.delta":
                return False
            self.checksum = sha256()
            self.done = False
        self.output, self.content, self.item_id = output, content, item_id
        return True


def _matches_final(response: dict, digest: bytes, *, allow_missing: bool) -> bool:
    """Check the completed messages in order without retaining streamed planner text."""
    if "output" not in response:
        return allow_missing
    output = response["output"]
    if not isinstance(output, list):
        return False
    final = sha256()
    has_text_part = False
    for item in output:
        if not isinstance(item, dict):
            return False
        if item.get("type") == "reasoning":
            continue
        if item.get("type") != "message" or item.get("status", "completed") != "completed":
            return False
        content = item.get("content")
        if not isinstance(content, list):
            return False
        for part in content:
            if not isinstance(part, dict) or part.get("type") != "output_text" or not isinstance(part.get("text"), str):
                return False
            has_text_part = True
            final.update(part["text"].encode())
    return has_text_part and final.digest() == digest


class _UpstreamProviderError(Exception):
    """Internal wrapper distinguishing upstream `sse_json` ProviderErrors from stream integrity errors."""

    def __init__(self, error: ProviderError) -> None:
        super().__init__()
        self.error = error


class ArkProvider:
    supports_images = True
    supports_audio_in = False  # Audio clips use the separate STT path.
    coordinate_space = NORM1000  # Seed can return resized-image pixels when asked for raw coordinates.

    def __init__(self, model: str, config: Config):
        self.model = model
        self.name = f"ark:{model}"
        self.base_url = config.base_url("ark")
        self._key = (config.api_key("ark") or "").strip()
        self.timing = StreamTiming()

    @property
    def key_missing(self) -> bool:
        return not self._key

    planner_note = (
        "Use the user's language for say and done. Prefer numbered controls when available. "
        "Give directions without acting for how-to questions. Submit each requested action once. "
        "Check the updated screen before reporting a result or attempting another action."
    )

    def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        return self.responses(inputs(messages, images), max_tokens)

    def stream_json(
        self, messages: list[Message], *, images: Sequence[Frame] = (), max_tokens: int = 800
    ) -> AsyncIterator[str]:
        return self.responses(inputs(messages, images), max_tokens, json_object=True)

    async def _stream_responses_once(
        self,
        *,
        headers: dict[str, str],
        payload: dict[str, Any],
        buffered: list[str] | None,
        timing: StreamTiming,
        error_prefix: str,
        transcript: bool = False,
        vendor: str | None = None,
        sse: Callable[..., AsyncIterator[dict[str, Any]]] | None = None,
    ) -> AsyncIterator[str]:
        received = sha256()
        part = _TextPart()
        # Both Ark and Raixis stream through this adapter. Voice classification
        # uses JSON output too, so identify it by the input type, never by text.
        audio_input = any(
            isinstance(item, dict)
            and isinstance(item.get("content"), list)
            and any(isinstance(part, dict) and part.get("type") == "input_audio" for part in item["content"])
            for item in (payload.get("input") or [])
        )
        route = "asr" if transcript or audio_input else "assessment" if buffered is not None else "model"
        request = request_number()
        trace: _JournalArgs = (
            {"journal_request": (route, request)}
            if os.environ.get("STARDIVE_JOURNAL") == "1" or os.environ.get("STARDIVE_TIMELINE") == "1"
            else {}
        )
        windows_planner = vendor == "raixis" and route == "model" and os.getenv("STARDIVE_DESKTOP_UI") == "1"
        stream_fn = sse or sse_json
        extra_kwargs: dict[str, Any] = dict(trace)
        if windows_planner and getattr(stream_fn, "func", stream_fn) is sse_json:
            extra_kwargs["timeout"] = WINDOWS_PLANNER_TIMEOUT
        events = stream_fn(
            f"{self.base_url}/responses",
            headers=headers,
            payload=payload,
            timing=timing,
            base_url=self.base_url,
            **extra_kwargs,
        )
        first = True
        complete = False
        reason, status = "incomplete", None
        stream_error = None
        received_text = False
        only_progress = True
        timed_out = False
        timeline_mark(route + "_request", request=request)
        try:
            async for event in events:
                if first:
                    timeline_mark(route + "_first_event", request=request)
                    first = False
                kind = event.get("type")
                if kind not in ("response.created", "response.in_progress", "response.queued") or event.get("error"):
                    only_progress = False
                if buffered is None and kind in ("response.output_text.delta", "response.output_text.done"):
                    if not part.select(event):
                        break
                if kind == "response.output_text.delta":
                    delta = event.get("delta")
                    if not isinstance(delta, str) or part.done:
                        break
                    if delta:
                        received_text = True
                        data = delta.encode()
                        received.update(data)
                        part.checksum.update(data)
                        if timing.first_token_at is None:
                            timeline_mark(route + "_first_text", request=request)
                        timing.mark_token()
                        if buffered is not None:
                            buffered.append(delta)
                        else:
                            yield delta
                elif kind == "response.output_text.done":
                    text = event.get("text")
                    if (
                        part.done
                        or not isinstance(text, str)
                        or sha256(text.encode()).digest() != part.checksum.digest()
                    ):
                        break
                    part.done = True
                elif kind == "response.completed":
                    response = event.get("response")
                    if (
                        not isinstance(response, dict)
                        or response.get("status") != "completed"
                        or response.get("error")
                        or response.get("incomplete_details")
                    ):
                        break
                    usage = response.get("usage")
                    if usage is not None and not isinstance(usage, dict):
                        break
                    counts = [(usage or {}).get(k) for k in ("input_tokens", "output_tokens")]
                    if any(n is not None and (type(n) is not int or n < 0) for n in counts):
                        break  # only validated counts enter the local timing log
                    # Silence can have an explicit empty transcript and no text
                    # deltas. A missing transcript is still an error.
                    if not transcript and timing.first_token_at is None:
                        break
                    if not _matches_final(response, received.digest(), allow_missing=part.done or buffered is None):
                        break
                    timing.input_tokens, timing.output_tokens = counts
                    timing.mark_done()
                    complete = True
                    timeline_mark(route + "_completed", request=request)
                    if buffered is not None:
                        yield "".join(buffered)
                    return
                elif kind in (
                    "error",
                    "response.failed",
                    "response.incomplete",
                    "response.refusal.delta",
                    "response.refusal.done",
                ):
                    if "refusal" in kind:
                        reason = "model_refusal"
                    elif kind == "response.incomplete":
                        reason = "incomplete"
                        response = event.get("response")
                        details = response.get("incomplete_details") if isinstance(response, dict) else None
                        if isinstance(details, dict) and details.get("reason") == "max_output_tokens":
                            reason = "output_limit"
                    else:
                        reason = "stream_error"
                        # Reuse the planner's existing one-retry budget only for
                        # explicit numerical server failures before any output.
                        # A stream code is not the gateway's HTTP status.
                        if windows_planner:
                            source = event.get("response") if kind == "response.failed" else event
                            if isinstance(source, dict):
                                detail = source.get("error", source)
                                if isinstance(detail, dict):
                                    stream_error = ProviderError.from_stream(
                                        "Raixis model stream failed", detail.get("code"), received=received_text
                                    )
                                    if stream_error.status is not None:
                                        reason = "stream_busy"
                    break
            else:
                # EOF after only progress events is a dropped Responses stream.
                # The normal planner may replan once. Explicit refusals,
                # incomplete results and all partial output remain terminal.
                if windows_planner and not first and only_progress:
                    reason = "unexpected_eof"
        except (GeneratorExit, asyncio.CancelledError) as exc:
            reason = "closed" if isinstance(exc, GeneratorExit) else "cancelled"
            raise
        except ProviderError as exc:
            reason, status = "upstream", exc.status
            raise _UpstreamProviderError(exc) from None
        except UnicodeEncodeError:
            reason = "invalid_text"
            raise ProviderError(f"{error_prefix} returned invalid text", vendor=vendor) from None
        except httpx.HTTPError as exc:
            reason = "timeout" if isinstance(exc, httpx.TimeoutException) else "transport"
            if windows_planner and isinstance(exc, httpx.TimeoutException):
                timed_out = True
            else:
                raise ProviderError(f"{error_prefix} transport failed", vendor=vendor) from None
        finally:
            # Stop or replan can close the planner halfway through a reply.
            if not complete:
                timeline_mark(route + "_aborted", request=request, reason=reason, status=status)
            if close := getattr(events, "aclose", None):
                await close()
        if timed_out:
            cause = httpx.ReadTimeout("Raixis model request timed out") if not received_text else None
            raise ProviderError(f"{error_prefix} transport failed", vendor=vendor) from cause
        if reason == "unexpected_eof":
            raise ProviderError("Raixis model stream failed", vendor=vendor) from httpx.RemoteProtocolError(
                "Responses stream ended during progress"
            )
        if stream_error is not None:
            raise stream_error
        raise ProviderError(f"{error_prefix} did not return a complete response", vendor=vendor)

    async def responses(
        self, items: list[dict], max_tokens: int, *, transcript: bool = False, json_object: bool = False
    ) -> AsyncIterator[str]:
        if self.key_missing:
            raise ProviderError("missing ARK_API_KEY for Doubao")
        # The structured decider can have several risk checks in flight.
        timing = self.timing = StreamTiming()
        # Only the planner streams early. A missing delta can leave a valid
        # last command, so check any final text before the brain flushes it.
        buffered: list[str] | None = [] if transcript or json_object else None
        payload: dict[str, Any] = {
            "model": self.model,
            "input": items,
            "stream": True,
            "store": False,
            "max_output_tokens": max_tokens,
            "reasoning": {"effort": "minimal"},
        }
        if json_object:
            payload["text"] = {"format": {"type": "json_object"}}
        stream = self._stream_responses_once(
            headers={"Authorization": f"Bearer {self._key}"},
            payload=payload,
            buffered=buffered,
            timing=timing,
            error_prefix="Ark",
            transcript=transcript,
        )
        try:
            async for chunk in stream:
                yield chunk
        except _UpstreamProviderError as wrapped:
            exc = wrapped.error
            # Even a short error from an upstream gateway can echo part of the input.
            message = f"Ark HTTP {exc.status}" if exc.status is not None else "Ark request failed"
            raise ProviderError(message, status=exc.status, retry_after=exc.retry_after) from None
        finally:
            await stream.aclose()


def create(model: str, config: Config) -> ArkProvider:
    return ArkProvider(model, config)
