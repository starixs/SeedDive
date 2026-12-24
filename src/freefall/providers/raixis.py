"""Doubao Seed via Raixis hosted Responses gateway (OAuth JWT + credits)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from collections.abc import AsyncIterator
from functools import partial
from typing import Any, NoReturn

import httpx

from .. import raixis_auth
from ..config import Config
from ._http import sse_json
from .ark import ArkProvider, _UpstreamProviderError
from .base import ProviderError, StreamTiming, UpstreamAuthError

_LOGIN_REQUIRED_MSG = "尚未登录锐识账号，请先执行 stardive login 登录。"
_AUTH_EXPIRED_MSG = "锐识登录已失效，请重新登录（stardive login）。"


def _clean_token(raw: object, *, missing_msg: str) -> str:
    if not isinstance(raw, str):
        raise ProviderError(missing_msg, status=401, vendor="raixis")
    if "\r" in raw or "\n" in raw:
        raise ProviderError(_AUTH_EXPIRED_MSG, status=401, vendor="raixis")
    token = raw.strip()
    if not token:
        raise ProviderError(missing_msg, status=401, vendor="raixis")
    return token


def _raise_auth_error(exc: raixis_auth.RaixisAuthError) -> NoReturn:
    if exc.status_code is not None and exc.status_code not in (401, 403):
        raise ProviderError(f"Raixis HTTP {exc.status_code}", status=exc.status_code, vendor="raixis") from None
    raise ProviderError(_AUTH_EXPIRED_MSG, status=401, vendor="raixis") from None


def _gateway_error(response: httpx.Response) -> UpstreamAuthError | None:
    """Only classify the gateway's own error code. Never display a raw response."""
    if response.status_code != 502:
        return None
    try:
        data = response.json()
    except ValueError:
        return None
    err = data.get("error", data) if isinstance(data, dict) else None
    if not isinstance(err, dict) or err.get("code") != "upstream_model_error":
        return None
    message = err.get("message")
    if not isinstance(message, str) or not re.search(r"\bHTTP\s+401\b", message):
        return None
    trace = response.headers.get("x-trace-id", "")
    suffix = f" trace={trace}" if re.fullmatch(r"[a-fA-F0-9]{32}", trace) else ""
    return UpstreamAuthError(f"Raixis HTTP 502 (upstream HTTP 401){suffix}", status=502, vendor="raixis")


class RaixisProvider(ArkProvider):
    """First-class Raixis Responses adapter sharing Ark's wire format and integrity checks."""

    def __init__(self, model: str, config: Config):
        self.model = model
        self.name = f"raixis:{model}"
        try:
            self.base_url = raixis_auth.validate_base_url(config.base_url("raixis"), label="Raixis base URL")
        except raixis_auth.RaixisAuthError as exc:
            raise ValueError(str(exc)) from None
        self.timing = StreamTiming()
        self._session_id = f"sd-{uuid.uuid4().hex[:20]}"
        self._turn = 0

    @property
    def key_missing(self) -> bool:
        # Pure local check (no network refresh) so synchronous readiness probes stay fast.
        return not raixis_auth.is_logged_in()

    async def select_strategy(self, request: str, candidates: list[str]) -> str | None:
        """Ask once, with no frame. Older gateways see only a request to decline."""
        fallback = [{"role": "user", "content": 'Return only JSON: {"strategy":"none"}'}]
        route = {"request": request, "candidates": candidates}
        chunks = [part async for part in self.responses(fallback, 64, json_object=True, strategy=route)]
        try:
            result = json.loads("".join(chunks), object_pairs_hook=list)
        except (ValueError, RecursionError):
            return None
        return next((name for name in candidates if result == [("strategy", name)]), None)

    async def responses(
        self,
        items: list[dict],
        max_tokens: int,
        *,
        transcript: bool = False,
        json_object: bool = False,
        strategy: dict | None = None,
    ) -> AsyncIterator[str]:
        raw_env = os.environ.get("RAIXIS_ACCESS_TOKEN", "")
        if raw_env.strip():
            token = _clean_token(raw_env, missing_msg=_AUTH_EXPIRED_MSG)
            can_retry = False
        else:
            try:
                raw_token = await asyncio.to_thread(raixis_auth.get_access_token)
            except raixis_auth.RaixisAuthError as exc:
                _raise_auth_error(exc)
            token = _clean_token(raw_token, missing_msg=_LOGIN_REQUIRED_MSG)
            can_retry = True

        turn = self._turn
        self._turn += 1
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
        if strategy is not None:
            payload["stardive_strategy"] = strategy

        for attempt in range(2):
            # The structured decider can have several risk checks in flight.
            timing = self.timing = StreamTiming()
            # Only the planner streams early. A missing delta can leave a valid
            # last command, so check any final text before the brain flushes it.
            buffered: list[str] | None = [] if transcript or json_object else None
            yielded = False
            headers = {
                **raixis_auth.client_headers(),
                "Authorization": f"Bearer {token}",
                "X-SeedDive-Session-Id": self._session_id,
                "X-SeedDive-Turn": str(turn),
            }
            stream = self._stream_responses_once(
                headers=headers,
                payload=payload,
                buffered=buffered,
                timing=timing,
                error_prefix="Raixis",
                transcript=transcript,
                vendor="raixis",
                sse=partial(
                    sse_json, map_http_error=_gateway_error, read_responses_tail=True, status_only_refusals=True
                ),
            )
            retry_with_refresh = False
            try:
                async for chunk in stream:
                    yielded = True
                    yield chunk
                return
            except _UpstreamProviderError as wrapped:
                exc = wrapped.error
                # A gateway 502 can wrap a rejected provider credential. Never
                # forward the actual error body or refresh the user's session.
                if isinstance(exc, UpstreamAuthError):
                    raise exc from None
                if exc.status == 401:
                    if attempt == 0 and can_retry and not yielded:
                        retry_with_refresh = True
                    else:
                        raise ProviderError(_AUTH_EXPIRED_MSG, status=401, vendor="raixis") from None
                elif exc.status == 402:
                    raise ProviderError(
                        f"锐识积分余额不足，请前往 {raixis_auth.RECHARGE_URL} 充值后重试。",
                        status=402,
                        vendor="raixis",
                    ) from None
                else:
                    # Never echo upstream response bodies or tokens.
                    message = f"Raixis HTTP {exc.status}" if exc.status is not None else "Raixis request failed"
                    raise ProviderError(
                        message,
                        status=exc.status,
                        retry_after=exc.retry_after,
                        vendor="raixis",
                    ) from None
            finally:
                await stream.aclose()

            if retry_with_refresh:
                try:
                    refreshed = await asyncio.to_thread(
                        raixis_auth.refresh_saved_session,
                        failed_access_token=token,
                    )
                except raixis_auth.RaixisAuthError as exc:
                    _raise_auth_error(exc)
                new_token = getattr(refreshed, "access_token", None) if refreshed is not None else None
                token = _clean_token(new_token, missing_msg=_AUTH_EXPIRED_MSG)
                continue


def create(model: str, config: Config) -> RaixisProvider:
    return RaixisProvider(model, config)
