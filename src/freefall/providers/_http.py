"""Small shared HTTP helpers for adapters (httpx only, no vendor SDKs)."""

from __future__ import annotations

import asyncio
import json
import ssl as _ssl
from collections.abc import Callable
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from typing import Any, AsyncIterator, Literal
from urllib.request import getproxies

import anyio
import certifi
import httpx
from websockets.asyncio.client import connect as _ws_client_connect

from freefall.config import _is_loopback
from freefall.redact import redact_provider_text
from freefall.providers.base import ProviderError, StreamTiming, parse_retry_after

WS_SEND_TIMEOUT_S = 5.0
WS_CLOSE_TIMEOUT_S = 2.0
_UNSET = object()


class NoRedirectWebSocketConnect(_ws_client_connect):
    """WebSocket connect subclass that refuses HTTP 3xx redirects so auth headers never leak cross-origin."""

    def process_redirect(self, exc: Exception) -> Exception:
        return exc


def no_redirect_ws_connect(
    uri: str,
    *args: Any,
    open_timeout: float | None = 10,
    ssl: Any = _UNSET,
    **kwargs: Any,
) -> NoRedirectWebSocketConnect:
    """Open a WebSocket without following HTTP 3xx redirects, with default open_timeout and certifi TLS."""
    if ssl is _UNSET:
        ssl = _ssl.create_default_context(cafile=certifi.where()) if uri.lower().startswith("wss:") else None
    return NoRedirectWebSocketConnect(uri, *args, open_timeout=open_timeout, ssl=ssl, **kwargs)


def abort_ws_transport(ws: Any) -> None:
    transport = getattr(ws, "transport", None)
    if transport is not None and hasattr(transport, "abort"):
        with suppress(Exception):
            transport.abort()


async def ws_send_bounded(ws: Any, data: str | bytes, *, timeout_s: float = WS_SEND_TIMEOUT_S) -> None:
    try:
        async with asyncio.timeout(timeout_s):
            await ws.send(data)
    except TimeoutError:
        abort_ws_transport(ws)
        raise


async def ws_close_bounded(ws: Any, *, timeout_s: float = WS_CLOSE_TIMEOUT_S) -> None:
    try:
        async with asyncio.timeout(timeout_s):
            await ws.close()
    except TimeoutError:
        abort_ws_transport(ws)
    except asyncio.CancelledError:
        abort_ws_transport(ws)
        raise
    except Exception:
        pass


async def ws_aexit_bounded(cm: Any, ws: Any = None, *, timeout_s: float = WS_CLOSE_TIMEOUT_S) -> None:
    try:
        async with asyncio.timeout(timeout_s):
            await cm.__aexit__(None, None, None)
    except TimeoutError:
        if ws is not None:
            abort_ws_transport(ws)
        conn = getattr(cm, "connection", None)
        if conn is not None:
            abort_ws_transport(conn)
    except asyncio.CancelledError:
        if ws is not None:
            abort_ws_transport(ws)
        conn = getattr(cm, "connection", None)
        if conn is not None:
            abort_ws_transport(conn)
        raise
    except Exception:
        pass


def is_unrecoverable_ws_close_code(code: int | None) -> bool:
    """Close codes indicating protocol/policy/app-level rejection that must not trigger reconnect loops."""
    if code is None:
        return False
    return code in (1003, 1008) or (4000 <= code <= 4999)


DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0)
# Bounded first-byte/chunk read timeout for Windows hosted planner turns so a
# stalled gateway socket fails over into the planner's single retry instead of
# blocking voice interaction for a full minute.
WINDOWS_PLANNER_TIMEOUT = httpx.Timeout(connect=10.0, read=15.0, write=30.0, pool=10.0)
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
_READ_CANCELLED = "stardive.read_cancelled"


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
            if pool is not self._pool and not pool.users and not pool.http.is_closed:
                _retire(pool.http)

    async def prepare(self) -> None:
        """Build the TLS/proxy configuration without opening a connection."""
        async with self._borrow():
            pass

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        async with self._borrow() as c:
            return await c.get(url, **kwargs)

    async def post(self, url: str, **kwargs: Any) -> httpx.Response:
        async with self._borrow() as c:
            return await c.post(url, **kwargs)

    @asynccontextmanager
    async def stream(self, method: str, url: str, **kwargs: Any) -> AsyncIterator[httpx.Response]:
        # Keep the lease through the last event, including cancellation.
        async with self._borrow() as c:
            owner = self._pool
            response = None
            cancelled = None
            try:
                async with c.stream(method, url, **kwargs) as response:
                    try:
                        yield response
                    except asyncio.CancelledError as exc:
                        if owner is self._pool and response.extensions.get(_READ_CANCELLED):
                            self._pool = None
                        cancelled = exc
                        raise
            except asyncio.CancelledError as exc:
                # An ordinary cancellation propagated after a successful close.
                if response is None or exc is cancelled:
                    raise
                # An interrupted close can leave an unfinished request in the pool.
                # Never drop a replacement pool or interrupt another active request.
                if owner is self._pool:
                    self._pool = None
                if cancelled is not None:
                    raise cancelled from None
                raise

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


async def _http_error_text(
    resp: httpx.Response,
    limit: int = 400,
    *,
    map_http_error: Callable[[httpx.Response], ProviderError | None] | None = None,
) -> str:
    """Keep a refusal even if the server disconnects while sending the explanation."""
    try:
        body = await resp.aread()
    except asyncio.CancelledError:
        # At EOF HTTPX marks the response closed before it releases the transport.
        resp.extensions[_READ_CANCELLED] = True
        raise
    except httpx.RequestError:
        if resp.status_code not in (401, 402, 403):
            raise
        return "error details unavailable"
    if map_http_error and (mapped := map_http_error(resp)) is not None:
        raise mapped
    return _safe_error_text(body, limit)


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


async def _finish_buffered_reply(resp: httpx.Response, lines: AsyncIterator[str], *, response: bool = False) -> None:
    """Let a buffered HTTP/1.1 end marker return a completed reply to its pool."""
    if resp.is_closed:
        return
    if response and (
        resp.http_version != "HTTP/1.1"
        or any(option.lower() == "close" for option in resp.headers.get_list("connection", split_commas=True))
    ):
        return
    try:
        url = resp.url
    except RuntimeError:  # No request associated with this response.
        return
    if url.scheme != "https" or _is_loopback(url.host):
        return

    async def finish():
        def stop_reading():
            # HTTPX sets is_closed before transport cleanup finishes.
            if not resp.is_closed:
                reading.cancel()

        # Give buffered EOF one turn. Respect httpcore's cancellation shields
        # if a reset has already started closing the connection.
        with anyio.CancelScope() as reading:
            asyncio.get_running_loop().call_soon(stop_reading)
            try:
                # The empty separator may span several HTTP chunks.
                # Responses can send one optional [DONE] after response.completed.
                allow_done = response
                for _ in range(4 if response else 2):
                    line = await anext(lines, None)
                    if allow_done and line and line.startswith("data:") and line[5:].strip() == "[DONE]":
                        allow_done = False
                    elif line != "":
                        break
            except Exception:
                if resp.is_closed:  # A close error, not a read past [DONE].
                    raise
        if reading.cancelled_caught:
            # Dropping an optional tail is not a cancellation by the caller.
            resp.extensions.pop(_READ_CANCELLED, None)
        if not response:
            await resp.aclose()

    if response:
        # Keep the adapter's existing cancellation path. Never shield a stalled
        # transport close, or leave a background reader behind after Stop.
        await finish()
        return

    # Cancelling the caller must not leave an unfinished close in the pool.
    await _finish_cleanup(asyncio.create_task(finish()))


async def _finish_cleanup(tail: asyncio.Task[None]) -> None:
    # Do not inject another cancellation into interrupted HTTP/1.1 cleanup.
    cancelled = None
    while not tail.done():
        try:
            await asyncio.wait([tail])
        except asyncio.CancelledError as exc:
            cancelled = cancelled or exc
    if cancelled is not None:
        if not tail.cancelled():
            tail.exception()
        raise cancelled
    tail.result()


async def _drain_refusal(stream: httpx.AsyncByteStream) -> None:
    # Bound the work even if an in-memory stream keeps yielding without a checkpoint.
    remaining = 64 * 1024
    with suppress(httpx.RequestError), anyio.move_on_after(0):
        chunks = aiter(stream)
        for _ in range(4):
            chunk = await anext(chunks, None)
            if chunk is None:
                return
            remaining -= len(chunk)
            if remaining <= 0:
                return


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

    chunks = resp.aiter_text()
    while True:
        try:
            text = await anext(chunks, None)
        except asyncio.CancelledError:
            # As for error bodies, HTTPX may be releasing the connection at EOF.
            resp.extensions[_READ_CANCELLED] = True
            raise
        if text is None:
            break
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


async def _sse_data(resp: httpx.Response, lines: AsyncIterator[str], *, responses: bool) -> AsyncIterator[str | None]:
    """Mark event boundaries with None, including a missing final blank line."""
    saw_data = False
    async for line in lines:
        if not line:
            yield None
        elif line.startswith("data:"):
            data = line[5:].strip()
            if not data:
                continue
            saw_data = True
            if data == "[DONE]":
                yield data  # Let the caller distinguish a Chat terminator from EOF.
                break
            yield data
    if not saw_data:
        kind = resp.headers.get("content-type", "").split(";")[0] or "no content type"
        raise ProviderError(f"{resp.url.host} sent no stream events (reply type {kind})")
    # A [DONE] without an accepted response.completed is a truncated
    # Responses stream. Do not run the Chat finalizer on its error path.
    if not responses:
        await _finish_buffered_reply(resp, lines)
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


@dataclass
class _StreamEnd:
    """Completion applies to one request, even on a shared adapter."""

    field: Literal["finish_reason", "finishReason"]
    started: bool = False
    finished: bool = False
    done: bool = False

    def observe(self, event: object) -> None:
        if not isinstance(event, dict):
            if self.started:
                raise ProviderError(f"invalid event before {self.field}")
            return
        chat = self.field == "finish_reason"
        for part in event.get("choices" if chat else "candidates") or ():
            # We request one result. A different candidate cannot finish it.
            if not isinstance(part, dict):
                raise ProviderError(f"invalid candidate for {self.field}")
            index = part.get("index", 0)
            if type(index) is not int or index != 0:
                raise ProviderError(f"unexpected candidate for {self.field}")
            if self.finished and part.get("delta" if chat else "content"):
                raise ProviderError(f"unexpected output after {self.field}")
            self.started = True
            reason = part.get(self.field)
            if reason is None:
                continue
            valid = ("stop", "tool_calls", "function_call", "length", "max_tokens") if chat else ("STOP", "MAX_TOKENS")
            if reason not in valid:
                raise ProviderError(f"unexpected {self.field} in stream")
            self.finished = True


async def sse_json(
    url: str,
    *,
    headers: dict[str, str],
    payload: dict[str, Any],
    timing: StreamTiming | None = None,
    base_url: str = "",
    model_spec: str = "",
    read_responses_tail: bool = False,
    status_only_refusals: bool = False,
    map_http_error: Callable[[httpx.Response], ProviderError | None] | None = None,
    journal_request: tuple[str, int] | None = None,
    finish: Literal["finish_reason", "finishReason"] | None = None,
    timeout: httpx.Timeout | float | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """POST `payload` and yield each SSE `data:` JSON object as it arrives.
    `model_spec` ("ollama:qwen2.5vl:7b") is named when the server answers 404."""
    c = client(base_url or _origin(url))
    extra: dict[str, Any] = {}
    if timeout is not None:
        extra["timeout"] = timeout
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
    async with AsyncExitStack() as reply:
        resp = await reply.enter_async_context(c.stream("POST", url, headers=headers, json=payload, **extra))
        if journal_request:
            mark(route + "_headers", request=number)
        if timing:
            timing.mark_headers()
        if resp.status_code >= 400:
            if status_only_refusals and resp.status_code in (401, 402, 403):
                # Consume only ready bytes for HTTP/1.1 reuse. Leave close to the
                # stream context so a cancelled close still retires its pool.
                if not resp.is_stream_consumed and isinstance(resp.stream, httpx.AsyncByteStream):
                    await _finish_cleanup(asyncio.create_task(_drain_refusal(resp.stream)))
                with suppress(httpx.RequestError):
                    await reply.aclose()
                reason = "request refused"
            else:
                reason = await _http_error_text(resp, map_http_error=map_http_error)
            text = f"HTTP {resp.status_code} from {httpx.URL(url).host}: {reason}"
            if resp.status_code == 404 and model_spec:
                text += model_not_found_hint(model_spec)
            raise ProviderError(
                text,
                status=resp.status_code,
                retry_after=parse_retry_after(resp.headers.get("retry-after")),
            )
        end = _StreamEnd(finish) if finish else None
        pending: list[str] = []
        lines = _sse_lines(resp)
        async for data in _sse_data(resp, lines, responses=read_responses_tail):
            if data is None:
                if not pending:
                    continue
                raw = "\n".join(pending)
                pending.clear()
            elif data == "[DONE]":
                if end is not None and end.field == "finish_reason":
                    end.done = True
                continue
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
                elif end is not None and end.started:
                    # A lost delta can leave a valid but unintended last line.
                    raise ProviderError(f"incomplete event before {end.field}") from None
                continue
            if end is not None:
                end.observe(event)
            if isinstance(event, dict):
                try:
                    yield event
                except GeneratorExit:
                    # Only the adapter can validate the completed message. An early
                    # stop, truncated output or a mismatched response must not wait.
                    if (
                        read_responses_tail
                        and event.get("type") == "response.completed"
                        and timing is not None
                        and timing.done_at is not None
                    ):
                        await _finish_buffered_reply(resp, lines, response=True)
                    raise

        if end is not None and not (end.done or end.finished):
            suffix = " or [DONE]" if end.field == "finish_reason" else ""
            raise ProviderError(f"stream ended without {end.field}{suffix}")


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
