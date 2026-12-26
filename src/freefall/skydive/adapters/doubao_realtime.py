"""Architecture A2: Doubao Seed-Realtime WebSocket adapter (`seed-realtime:1.3.0.0`).

Connects to `wss://openspeech.bytedance.com/api/v3/realtime` using `X-Api-Key`.
Uses a single command-stream tool `act(dsl)` so multi-step execution follows
the exact same plain-text Skydive DSL as all other adapters without registering
per-action tools. Supports sub-250ms first-action latency and instant
`response.cancel` barge-in.
"""

from __future__ import annotations

import asyncio
import base64
import json
import ssl
import time
from typing import Any, AsyncIterator

import certifi
from websockets.asyncio.client import ClientConnection

from freefall.providers._http import (
    WS_CLOSE_TIMEOUT_S,
    WS_SEND_TIMEOUT_S,
    no_redirect_ws_connect as ws_connect,
    ws_close_bounded,
    ws_send_bounded,
)
from freefall.skydive.audio import CHUNK_BYTES, synthesize_mandarin_pcm
from freefall.skydive.context import ContextManager
from freefall.skydive.vision import ScaledFrame
from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry

_REALTIME_URL = "wss://openspeech.bytedance.com/api/v3/realtime"

_ACT_TOOL = {
    "type": "function",
    "name": "act",
    "description": (
        "Execute one or more plain-text Skydive DSL lines on the 0-1000 normalized screen grid "
        "(0,0 top-left; 1000,1000 bottom-right). Allowed verbs: click X Y, double_click X Y, "
        "right_click X Y, move X Y, drag X1 Y1 X2 Y2, scroll X Y DX DY, type TEXT, key COMBO, "
        "wait MS, inspect, ask QUESTION, note TEXT, load_history STEP_ID, "
        "draw_box X Y W H LABEL, draw_label X Y TEXT, clear, done REASON."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "dsl": {
                "type": "string",
                "description": "Newline-separated Skydive DSL commands, e.g. 'click 500 500'",
            }
        },
        "required": ["dsl"],
    },
}


class DoubaoSeedRealtimeAdapter(ModelSessionAdapter):
    arch = "realtime_ws"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = "1.3.0.0",
        url: str = _REALTIME_URL,
        use_tool_channel: bool = True,
        timeout_s: float = 15.0,
    ) -> None:
        self.api_key = api_key.strip()
        self.model = model
        self.url = url
        self.use_tool_channel = use_tool_channel
        self.timeout_s = timeout_s
        self.name = f"doubao_realtime:seed-realtime-{model}"
        super().__init__()
        self._ws: ClientConnection | None = None
        self._pending_call_id: str | None = None

    async def open(self, system_prompt: str) -> None:
        if self._ws is not None:
            return
        self._pending_call_id = None
        ssl_ctx = ssl.create_default_context(cafile=certifi.where())
        self._ws = await ws_connect(
            self.url,
            additional_headers={"X-Api-Key": self.api_key},
            ssl=ssl_ctx,
            open_timeout=10,
            max_size=16 * 1024 * 1024,
        )
        tool_hint = (
            "\n\nIMPORTANT: Execute every desktop action, ask, wait, inspect, draw_box, draw_label, "
            "or done via the `act` tool with plain-text DSL in `dsl`. Do not narrate actions in prose."
            if self.use_tool_channel
            else ""
        )
        payload: dict[str, Any] = {
            "type": "session.create",
            "session": {
                "model": self.model,
                "instructions": system_prompt + tool_hint,
                "audio": {
                    "input": {"format": {"type": "pcm", "rate": 16000}},
                    "output": {
                        "format": {"type": "pcm_s16le", "rate": 24000},
                        "voice": "zh_female_vv_jupiter_bigtts",
                    },
                },
                "tools": [_ACT_TOOL] if self.use_tool_channel else [],
            },
            "extension": {"video": {"frame_format": "JPEG", "frame_rate": 1}},
        }
        try:
            async with asyncio.timeout(8):
                await ws_send_bounded(self._ws, json.dumps(payload), timeout_s=WS_SEND_TIMEOUT_S)
                while True:
                    ev = json.loads(await self._ws.recv())
                    if ev.get("type") == "session.created":
                        return
                    if ev.get("type") == "error":
                        raise RuntimeError("Doubao Seed-Realtime session.create failed")
        except BaseException:
            await self.close(abort=True)
            raise

    async def close(self, *, abort: bool = False) -> None:
        ws, self._ws = self._ws, None
        self._pending_call_id = None
        if ws is None:
            return
        transport = getattr(ws, "transport", None)
        if abort and transport is not None:
            transport.abort()
            return
        try:
            await ws_send_bounded(ws, json.dumps({"type": "session.close"}), timeout_s=WS_CLOSE_TIMEOUT_S)
        except Exception:
            pass
        finally:
            await ws_close_bounded(ws, timeout_s=WS_CLOSE_TIMEOUT_S)

    async def _stream_audio(self, pcm: bytes, frame: ScaledFrame | None, cancel_event: asyncio.Event | None) -> bool:
        assert self._ws is not None
        if frame is not None:
            await ws_send_bounded(
                self._ws,
                json.dumps({"type": "input_image_buffer.append", "image": frame.b64()}),
                timeout_s=WS_SEND_TIMEOUT_S,
            )
        step = CHUNK_BYTES * 5  # 100ms chunks (3200B @ 16kHz PCM16)
        sent_mid_frame = False
        for off in range(0, len(pcm), step):
            if cancel_event is not None and cancel_event.is_set():
                return True
            b64 = base64.b64encode(pcm[off : off + step]).decode("ascii")
            await ws_send_bounded(
                self._ws,
                json.dumps({"type": "input_audio_buffer.append", "audio": b64}),
                timeout_s=WS_SEND_TIMEOUT_S,
            )
            if frame is not None and not sent_mid_frame and off >= len(pcm) // 2:
                await ws_send_bounded(
                    self._ws,
                    json.dumps({"type": "input_image_buffer.append", "image": frame.b64()}),
                    timeout_s=WS_SEND_TIMEOUT_S,
                )
                sent_mid_frame = True
            await asyncio.sleep(0.015)
        return False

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
            audio_mode="pcm_stream" if has_audio else ("tool_continuation" if self._pending_call_id else "tts_uplink"),
        )
        self.last_telemetry = tel

        ws = self._ws
        complete = False
        try:
            async for delta in self._exchange(context, frame, user_text, audio_pcm, cancel_event, tel):
                yield delta
            complete = not (tel.cancelled or tel.error)
        finally:
            if not complete and self._ws is ws:
                await self.close(abort=True)

    async def _exchange(
        self,
        context: ContextManager,
        frame: ScaledFrame | None,
        user_text: str,
        audio_pcm: bytes | None,
        cancel_event: asyncio.Event | None,
        tel: TurnTelemetry,
    ) -> AsyncIterator[str]:
        assert self._ws is not None
        recalled = context.latest_recalled_frame()
        if recalled is not None:
            # Keep the live screen last, both for tool receipts and audio turns.
            await ws_send_bounded(
                self._ws,
                json.dumps({"type": "input_image_buffer.append", "image": recalled.b64()}),
                timeout_s=WS_SEND_TIMEOUT_S,
            )
        if self._pending_call_id and not audio_pcm:
            # Multi-step continuation via tool result + fresh frame.
            cid = self._pending_call_id
            self._pending_call_id = None
            if frame is not None:
                await ws_send_bounded(
                    self._ws,
                    json.dumps({"type": "input_image_buffer.append", "image": frame.b64()}),
                    timeout_s=WS_SEND_TIMEOUT_S,
                )
            receipt_text = user_text or context.latest_turn_text() or "Action executed; inspect the updated screen."
            await ws_send_bounded(
                self._ws,
                json.dumps(
                    {
                        "type": "conversation.item.create",
                        "items": [
                            {
                                "type": "message",
                                "role": "tool",
                                "call_id": cid,
                                "content": [{"type": "input_text", "text": receipt_text}],
                            }
                        ],
                    }
                ),
                timeout_s=WS_SEND_TIMEOUT_S,
            )
            t0 = time.monotonic()
        else:
            # Seed-Realtime requires audio input to initiate a turn (no raw role=user text turn).
            self._pending_call_id = None
            pcm = (
                audio_pcm
                if audio_pcm
                else synthesize_mandarin_pcm(user_text or "请查看当前屏幕并执行", pad_silence_ms=900)
            )
            cancelled = await self._stream_audio(pcm, frame, cancel_event)
            if cancelled:
                tel.cancelled = True
                return
            t0 = time.monotonic()

        first_tok_at: float | None = None
        acc: list[str] = []
        plain_text_parts: list[str] = []
        saw_tool_call = False
        # Time spent executing a yielded action is outside the model read budget.
        remaining = self.timeout_s - (time.monotonic() - t0)

        while True:
            if cancel_event is not None and cancel_event.is_set():
                tel.cancelled = True
                try:
                    await ws_send_bounded(
                        self._ws,
                        json.dumps({"type": "response.cancel"}),
                        timeout_s=WS_SEND_TIMEOUT_S,
                    )
                except Exception:
                    pass
                break

            try:
                if remaining <= 0:
                    raise TimeoutError
                started = time.monotonic()
                async with asyncio.timeout(remaining):
                    raw = await self._ws.recv()
                remaining -= time.monotonic() - started
            except TimeoutError:
                tel.error = "doubao_realtime_timeout"
                break

            ev = json.loads(raw)
            et = ev.get("type", "")

            # The caller executes at yield. Drain the old tail before sending its receipt.
            if saw_tool_call and et not in ("response.done", "error"):
                continue

            if et == "conversation.item.input_audio_transcription.completed":
                tel.transcript = (ev.get("text") or ev.get("transcript") or "").strip()

            elif et == "response.function_call_arguments.done":
                items = ev.get("items") or []
                for item in items:
                    cid = item.get("call_id") or item.get("id")
                    if cid:
                        self._pending_call_id = str(cid)
                    arg_raw = item.get("arguments") or "{}"
                    try:
                        parsed = json.loads(arg_raw) if isinstance(arg_raw, str) else arg_raw
                    except json.JSONDecodeError:
                        parsed = {"dsl": str(arg_raw)}
                    dsl_text = str(parsed.get("dsl") or parsed.get("lines") or "").strip()
                    if dsl_text:
                        saw_tool_call = True
                        if first_tok_at is None:
                            first_tok_at = time.monotonic()
                            tel.ttft_ms = (first_tok_at - t0) * 1000.0
                        if not dsl_text.endswith("\n"):
                            dsl_text += "\n"
                        acc.append(dsl_text)
                        yield dsl_text

            elif et == "response.output_text.delta":
                delta = ev.get("delta") or ""
                if delta:
                    plain_text_parts.append(delta)
                    if not self.use_tool_channel:
                        if first_tok_at is None:
                            first_tok_at = time.monotonic()
                            tel.ttft_ms = (first_tok_at - t0) * 1000.0
                        acc.append(delta)
                        yield delta

            elif et == "response.output_text.done":
                if self.use_tool_channel and not saw_tool_call:
                    full_txt = (ev.get("text") or "".join(plain_text_parts)).strip()
                    if full_txt:
                        if first_tok_at is None:
                            first_tok_at = time.monotonic()
                            tel.ttft_ms = (first_tok_at - t0) * 1000.0
                        # If the model answered directly with prose (e.g. clarification question or confirmation)
                        # instead of calling `act`, map questions cleanly to `ask` and confirmations to `done`.
                        lower = full_txt.lstrip().lower()
                        if lower.startswith(("click ", "double_click ", "type ", "ask ", "done ", "wait ", "draw_")):
                            out = full_txt + "\n"
                        elif "?" in full_txt or "？" in full_txt or "哪一个" in full_txt or "请问" in full_txt:
                            out = f"ask {full_txt}\n"
                        else:
                            out = f"done {full_txt}\n"
                        acc.append(out)
                        yield out

            elif et == "response.done":
                break

            elif et == "error":
                tel.error = str(ev.get("error") or "doubao_realtime_error")
                break

        end = time.monotonic()
        tel.total_ms = (end - t0) * 1000.0
        tel.decode_ms = (end - first_tok_at) * 1000.0 if first_tok_at is not None else 0.0
        tel.raw_text = "".join(acc)
