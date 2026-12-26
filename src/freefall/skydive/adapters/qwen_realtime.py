"""Architecture A: True Realtime WebSocket adapter (Qwen3.8-Omni-Flash-Realtime).

Streams 16kHz mono PCM16 uplink audio + event-driven JPEG frames over a single
persistent WebSocket while disabling audio output (`modalities: ["text"]`),
devoting 100% of decoding budget to plain-text DSL commands.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import ssl
import time
import weakref
from contextlib import suppress
from dataclasses import dataclass
from typing import AsyncIterator, Callable

import certifi
from websockets.asyncio.client import ClientConnection

from websockets.exceptions import ConnectionClosed, InvalidStatus

from freefall import raixis_auth
from freefall.config import ws_proxy
from freefall.live.seed_realtime import _Connect as ws_connect
from freefall.providers._http import (
    WS_CLOSE_TIMEOUT_S,
    WS_SEND_TIMEOUT_S,
    ws_close_bounded,
    ws_send_bounded,
)
from freefall.providers.base import ProviderError
from freefall.skydive.audio import CHUNK_BYTES, wait_for_qwen_session
from freefall.skydive.context import ContextManager
from freefall.skydive.vision import REALTIME_MAX_IMAGE_BYTES, ScaledFrame, ensure_realtime_image_cap
from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry

_log = logging.getLogger(__name__)
MAX_PRESTREAMED_BYTES = 32 * 1024 * 1024  # 32 MiB hard OOM safety cap (~16.6 min @ 16kHz PCM16)


_AUTHORIZATION_TTL_S = 300
hosted_connect = ws_connect
WireObserver = Callable[[int, str, str | bytes], None]
_MAX_GOAL_PCM = 16000 * 2 * 20  # 20 s of mono PCM16


@dataclass
class _WsTurn:
    item_ids: list[str]
    snapshot_key: str = ""
    compactions: int = 0
    urgent_keys: frozenset[str] = frozenset()
    live_context_key: str | None = None
    is_voice_source: bool = False
    audio_item_id: str = ""
    preserve_audio_order: bool = False


def _snapshot_memory_key(snapshot: str) -> str:
    """Stable key for durable memory; hashes actions when no durable tasks/notes exist."""
    if not snapshot:
        return ""
    durable: list[str] = []
    skip_volatile = False
    in_vfs = False
    for line in snapshot.splitlines():
        if line == "[MEMORY SNAPSHOT]":
            continue
        if line.startswith("VFS "):
            skip_volatile = False
            in_vfs = True
        elif not in_vfs and (
            line.startswith("Prior actions and receipts")
            or line.startswith("Compacted summary")
            or line.startswith("History frames (load_history")
        ):
            skip_volatile = True
            continue
        elif not in_vfs and (
            line.startswith("Failed actions")
            or line.startswith("Steering notes:")
            or line.startswith("Tasks:")
            or line.startswith("Primary goal")
        ):
            skip_volatile = False
        if not skip_volatile:
            durable.append(line)
    if durable:
        return hashlib.sha256("\n".join(durable).encode("utf-8")).hexdigest()[:24]
    return "actions:" + hashlib.sha256(snapshot.encode("utf-8")).hexdigest()[:24]


INSPECTION_NOTICE = "当前画面或内容未通过安全审核，请切换窗口或换一种说法重试。"


class HostedError(ProviderError):
    """Only fixed, user-facing reasons may cross the gateway boundary."""


class InspectionRefusal(HostedError):
    """An explicit content refusal must not turn into a reconnect or a replay."""

    def __init__(self) -> None:
        super().__init__(INSPECTION_NOTICE)


def hosted_error(exc: Exception) -> str:
    if isinstance(exc, HostedError):
        return str(exc)
    if isinstance(exc, TimeoutError):
        return "锐识实时语音连接超时，请稍后重试。"
    code = 0
    if isinstance(exc, ConnectionClosed) and exc.rcvd:
        code = exc.rcvd.code
    elif isinstance(exc, InvalidStatus):
        code = exc.response.status_code
    elif isinstance(exc, raixis_auth.RaixisAuthError):
        code = exc.status_code or 0
    return {
        400: "锐识实时语音请求无效，请更新客户端或稍后重试。",
        401: "锐识登录已过期，请重新登录。",
        402: "锐识积分不足，请充值后恢复监听。",
        403: "请确认锐识账号已开通千问实时语音。",
        429: "锐识实时请求过于频繁，请稍后重试。",
        500: "锐识实时服务暂不可用，请稍后重试。",
        502: "锐识实时服务暂不可用，请稍后重试。",
        503: "锐识实时服务暂不可用，请稍后重试。",
        504: "锐识实时服务暂不可用，请稍后重试。",
        4400: "锐识实时语音请求无效，请更新客户端或稍后重试。",
        4401: "锐识登录已过期，请重新登录。",
        4402: "锐识积分不足，请充值后恢复监听。",
        4403: "请确认锐识账号已开通千问实时语音。",
        4422: INSPECTION_NOTICE,
        4429: "锐识实时连接过多，请关闭其他监听后重试。",
        4500: "锐识实时服务暂不可用，请稍后重试。",
        4502: "锐识实时服务暂不可用，请稍后重试。",
        4503: "锐识实时服务暂不可用，请稍后重试。",
        4504: "锐识实时服务暂不可用，请稍后重试。",
        4510: "锐识实时服务拒绝了请求，请检查模型权限。",
    }.get(code, "锐识实时连接失败，请检查网络和登录状态。")


def direct_error(exc: Exception) -> str:
    """Map direct Qwen realtime transport/handshake errors to fixed, secret-free messages."""
    if isinstance(exc, ProviderError):
        return str(exc)
    if isinstance(exc, TimeoutError):
        return "千问实时语音连接超时，请稍后重试。"
    code = 0
    if isinstance(exc, ConnectionClosed) and exc.rcvd:
        code = exc.rcvd.code
    elif isinstance(exc, InvalidStatus):
        code = exc.response.status_code
    mapped = {
        400: "千问实时请求参数无效，请检查模型配置。",
        401: "千问 API 密钥无效或已过期，请检查密钥设置。",
        402: "千问账户欠费或额度不足，请充值后再试。",
        403: "当前千问 API 密钥无权访问所选实时模型，请检查模型权限。",
        404: "所选千问实时模型不存在或未开通，请检查模型名称。",
        429: "千问实时请求过于频繁或并发超限，请稍后重试。",
        500: "千问实时服务暂不可用，请稍后重试。",
        502: "千问实时服务暂不可用，请稍后重试。",
        503: "千问实时服务暂不可用，请稍后重试。",
        504: "千问实时服务暂不可用，请稍后重试。",
        4400: "千问实时请求参数无效，请检查模型配置。",
        4401: "千问 API 密钥无效或已过期，请检查密钥设置。",
        4402: "千问账户欠费或额度不足，请充值后再试。",
        4403: "当前千问 API 密钥无权访问所选实时模型，请检查模型权限。",
        4422: INSPECTION_NOTICE,
        4429: "千问实时请求过于频繁或并发超限，请稍后重试。",
        4500: "千问实时服务暂不可用，请稍后重试。",
        4502: "千问实时服务暂不可用，请稍后重试。",
        4503: "千问实时服务暂不可用，请稍后重试。",
        4504: "千问实时服务暂不可用，请稍后重试。",
    }.get(code)
    if mapped:
        return mapped
    if isinstance(exc, ConnectionClosed):
        return "千问实时连接已断开，请重试。"
    return "千问实时连接失败，请检查网络或 API 密钥后重试。"


def _extract_error_code(error: object) -> str:
    """Keep only a safe category/code token from a realtime error payload."""
    if isinstance(error, dict):
        for key in ("code", "type"):
            val = error.get(key)
            if isinstance(val, int) and val in (402, 429, 4402, 4422, 4429):
                return str(val)
            if isinstance(val, str) and val.strip():
                return val.strip()[:64]
        return "realtime_error"
    if isinstance(error, str) and error.strip():
        return error.strip()[:64]
    return "realtime_error"


def is_inspection_refusal(error: object) -> bool:
    """Use a protocol category, never an arbitrary provider message."""
    code = _extract_error_code(error).lower()
    return code == "4422" or any(
        k in code for k in ("data_inspection", "datainspection", "content_filter", "safety", "inappropriate")
    )


def _check_inspection(error: object) -> None:
    if is_inspection_refusal(error):
        raise InspectionRefusal()


def _refusal_status(code: str) -> int | None:
    if any(k in code for k in ("throttling", "ratelimit", "rate_limit", "too_many", "429")):
        return 429
    if any(k in code for k in ("arrearage", "insufficient", "quota", "balance", "payment", "402")):
        return 402
    return None


def realtime_error_message(error: object, *, hosted: bool = False) -> str:
    """Translate a realtime telemetry or protocol error code into a fixed Chinese notice."""
    code = _extract_error_code(error).lower()
    if code == "realtime_timeout":
        return "千问实时响应超时，请稍后重试。"
    if code == "response_incomplete":
        return "千问实时回复未完整生成，请重试。"
    if code == "response_failed":
        return "千问实时回复生成失败，请稍后重试。"
    if code == "response_cancelled":
        return "回复中断，请检查当前画面。"
    if any(k in code for k in ("invalidapikey", "authentication", "unauthorized", "invalid_api_key", "401")):
        return "锐识登录已过期，请重新登录。" if hosted else "千问 API 密钥无效或已过期，请检查密钥设置。"
    status = _refusal_status(code)
    if status == 429:
        return "锐识实时请求过于频繁，请稍后重试。" if hosted else "千问实时请求过于频繁，请稍后重试。"
    if status == 402:
        return "锐识积分不足，请充值后恢复监听。" if hosted else "千问账户欠费或额度不足，请充值后再试。"
    if is_inspection_refusal(code):
        return INSPECTION_NOTICE
    if any(k in code for k in ("modelnotfound", "invalid_model", "model_not_found", "404")):
        return "所选千问实时模型不可用，请检查模型配置。"
    if any(k in code for k in ("invalidparameter", "invalid_request", "bad_request", "400")):
        return "千问实时请求参数无效，请检查模型配置。"
    if any(k in code for k in ("accessdenied", "forbidden", "permission", "403")):
        return (
            "请确认锐识账号已开通千问实时语音。"
            if hosted
            else "当前千问 API 密钥无权访问所选实时模型，请检查模型权限。"
        )
    if any(k in code for k in ("internalerror", "serviceunavailable", "server_error", "500", "502", "503", "504")):
        return "锐识实时服务暂不可用，请稍后重试。" if hosted else "千问实时服务暂不可用，请稍后重试。"
    return "回复中断，请检查当前画面。"


class GatewayRefusal(HostedError):
    def __init__(self, message: str, stage: str, status_code: int, retry_after_s: int | None = None):
        super().__init__(message)
        self.stage = stage
        self.status_code = status_code
        self.sent = stage in ("append", "turn")
        self.recoverable_goal = True
        self.retry_after_s = retry_after_s


def _refusal(exc: Exception, stage: str) -> GatewayRefusal | None:
    if isinstance(exc, GatewayRefusal):
        return exc
    retry = None
    if isinstance(exc, InvalidStatus):
        status = exc.response.status_code
        retry = raixis_auth.retry_after_seconds(getattr(exc.response, "headers", {}).get("Retry-After"))
    elif isinstance(exc, ConnectionClosed) and exc.rcvd:
        status = exc.rcvd.code - 4000
    elif isinstance(exc, raixis_auth.RaixisAuthError):
        status = exc.status_code
        retry = exc.retry_after_s
    else:
        return None
    if status in (402, 429):
        return GatewayRefusal(hosted_error(exc), stage, status, retry)
    return None


def _check_error(error: object, stage: str) -> None:
    status = _refusal_status(_extract_error_code(error).lower())
    if status:
        retry = None
        if isinstance(error, dict):
            retry = raixis_auth.retry_after_seconds(str(error.get("retry_after_s")))
        raise GatewayRefusal(realtime_error_message(error, hosted=True), stage, status, retry)


def _authorize(base: str, model: str, token: str) -> None:
    account = raixis_auth.fetch_account(api_base_url=base, access_token=token)
    models = account.get("realtime_models")
    if not isinstance(models, list) or not all(isinstance(m, str) for m in models) or model not in models:
        raise HostedError("当前锐识账号未开通千问实时语音。")


def _session_update(prompt: str) -> str:
    return json.dumps(
        {
            "type": "session.update",
            "session": {
                "modalities": ["text"],
                "instructions": prompt,
                "input_audio_format": "pcm16",
                "turn_detection": None,
            },
        }
    )


@dataclass(frozen=True)
class _AuthorizationKey:
    base: str
    model: str
    token_digest: bytes
    authorize: Callable
    fetch_account: Callable


@dataclass(frozen=True)
class _Authorization:
    key: _AuthorizationKey
    expires_at: float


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
        prune_high_water: int | None = None,
        max_prestreamed_bytes: int = MAX_PRESTREAMED_BYTES,
        send_timeout_s: float = WS_SEND_TIMEOUT_S,
        close_timeout_s: float = WS_CLOSE_TIMEOUT_S,
    ) -> None:
        self.hosted_session = hosted_session
        self._authorization: _Authorization | None = None
        self.api_key = api_key.strip()
        self.model = model
        self.host = host
        self.timeout_s = timeout_s
        if prune_high_water is not None and not (max_hot_ws_turns and 0 < max_hot_ws_turns < prune_high_water):
            raise ValueError("prune_high_water requires a smaller positive max_hot_ws_turns")
        self.max_hot_ws_turns = max_hot_ws_turns
        self.prune_high_water = prune_high_water
        self.live_context: Callable[[], str] | None = None
        self.max_prestreamed_bytes = max(CHUNK_BYTES, int(max_prestreamed_bytes))
        self._send_timeout_s = float(send_timeout_s)
        self._close_timeout_s = float(close_timeout_s)
        self.name = f"qwen_realtime:{model}"
        super().__init__()
        # Set before open. The callback must hand off raw data without blocking.
        self.wire_observer: WireObserver | None = None
        self._socket_ordinal = 0
        self._session_lock = asyncio.Lock()
        self._handshake_ws: ClientConnection | _ObservedSocket | None = None
        self._ws: ClientConnection | _ObservedSocket | None = None
        self._system_prompt = ""
        self._acked_system_prompt: str | None = ""
        self._sent_any_audio = False
        self._ws_turn_items: list[_WsTurn] = []
        self._goal_item_id: str | None = None
        self._pinned_audio_item_id: str | None = None
        self._stale_pinned_ids: list[str] = []
        self._goal_pinned_text: str = ""
        self._active_voice_goal: str = ""
        self._pinned_voice_pcm: bytes = b""
        self._active_voice_source_in_window: bool = False
        self._goal_context: weakref.ref[ContextManager] | None = None
        self._goal_step: int = 0
        self._ws_pruned_items: int = 0
        self._prestreamed = bytearray()
        self._recovery_allowed: bool = True
        self._hydrated_recovered: bool = False

    def _clear_voice_goal(self) -> None:
        self._active_voice_goal = ""
        self._pinned_voice_pcm = b""
        self._active_voice_source_in_window = False
        self._goal_pinned_text = ""
        self._goal_context = None
        self._goal_step = 0

    @property
    def has_pinned_voice_goal(self) -> bool:
        return bool(
            self._pinned_voice_pcm or self._pinned_audio_item_id or any(t.is_voice_source for t in self._ws_turn_items)
        )

    def retire_active_goal(self) -> None:
        self._clear_voice_goal()
        for turn in self._ws_turn_items:
            turn.is_voice_source = False
        if self._pinned_audio_item_id:
            self._stale_pinned_ids.append(self._pinned_audio_item_id)
            self._pinned_audio_item_id = None
        if self._goal_item_id:
            self._stale_pinned_ids.append(self._goal_item_id)
            self._goal_item_id = None

    def _reset_socket_state(self, *, preserve_goal: bool = False) -> None:
        self._sent_any_audio = False
        self._acked_system_prompt = None
        self._ws_turn_items.clear()
        self._goal_item_id = None
        self._pinned_audio_item_id = None
        self._stale_pinned_ids.clear()
        self._goal_pinned_text = ""
        self._active_voice_source_in_window = False
        self._prestreamed.clear()
        if not preserve_goal:
            self._clear_voice_goal()

    async def open(self, system_prompt: str) -> None:
        async with self._session_lock:
            if self._ws is None:
                await self._open_session(system_prompt)
                return
            if not self._prestreamed and self._acked_system_prompt != self._system_prompt:
                if not await self._sync_system_prompt_locked(self._ws, preserve_goal=True):
                    await self._open_session(self._system_prompt)

    async def _open_session(self, system_prompt: str) -> None:
        self._reset_socket_state(preserve_goal=True)
        try:
            await self._connect(system_prompt)
            if self._ws is not None and self._acked_system_prompt is None:
                # Subclasses overriding _connect() publish a ready socket directly.
                self._system_prompt = system_prompt
                self._acked_system_prompt = system_prompt
        except (Exception, asyncio.CancelledError) as exc:
            if self.hosted_session is not None and isinstance(exc, Exception):
                refusal = _refusal(exc, "handshake")
                if refusal:
                    raise refusal from None
            status = exc.response.status_code if isinstance(exc, InvalidStatus) else getattr(exc, "status_code", None)
            if isinstance(exc, ConnectionClosed) and exc.rcvd:
                status = exc.rcvd.code - 4000
            if status in (401, 403):
                self._authorization = None
            if status not in (402, 429, 500, 502, 503, 504):
                self._clear_voice_goal()
                self._recovery_allowed = False
            if isinstance(exc, (asyncio.CancelledError, InspectionRefusal)):
                raise
            if self.hosted_session is None:
                if isinstance(exc, (InvalidStatus, ConnectionClosed, TimeoutError)):
                    raise ProviderError(direct_error(exc)) from None
                raise
            raise HostedError(hosted_error(exc)) from None

    async def _ws_send(self, ws: ClientConnection | _ObservedSocket, raw: str | bytes) -> None:
        await ws_send_bounded(ws, raw, timeout_s=self._send_timeout_s)

    async def _sync_system_prompt_locked(
        self,
        ws: ClientConnection | _ObservedSocket,
        *,
        preserve_goal: bool = False,
    ) -> bool:
        """Flush a deferred session.update while holding _session_lock on an idle socket."""
        while self._ws is ws and not self._prestreamed and self._acked_system_prompt != self._system_prompt:
            prompt = self._system_prompt
            try:
                await self._ws_send(ws, _session_update(prompt))
                await wait_for_qwen_session(ws, "session.updated", 5, on_error=_check_inspection)
                if self._ws is ws:
                    self._acked_system_prompt = prompt
            except (Exception, asyncio.CancelledError) as exc:
                refused = isinstance(exc, InspectionRefusal) or (
                    isinstance(exc, ConnectionClosed) and exc.rcvd is not None and exc.rcvd.code == 4422
                )
                if self._ws is ws:
                    if preserve_goal and not refused:
                        await self.retire_socket(abort=True, preserve_goal=True)
                    else:
                        await self.close(abort=True)
                if isinstance(exc, (asyncio.CancelledError, InspectionRefusal)):
                    raise
                if refused:
                    raise InspectionRefusal() from None
                return False
        return self._ws is ws

    async def update_system_prompt(self, system_prompt: str) -> None:
        """Refresh instructions on an idle warm socket when session mode/capabilities change."""
        if self._ws is None:
            # During dial and handshake only _connect may read acknowledgements.
            self._system_prompt = system_prompt
            return
        async with self._session_lock:
            ws = self._ws
            self._system_prompt = system_prompt
            if ws is None or self._acked_system_prompt == system_prompt:
                return
            if self._prestreamed:
                return
            await self._sync_system_prompt_locked(ws, preserve_goal=False)

    async def _ensure_authorized(self, base: str, model: str, token: str) -> None:
        key = _AuthorizationKey(
            base, model, hashlib.sha256(token.encode()).digest(), _authorize, raixis_auth.fetch_account
        )
        cached = self._authorization
        if cached and cached.key == key and time.monotonic() < cached.expires_at:
            return
        # Drop the previous identity before I/O. A cancelled lookup cannot publish a late result.
        self._authorization = None
        # Only the standard None-on-success contract grants a reusable check.
        if await asyncio.to_thread(key.authorize, base, model, token) is None:
            self._authorization = _Authorization(key, time.monotonic() + _AUTHORIZATION_TTL_S)

    async def _dial(self):
        if self.hosted_session is None:
            url = f"wss://{self.host}/api-ws/v1/realtime?model={self.model}"
            return await self._upgrade(ws_connect, url, {"Authorization": f"Bearer {self.api_key}"})
        base = raixis_auth.api_base()
        url = base.replace("http", "ws", 1) + f"/api/seeddive/v1/realtime?model={self.model}"
        env_token = os.environ.get("RAIXIS_ACCESS_TOKEN", "").strip()
        try:
            token = env_token or await asyncio.to_thread(
                raixis_auth.get_access_token, api_base_url=base, use_env_token=False
            )
        except raixis_auth.RaixisAuthError:
            self._authorization = None
            raise
        if not token:
            self._authorization = None
            raise HostedError("请先登录锐识账号。")
        can_refresh = not env_token
        while True:
            stage = "account"
            try:
                await self._ensure_authorized(base, self.model, token)
                stage = "upgrade"
                return await self._upgrade(
                    hosted_connect,
                    url,
                    {
                        **raixis_auth.client_headers(),
                        "Authorization": f"Bearer {token}",
                        "X-SeedDive-Session-Id": self.hosted_session,
                    },
                )
            except (InvalidStatus, raixis_auth.RaixisAuthError) as exc:
                refusal = _refusal(exc, stage)
                if refusal:
                    raise refusal from None
                status = exc.response.status_code if isinstance(exc, InvalidStatus) else exc.status_code
                if status in (401, 403):
                    self._authorization = None
                if status != 401 or not can_refresh:
                    raise
                can_refresh = False
                session = await asyncio.to_thread(
                    raixis_auth.refresh_saved_session, api_base_url=base, failed_access_token=token
                )
                token = session.access_token

    @staticmethod
    async def _upgrade(connect, url, headers):
        return await connect(
            url,
            additional_headers=headers,
            proxy=ws_proxy(url),
            ssl=ssl.create_default_context(cafile=certifi.where()) if url.startswith("wss:") else None,
            open_timeout=10,
            max_size=16 * 1024 * 1024,
        )

    async def _connect(self, system_prompt: str) -> None:
        self._system_prompt = system_prompt
        raw = await self._dial()

        def check(error):
            _check_inspection(error)
            if self.hosted_session is not None:
                _check_error(error, "handshake")

        if self.wire_observer is not None:
            self._socket_ordinal += 1
            ws: ClientConnection | _ObservedSocket = _ObservedSocket(raw, self._socket_ordinal, self.wire_observer)
        else:
            ws = raw
        self._handshake_ws = ws
        try:
            task = asyncio.current_task()
            if task and task.cancelling():
                raise asyncio.CancelledError
            await wait_for_qwen_session(ws, "session.created", 10, on_error=check)
            # Publish only after the latest instructions have been acknowledged.
            while self._handshake_ws is ws:
                prompt = self._system_prompt
                await self._ws_send(ws, _session_update(prompt))
                await wait_for_qwen_session(ws, "session.updated", on_error=check)
                if self._handshake_ws is ws and prompt == self._system_prompt:
                    self._acked_system_prompt = prompt
                    self._ws, self._handshake_ws = ws, None
                    return
            raise asyncio.CancelledError
        except BaseException:
            if self._handshake_ws is ws:
                self._handshake_ws = None
                if self._ws is None:
                    self._recovery_allowed = True
                    self._reset_socket_state(preserve_goal=True)
            transport = getattr(ws, "transport", None)
            if transport is not None:
                with suppress(Exception):
                    transport.abort()
            else:
                await ws_close_bounded(ws, timeout_s=self._close_timeout_s)
            raise

    async def close(self, *, abort: bool = False) -> None:
        self._recovery_allowed = False
        await self._retire_socket(abort=abort, preserve_goal=False)

    async def retire_socket(self, *, abort: bool = False, preserve_goal: bool = True) -> None:
        """Retire the active WebSocket, preserving confirmed goal/recovery eligibility when requested."""
        self._recovery_allowed = preserve_goal
        await self._retire_socket(abort=abort, preserve_goal=preserve_goal)

    async def disconnect_idle(self) -> None:
        """Close an idle WebSocket (e.g. 30s silence) while keeping context ready for instant resume."""
        if self._ws is not None:
            await self.retire_socket(abort=False, preserve_goal=True)

    def detach_socket(self, *, abort: bool = False, preserve_goal: bool = False):
        """Detach and reset the current socket synchronously so a late close cannot hit a newer one."""
        self._recovery_allowed = preserve_goal
        ws = self._ws if self._ws is not None else self._handshake_ws
        self._ws = self._handshake_ws = None
        self._reset_socket_state(preserve_goal=preserve_goal)
        if ws is not None and abort:
            transport = getattr(ws, "transport", None)
            if transport is not None:
                transport.abort()
                return None
        return ws

    async def _retire_socket(self, *, abort: bool = False, preserve_goal: bool = False) -> None:
        # A second takeover can cancel close itself. Retire this session before
        # waiting for the network, including the audio prefix owned by its socket.
        ws = self.detach_socket(abort=abort, preserve_goal=preserve_goal)
        if ws is not None:
            await ws_close_bounded(ws, timeout_s=self._close_timeout_s)

    async def push_live_audio(self, pcm_chunk: bytes) -> bool:
        """Stream 16 kHz mono PCM16 into DashScope in bounded <=200 ms frames.

        Eliminates upload tail latency when VAD commits the utterance while
        ensuring buffered bursts (e.g. post-speaker-lock drains or queued
        utterances) never exceed the Raixis/DashScope single-frame limit (4400).
        """
        ws = self._ws
        if ws is None or not pcm_chunk:
            return False
        step = CHUNK_BYTES * 10  # 6,400 bytes = 200 ms (~8.5 KiB base64 JSON per frame)
        try:
            for off in range(0, len(pcm_chunk), step):
                if self._ws is not ws:
                    return False
                part = pcm_chunk[off : off + step]
                if len(self._prestreamed) + len(part) > self.max_prestreamed_bytes:
                    _log.warning(
                        "qwen_realtime_prestream_limit_exceeded current=%d incoming=%d limit=%d",
                        len(self._prestreamed),
                        len(part),
                        self.max_prestreamed_bytes,
                    )
                    raise BufferError("prestreamed audio buffer limit exceeded")
                await self._ws_send(
                    ws,
                    json.dumps({"type": "input_audio_buffer.append", "audio": base64.b64encode(part).decode("ascii")}),
                )
                if self._ws is not ws:
                    return False
                self._sent_any_audio = True
                self._prestreamed.extend(part)
        except ConnectionClosed as exc:
            if self.hosted_session is not None and (refusal := _refusal(exc, "append")):
                raise refusal from None
            raise
        return True

    async def clear_live_audio(self) -> None:
        if self._ws is not None:
            await self._ws_send(self._ws, json.dumps({"type": "input_audio_buffer.clear"}))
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
        required_prefix_bytes: int | None = None,
    ) -> AsyncIterator[str]:
        if required_prefix_bytes is not None:
            if self._ws is None or len(self._prestreamed) != required_prefix_bytes:
                raise ConnectionError("audio prefix retired")
            if audio_pcm is not None and not audio_pcm.startswith(self._prestreamed):
                raise ValueError("invalid audio prefix")
            prestreamed_audio = bool(required_prefix_bytes)
        if self._ws is None:
            await self.open(context.system_prompt)
        elif not self._prestreamed and self._acked_system_prompt != self._system_prompt:
            async with self._session_lock:
                if self._ws is not None and not self._prestreamed and self._acked_system_prompt != self._system_prompt:
                    if not await self._sync_system_prompt_locked(self._ws, preserve_goal=True):
                        if required_prefix_bytes is not None:
                            raise ConnectionError("audio prefix retired")
                        await self._open_session(self._system_prompt)
                elif self._ws is None:
                    if required_prefix_bytes is not None:
                        raise ConnectionError("audio prefix retired")
                    await self._open_session(self._system_prompt)
        ws = self._ws
        assert ws is not None
        completed = False
        recoverable_drop = False
        try:
            async for delta in self._stream(
                ws, context, frame, user_text, audio_pcm, cancel_event, prestreamed_audio, recalled_frame
            ):
                yield delta
            completed = not (self.last_telemetry.cancelled or self.last_telemetry.error)
            recoverable_drop = (
                bool(self.last_telemetry.error)
                and not self.last_telemetry.cancelled
                and (cancel_event is None or not cancel_event.is_set())
            )
        except asyncio.CancelledError:
            self._recovery_allowed = False
            if self._ws is ws:
                await self.close(abort=True)
            raise
        except Exception as exc:
            recoverable_drop = cancel_event is None or not cancel_event.is_set()
            if self.hosted_session is not None and (refusal := _refusal(exc, "turn")):
                raise refusal from None
            raise
        finally:
            # Never reuse a partial response. Reconnect only on the next request.
            if not completed and self._ws is ws:
                self._recovery_allowed = recoverable_drop
                # LazyTransport owns prefix-checked turns. Once detached, its
                # cancellation path can no longer abort a stalled close handshake.
                await self._retire_socket(abort=required_prefix_bytes is not None, preserve_goal=recoverable_drop)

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
        if self._acked_system_prompt != self._system_prompt:
            async with self._session_lock:
                if self._ws is not ws:
                    raise ConnectionError("audio socket retired")
                if self._prestreamed and self._acked_system_prompt != self._system_prompt:
                    # DashScope binds session instructions at the first input_audio_buffer.append:
                    # applying session.update while audio is still buffered leaves this turn running
                    # under the previous instructions. Clear first so session.update takes effect on
                    # turn 1, then replay the utterance under the updated instructions.
                    replay_prefix = bytes(self._prestreamed)
                    await self.clear_live_audio()
                    if audio_pcm is None:
                        audio_pcm = replay_prefix
                    prestreamed_audio = False
                if self._ws is not ws:
                    raise ConnectionError("audio socket retired")
                if not self._prestreamed and self._acked_system_prompt != self._system_prompt:
                    if not await self._sync_system_prompt_locked(ws, preserve_goal=True):
                        raise ConnectionError("system prompt sync failed")
        has_prestreamed = bool(self._prestreamed)
        has_audio = bool(audio_pcm) or has_prestreamed
        tel = TurnTelemetry(
            model=self.model,
            arch=self.arch,
            audio_mode="pcm_live_prestream" if has_prestreamed else ("pcm_stream" if has_audio else "text"),
        )
        self.last_telemetry = tel

        window_enabled = self.max_hot_ws_turns is not None and self.max_hot_ws_turns > 0
        ctx_step = int(getattr(context, "step_count", 0))
        if self._goal_context is not None and (self._goal_context() is not context or ctx_step < self._goal_step):
            self._clear_voice_goal()
            self._hydrated_recovered = False

        hydrated_recover = bool(getattr(context, "hydrated", False)) and not self._hydrated_recovered
        same_context = self._goal_context is None or self._goal_context() is context
        reopened = (
            not self._ws_turn_items
            and self._recovery_allowed
            and (
                (ctx_step > 1 and (bool(self._active_voice_goal) or bool(self._pinned_voice_pcm) or same_context))
                or (ctx_step >= 1 and bool(self._pinned_voice_pcm))
                or hydrated_recover
            )
        )
        deleting: set[str] = set()
        if window_enabled and self._stale_pinned_ids:
            for stale_id in self._stale_pinned_ids:
                await self._ws_send(ws, json.dumps({"type": "conversation.item.delete", "item_id": stale_id}))
                self._ws_pruned_items += 1
                deleting.add(stale_id)
            self._stale_pinned_ids.clear()
        if has_audio:
            if not getattr(context, "steering", False):
                self._clear_voice_goal()
                for turn in self._ws_turn_items:
                    turn.is_voice_source = False
                if window_enabled and self._goal_item_id:
                    await self._ws_send(
                        ws, json.dumps({"type": "conversation.item.delete", "item_id": self._goal_item_id})
                    )
                    self._ws_pruned_items += 1
                    deleting.add(self._goal_item_id)
                    self._goal_item_id = None
                if window_enabled and self._pinned_audio_item_id:
                    await self._ws_send(
                        ws,
                        json.dumps({"type": "conversation.item.delete", "item_id": self._pinned_audio_item_id}),
                    )
                    self._ws_pruned_items += 1
                    deleting.add(self._pinned_audio_item_id)
                    self._pinned_audio_item_id = None
            elif self.prune_high_water:
                # Keep the original item before a spoken correction. Moving it
                # would reorder the utterances or clear the new audio prefix.
                for turn in self._ws_turn_items:
                    if turn.is_voice_source and turn.audio_item_id:
                        turn.preserve_audio_order = True
        elif reopened and not self._active_voice_goal and (hydrated_recover or same_context):
            recovered_goal = getattr(context, "active_primary_goal_text", "")
            if recovered_goal:
                self._active_voice_goal = recovered_goal
                self._goal_context = weakref.ref(context)
                self._goal_step = context.step_count
        if not has_audio and self._active_voice_goal:
            if self._active_voice_source_in_window or any(t.is_voice_source for t in self._ws_turn_items):
                self._active_voice_source_in_window = False
                for turn in self._ws_turn_items:
                    turn.is_voice_source = False
            if window_enabled and self._pinned_audio_item_id:
                await self._ws_send(
                    ws, json.dumps({"type": "conversation.item.delete", "item_id": self._pinned_audio_item_id})
                )
                self._ws_pruned_items += 1
                deleting.add(self._pinned_audio_item_id)
                self._pinned_audio_item_id = None

        sent_snapshot_key = ""
        sent_live_key = None
        urgent_keys: frozenset[str] = frozenset()
        refresh_audio = False
        pending_pin_create = False
        if window_enabled:
            assert self.max_hot_ws_turns is not None
            # Deleting the prefix invalidates the provider's KV cache. Callers
            # without a high water mark retain their strict history limit.
            high = self.prune_high_water or self.max_hot_ws_turns + 1
            pruning = len(self._ws_turn_items) >= high
            evicted = []
            if pruning:
                evicted = self._ws_turn_items[: -self.max_hot_ws_turns]
                del self._ws_turn_items[: -self.max_hot_ws_turns]
            for old_turn in evicted:
                voice_source = (
                    old_turn.is_voice_source and not self._active_voice_goal and self._pinned_audio_item_id is None
                )
                # DashScope binds the image to the committed audio. Move a complete
                # goal onto the current frame at eviction; never replace a longer
                # recording with the bounded recovery prefix.
                if (
                    voice_source
                    and self.prune_high_water
                    and not old_turn.preserve_audio_order
                    and 0 < len(self._pinned_voice_pcm) < _MAX_GOAL_PCM
                ):
                    refresh_audio = True
                elif voice_source and old_turn.audio_item_id:
                    self._pinned_audio_item_id = old_turn.audio_item_id
                if old_turn.is_voice_source:
                    self._active_voice_source_in_window = False
                for oid in old_turn.item_ids:
                    if oid == self._pinned_audio_item_id:
                        continue
                    await self._ws_send(ws, json.dumps({"type": "conversation.item.delete", "item_id": oid}))
                    self._ws_pruned_items += 1
                    deleting.add(oid)

            goal_source = getattr(getattr(context, "primary_goal", None), "source", "voice")
            pin_prefix = "[Active text goal]:" if goal_source == "text" else "[Active voice goal]:"
            pin_text = f"{pin_prefix} {self._active_voice_goal}" if self._active_voice_goal else ""
            if (
                not has_audio
                and pin_text
                and not self._active_voice_source_in_window
                and self._goal_pinned_text != pin_text
                and (bool(self._ws_turn_items) or reopened)
            ):
                if self._goal_item_id:
                    await self._ws_send(
                        ws, json.dumps({"type": "conversation.item.delete", "item_id": self._goal_item_id})
                    )
                    self._ws_pruned_items += 1
                    deleting.add(self._goal_item_id)
                    self._goal_item_id = None
                await self._ws_send(
                    ws,
                    json.dumps(
                        {
                            "type": "conversation.item.create",
                            "item": {
                                "type": "message",
                                "role": "user",
                                "content": [{"type": "input_text", "text": pin_text}],
                            },
                        }
                    ),
                )
                self._goal_pinned_text = pin_text
                pending_pin_create = True

            previous = self._ws_turn_items[-1] if self._ws_turn_items else None
            compacted = context.compactions != (previous.compactions if previous else 0)
            snapshot = ""
            if pruning or reopened or compacted:
                if reopened and hasattr(context, "build_recovery_packet"):
                    snapshot = context.build_recovery_packet()
                else:
                    try:
                        snapshot = context.live_snapshot(include_compacted=True, include_history_index=True)
                    except TypeError:
                        snapshot = context.live_snapshot()
                cur_key = (
                    context.snapshot_durable_key(snapshot)
                    if hasattr(context, "snapshot_durable_key")
                    else _snapshot_memory_key(snapshot)
                )
                last_snap_key = next((t.snapshot_key for t in reversed(self._ws_turn_items) if t.snapshot_key), "")
                if snapshot and (reopened or last_snap_key != cur_key):
                    sent_snapshot_key = cur_key
                else:
                    snapshot = ""

            failures = context.snapshot_failures()
            steering = [f"[step {n.step_id}] {n.text}" for n in context.steering_notes]
            urgent_keys = frozenset(failures).union(steering)
            pending = urgent_keys - previous.urgent_keys if previous else urgent_keys
            if pending and not snapshot:
                new_failures = [f.format_line() for key, f in failures.items() if key in pending]
                new_notes = [note for note in steering if note in pending]
                updates = []
                if new_notes:
                    updates.append("Steering notes: " + " | ".join(new_notes))
                if new_failures:
                    updates.append(
                        "Failed actions & avoid zones (do not repeat same failed area):\n" + "\n".join(new_failures)
                    )
                snapshot = "\n".join(updates)
            if snapshot:
                current = context.latest_turn_text()
                # A visual follow-up may already include the receipt plus a transient instruction.
                if current and not user_text.startswith(current):
                    user_text = f"{current}\n{user_text}" if (user_text and user_text not in current) else current
                user_text = f"{snapshot}\n{user_text}" if user_text else snapshot
        elif reopened and hasattr(context, "build_recovery_packet"):
            snapshot = context.build_recovery_packet()
            if snapshot:
                user_text = f"{snapshot}\n{user_text}" if user_text else snapshot

        if self.live_context:
            extra = self.live_context()
            key = hashlib.sha256(extra.encode()).hexdigest() if extra else ""
            last_key = next(
                (t.live_context_key for t in reversed(self._ws_turn_items) if t.live_context_key is not None), ""
            )
            if key != last_key:
                sent_live_key = key
                base = user_text or ("" if has_audio else context.latest_turn_text())
                header = "[Current preferences and app notes replace earlier ones.]"
                user_text = "\n".join(filter(None, (base, header, extra or "(none)")))

        if recalled_frame is not None:
            recall_anchor = (
                f"[Recalled history frame step={recalled_frame.seq}] "
                f"(first attached image is historical step {recalled_frame.seq}; "
                "second attached image is the current screen)"
            )
            if recall_anchor not in user_text:
                user_text = f"{recall_anchor}\n{user_text}" if user_text else recall_anchor

        # Snapshot turn audio bytes before `_prestreamed.clear()` so a completed
        # primary pure-audio turn can pin bounded PCM in RAM for zero-ASR reconnect recovery.
        turn_audio_pcm = bytes(audio_pcm) if audio_pcm else (bytes(self._prestreamed) if has_prestreamed else b"")
        replay_pinned_pcm = (
            self._pinned_voice_pcm if (reopened or refresh_audio) and not self._active_voice_goal else b""
        )
        replayed_as_goal_item = False
        if replay_pinned_pcm and has_audio and getattr(context, "steering", False):
            # If the new steering/resume audio was already pre-streamed into the fresh WS
            # buffer, clear it first so the original voice goal commits cleanly as item 1
            # and the steering/resume audio follows as item 2.
            if has_prestreamed:
                await self.clear_live_audio()
                has_prestreamed = False
                audio_pcm = turn_audio_pcm
            # Re-pin original voice goal audio as a prior committed item before steering audio.
            step = CHUNK_BYTES * 10
            for off in range(0, len(replay_pinned_pcm), step):
                if cancel_event is not None and cancel_event.is_set():
                    tel.cancelled = True
                    return
                await self._ws_send(
                    ws,
                    json.dumps(
                        {
                            "type": "input_audio_buffer.append",
                            "audio": base64.b64encode(replay_pinned_pcm[off : off + step]).decode("ascii"),
                        }
                    ),
                )
            await self._ws_send(ws, json.dumps({"type": "input_audio_buffer.commit"}))
            self._sent_any_audio = True
            replayed_as_goal_item = True

        async def _send_image(img: ScaledFrame) -> None:
            safe = ensure_realtime_image_cap(img, REALTIME_MAX_IMAGE_BYTES)
            await self._ws_send(ws, json.dumps({"type": "input_image_buffer.append", "image": safe.b64()}))

        # DashScope requires at least one input_audio_buffer.append before input_image_buffer.append.
        if has_prestreamed:
            if audio_pcm:
                step = CHUNK_BYTES * 10
                for off in range(len(self._prestreamed), len(audio_pcm), step):
                    await self.push_live_audio(audio_pcm[off : off + step])
            self._prestreamed.clear()
            if recalled_frame is not None:
                await _send_image(recalled_frame)
            if frame is not None:
                await _send_image(frame)
            if user_text:
                await self._ws_send(
                    ws,
                    json.dumps(
                        {
                            "type": "conversation.item.create",
                            "item": {
                                "type": "message",
                                "role": "user",
                                "content": [{"type": "input_text", "text": user_text}],
                            },
                        }
                    ),
                )
            t0 = time.monotonic()
            await self._ws_send(ws, json.dumps({"type": "input_audio_buffer.commit"}))
            await self._ws_send(ws, json.dumps({"type": "response.create"}))
        elif has_audio and audio_pcm:
            first_slice = audio_pcm[:CHUNK_BYTES]
            await self._ws_send(
                ws,
                json.dumps(
                    {"type": "input_audio_buffer.append", "audio": base64.b64encode(first_slice).decode("ascii")}
                ),
            )
            self._sent_any_audio = True
            if recalled_frame is not None:
                await _send_image(recalled_frame)
            if frame is not None:
                await _send_image(frame)
            # Stream remaining audio in 200ms frames (6400B) to avoid frame flood while staying real streaming.
            step = CHUNK_BYTES * 10
            for off in range(CHUNK_BYTES, len(audio_pcm), step):
                if cancel_event is not None and cancel_event.is_set():
                    tel.cancelled = True
                    return
                await self._ws_send(
                    ws,
                    json.dumps(
                        {
                            "type": "input_audio_buffer.append",
                            "audio": base64.b64encode(audio_pcm[off : off + step]).decode("ascii"),
                        }
                    ),
                )
            if user_text:
                await self._ws_send(
                    ws,
                    json.dumps(
                        {
                            "type": "conversation.item.create",
                            "item": {
                                "type": "message",
                                "role": "user",
                                "content": [{"type": "input_text", "text": user_text}],
                            },
                        }
                    ),
                )
            t0 = time.monotonic()
            await self._ws_send(ws, json.dumps({"type": "input_audio_buffer.commit"}))
            await self._ws_send(ws, json.dumps({"type": "response.create"}))
        else:
            if replay_pinned_pcm:
                first_slice = replay_pinned_pcm[:CHUNK_BYTES]
                await self._ws_send(
                    ws,
                    json.dumps(
                        {"type": "input_audio_buffer.append", "audio": base64.b64encode(first_slice).decode("ascii")}
                    ),
                )
                self._sent_any_audio = True
                if recalled_frame is not None:
                    await _send_image(recalled_frame)
                if frame is not None:
                    await _send_image(frame)
                step = CHUNK_BYTES * 10
                for off in range(CHUNK_BYTES, len(replay_pinned_pcm), step):
                    if cancel_event is not None and cancel_event.is_set():
                        tel.cancelled = True
                        return
                    await self._ws_send(
                        ws,
                        json.dumps(
                            {
                                "type": "input_audio_buffer.append",
                                "audio": base64.b64encode(replay_pinned_pcm[off : off + step]).decode("ascii"),
                            }
                        ),
                    )
                replayed_as_goal_item = True
                reason = "WS重连恢复" if reopened else "历史窗口裁剪"
                anchor = (
                    f"[{reason}：以上音频为当前任务的原始语音目标，请结合最新画面与下方进度继续，切勿重放已完成操作]"
                )
                base_text = user_text or context.latest_turn_text() or "Inspect the latest screen and act."
                turn_text = f"{anchor}\n{base_text}"
            else:
                silence = b"\x00" * (CHUNK_BYTES * 2)
                await self._ws_send(
                    ws,
                    json.dumps(
                        {"type": "input_audio_buffer.append", "audio": base64.b64encode(silence).decode("ascii")}
                    ),
                )
                self._sent_any_audio = True
                if recalled_frame is not None:
                    await _send_image(recalled_frame)
                if frame is not None:
                    await _send_image(frame)
                turn_text = user_text or context.latest_turn_text() or "Inspect the latest screen and act."
            await self._ws_send(
                ws,
                json.dumps(
                    {
                        "type": "conversation.item.create",
                        "item": {
                            "type": "message",
                            "role": "user",
                            "content": [{"type": "input_text", "text": turn_text}],
                        },
                    }
                ),
            )
            t0 = time.monotonic()
            await self._ws_send(ws, json.dumps({"type": "input_audio_buffer.commit"}))
            await self._ws_send(ws, json.dumps({"type": "response.create"}))

        first_tok_at: float | None = None
        acc: list[str] = []
        cur_item_ids: list[str] = []
        seen_item_ids: set[str] = set()
        audio_item = ""
        # Time spent executing a yielded action is outside the model read budget.
        remaining = self.timeout_s - (time.monotonic() - t0)

        def _record_item(raw_id: object) -> None:
            if not raw_id:
                return
            iid = str(raw_id)
            if iid == self._goal_item_id or iid in seen_item_ids:
                return
            seen_item_ids.add(iid)
            cur_item_ids.append(iid)

        while True:
            if cancel_event is not None and cancel_event.is_set():
                tel.cancelled = True
                try:
                    await self._ws_send(ws, json.dumps({"type": "response.cancel"}))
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
                committed_id = str(ev.get("item_id") or "")
                if committed_id:
                    # When replaying the original voice goal before a steering/resume clip,
                    # preserve the first committed item_id as the pinned voice-goal source.
                    if not audio_item or not (replayed_as_goal_item and has_audio):
                        audio_item = committed_id
                    _record_item(committed_id)
            elif et == "conversation.item.created":
                item = ev.get("item") or {}
                iid = str(item.get("id") or "")
                content_list = item.get("content") or []
                is_pinned = any(
                    isinstance(c, dict)
                    and str(c.get("text", "")).startswith(("[Active voice goal]:", "[Active text goal]:"))
                    for c in content_list
                )
                if (
                    not is_pinned
                    and pending_pin_create
                    and iid
                    and iid != audio_item
                    and not content_list
                    and item.get("role") in (None, "", "user")
                ):
                    is_pinned = True
                if iid and is_pinned:
                    self._goal_item_id = iid
                    pending_pin_create = False
                    if iid in seen_item_ids:
                        seen_item_ids.discard(iid)
                        cur_item_ids.remove(iid)
                elif iid:
                    _record_item(iid)
            elif et in ("response.output_item.added", "response.output_item.done"):
                item = ev.get("item") or {}
                if isinstance(item, dict):
                    _record_item(item.get("id"))
            elif et == "response.text.delta":
                delta = ev.get("delta") or ""
                if delta:
                    if first_tok_at is None:
                        first_tok_at = time.monotonic()
                        tel.ttft_ms = (first_tok_at - t0) * 1000.0
                        if (
                            has_audio
                            and not getattr(context, "steering", False)
                            and not self._active_voice_goal
                            and not replayed_as_goal_item
                            and turn_audio_pcm
                        ):
                            # Pin accepted primary voice goal as soon as execution starts so
                            # a mid-stream input takeover before response.done still preserves it.
                            self._pinned_voice_pcm = turn_audio_pcm[:_MAX_GOAL_PCM]
                            self._goal_context = weakref.ref(context)
                            self._goal_step = context.step_count
                    acc.append(delta)
                    yield delta
            elif et == "response.done":
                resp = ev.get("response") or {}
                for out_item in resp.get("output") or ():
                    if isinstance(out_item, dict):
                        _record_item(out_item.get("id"))
                status = resp.get("status")
                if status in ("cancelled", "canceled"):
                    tel.cancelled = True
                    tel.error = "response_cancelled"
                elif status in ("failed", "incomplete"):
                    tel.error = f"response_{status}"
                    details = resp.get("status_details")
                    if isinstance(details, dict) and (
                        is_inspection_refusal(details.get("error"))
                        or details.get("reason") in ("content_filter", "data_inspection_failed")
                    ):
                        tel.error = "data_inspection_failed"
                usage = resp.get("usage") or {}
                tel.input_tokens = int(usage.get("input_tokens") or 0)
                tel.output_tokens = int(usage.get("output_tokens") or 0)
                in_det = usage.get("input_tokens_details") or {}
                tel.audio_tokens = int(in_det.get("audio_tokens") or 0)
                tel.image_tokens = int(in_det.get("video_tokens") or in_det.get("image_tokens") or 0)
                tel.cached_tokens = int(in_det.get("cached_tokens") or 0)
                break
            elif et == "error":
                raw_err = ev.get("error")
                if self.hosted_session is not None:
                    _check_error(raw_err, "turn")
                # A failed eviction leaves the peer's history different from ours.
                # Only an already absent item from this turn is safe to ignore.
                if isinstance(raw_err, dict) and raw_err.get("code") == "item_not_found":
                    missing = raw_err.get("item_id")
                    if isinstance(missing, str) and missing in deleting:
                        deleting.remove(missing)
                        continue
                tel.error = _extract_error_code(raw_err)
                break

        if not tel.cancelled and not tel.error:
            self._recovery_allowed = True
            if hydrated_recover:
                self._hydrated_recovered = True
            is_primary_voice = (
                has_audio and not getattr(context, "steering", False) and not self._active_voice_goal
            ) or replayed_as_goal_item
            if is_primary_voice:
                self._goal_context = weakref.ref(context)
                self._goal_step = context.step_count
                self._active_voice_source_in_window = bool(window_enabled and cur_item_ids)
                if not replayed_as_goal_item and turn_audio_pcm:
                    self._pinned_voice_pcm = turn_audio_pcm[:_MAX_GOAL_PCM]
            if window_enabled and cur_item_ids:
                self._ws_turn_items.append(
                    _WsTurn(
                        item_ids=cur_item_ids,
                        snapshot_key=sent_snapshot_key,
                        compactions=context.compactions,
                        urgent_keys=urgent_keys,
                        live_context_key=sent_live_key,
                        is_voice_source=is_primary_voice,
                        audio_item_id=audio_item if is_primary_voice else "",
                    )
                )

        end = time.monotonic()
        tel.total_ms = (end - t0) * 1000.0
        tel.decode_ms = (end - first_tok_at) * 1000.0 if first_tok_at is not None else 0.0
        tel.raw_text = "".join(acc)
