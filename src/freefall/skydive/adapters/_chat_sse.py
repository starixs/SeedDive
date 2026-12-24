"""Chat Completions must end explicitly before the runtime flushes a partial DSL line."""

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from .base import TurnTelemetry


async def chat_events(
    lines: AsyncIterator[str], tel: TurnTelemetry, cancel_event: asyncio.Event | None
) -> AsyncIterator[dict[str, Any]]:
    async for line in lines:
        if cancel_event is not None and cancel_event.is_set():
            tel.cancelled = True
            return
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data:
            continue
        if data == "[DONE]":
            return
        event = json.loads(data)
        if event.get("error") or event.get("type") == "error":
            tel.error = "chat_stream_error"
            return
        choices = event.get("choices") or []
        if choices and choices[0].get("finish_reason") not in (None, "stop"):
            tel.error = "chat_incomplete"
            return
        yield event
    tel.error = "chat_missing_done"
