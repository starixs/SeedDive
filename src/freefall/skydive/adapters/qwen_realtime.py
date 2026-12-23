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
from typing import AsyncIterator, Callable

import certifi
from websockets.asyncio.client import ClientConnection, connect as ws_connect

from websockets.exceptions import ConnectionClosed, InvalidStatus

from ... import raixis_auth
from ...config import ws_proxy
from ...live.seed_realtime import _Connect as hosted_connect
from ...providers.base import ProviderError
from ..audio import CHUNK_BYTES, wait_for_qwen_session
from ..context import ContextManager
from ..vision import ScaledFrame
from .base import ModelSessionAdapter, TurnTelemetry


WireObserver = Callable[[int, str, str | bytes], None]


class HostedError(ProviderError):
    """Only fixed, user-facing reasons may cross the gateway boundary."""


def hosted_error(exc: Exception) -> str:
    if isinstance(exc, HostedError):
        return str(exc)
    code = 0
    if isinstance(exc, ConnectionClosed) and exc.rcvd:
        code = exc.rcvd.code
    elif isinstance(exc, InvalidStatus):
        code = exc.response.status_code
    elif isinstance(exc, raixis_auth.RaixisAuthError):
        code = exc.status_code or 0
    return {
        401: "锐识登录已过期，请重新登录。",
        403: "请确认锐识账号已开通 Skydive。",
        4401: "锐识登录已过期，请重新登录。",
        4402: "锐识积分不足，请充值后恢复监听。",
        4403: "请确认锐识账号已开通 Skydive。",
        4429: "锐识实时连接过多，请关闭其他监听后重试。",
        4503: "锐识实时服务暂不可用，请稍后重试。",
        4510: "锐识实时服务拒绝了请求，请检查模型权限。",
    }.get(code, "锐识实时连接失败，请检查网络和登录状态。")


def _authorize(base: str, model: str) -> str:
    token = raixis_auth.get_access_token(api_base_url=base)
    if not token:
        raise HostedError("请先登录锐识账号。")
    account = raixis_auth.fetch_account(api_base_url=base, access_token=token)
    models = account.get("realtime_models")
    if not isinstance(models, list) or not all(isinstance(m, str) for m in models) or model not in models:
        raise HostedError("锐识账号未开通 Skydive，请检查实时模型权限。")
    return token


class _ObservedSocket:
    def __init__(self, ws: ClientConnection, ordinal: int, observer: WireObserver) -> None:
        self._ws = ws
        self._ordinal = ordinal
        self._observer = observer

    def _observe(self, direction: str, raw: str | bytes) -> None:
        try:
            self._observer(self._ordinal, direction, raw)
        except (Exception, asyncio.CancelledError):
            # Only isolate callback failures. Socket cancellation must propagate.
            pass

    async def send(self, raw: str | bytes) -> None:
        await self._ws.send(raw)
        self._observe("send", raw)

    async def recv(self) -> str | bytes:
        raw = await self._ws.recv()
        self._observe("recv", raw)
        return raw

    @property
    def transport(self):
        return self._ws.transport

    async def close(self) -> None:
        await self._ws.close()


class QwenRealtimeAdapter(ModelSessionAdapter):
    arch = "realtime_ws"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "qwen3.8-omni-flash-realtime",
        hosted_session: str | None = None,
        host: str = "dashscope.aliyuncs.com",
        timeout_s: float = 20.0,
        max_hot_ws_turns: int | None = None,
    ) -> None:
        self.hosted_session = hosted_session
        self.api_key = api_key.strip()
        self.model = model
        self.host = host
        self.timeout_s = timeout_s
        self.max_hot_ws_turns = max_hot_ws_turns
        self.name = f"qwen_realtime:{model}"
        super().__init__()
        # Set before open. The callback must hand off raw data without blocking.
        self.wire_observer: WireObserver | None = None
        self._socket_ordinal = 0
        self._ws: ClientConnection | _ObservedSocket | None = None
        self._system_prompt = ""
        self._sent_any_audio = False
        self._ws_turn_items: list[tuple[str, list[str], bool]] = []
        self._goal_item_id: str | None = None
        self._ws_pruned_items: int = 0
        self._prestreamed = bytearray()

    async def open(self, system_prompt: str) -> None:
        if self._ws is not None:
            return
        self._system_prompt = system_prompt
        self._sent_any_audio = False
        self._ws_turn_items.clear()
        self._goal_item_id = None
        self._prestreamed.clear()
        try:
            await self._connect(system_prompt)
        except Exception as exc:
            if self.hosted_session is None:
                raise
            raise HostedError(hosted_error(exc)) from None

    async def _connect(self, system_prompt: str) -> None:
        connect = ws_connect
        if self.hosted_session is not None:
            base = raixis_auth.api_base()
            token = await asyncio.to_thread(_authorize, base, self.model)
            url = base.replace("http", "ws", 1) + f"/api/seeddive/v1/realtime?model={self.model}"
            headers = {"Authorization": f"Bearer {token}", "X-SeedDive-Session-Id": self.hosted_session}
            connect = hosted_connect  # Seed's connector refuses redirects carrying the bearer.
        else:
            url = f"wss://{self.host}/api-ws/v1/realtime?model={self.model}"
            headers = {"Authorization": f"Bearer {self.api_key}"}
        raw = await connect(
            url,
            additional_headers=headers,
            proxy=ws_proxy(url),
            ssl=ssl.create_default_context(cafile=certifi.where()) if url.startswith("wss:") else None,
            open_timeout=10,
            max_size=16 * 1024 * 1024,
        )
        if self.wire_observer is not None:
            self._socket_ordinal += 1
            self._ws = _ObservedSocket(raw, self._socket_ordinal, self.wire_observer)
        else:
            self._ws = raw
        try:
            await wait_for_qwen_session(self._ws, "session.created", 10)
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
            await wait_for_qwen_session(self._ws, "session.updated")
        except asyncio.CancelledError:
            # No turn has started on this socket. Stop and takeover must not
            # wait for a peer that is already stuck during the handshake.
            await self.close(abort=True)
            raise
        except BaseException:
            await self.close()
            raise

    async def close(self, *, abort: bool = False) -> None:
        # A second takeover can cancel close itself. Retire this session before
        # waiting for the network, including the audio prefix owned by its socket.
        ws, self._ws = self._ws, None
        self._sent_any_audio = False
        self._ws_turn_items.clear()
        self._goal_item_id = None
        self._prestreamed.clear()
        if ws is not None:
            transport = getattr(ws, "transport", None)
            if abort and transport is not None:
                transport.abort()
                return
            try:
                await ws.close()
            except asyncio.CancelledError:
                if transport is not None:
                    transport.abort()
                raise
            except Exception:
                pass

    async def push_live_audio(self, pcm_chunk: bytes) -> bool:
        """Stream a 20 ms 16 kHz mono PCM16 chunk live into DashScope while speaking.

        Eliminates upload tail latency when VAD commits the utterance, enabling
        half-sentence pre-streaming over the warm WebSocket.
        """
        if self._ws is None or not pcm_chunk:
            return False
        await self._ws.send(
            json.dumps({"type": "input_audio_buffer.append", "audio": base64.b64encode(pcm_chunk).decode("ascii")})
        )
        self._sent_any_audio = True
        self._prestreamed.extend(pcm_chunk)
        return True

    async def clear_live_audio(self) -> None:
        if self._ws is not None:
            await self._ws.send(json.dumps({"type": "input_audio_buffer.clear"}))
        self._prestreamed.clear()

    async def stream_turn(
        self,
        *,
        context: ContextManager,
        frame: ScaledFrame | None,
        user_text: str,
        audio_pcm: bytes | None = None,
        audio_wav: bytes | None = None,
        cancel_event: asyncio.Event | None = None,
        prestreamed_audio: bool = False,
        recalled_frame: ScaledFrame | None = None,
    ) -> AsyncIterator[str]:
        if self._ws is None:
            await self.open(context.system_prompt)
        ws = self._ws
        assert ws is not None
        completed = False
        try:
            async for delta in self._stream(
                ws, context, frame, user_text, audio_pcm, cancel_event, prestreamed_audio, recalled_frame
            ):
                yield delta
            completed = not (self.last_telemetry.cancelled or self.last_telemetry.error)
        except asyncio.CancelledError:
            if self._ws is ws:
                await self.close(abort=True)
            raise
        finally:
            # Never reuse a partial response. Reconnect only on the next request.
            if not completed and self._ws is ws:
                await self.close()

    async def _stream(
        self,
        ws: ClientConnection | _ObservedSocket,
        context: ContextManager,
        frame: ScaledFrame | None,
        user_text: str,
        audio_pcm: bytes | None,
        cancel_event: asyncio.Event | None,
        prestreamed_audio: bool,
        recalled_frame: ScaledFrame | None,
    ) -> AsyncIterator[str]:
        if recalled_frame is None:
            recalled_frame = context.latest_recalled_frame()

        # VAD owns the complete utterance. A delayed append or a cancelled
        # utterance can leave a partial or unrelated buffer on the socket.
        if self._prestreamed and (
            not prestreamed_audio or (audio_pcm is not None and not audio_pcm.startswith(self._prestreamed))
        ):
            await self.clear_live_audio()
        has_prestreamed = bool(self._prestreamed)
        has_audio = bool(audio_pcm) or has_prestreamed
        tel = TurnTelemetry(
            model=self.model,
            arch=self.arch,
            audio_mode="pcm_live_prestream" if has_prestreamed else ("pcm_stream" if has_audio else "text"),
        )
        self.last_telemetry = tel

        # In-place WS hot-window pruning: evict oldest turn items via
        # `conversation.item.delete` so visual tokens stay constant over
        # hundreds of turns without WS reconnect stalls.
        carries_snapshot = False
        if self.max_hot_ws_turns is not None and self.max_hot_ws_turns > 0:
            if has_audio:
                # Keep previous turns as history, never promote them to the new goal.
                self._ws_turn_items = [("", ids, present) for _, ids, present in self._ws_turn_items]
                if self._goal_item_id:
                    await ws.send(json.dumps({"type": "conversation.item.delete", "item_id": self._goal_item_id}))
                    self._ws_pruned_items += 1
                    self._goal_item_id = None
            pruning = len(self._ws_turn_items) > self.max_hot_ws_turns
            while len(self._ws_turn_items) > self.max_hot_ws_turns:
                goal, old_ids, _ = self._ws_turn_items.pop(0)
                for oid in old_ids:
                    await ws.send(json.dumps({"type": "conversation.item.delete", "item_id": oid}))
                    self._ws_pruned_items += 1
                if goal:
                    await ws.send(
                        json.dumps(
                            {
                                "type": "conversation.item.create",
                                "item": {
                                    "type": "message",
                                    "role": "user",
                                    "content": [{"type": "input_text", "text": f"[Active voice goal]: {goal}"}],
                                },
                            }
                        )
                    )

            # A short socket window can evict a note well before the first
            # local compaction. Keep one copy while its carrying turn survives.
            reopened = not self._ws_turn_items and context.step_count > 1
            if (pruning or reopened or context.compactions) and not any(
                present for _, _, present in self._ws_turn_items
            ):
                snapshot = context.live_snapshot()
                if snapshot:
                    carries_snapshot = True
                    current = context.latest_turn_text()
                    # A visual follow-up may already include the receipt plus a transient instruction.
                    if current and not user_text.startswith(current):
                        user_text = current
                    user_text = f"{snapshot}\n{user_text}"

        # DashScope requires at least one input_audio_buffer.append before input_image_buffer.append.
        if has_prestreamed:
            if audio_pcm:
                step = CHUNK_BYTES * 10
                for off in range(len(self._prestreamed), len(audio_pcm), step):
                    await self.push_live_audio(audio_pcm[off : off + step])
            self._prestreamed.clear()
            if recalled_frame is not None:
                await ws.send(json.dumps({"type": "input_image_buffer.append", "image": recalled_frame.b64()}))
            if frame is not None:
                await ws.send(json.dumps({"type": "input_image_buffer.append", "image": frame.b64()}))
            if user_text:
                await ws.send(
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
            await ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
            await ws.send(json.dumps({"type": "response.create"}))
        elif has_audio and audio_pcm:
            first_slice = audio_pcm[:CHUNK_BYTES]
            await ws.send(
                json.dumps(
                    {"type": "input_audio_buffer.append", "audio": base64.b64encode(first_slice).decode("ascii")}
                )
            )
            self._sent_any_audio = True
            if recalled_frame is not None:
                await ws.send(json.dumps({"type": "input_image_buffer.append", "image": recalled_frame.b64()}))
            if frame is not None:
                await ws.send(json.dumps({"type": "input_image_buffer.append", "image": frame.b64()}))
            # Stream remaining audio in 200ms frames (6400B) to avoid frame flood while staying real streaming.
            step = CHUNK_BYTES * 10
            for off in range(CHUNK_BYTES, len(audio_pcm), step):
                if cancel_event is not None and cancel_event.is_set():
                    tel.cancelled = True
                    return
                await ws.send(
                    json.dumps(
                        {
                            "type": "input_audio_buffer.append",
                            "audio": base64.b64encode(audio_pcm[off : off + step]).decode("ascii"),
                        }
                    )
                )
            if user_text:
                await ws.send(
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
            await ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
            await ws.send(json.dumps({"type": "response.create"}))
        else:
            # Pure visual + text turn: seed a 40ms silent PCM packet once so image append is accepted.
            silence = b"\x00" * (CHUNK_BYTES * 2)
            await ws.send(
                json.dumps({"type": "input_audio_buffer.append", "audio": base64.b64encode(silence).decode("ascii")})
            )
            self._sent_any_audio = True
            if recalled_frame is not None:
                await ws.send(json.dumps({"type": "input_image_buffer.append", "image": recalled_frame.b64()}))
            if frame is not None:
                await ws.send(json.dumps({"type": "input_image_buffer.append", "image": frame.b64()}))
            turn_text = user_text or context.latest_turn_text() or "Inspect the latest screen and act."
            await ws.send(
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
            await ws.send(json.dumps({"type": "input_audio_buffer.commit"}))
            await ws.send(json.dumps({"type": "response.create"}))

        first_tok_at: float | None = None
        acc: list[str] = []
        cur_item_ids: list[str] = []
        audio_item = ""
        transcripts: dict[str, str] = {}
        # Time spent executing a yielded action is outside the model read budget.
        remaining = self.timeout_s - (time.monotonic() - t0)

        while True:
            if cancel_event is not None and cancel_event.is_set():
                tel.cancelled = True
                try:
                    await ws.send(json.dumps({"type": "response.cancel"}))
                except Exception:
                    pass
                break

            try:
                if remaining <= 0:
                    raise TimeoutError
                started = time.monotonic()
                async with asyncio.timeout(remaining):
                    raw = await ws.recv()
                remaining -= time.monotonic() - started
            except TimeoutError:
                tel.error = "realtime_timeout"
                break

            ev = json.loads(raw)
            et = ev.get("type", "")
            if et == "input_audio_buffer.committed":
                audio_item = str(ev.get("item_id") or "")
            elif et == "conversation.item.created":
                item = ev.get("item") or {}
                iid = item.get("id")
                content_list = item.get("content") or []
                is_pinned = any(
                    isinstance(c, dict) and str(c.get("text", "")).startswith("[Active voice goal]:")
                    for c in content_list
                )
                if iid and is_pinned:
                    self._goal_item_id = str(iid)
                elif iid:
                    cur_item_ids.append(str(iid))
            elif et == "response.text.delta":
                delta = ev.get("delta") or ""
                if delta:
                    if first_tok_at is None:
                        first_tok_at = time.monotonic()
                        tel.ttft_ms = (first_tok_at - t0) * 1000.0
                    acc.append(delta)
                    yield delta
            elif et == "conversation.item.input_audio_transcription.completed":
                if has_audio and isinstance(ev.get("transcript"), str):
                    transcripts[str(ev.get("item_id") or "")] = ev["transcript"].strip()
            elif et == "response.done":
                resp = ev.get("response") or {}
                status = resp.get("status")
                if status in ("cancelled", "canceled"):
                    tel.cancelled = True
                    tel.error = "response_cancelled"
                elif status in ("failed", "incomplete"):
                    tel.error = f"response_{status}"
                usage = resp.get("usage") or {}
                tel.input_tokens = int(usage.get("input_tokens") or 0)
                tel.output_tokens = int(usage.get("output_tokens") or 0)
                in_det = usage.get("input_tokens_details") or {}
                tel.audio_tokens = int(in_det.get("audio_tokens") or 0)
                tel.image_tokens = int(in_det.get("video_tokens") or in_det.get("image_tokens") or 0)
                tel.cached_tokens = int(in_det.get("cached_tokens") or 0)
                break
            elif et == "error":
                err_str = str(ev.get("error") or "realtime_error")
                # Ignore benign delete-not-found races during pruning.
                if "delete" in err_str.lower() or "item_id" in err_str.lower():
                    continue
                tel.error = err_str
                break

        # A delayed transcript from the preceding response can arrive on the
        # same socket. Prefer the committed audio ID, then this turn's items.
        for item_id in ([audio_item] if audio_item else cur_item_ids) + [""]:
            if item_id in transcripts:
                tel.transcript = transcripts[item_id]
                tel.extra["transcript_received"] = True
                break
        if cur_item_ids and not tel.cancelled and not tel.error:
            self._ws_turn_items.append((tel.transcript if has_audio else "", cur_item_ids, carries_snapshot))

        end = time.monotonic()
        tel.total_ms = (end - t0) * 1000.0
        tel.decode_ms = (end - first_tok_at) * 1000.0 if first_tok_at is not None else 0.0
        tel.raw_text = "".join(acc)
