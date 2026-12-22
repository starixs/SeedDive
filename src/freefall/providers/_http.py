"""Small shared HTTP helpers for adapters (httpx only, no vendor SDKs)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from typing import Any, AsyncIterator
from urllib.request import getproxies

import httpx

from ..config import _is_loopback
from ..redact import redact_provider_text
from .base import ProviderError, StreamTiming, parse_retry_after

DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0)
# A model server on this computer (Ollama, LM Studio, vLLM...) may need well
# over a minute before its first token on a modest GPU or the CPU, most of it
# reading a large screenshot (public #1225). Nothing is billed and nothing
# leaves the machine, so it gets longer; the task's own time limit
# (max_seconds) still ends a run that takes too long.
LOCAL_TIMEOUT = httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0)


def timeout_for(url: str) -> httpx.Timeout:
    """LOCAL_TIMEOUT for a loopback server, DEFAULT_TIMEOUT for anything else."""
    try:
        host = httpx.URL(url).host
    except Exception:
        return DEFAULT_TIMEOUT
    return LOCAL_TIMEOUT if host and _is_loopback(host) else DEFAULT_TIMEOUT


USER_AGENT = "StarDive/0.7"


@dataclass
class _Pool:
    http: httpx.AsyncClient
    route: int | None
    users: int = 0


def _proxy_fingerprint() -> int:
    # HTTPX snapshots these settings at construction, including OS proxies on
    # macOS. Keep a process-local change detector, never the proxy credentials.
    proxies = getproxies()
    return hash(tuple(proxies.get(k) for k in ("http", "https", "all", "no")))


_closing: set[asyncio.Task[None]] = set()


def _retire(http: httpx.AsyncClient) -> None:
    # Cleanup belongs to the pool, not to the last caller. A canceled request
    # or a close error must not mask a result or affect the next request.
    async def close() -> None:
        with suppress(Exception):
            await http.aclose()

    task = asyncio.create_task(close())
    _closing.add(task)
    task.add_done_callback(_closing.discard)


class _PooledClient:
    """Share a client until the proxy settings change. Let existing requests finish on the old client."""

    def __init__(self, base_url: str):
        self.trust_env = not _is_loopback(httpx.URL(base_url).host)
        self.timeout = timeout_for(base_url)
        self._pool: _Pool | None = None

    @asynccontextmanager
    async def _borrow(self) -> AsyncIterator[httpx.AsyncClient]:
        route = _proxy_fingerprint() if self.trust_env else None
        old = self._pool
        if old is None or old.route != route or old.http.is_closed:
            try:
                http = httpx.AsyncClient(
                    timeout=self.timeout, headers={"user-agent": USER_AGENT}, trust_env=self.trust_env
                )
            except (ValueError, httpx.InvalidURL):
                raise ProviderError("Invalid HTTP client configuration") from None
            self._pool = pool = _Pool(http, route)
        else:
            pool = old
        pool.users += 1
        try:
            if old is not None and old is not pool and not old.users:
                _retire(old.http)
            yield pool.http
        finally:
            pool.users -= 1
            if pool is not self._pool and not pool.users:
                _retire(pool.http)

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        async with self._borrow() as c:
            return await c.get(url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        async with self._borrow() as c:
            return await c.post(url, **kwargs)

    @asynccontextmanager
    async def stream(self, method: str, url: str, **kwargs: Any) -> AsyncIterator[httpx.Response]:
        # Keep the lease through the last event, including cancellation.
        async with self._borrow() as c, c.stream(method, url, **kwargs) as response:
            yield response

    async def aclose(self) -> None:
        pool, self._pool = self._pool, None
        if pool and not pool.users:
            await pool.http.aclose()


_clients: dict[str, tuple[asyncio.AbstractEventLoop, _PooledClient]] = {}


def _origin(url: str) -> str:
    """Keep local and remote pools separate without caching paths or query strings."""
    target = httpx.URL(url)
    return f"{target.scheme}://{target.netloc.decode('ascii')}"


def client(base_url: str = "") -> _PooledClient:
    """Never hand a client from a finished event loop to a later asyncio.run()."""
    loop = asyncio.get_running_loop()
    entry = _clients.get(base_url)
    if entry is None or entry[0] is not loop:
        entry = _clients[base_url] = (loop, _PooledClient(base_url))
    return entry[1]


async def aclose_all() -> None:
    """Close this loop's pooled clients. Clients from another loop cannot be
    closed safely from here; they are dropped and reclaimed by the GC."""
    loop = asyncio.get_running_loop()
    for key in [k for k, (owner, _) in _clients.items() if owner is loop]:
        await _clients.pop(key)[1].aclose()
    closing = [task for task in _closing if task.get_loop() is loop]
    if closing:
        await asyncio.gather(*(asyncio.shield(task) for task in closing))


def _safe_error_text(body: bytes, limit: int = 400) -> str:
    """Error message only, with credentials scrubbed. Drops account ids and
    other echoed fields; keeps the error code when the body has one."""
    text = body.decode("utf-8", "replace")
    try:
        data = json.loads(text)
        err = data.get("error", data) if isinstance(data, dict) else data
        if isinstance(err, list) and err and isinstance(err[0], dict):
            err = err[0].get("error", err[0])
        if isinstance(err, dict):
            text = str(err.get("message") or err.get("type") or err.get("status") or err)
            code = err.get("code") or err.get("status")
            if isinstance(code, (str, int)) and str(code) not in text:
                # After the message, not before: "invalid_api_key: Incorrect..."
                # reads to redact() as "api_key: <value>" and loses a word.
                text = f"{text} ({code})"
        else:
            text = str(err)
    except (ValueError, AttributeError):
        pass
    # Scrub before cutting, so a key is never left half-visible at the limit.
    return redact_provider_text(text)[:limit]


async def _sse_lines(resp: httpx.Response) -> AsyncIterator[str]:
    """Yield SSE lines split only on CR, LF and CRLF.

    ``aiter_lines`` also breaks on NEL, U+2028 and U+2029 (str.splitlines
    semantics), which sit inside JSON strings in streamed events and silently
    split an event that never parses again.
    """
    # A CR ends its line at once; whether an LF follows only decides if one
    # more (empty) line starts. Holding the line until that is known would
    # delay the event past the chunk — hanging a still-open connection that
    # sends nothing after the blank line.
    pending_lf = False
    buffer: list[str] = []

    async for text in resp.aiter_text():
        start = 0
        i = 0
        n = len(text)
        while i < n:
            if pending_lf:
                pending_lf = False
                if text[i] == "\n":  # the LF half of a CRLF: not a line ending
                    i += 1
                    start = i
                    continue
            ch = text[i]
            if ch == "\r":
                buffer.append(text[start:i])
                yield "".join(buffer)
                buffer = []
                pending_lf = True
                start = i + 1
            elif ch == "\n":
                buffer.append(text[start:i])
                yield "".join(buffer)
                buffer = []
                start = i + 1
            i += 1
        if start < n:
            buffer.append(text[start:])

    if buffer:
        yield "".join(buffer)


async def _sse_data(resp: httpx.Response) -> AsyncIterator[str | None]:
    """Mark event boundaries with None, including a missing final blank line."""
    saw_data = False
    async for line in _sse_lines(resp):
        if not line:
            yield None
        elif line.startswith("data:"):
            data = line[5:].strip()
            if not data:
                continue
            saw_data = True
            if data == "[DONE]":
                break
            yield data
    if not saw_data:
        kind = resp.headers.get("content-type", "").split(";")[0] or "no content type"
        raise ProviderError(f"{resp.url.host} sent no stream events (reply type {kind})")
    yield None


def model_not_found_hint(model_spec: str) -> str:
    """After a 404: which model StarDive asked for, and where that name is
    set (public #1276: a config model that was not the one used)."""
    vendor = model_spec.partition(":")[0]
    return (
        f' StarDive asked this server for the model "{model_spec}", from the `provider` setting.'
        " Pick a model the server has: in the app, Settings > Models; in ~/.config/stardive/config.toml,"
        f' provider = "{vendor}:<model name>".'
    )


async def sse_json(
    url: str,
    *,
    headers: dict[str, str],
    payload: dict[str, Any],
    timing: StreamTiming | None = None,
    base_url: str = "",
    model_spec: str = "",
    map_http_error: Callable[[httpx.Response], ProviderError | None] | None = None,
    journal_request: tuple[str, int] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """POST `payload` and yield each SSE `data:` JSON object as it arrives.
    `model_spec` ("ollama:qwen2.5vl:7b") is named when the server answers 404."""
    c = client(base_url or _origin(url))
    extra = {}
    if journal_request:
        from ..windows_timing import mark

        route, number = journal_request
        posting = False

        async def progress(name, info):
            nonlocal posting
            # A proxy tunnel has its own CONNECT body. Only time the actual POST.
            if name.endswith("send_request_body.started"):
                posting = getattr(info.get("request"), "method", None) == b"POST"
            elif posting and name.endswith("send_request_body.complete"):
                posting = False
                mark(route + "_upload_complete", request=number)

        extra["extensions"] = {"trace": progress}
    async with c.stream("POST", url, headers=headers, json=payload, **extra) as resp:
        if journal_request:
            mark(route + "_headers", request=number)
        if timing:
            timing.mark_headers()
        if resp.status_code >= 400:
            body = await resp.aread()
            if map_http_error and (mapped := map_http_error(resp)) is not None:
                raise mapped
            text = f"HTTP {resp.status_code} from {httpx.URL(url).host}: {_safe_error_text(body)}"
            if resp.status_code == 404 and model_spec:
                text += model_not_found_hint(model_spec)
            raise ProviderError(
                text,
                status=resp.status_code,
                retry_after=parse_retry_after(resp.headers.get("retry-after")),
            )
        pending: list[str] = []
        async for data in _sse_data(resp):
            if data is None:
                if not pending:
                    continue
                raw = "\n".join(pending)
                pending.clear()
            elif pending:
                pending.append(data)
                continue
            else:
                # Some compatible servers omit separators between complete objects.
                raw = data
            try:
                event = json.loads(raw)
            except json.JSONDecodeError as exc:
                # Only an incomplete first line can continue after a newline.
                if data is not None and exc.pos == len(raw):
                    pending.append(data)
                continue
            if isinstance(event, dict):
                yield event


async def post_json(
    url: str, *, headers: dict[str, str], payload: dict[str, Any], base_url: str = "", timeout: float | None = None
) -> dict[str, Any]:
    c = client(base_url or _origin(url))
    resp = await c.post(url, headers=headers, json=payload, timeout=timeout or timeout_for(url))
    if resp.status_code >= 400:
        raise ProviderError(
            f"HTTP {resp.status_code} from {httpx.URL(url).host}: {_safe_error_text(resp.content)}",
            status=resp.status_code,
            retry_after=parse_retry_after(resp.headers.get("retry-after")),
        )
    return resp.json()
