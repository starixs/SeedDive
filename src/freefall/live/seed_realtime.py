"""Doubao Seed-Realtime. LiveAgent owns capture, playback and all tool execution."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import re
import ssl
import time
from collections import OrderedDict, deque
from contextlib import suppress
from enum import Enum, auto
from typing import Any, AsyncIterator, Awaitable, Callable, Sequence

from freefall.windows_timing import mark as timeline_mark

import certifi
from PIL import Image
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from freefall.audio.utterance import clean_transcript
from freefall.audio.vad import EnergyVAD
from freefall.capture.gate import draft
from freefall.config import SEED_REALTIME, ws_proxy
from freefall.providers.base import ProviderError
from freefall.redact import error_text, redact_provider_text
from freefall.types import Frame, ToolSpec
from freefall.live.base import LiveEvent, Usage, resample_pcm16
from freefall.live.local_wake import VoiceContext, VoiceContextChanged

_log = logging.getLogger(__name__)

_URL = "wss://openspeech.bytedance.com/api/v3/realtime"
_MODEL = SEED_REALTIME.partition(":")[2]
_ASR = "conversation.item.input_audio_transcription."
_PACKET = 960  # 20 ms of mono PCM16 at the client's 24 kHz


class _SpeechOnset:
    """Delay five 20 ms packets so a short tap never reaches the remote VAD."""

    def __init__(self):
        self.vad = EnergyVAD(rate=24000, start_ms=100, hangover_ms=180)
        self.pending: deque[bytes] = deque()
        self.speaking = False
        self.suppressed = 0

    def feed(self, packet: bytes, protect: bool) -> bytes:
        if not protect and not self.pending:
            return packet
        if not protect and not self.speaking and self.vad._voiced_samples == 0:
            # Protection ended with no active or pending speech onset; drop
            # trailing/ambient silence immediately so idle audio has 0 ms lag.
            self.pending.clear()
            self.vad.clear_utterance()
            return packet
        for event in self.vad.feed(packet, emit_speech=False):
            self.speaking = event.kind == "start"
        if not protect and not self.speaking and self.vad._voiced_samples == 0:
            self.pending.clear()
            self.vad.clear_utterance()
            return packet
        self.pending.append(packet)
        if len(self.pending) <= 5:
            return bytes(_PACKET)
        out = self.pending.popleft()
        if self.speaking or not protect:
            return out
        if any(out):
            self.suppressed += 1
        return bytes(_PACKET)


class _Connect(connect):
    def process_redirect(self, exc: Exception) -> Exception:
        # websockets otherwise forwards additional_headers to the redirect target.
        return exc


def _jpeg(data: bytes) -> str:
    with Image.open(io.BytesIO(data), formats=["JPEG"]) as source:
        image: Image.Image = source
        scale = min(1, 720 / min(image.size))
        if scale < 1:
            size = round(image.width * scale), round(image.height * scale)
            box = draft(image, size)
            image = image.copy() if image.size == size else image.resize(size, Image.Resampling.LANCZOS, box=box)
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
    PLAYBACK_CANCELED = auto()
    WAITING_FOR_INPUT = auto()


_MAX_PENDING = 64
_MAX_EARLY_EVENTS = 1024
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
        self.require_input = False
        self.trigger = ""
        self.speech_resolved = asyncio.Event()
        self.classifying = False
        self.canceled_at = 0.0
        self.early: list[dict] = []
        self.rid = self.qid = self.identity = ""
        self.seen: OrderedDict[tuple[str, str], None] = OrderedDict()
        self.batches: dict[str, dict[str, dict | None]] = {}

    def remember(self, category: str, value: str) -> bool:
        if not value:
            return True
        if len(value) > 512:
            raise ValueError("Seed-Realtime identifier limit")
        key = (category, value)
        if key in self.seen:
            self.seen.move_to_end(key)
            return False
        if len(self.seen) >= _MAX_IDS:
            self.seen.popitem(last=False)
        self.seen[key] = None
        return True

    def stop(self, phase: _Phase) -> bool:
        active = self.phase is _Phase.ACTIVE
        self.speech_resolved.set()
        self.early.clear()
        if phase is _Phase.WAITING_FOR_INPUT or self.trigger == "tool":
            self.trigger = ""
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
            self.speech_resolved.clear()
            self.early.clear()
            self.before_speech = self.identity
        if not self.asr_open:
            self.speech_resolved.set()
            text = event.get("transcript") or event.get("text")
            if not isinstance(text, str) or not text.strip():
                self.early.clear()
                return False
            if not self.remember("item", _id(event, "item_id")):
                return False
            words = clean_transcript(text)
            if not words or re.fullmatch(r"[嗯呃唔，。！、\s]+", words):
                if self.require_input:
                    self.early.clear()
                    return False
            elif not finishing_old:
                self.trigger = "speech"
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
            if self.require_input and not self.trigger:
                return [LiveEvent("unprompted")]
            if qid and qid != self.qid and not self.remember("question", qid):
                return []
            if not rid and self.phase is _Phase.ACTIVE and (not qid or qid == self.qid):
                return []
            self.batches.clear()
            self.speech_resolved.set()
            # Only an accepted user's utterance can release a previous action's
            # feedback guard. A new response ID alone may be a tool follow-up.
            args = {}
            if self.trigger == "speech":
                args["from_speech"] = True
            elif self.require_input and self.trigger == "tool":
                args["continuation"] = True
            self.trigger = ""
            self.serial += 1
            self.rid, self.qid = rid, qid
            self.identity = rid if rid and not rid.startswith("local:") else f"local:{self.serial}"
            self.phase = _Phase.ACTIVE
            return [LiveEvent("response_started", args=args)]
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
            if self.phase is _Phase.PLAYBACK_CANCELED:
                return []
            if self.require_input and (self.batches or self.trigger == "tool") and self.trigger != "speech":
                # Reject all further output from this response. Only the
                # already accepted batch can finish, after the ASR boundary.
                self.phase = _Phase.PLAYBACK_CANCELED
                self.canceled_at = time.monotonic()
                self.speech_resolved.clear()
                return [LiveEvent("playback_interrupted")]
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


def _hosted_handshake_notice(status: int | None) -> str:
    """A fixed user-facing reason for the desktop, never the response body."""
    if status in (401, 403):
        return "请检查锐识账号登录和实时语音权限"
    if status == 402:
        return "锐识积分不足，请充值后恢复监听"
    if status == 429:
        return "锐识实时请求过于频繁，请稍后重试。"
    if status is not None and 400 <= status < 500:
        return "锐识实时语音服务拒绝了请求"
    return "锐识实时服务暂不可用，请稍后重试。"


class SeedRealtimeBackend:
    max_fps = 2.0
    prefers_crops = False
    audio_rate = 16_000
    cancel_on_interrupt = True
    wait_for_delegate = True
    guard_retries = True
    frame_allowed: Callable[[Frame], bool] | None = None

    def __init__(self, model: str = _MODEL, *, api_key: str | None, hosted_session: str | None = None):
        if model != _MODEL:
            raise ProviderError("unsupported Seed-Realtime model")
        if not hosted_session and (not api_key or not api_key.strip()):
            raise ProviderError("missing SEED_REALTIME_API_KEY")
        self.model = model
        self.name = f"raixis-realtime:{model}" if hosted_session else f"seed-realtime:{model}"
        self._hosted_session = hosted_session
        self.voice_context: VoiceContext | None = None
        self.terminal_error = None
        self._key = (api_key or "").strip()
        self._ws: ClientConnection | None = None
        self._read_lock = asyncio.Lock()
        self._closed_ack = False
        self._pcm = bytearray()
        self._next = 0.0
        self._replies = _Replies()
        if hosted_session:
            self.require_user_turns()
        self._onset = _SpeechOnset()
        self.playing: Callable[[], bool] | None = None
        self.classify_interruption: Callable[[str], Awaitable[str]] | None = None
        self.observe: Callable[[str], None] | None = None
        self._new_caption = True
        self.on_delivery: Callable[[str, str], None] | None = None

    @property
    def active_task(self) -> bool:
        """True only while a response generation or tool batch/continuation is in flight."""
        r = self._replies
        return bool(r.phase is _Phase.ACTIVE or r.batches or r.trigger == "tool")

    def discard_input_audio(self) -> None:
        self._onset = _SpeechOnset()
        self._pcm.clear()

    @property
    def reply_pending(self) -> bool:
        r = self._replies
        # A bare ASR start can be room noise. Local speech keeps the idle
        # clock alive independently. Never discard words or an early reply.
        return bool(
            r.phase is _Phase.ACTIVE
            or r.batches
            or r.classifying
            or r.trigger
            or r.early
            or (r.asr_open and not self._new_caption)
        )

    @property
    def partial_input_only(self) -> bool:
        # The vendor may never finalize an empty or abandoned utterance.
        # Local speech and each ASR delta independently reset the idle timer.
        r = self._replies
        return self.orphaned_input and r.asr_open and not r.early and not r.trigger

    @property
    def orphaned_input(self) -> bool:
        # A reordered or lost reply can leave a speech trigger with no
        # generation. Only recycle the transport, never replay a request.
        r = self._replies
        return not (r.phase is _Phase.ACTIVE or r.classifying or r.batches or r.trigger == "tool")

    @property
    def waiting_for_input(self) -> bool:
        return self._replies.phase is _Phase.WAITING_FOR_INPUT

    @property
    def response_id(self) -> str:
        return self._replies.identity

    @property
    def filtered_audio_packets(self) -> int:
        return self._onset.suppressed

    def invalidate(self) -> bool:
        self._onset = _SpeechOnset()
        self._pcm.clear()
        return self._replies.stop(_Phase.WAITING_FOR_INPUT)

    async def allow_pending_action(self) -> bool:
        r = self._replies
        if r.classifying:
            await r.speech_resolved.wait()
            if r.trigger == "speech":
                return False
        if r.phase is not _Phase.PLAYBACK_CANCELED:
            return True
        # Cancellation may precede ASR start. Never dispatch through an
        # unresolved utterance, even if the transcription service stalls.
        if not r.asr_open and not r.speech_resolved.is_set():
            with suppress(TimeoutError):
                async with asyncio.timeout(r.canceled_at + 0.35 - time.monotonic()):
                    await r.speech_resolved.wait()
        if r.asr_open:
            with suppress(TimeoutError):
                async with asyncio.timeout(2):
                    await r.speech_resolved.wait()
        return not r.asr_open and r.trigger != "speech"

    def reply_predates_speech(self) -> bool:
        return bool(self.response_id and self.response_id == self._replies.before_speech)

    def require_user_turns(self) -> None:
        self._replies.require_input = True

    async def cancel_response(self) -> None:
        if self._replies.cancel_pending:
            self._replies.cancel_pending = False
            await self._send({"type": "response.cancel"})

    def _observe(self, kind: str) -> None:
        if self.observe is not None:
            with suppress(Exception):
                self.observe(kind)

    async def _receive(self, ws: ClientConnection) -> dict:
        try:
            event = json.loads(await ws.recv())
        except ConnectionClosed as exc:
            close = exc.rcvd or exc.sent
            code = close.code if close is not None else None
            reason = redact_provider_text((close.reason or "").strip(), (self._key,))[:120] if close is not None else ""
            _log.warning(
                "seed_realtime_ws_closed hosted=%s code=%s reason=%s",
                bool(self._hosted_session),
                code,
                reason or "none",
            )
            if self._hosted_session and exc.rcvd:
                self.terminal_error = {
                    4400: "锐识实时语音请求无效",
                    # An open socket may outlive its bearer. Reconnect once with a fresh token.
                    4401: None if self._ws is ws else "锐识登录已过期，请重新登录",
                    4402: "锐识积分不足，请充值后恢复监听",
                    4403: "锐识实时语音未开通",
                    4429: "锐识实时语音连接过多",
                    4510: "锐识实时语音服务拒绝了请求",
                }.get(exc.rcvd.code)
            raise
        if not isinstance(event, dict):
            raise ValueError("invalid Seed-Realtime message")
        kind = _string(event, "type")
        if not kind.startswith(("response.", _ASR)):
            self._observe(kind)
        return event

    def bind_voice_session(self, sid: str) -> None:
        if not self._hosted_session or self._ws is not None:
            raise ValueError("Cannot rebind an active or direct voice connection")
        self._hosted_session = sid

    async def connect(self, system: str | Callable[[], str], tools: Sequence[ToolSpec]) -> None:
        payload = {
            "type": "session.create",
            "session": {
                "model": self.model,
                "instructions": "",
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
        url = _URL
        headers = {"X-Api-Key": self._key}
        if self._hosted_session:
            from .. import raixis_auth

            url = raixis_auth.api_base().replace("http", "ws", 1) + "/api/seeddive/v1/realtime"
            # The lazy wake loop reports terminal_error when the session ends.
            self.terminal_error = None
            try:
                token = await asyncio.to_thread(raixis_auth.get_access_token)
            except raixis_auth.RaixisAuthError as exc:
                self.terminal_error = _hosted_handshake_notice(exc.status_code)
                raise ProviderError(self.terminal_error) from None
            if not token:
                self.terminal_error = "请先登录锐识账号"
                raise ProviderError(self.terminal_error)
            headers = {
                **raixis_auth.client_headers(),
                "Authorization": f"Bearer {token}",
                "X-SeedDive-Session-Id": self._hosted_session,
            }
        ws = None
        try:
            async with asyncio.timeout(10):
                ws = await _Connect(
                    url,
                    additional_headers=headers,
                    subprotocols=["raixis.context.v1"] if self.voice_context else None,
                    ssl=ssl.create_default_context(cafile=certifi.where()) if url.startswith("wss:") else None,
                    proxy=ws_proxy(url),
                    close_timeout=2,
                )
                resume_owner = None
                context = ""
                if self.voice_context and getattr(ws, "subprotocol", None) == "raixis.context.v1":
                    status = await self._receive(ws)
                    if status["type"] != "raixis.context" or type(status.get("resuming")) is not bool:
                        raise ValueError("Invalid voice context")
                    context = self.voice_context.restore(status["owner"], status["resuming"])
                    if status["resuming"]:
                        resume_owner = status["owner"]
                payload["session"]["instructions"] = (system() if callable(system) else system) + context
                await ws.send(json.dumps(payload))
                while True:
                    event = await self._receive(ws)
                    kind = event["type"]
                    if kind == "raixis.context":
                        if (
                            not resume_owner
                            or not self.voice_context
                            or event.get("owner") != resume_owner
                            or event.get("resuming") is not False
                        ):
                            raise ValueError("Unexpected voice resume fallback")
                        payload["session"]["instructions"] = (
                            system() if callable(system) else system
                        ) + self.voice_context.restore(resume_owner, False)
                        resume_owner = None
                        await ws.send(json.dumps(payload))
                        continue
                    if kind == "session.created":
                        self._ws = ws
                        self._closed_ack = False
                        self._new_caption = True
                        _log.info(
                            "seed_realtime_connected hosted=%s resuming=%s",
                            bool(self._hosted_session),
                            bool(resume_owner),
                        )
                        return
                    if kind in ("error", "session.closed"):
                        _log.warning(
                            "seed_realtime_handshake_rejected hosted=%s event=%s",
                            bool(self._hosted_session),
                            kind,
                        )
                        break
        except VoiceContextChanged:
            raise
        except InvalidStatus as exc:
            code = exc.response.status_code
            _log.warning(
                "seed_realtime_connect_http_error hosted=%s status=%s",
                bool(self._hosted_session),
                code,
            )
            if self._hosted_session:
                self.terminal_error = _hosted_handshake_notice(code)
                raise ProviderError(self.terminal_error) from None
            if code in (401, 403):
                raise ProviderError("Check your Doubao Voice API key and Seed-Realtime access") from None
            raise ProviderError(f"Seed-Realtime connection refused (HTTP {code})") from None
        except TimeoutError:
            _log.warning("seed_realtime_connect_timeout hosted=%s", bool(self._hosted_session))
            if self._hosted_session:
                self.terminal_error = "锐识实时语音连接超时，请稍后重试。"
            raise ProviderError("Seed-Realtime connection timed out") from None
        except Exception as exc:
            _log.warning(
                "seed_realtime_connect_error hosted=%s exc_type=%s err=%s",
                bool(self._hosted_session),
                type(exc).__name__,
                redact_provider_text(error_text(exc, limit=200), (self._key,)),
            )
            # Neither handshake failures nor server messages are safe to echo.
            raise ProviderError(self.terminal_error or "Could not connect to Seed-Realtime") from None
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

    async def send_audio(self, pcm: bytes, rate: int, *, catching_up: bool = False) -> None:
        if rate != 24000:
            raise ProviderError("Seed-Realtime requires 24 kHz client PCM")
        # Packetize before resampling: even a split sample survives, and each
        # packet spans an integral number of samples at both rates.
        self._pcm.extend(pcm)
        while len(self._pcm) >= _PACKET:
            delay = self._next - time.monotonic()
            if delay > 0:
                if os.name == "nt" and os.environ.get("STARDIVE_LIVE") == "1":
                    # Windows IOCP timers may round a 20 ms wait up to ~31 ms.
                    await asyncio.to_thread(time.sleep, delay)
                else:
                    await asyncio.sleep(delay)
            now = time.monotonic()
            if os.name == "nt" and os.environ.get("STARDIVE_LIVE") == "1" and not catching_up:
                self._next = (now if now - self._next > 0.015 else self._next) + 0.020
            else:
                # Keep the packet clock anchored across jitter, with bounded wake catch-up.
                interval = 0.010 if catching_up else 0.020
                self._next = now + interval if now - self._next >= interval else max(self._next + interval, now + 0.010)
            if len(self._pcm) < _PACKET:
                return  # takeover cleared the buffer during pacing
            pcm_packet = bytes(self._pcm[:_PACKET])
            del self._pcm[:_PACKET]
            r = self._replies
            if r.require_input:
                protect = (
                    r.phase is _Phase.ACTIVE
                    or bool(r.batches)
                    or r.trigger == "tool"
                    or bool(self.playing and self.playing())
                )
                pcm_packet = self._onset.feed(pcm_packet, protect)
            packet = resample_pcm16(pcm_packet, rate, self.audio_rate)
            await self._send({"type": "input_audio_buffer.append", "audio": base64.b64encode(packet).decode()})
            if not getattr(self, "_logged_audio_stream", False):
                timeline_mark("seed_audio_sent")
                self._logged_audio_stream = True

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

    async def render_reply(self, text: str) -> bytes:
        """Dedicated output-only connection. Never attach tools, frames or microphone audio."""
        if self._ws is not None or not text.strip() or len(text) > 400:
            raise ValueError("invalid voice reply")
        audio = bytearray()
        try:
            async with asyncio.timeout(24):
                await self.connect("", [])
                await self._send({"type": "input_audio_mute.commit"})
                await self._send({"type": "speech_text_buffer.commit", "text": text})
                while True:
                    event = await self._receive(self._ws)
                    kind = event["type"]
                    if kind == "response.output_audio.delta":
                        chunk = base64.b64decode(_string(event, "delta"), validate=True)
                        if len(chunk) % 2 or len(audio) + len(chunk) > 24_000 * 2 * 90:
                            raise ValueError("invalid speech audio")
                        audio.extend(chunk)
                    elif kind in ("response.output_audio.done", "response.done"):
                        if any(audio):
                            return bytes(audio)
                        break
                    elif kind in ("error", "session.closed", "response.canceled"):
                        break
                raise ProviderError("Seed-Realtime returned no playable audio")
        finally:
            await self.close()

    async def send_tool_result(self, call_id: str, name: str, result: dict) -> None:
        batch = self._replies.batches.get(call_id)
        if batch is None or batch[call_id] is not None:
            if self.on_delivery:
                self.on_delivery(call_id, "skipped")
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
            state = "send_unknown"
            try:
                await self._send({"type": "conversation.item.create", "items": list(batch.values())})
                state = "sent"
            finally:
                if self.on_delivery:
                    for cid in batch:
                        self.on_delivery(cid, state)
            # A hosted submission is an acknowledgement, not a request for
            # another generation. The independent planner owns all feedback.
            if not self._hosted_session and self.response_id and not self._replies.trigger:
                self._replies.trigger = "tool"

    def _events(self, event: dict) -> list[LiveEvent]:
        kind = event["type"]
        if kind in (_ASR + "started", _ASR + "completed") and not self._replies.input_boundary(event):
            return []
        if kind.startswith(_ASR):
            self.asr_item = _id(event, "item_id")
            self._observe(kind)
        if kind == _ASR + "started":
            self._new_caption = True
        elif kind == _ASR + "delta":
            if not self._replies.asr_open:
                self._replies.speech_resolved.clear()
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
                final = LiveEvent("transcript_in", text=text, final=True)
                if self._replies.phase is _Phase.PLAYBACK_CANCELED:
                    early, self._replies.early = self._replies.early, []
                    self._replies.stop(_Phase.READY)
                    self._replies.early = early
                    return [LiveEvent("interrupted"), final]
                return [final]
        elif kind == _ASR + "failed":
            if self._replies.phase is _Phase.PLAYBACK_CANCELED:
                self._replies.stop(_Phase.READY)
                self._replies.asr_open = False
                return [LiveEvent("interrupted"), LiveEvent("error", text="Seed-Realtime transcription failed")]
            self._replies.early.clear()
            self._replies.asr_open = False
            self._replies.asr_predates_stop = False
            return [LiveEvent("error", text="Seed-Realtime transcription failed")]
        elif kind.startswith("response."):
            replies = self._replies
            if (
                replies.require_input
                and replies.asr_open
                and replies.trigger != "speech"
                and (kind in ("response.created", "response.output_audio.started") or replies.early)
                and not (kind == "response.canceled" and event.get("response_id") == replies.rid)
            ):
                # Some streams start generation before the final transcript.
                # Never play or dispatch this reply until that utterance is accepted.
                if len(replies.early) >= _MAX_EARLY_EVENTS:
                    raise ValueError("too many responses before transcription")
                replies.early.append(event)
                return []
            accepted = self._replies.response(event)
            if accepted and accepted[0].kind != "unprompted":
                self._observe(kind)
            return accepted
        return []

    async def _interruption(self, event: dict) -> str:
        r = self._replies
        if not self.classify_interruption or not r.identity or r.asr_predates_stop:
            return "accept"
        if not (
            r.phase in (_Phase.ACTIVE, _Phase.PLAYBACK_CANCELED)
            or r.batches
            or r.trigger == "tool"
            or (self.playing and self.playing())
        ):
            return "accept"
        text = event.get("transcript") or event.get("text")
        if (
            not isinstance(text, str)
            or not (words := clean_transcript(text))
            or re.fullmatch(r"[嗯呃唔，。！、\s]+", words)
        ):
            return "accept"
        if ("item", event.get("item_id")) in r.seen or ("asr", event.get("event_id")) in r.seen:
            return "accept"
        identity = r.identity
        r.classifying = True
        r.speech_resolved.clear()
        try:
            verdict = await self.classify_interruption(words)
            return verdict if identity == r.identity else "discard"
        finally:
            r.classifying = False
            r.speech_resolved.set()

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
                if event["type"] == _ASR + "completed":
                    verdict = await self._interruption(event)
                    if verdict == "discard":
                        continue
                    if verdict in ("background", "incomplete"):
                        # Resolve any pending audio-only pause without granting a new turn.
                        self._events(dict(event, text="", transcript=""))
                        if verdict == "incomplete":
                            yield LiveEvent("incomplete_request")
                        continue
                for item in self._events(event):
                    if item.kind == "tool_call" and item.call_id not in self._replies.batches:
                        continue
                    yield item
                if event["type"] == _ASR + "completed" and self._replies.early:
                    early, self._replies.early = self._replies.early, []
                    # Seed can send synthesized audio before response.created. Bind it only
                    # to the matching question, after acceptance of the user's transcript.
                    if early[0]["type"] == "response.output_audio.started":
                        qid = early[0].get("question_id")
                        for i, candidate in enumerate(early):
                            if candidate["type"] == "response.created":
                                if (
                                    qid
                                    and qid == candidate.get("question_id")
                                    and all(e["type"].startswith("response.output_audio.") for e in early[:i])
                                ):
                                    early.insert(0, early.pop(i))
                                else:
                                    early = early[i:]
                                break
                        else:
                            early = []
                    for deferred in early:
                        if self._replies.phase is _Phase.WAITING_FOR_INPUT:
                            break
                        for item in self._events(deferred):
                            yield item
        except Exception as exc:
            if ws is self._ws:
                _log.warning(
                    "seed_realtime_protocol_error hosted=%s exc_type=%s err=%s",
                    bool(self._hosted_session),
                    type(exc).__name__,
                    redact_provider_text(error_text(exc, limit=200), (self._key,)),
                )
                self.invalidate()
                yield LiveEvent("error", text="Seed-Realtime connection or protocol error")
        if ws is self._ws:
            await self._shutdown(False)
        yield LiveEvent("closed")

    async def _shutdown(self, graceful: bool) -> None:
        ws, self._ws = self._ws, None
        self.playing = None
        self.classify_interruption = None
        self._onset.pending.clear()
        self._onset.vad.clear_utterance()
        self._onset.speaking = False
        self._pcm.clear()
        self._next = 0.0
        self._replies = _Replies()
        if ws is None:
            return
        _log.info("seed_realtime_shutdown hosted=%s graceful=%s", bool(self._hosted_session), graceful)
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
