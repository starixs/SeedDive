"""Doubao Seed-Realtime. LiveAgent owns capture, playback and all tool execution."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import ssl
import time
from contextlib import suppress
from enum import Enum, auto
from typing import Any, AsyncIterator, Callable, Sequence

import certifi
from PIL import Image
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import InvalidStatus

from ..config import SEED_REALTIME, ws_proxy
from ..providers.base import ProviderError
from ..types import Frame, ToolSpec
from .base import LiveEvent, Usage, resample_pcm16

_URL = "wss://openspeech.bytedance.com/api/v3/realtime"
_MODEL = SEED_REALTIME.partition(":")[2]
_ASR = "conversation.item.input_audio_transcription."
_PACKET = 960  # 20 ms of mono PCM16 at the client's 24 kHz


class _Connect(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        # websockets otherwise forwards additional_headers to the redirect target.
        return exc


def _jpeg(data: bytes) -> str:
    with Image.open(io.BytesIO(data), formats=["JPEG"]) as source:
        image: Image.Image = source
        scale = min(1, 720 / min(image.size))
        if scale < 1:
            image = image.resize(tuple(round(d * scale) for d in image.size), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        image.convert("RGB").save(out, "JPEG", quality=75)
        return base64.b64encode(out.getvalue()).decode("ascii")


def _string(obj: dict, key: str) -> str:
    value = obj[key]
    if not isinstance(value, str) or (key not in ("delta", "text") and not value.strip()):
        raise ValueError("invalid Seed-Realtime field")
    return value


class _Phase(Enum):
    READY = auto()
    ACTIVE = auto()
    GENERATION_DONE = auto()
    WAITING_FOR_INPUT = auto()


_MAX_PENDING = 64
_MAX_IDS = 16384


def _id(event: dict, key: str) -> str:
    return "" if key not in event or event[key] == "" else _string(event, key)


class _Replies:
    def __init__(self):
        self.phase = _Phase.READY
        self.serial = 0
        self.asr_open = False
        self.asr_predates_stop = False
        self.before_speech = ""
        self.cancel_pending = False
        self.rid = self.qid = self.identity = ""
        self.seen: set[tuple[str, str]] = set()
        self.batches: dict[str, dict[str, dict | None]] = {}

    def remember(self, category: str, value: str) -> bool:
        if not value:
            return True
        key = (category, value)
        if key in self.seen:
            return False
        if len(self.seen) >= _MAX_IDS or len(value) > 512:
            raise ValueError("Seed-Realtime identifier limit")
        self.seen.add(key)
        return True

    def stop(self, phase: _Phase) -> bool:
        active = self.phase is _Phase.ACTIVE
        if self.phase is not phase:
            self.cancel_pending = active and phase is _Phase.WAITING_FOR_INPUT
        self.asr_predates_stop = self.asr_open and phase is _Phase.WAITING_FOR_INPUT
        self.phase = phase
        self.batches.clear()
        self.identity = self.rid = self.qid = ""
        return active

    def input_boundary(self, event: dict) -> bool:
        if not self.remember("asr", _id(event, "event_id")):
            return False
        # A delta can be the first event of a new utterance. Only the
        # completion of speech already in progress at takeover is stale.
        finishing_old = self.asr_predates_stop
        self.asr_predates_stop = False
        self.asr_open = event["type"] == _ASR + "started"
        if self.asr_open:
            self.before_speech = self.identity
        if not self.asr_open:
            text = event.get("transcript") or event.get("text")
            if not isinstance(text, str) or not text.strip():
                return False
            if not self.remember("item", _id(event, "item_id")):
                return False
        if self.phase is _Phase.WAITING_FOR_INPUT and (self.asr_open or not finishing_old):
            self.phase = _Phase.READY
            self.cancel_pending = False
        return True

    def reserve_batch(self, event):
        calls = _calls(event["items"]) if event["type"] == "response.function_call_arguments.done" else []
        if calls:
            fresh = [self.remember("call", call.call_id) for call in calls]
            if len({call.call_id for call in calls}) != len(calls):
                raise ValueError("duplicate tool call")
            if not all(fresh):
                return None
        return calls

    def response(self, event: dict) -> list[LiveEvent]:
        kind = event["type"]
        body = event.get("response", {})
        if not isinstance(body, dict):
            raise ValueError("invalid response")
        rid, nested = _id(event, "response_id"), _id(body, "id")
        if rid and nested and rid != nested:
            raise ValueError("conflicting response IDs")
        rid = rid or nested
        qid = _id(event, "question_id")
        if kind in ("response.created", "response.canceled", "response.done", "response.function_call_arguments.done"):
            if not self.remember("event", _id(event, "event_id")):
                return []
        calls = self.reserve_batch(event)
        if calls is None:
            return []
        if self.phase is _Phase.WAITING_FOR_INPUT:
            self.remember("reply", rid)
            self.remember("question", qid)
            return []
        if kind == "response.created":
            if not self.remember("reply", rid):
                return []
            if qid and qid != self.qid and not self.remember("question", qid):
                return []
            if not rid and self.phase is _Phase.ACTIVE and (not qid or qid == self.qid):
                return []
            self.batches.clear()
            self.serial += 1
            self.rid, self.qid = rid, qid
            self.identity = rid if rid and not rid.startswith("local:") else f"local:{self.serial}"
            self.phase = _Phase.ACTIVE
            return [LiveEvent("response_started")]
        if self.phase is _Phase.READY or (self.rid and rid and rid != self.rid):
            self.remember("reply", rid)
            self.remember("question", qid)
            return []
        if qid and qid != self.qid and (self.qid or ("question", qid) in self.seen):
            return []
        if rid and not self.rid:
            if not self.remember("reply", rid):
                return []
            self.rid = rid  # created can carry only question_id
        if qid and not self.qid:
            self.remember("question", qid)
            self.qid = qid
        if kind == "response.canceled":
            self.stop(_Phase.READY)
            return [LiveEvent("interrupted")]
        if self.phase is not _Phase.ACTIVE:
            return []
        if kind == "response.done":
            self.phase = _Phase.GENERATION_DONE
            return _completion(body.get("usage"))
        if kind == "response.output_audio.delta":
            audio = base64.b64decode(_string(event, "delta"), validate=True)
            if len(audio) % 2:
                raise ValueError("invalid PCM")
            return [LiveEvent("audio_out", audio=audio)] if audio else []
        if kind == "response.output_text.delta":
            return [LiveEvent("transcript_out", text=_string(event, "delta"))]
        if kind == "response.output_text.done" and event.get("text"):
            return [LiveEvent("transcript_out", text=_string(event, "text"), replace=True, final=True)]
        if calls:
            batch = dict.fromkeys(call.call_id for call in calls)
            if len(self.batches) + len(batch) > _MAX_PENDING:
                raise ValueError("too many pending tool calls")
            for cid in batch:
                self.batches[cid] = batch
            return calls
        return []


def _completion(usage: object) -> list[LiveEvent]:
    events = [LiveEvent("turn_complete")]
    if not isinstance(usage, dict):
        return events
    inp, out = usage.get("input_token_details"), usage.get("output_token_details")
    if not isinstance(inp, dict) or not isinstance(out, dict):
        return events
    counts: list[int] = []
    for block, keys in ((inp, ("text_tokens", "audio_tokens", "image_tokens")), (out, ("text_tokens", "audio_tokens"))):
        for key in keys:
            n = block.get(key)
            if type(n) is not int or n < 0:
                return events
            counts.append(n)
    events.append(LiveEvent("usage", usage=Usage(*counts)))
    return events


def _calls(items: list) -> list[LiveEvent]:
    # Validate the whole batch before any command reaches LiveAgent.
    if not isinstance(items, list) or not items or len(items) > _MAX_PENDING:
        raise ValueError("missing tool calls")
    calls = []
    for item in items:
        args = item["arguments"]
        if isinstance(args, str):
            args = json.loads(args)
        if not isinstance(args, dict):
            raise ValueError("invalid tool arguments")
        calls.append(LiveEvent("tool_call", name=_string(item, "name"), call_id=_string(item, "call_id"), args=args))
    return calls


class SeedRealtimeBackend:
    max_fps = 2.0
    prefers_crops = False
    audio_rate = 16_000
    cancel_on_interrupt = True
    wait_for_delegate = True
    guard_retries = True
    frame_allowed: Callable[[Frame], bool] | None = None

    def __init__(self, model: str = _MODEL, *, api_key: str | None):
        if model != _MODEL:
            raise ProviderError("unsupported Seed-Realtime model")
        if not api_key or not api_key.strip():
            raise ProviderError("missing SEED_REALTIME_API_KEY")
        self.model = model
        self.name = f"seed-realtime:{model}"
        self._key = api_key.strip()
        self._ws: ClientConnection | None = None
        self._read_lock = asyncio.Lock()
        self._closed_ack = False
        self._pcm = bytearray()
        self._next = 0.0
        self._replies = _Replies()
        self.observe: Callable[[str], None] | None = None
        self._new_caption = True

    @property
    def response_id(self) -> str:
        return self._replies.identity

    def invalidate(self) -> bool:
        return self._replies.stop(_Phase.WAITING_FOR_INPUT)

    def reply_predates_speech(self) -> bool:
        return bool(self.response_id and self.response_id == self._replies.before_speech)

    async def cancel_response(self) -> None:
        if self._replies.cancel_pending:
            self._replies.cancel_pending = False
            await self._send({"type": "response.cancel"})

    def _observe(self, kind: str) -> None:
        if self.observe is not None:
            with suppress(Exception):
                self.observe(kind)

    async def _receive(self, ws: ClientConnection) -> dict:
        event = json.loads(await ws.recv())
        if not isinstance(event, dict):
            raise ValueError("invalid Seed-Realtime message")
        kind = _string(event, "type")
        if not kind.startswith(("response.", _ASR)):
            self._observe(kind)
        return event

    async def connect(self, system: str, tools: Sequence[ToolSpec]) -> None:
        payload = {
            "type": "session.create",
            "session": {
                "model": self.model,
                "instructions": system,
                "audio": {
                    "input": {"format": {"type": "pcm", "rate": 16000}},
                    "output": {
                        "format": {"type": "pcm_s16le", "rate": 24000},
                        "voice": "zh_female_vv_jupiter_bigtts",
                    },
                },
                "tools": [
                    {"type": "function", "name": t.name, "description": t.description, "parameters": t.parameters}
                    for t in tools
                ],
            },
            # The vendor's Python, Go and Web demos put extension next to session.
            "extension": {"video": {"frame_format": "JPEG", "frame_rate": int(self.max_fps)}},
        }
        ws = None
        try:
            async with asyncio.timeout(10):
                ws = await _Connect(
                    _URL,
                    additional_headers={"X-Api-Key": self._key},
                    ssl=ssl.create_default_context(cafile=certifi.where()),
                    proxy=ws_proxy(_URL),
                    close_timeout=2,
                )
                await ws.send(json.dumps(payload))
                while True:
                    kind = (await self._receive(ws))["type"]
                    if kind == "session.created":
                        self._ws = ws
                        self._closed_ack = False
                        self._new_caption = True
                        return
                    if kind in ("error", "session.closed"):
                        break
        except InvalidStatus as exc:
            code = exc.response.status_code
            if code in (401, 403):
                raise ProviderError("Check your Doubao Voice API key and Seed-Realtime access") from None
            raise ProviderError(f"Seed-Realtime connection refused (HTTP {code})") from None
        except TimeoutError:
            raise ProviderError("Seed-Realtime connection timed out") from None
        except Exception:
            # Neither handshake failures nor server messages are safe to echo.
            raise ProviderError("Could not connect to Seed-Realtime") from None
        finally:
            if ws is not None and self._ws is not ws:
                with suppress(Exception):
                    await ws.close()
        raise ProviderError("Seed-Realtime session creation failed")

    async def _send(self, payload: dict) -> None:
        if self._ws is None:
            raise ProviderError("Seed-Realtime is disconnected")
        try:
            await self._ws.send(json.dumps(payload))
            if payload["type"] in (
                "input_audio_buffer.append",
                "input_image_buffer.append",
                "conversation.item.create",
            ):
                self._observe(payload["type"])
        except Exception:
            raise ProviderError("Seed-Realtime send failed") from None

    async def send_audio(self, pcm: bytes, rate: int) -> None:
        if rate != 24000:
            raise ProviderError("Seed-Realtime requires 24 kHz client PCM")
        # Packetize before resampling: even a split sample survives, and each
        # packet spans an integral number of samples at both rates.
        self._pcm.extend(pcm)
        while len(self._pcm) >= _PACKET:
            delay = self._next - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            # Absorb scheduler jitter but never catch up after a stall.
            now = time.monotonic()
            self._next = (now if now - self._next > 0.005 else self._next) + 0.020
            packet = resample_pcm16(bytes(self._pcm[:_PACKET]), rate, self.audio_rate)
            del self._pcm[:_PACKET]
            await self._send({"type": "input_audio_buffer.append", "audio": base64.b64encode(packet).decode()})

    async def send_image(self, image: str, frame_id: str) -> None:
        await self._send({"type": "input_image_buffer.append", "image": image, "frame_id": frame_id})

    async def send_frame(self, frame: Frame, note: str = "") -> bool:
        if "crop" in frame.meta:
            return False
        ws = self._ws
        image = await asyncio.to_thread(_jpeg, frame.jpeg)
        if ws is not self._ws or (self.frame_allowed is not None and not self.frame_allowed(frame)):
            return False
        await self._send({"type": "input_image_buffer.append", "image": image})
        return True

    async def send_text(self, text: str) -> None:
        raise ProviderError("Seed-Realtime has no user text input")

    async def send_tool_result(self, call_id: str, name: str, result: dict) -> None:
        batch = self._replies.batches.get(call_id)
        if batch is None or batch[call_id] is not None:
            return  # canceled or already answered
        batch[call_id] = {
            "type": "message",
            "role": "tool",
            "call_id": call_id,
            "content": [{"type": "input_text", "text": json.dumps(result, ensure_ascii=False)}],
        }
        if None not in batch.values():
            for cid in batch:
                del self._replies.batches[cid]
            await self._send({"type": "conversation.item.create", "items": list(batch.values())})

    def _events(self, event: dict) -> list[LiveEvent]:
        kind = event["type"]
        if kind in (_ASR + "started", _ASR + "completed") and not self._replies.input_boundary(event):
            return []
        if kind.startswith(_ASR):
            self._observe(kind)
        if kind == _ASR + "started":
            self._new_caption = True
        elif kind == _ASR + "delta":
            if not self._replies.asr_open:
                self._replies.before_speech = self.response_id
            self._replies.asr_open = True
            delta = event.get("delta")
            if isinstance(delta, str) and delta:
                first, self._new_caption = self._new_caption, False
                return [LiveEvent("transcript_in", text=delta, replace=first)]
        elif kind == _ASR + "completed":
            self._new_caption = True
            text = event.get("transcript") or event.get("text")
            if isinstance(text, str) and text:
                return [LiveEvent("transcript_in", text=text, final=True)]
        elif kind == _ASR + "failed":
            self._replies.asr_open = False
            self._replies.asr_predates_stop = False
            return [LiveEvent("error", text="Seed-Realtime transcription failed")]
        elif kind.startswith("response."):
            accepted = self._replies.response(event)
            if accepted:
                self._observe(kind)
            return accepted
        return []

    async def events(self) -> AsyncIterator[LiveEvent]:
        ws = self._ws
        if ws is None:
            raise ProviderError("Seed-Realtime is disconnected")
        try:
            while ws is self._ws:
                async with self._read_lock:
                    if ws is not self._ws:
                        break
                    event = await self._receive(ws)
                    self._closed_ack = event["type"] in ("session.closed", "error")
                if ws is not self._ws or event["type"] == "session.closed":
                    break
                if event["type"] == "error":
                    raise ProviderError("Seed-Realtime server error")
                for item in self._events(event):
                    if item.kind == "tool_call" and item.call_id not in self._replies.batches:
                        continue
                    yield item
        except Exception:
            if ws is self._ws:
                self.invalidate()
                yield LiveEvent("error", text="Seed-Realtime connection or protocol error")
        if ws is self._ws:
            await self._shutdown(False)
        yield LiveEvent("closed")

    async def _shutdown(self, graceful: bool) -> None:
        ws, self._ws = self._ws, None
        self._pcm.clear()
        self._next = 0.0
        self._replies = _Replies()
        if ws is None:
            return
        try:
            if graceful:
                async with asyncio.timeout(3):
                    await ws.send(json.dumps({"type": "session.close"}))
                    async with self._read_lock:
                        while not self._closed_ack:
                            self._closed_ack = (await self._receive(ws))["type"] in ("session.closed", "error")
        except Exception:
            pass  # A timed-out or disconnected peer still needs local cleanup.
        finally:
            with suppress(Exception):
                await ws.close()

    async def close(self) -> None:
        await self._shutdown(True)


def create(model: str, config: Any, **kw: Any) -> SeedRealtimeBackend:
    return SeedRealtimeBackend(model, api_key=config.api_key("seed-realtime"))
