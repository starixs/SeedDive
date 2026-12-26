"""Single-owner, single-turn realtime uplink. All methods run on one event loop."""

from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from freefall.providers._http import WS_CLOSE_TIMEOUT_S, ws_close_bounded
from freefall.skydive.adapters.base import TurnTelemetry
from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter
from freefall.skydive.audio import CHUNK_BYTES
from freefall.skydive.context import ContextManager
from freefall.skydive.vision import ScaledFrame

_log = logging.getLogger(__name__)
MAX_TURN_QUEUE_ITEMS = 32_768  # >10 min of 20ms packets; last slot reserved for _Commit


def transport_status_code(exc: Exception) -> int | None:
    """Read only a numeric protocol status. Close reasons can contain user data."""
    with suppress(Exception):
        code = (
            getattr(getattr(exc, "rcvd", None), "code", None)
            or getattr(getattr(exc, "response", None), "status_code", None)
            or getattr(exc, "status_code", None)
        )
        if isinstance(code, int) and 100 <= code <= 4999:
            return int(code)
    return None


@dataclass
class _Commit:
    audio_pcm: bytes | None
    frame: ScaledFrame | None
    user_text: str
    on_delta: Callable[[str], Awaitable[None] | None] | None


@dataclass
class _Warmup:
    epoch: int
    utterance_id: int
    task: asyncio.Task[None]


@dataclass
class _Turn:
    key: tuple[int, int]
    end: int
    deadline: float
    ws: object | None = None
    initial_ws: object | None = None
    opened: bool = False
    queue: asyncio.Queue[bytes | _Commit] = field(default_factory=lambda: asyncio.Queue(maxsize=MAX_TURN_QUEUE_ITEMS))
    size: int = 0
    pending_bytes: int = 0
    drained: asyncio.Event = field(default_factory=asyncio.Event)
    committing: bool = False
    preserve_socket: bool = False
    failure: Exception | None = None
    task: asyncio.Task = field(init=False)


class LazyTransport:
    """Increasing (epoch, utterance_id) pairs. Cancel retires the entire epoch."""

    def __init__(
        self,
        adapter: QwenRealtimeAdapter,
        context: ContextManager,
        *,
        hot_tail_s: float = 30,
        handshake_timeout_s: float = 1.5,
        max_pending_bytes: int | None = None,
        allowed: Callable[[int, int], bool] = lambda epoch, utterance_id: True,
        on_upload_error: Callable[[str, int | None], None] | None = None,
    ):
        if not 15 <= hot_tail_s <= 30:
            raise ValueError("hot tail must be 15–30 seconds")
        if handshake_timeout_s <= 0:
            raise ValueError("handshake timeout must be positive")
        self._adapter = adapter
        self._context = context
        self._allowed = allowed
        self._on_upload_error = on_upload_error
        self._tail = hot_tail_s
        self._handshake_timeout_s = float(handshake_timeout_s)
        self._max_pending_bytes = max_pending_bytes
        self._turn: _Turn | None = None
        self._warmup: _Warmup | None = None
        self._last = (-1, -1)
        self._last_prewarm_key: tuple[int, int] = (-1, -1)
        self._cancelled = -1
        self._idle: asyncio.Task | None = None
        self._closed = False
        self._lock = asyncio.Lock()

    def _check(self, t: _Turn):
        if self._turn is not t or self._closed or t.key[0] <= self._cancelled:
            raise asyncio.CancelledError
        if not self._allowed(*t.key):
            raise PermissionError("audio scope expired")

    def _cancel_idle(self) -> None:
        if self._idle:
            self._idle.cancel()
            self._idle = None

    def _arm_idle(self, key: tuple[int, int]) -> None:
        self._cancel_idle()
        if not self._closed and self._turn is None:
            self._idle = asyncio.create_task(self._expire(key))

    def _turn_owns_socket(self, t: _Turn, current: object | None) -> bool:
        if current is None:
            return False
        if t.ws is not None and current is t.ws:
            return True
        if t.opened:
            return False
        return (
            current is not t.initial_ws
            and self._last == t.key
            and self._last_prewarm_key <= t.key
            and self._turn in (None, t)
        )

    def _begin(self, key, start):
        if self._closed or key[0] <= self._cancelled or key <= self._last:
            raise ValueError("retired turn")
        if not self._allowed(*key):
            raise PermissionError("audio scope expired")
        self._cancel_idle()
        self._last = key
        existing_ws = getattr(self._adapter, "_ws", None)
        self._turn = t = _Turn(
            key,
            start,
            asyncio.get_running_loop().time() + self._handshake_timeout_s,
            ws=existing_ws,
            initial_ws=existing_ws,
        )
        t.task = asyncio.create_task(self._pump(t))
        return t

    @property
    def can_prewarm(self) -> bool:
        return (
            not self._closed
            and not self._lock.locked()
            and self._turn is None
            and self._warmup is None
            and self._adapter._ws is None
        )

    def prewarm(self, epoch: int, utterance_id: int) -> None:
        """Open only the socket. The first send or text commit owns the turn and its key."""
        if not self.can_prewarm or epoch <= self._cancelled or not self._allowed(epoch, utterance_id):
            return
        self._cancel_idle()
        self._last_prewarm_key = max(self._last_prewarm_key, (epoch, utterance_id))
        deadline = asyncio.get_running_loop().time() + self._handshake_timeout_s

        async def warm():
            if self._turn is not None:
                self._check(self._turn)
            elif self._closed or epoch <= self._cancelled or not self._allowed(epoch, utterance_id):
                return
            await self._open(deadline)

        task = asyncio.create_task(warm())
        self._warmup = _Warmup(epoch, utterance_id, task)
        task.add_done_callback(self._warmed)

    def _warmed(self, task):
        # Clear warmup ownership on both success and failure so can_prewarm recovers
        # immediately, and arm idle expiry only if the transport is still open and idle.
        failed = not task.cancelled() and task.exception() is not None
        if not self._warmup or self._warmup.task is not task:
            return
        warmup = self._warmup
        self._warmup = None
        if not self._closed and self._turn is None and getattr(self._adapter, "_ws", None) is not None:
            self._arm_idle(self._last)
        if failed:
            # Release ownership before diagnostics. Provider error messages
            # can contain private speech even when no API key is present.
            exc = task.exception()
            with suppress(Exception):
                _log.warning(
                    "lazy_transport_prewarm_failed key=%s exc_type=%s code=%s",
                    (warmup.epoch, warmup.utterance_id),
                    type(exc).__name__,
                    transport_status_code(exc),
                )

    async def _open(self, deadline, *, turn: _Turn | None = None):
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("handshake expired")
        ws_before = getattr(self._adapter, "_ws", None)
        try:
            async with asyncio.timeout_at(deadline):
                await self._adapter.open(self._context.system_prompt)
        finally:
            if (
                turn is not None
                and self._last == turn.key
                and self._last_prewarm_key <= turn.key
                and self._turn in (None, turn)
            ):
                ws_after = getattr(self._adapter, "_ws", None)
                if ws_after is not None and ws_after is not ws_before:
                    turn.ws = ws_after
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("handshake expired")

    async def _finish_failed_turn(self, t: _Turn) -> None:
        if not t.task.done():
            try:
                async with asyncio.timeout(0.5):
                    await asyncio.gather(asyncio.shield(t.task), return_exceptions=True)
            except TimeoutError:
                t.task.cancel()
                await asyncio.gather(t.task, return_exceptions=True)

    async def wait_capacity(self, epoch: int, utterance_id: int, incoming_bytes: int) -> None:
        """Wait for the active turn's pump to drain backlog before pushing another chunk."""
        if self._max_pending_bytes is None:
            return
        key = (epoch, utterance_id)
        while True:
            t = self._turn
            if t is None or t.key != key or t.failure is not None or t.task.done():
                return
            if (
                t.pending_bytes + incoming_bytes <= self._max_pending_bytes
                and t.queue.qsize() < MAX_TURN_QUEUE_ITEMS - 1
            ):
                return
            t.drained.clear()
            waiter = asyncio.create_task(t.drained.wait())
            try:
                done, pending = await asyncio.wait(
                    {waiter, t.task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if waiter in pending:
                    waiter.cancel()
                    await asyncio.gather(waiter, return_exceptions=True)
                if t.task in done:
                    return
            except BaseException:
                if not waiter.done():
                    waiter.cancel()
                    await asyncio.gather(waiter, return_exceptions=True)
                raise

    async def send(self, epoch: int, utterance_id: int, sample_start: int, pcm16: bytes):
        if not pcm16 or len(pcm16) % 2 or sample_start < 0:
            raise ValueError("invalid PCM interval")
        key = (epoch, utterance_id)
        detached_ws = None
        need_retire_turn: _Turn | None = None
        failed_task: asyncio.Task | None = None
        exc_to_raise: Exception | None = None
        async with self._lock:
            t = self._turn
            if t is not None and t.failure is not None:
                self._turn = None
                await self._finish_failed_turn(t)
                if key == t.key:
                    raise t.failure
                _log.warning(
                    "lazy_transport_cleared_failed_turn prev_key=%s next_key=%s exc_type=%s",
                    t.key,
                    key,
                    type(t.failure).__name__,
                )
                t = None
            if t is None and self._max_pending_bytes is not None and len(pcm16) > self._max_pending_bytes:
                raise BufferError("audio send backlog exceeded")
            t = t or self._begin(key, sample_start)
            if key != t.key or t.committing:
                raise ValueError("inactive turn")
            self._check(t)
            if sample_start != t.end:
                raise ValueError("non-contiguous utterance")
            if self._max_pending_bytes is not None and t.pending_bytes + len(pcm16) > self._max_pending_bytes:
                exc_to_raise = BufferError("audio send backlog exceeded")
            elif t.queue.qsize() >= MAX_TURN_QUEUE_ITEMS - 1:
                exc_to_raise = BufferError("audio send queue full")
            if exc_to_raise is not None:
                t.failure = exc_to_raise
                self._turn = None
                current = getattr(self._adapter, "_ws", None)
                if self._turn_owns_socket(t, current):
                    if hasattr(self._adapter, "detach_socket"):
                        detached_ws = self._adapter.detach_socket(abort=True, preserve_goal=True)
                    else:
                        need_retire_turn = t
                t.task.cancel("buffer_limit")
                failed_task = t.task
            else:
                t.pending_bytes += len(pcm16)
                t.size += len(pcm16)
                t.end += len(pcm16) // 2
                t.queue.put_nowait(pcm16)
        if exc_to_raise is not None:
            if detached_ws is not None:
                await ws_close_bounded(detached_ws, timeout_s=WS_CLOSE_TIMEOUT_S)
            elif need_retire_turn is not None:
                await self._retire_turn_socket(need_retire_turn, reason="buffer_limit")
            if failed_task is not None:
                await asyncio.gather(failed_task, return_exceptions=True)
            raise exc_to_raise

    async def _retire_turn_socket(self, t: _Turn, *, reason: str = "retire"):
        current = getattr(self._adapter, "_ws", None)
        if not self._turn_owns_socket(t, current):
            return
        _log.info("lazy_transport_retire key=%s reason=%s", t.key, reason)
        try:
            async with asyncio.timeout(WS_CLOSE_TIMEOUT_S):
                await self._adapter.retire_socket(abort=True)
        except TimeoutError:
            _log.warning("lazy_transport_retire_timeout key=%s reason=%s", t.key, reason)

    async def _pump(self, t):
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        try:
            self._check(t)
            was_connected = getattr(self._adapter, "_ws", None) is not None
            warmup, self._warmup = self._warmup, None
            if warmup is not None:
                # QwenDuplex calls prewarm(wire_epoch, uid) before bumping wire_epoch += 1
                # on the same utterance's first send()/stream(). Treat an uncancelled
                # prewarm for the same utterance_id within that +1 handoff as the same turn
                # so a terminal refusal (e.g. 401/402/403) fails fast without double-dialing.
                same_turn = (
                    warmup.utterance_id == t.key[1] and warmup.epoch > self._cancelled and t.key[0] <= warmup.epoch + 1
                )
                if same_turn or not warmup.task.done():
                    try:
                        async with asyncio.timeout_at(t.deadline) as cm:
                            await asyncio.shield(warmup.task)
                    except TimeoutError:
                        if cm.expired():
                            warmup.task.cancel("superseded_timeout")
                            await asyncio.gather(warmup.task, return_exceptions=True)
                            raise TimeoutError("handshake expired") from None
                        if same_turn:
                            raise
                        _log.warning(
                            "lazy_transport_stale_prewarm_ignored warmup_key=%s turn_key=%s exc_type=TimeoutError",
                            (warmup.epoch, warmup.utterance_id),
                            t.key,
                        )
                    except asyncio.CancelledError:
                        cur_task = asyncio.current_task()
                        if cur_task is not None and cur_task.cancelling():
                            warmup.task.cancel("turn_cancelled")
                            await asyncio.gather(warmup.task, return_exceptions=True)
                            raise
                        self._check(t)
                    except Exception as exc:
                        if same_turn:
                            raise
                        _log.warning(
                            "lazy_transport_stale_prewarm_ignored warmup_key=%s turn_key=%s exc_type=%s",
                            (warmup.epoch, warmup.utterance_id),
                            t.key,
                            type(exc).__name__,
                        )
                elif not warmup.task.cancelled():
                    warmup.task.exception()
                self._check(t)
            # A superseded warmup may never dial. open() checks readiness under
            # the session lock and also waits for an idle prompt refresh.
            await self._open(t.deadline, turn=t)
            dial_ms = (loop.time() - started_at) * 1000.0
            t.ws = getattr(self._adapter, "_ws", None)
            t.opened = True
            if not was_connected:
                _log.info("lazy_transport_connected key=%s dial_ms=%.1f", t.key, dial_ms)
            self._check(t)
            step = CHUNK_BYTES * 10
            while isinstance(packet := await t.queue.get(), bytes):
                for off in range(0, len(packet), step):
                    self._check(t)
                    part = packet[off : off + step]
                    if not await self._adapter.push_live_audio(part):
                        raise ConnectionError("audio socket retired")
                    t.pending_bytes -= len(part)
                    t.drained.set()
            result = await self._finish(t, packet)
            _log.info(
                "lazy_transport_turn_done key=%s audio_bytes=%d dur_ms=%.1f",
                t.key,
                t.size,
                (loop.time() - started_at) * 1000.0,
            )
            return result
        except asyncio.CancelledError:
            _log.info("lazy_transport_pump_cancelled key=%s", t.key)
            if not t.preserve_socket:
                await self._retire_turn_socket(t, reason="cancelled")
            raise
        except Exception as exc:
            t.failure = exc
            name, code = type(exc).__name__, transport_status_code(exc)
            _log.warning(
                "lazy_transport_pump_failed key=%s exc_type=%s code=%s",
                t.key,
                name,
                code,
            )
            # A producer only enqueues audio. The last append can fail after
            # its caller has returned, with no later packet to observe it.
            # A commit has its own waiter and reports its own failure.
            if (
                self._on_upload_error is not None
                and self._turn is t
                and not t.committing
                and not self._closed
                and t.key[0] > self._cancelled
            ):
                with suppress(Exception):
                    self._on_upload_error(name, code)
            await self._retire_turn_socket(t, reason=type(exc).__name__)

    async def commit(
        self,
        epoch: int,
        utterance_id: int,
        *,
        audio_pcm: bytes | None = None,
        frame: ScaledFrame | None = None,
        user_text: str = "",
        on_delta: Callable[[str], Awaitable[None] | None] | None = None,
    ) -> TurnTelemetry:
        key = (epoch, utterance_id)
        async with self._lock:
            t = self._turn
            if t is not None and t.key != key and t.failure is not None:
                self._turn = None
                await self._finish_failed_turn(t)
                _log.warning(
                    "lazy_transport_cleared_failed_turn_on_commit prev_key=%s next_key=%s exc_type=%s",
                    t.key,
                    key,
                    type(t.failure).__name__,
                )
                t = None
            if t is None and user_text and not audio_pcm:
                t = self._begin(key, 0)
            if not t or t.key != key or t.committing:
                raise ValueError("inactive turn")
            t.committing = True
            t.queue.put_nowait(_Commit(audio_pcm, frame, user_text, on_delta))
        try:
            result = await t.task
            if t.failure:
                raise t.failure
            self._check(t)
            return result
        finally:
            if self._turn is t:
                self._turn = None
                if not self._closed and not t.failure and not t.task.cancelled():
                    self._arm_idle(t.key)

    async def _finish(self, t: _Turn, request: _Commit):
        self._check(t)
        audio_pcm = request.audio_pcm
        if audio_pcm is not None and len(audio_pcm) % 2:
            raise ValueError("invalid audio length")
        async for delta in self._adapter.stream_turn(
            context=self._context,
            frame=request.frame,
            user_text=request.user_text,
            audio_pcm=audio_pcm,
            required_prefix_bytes=t.size,
        ):
            self._check(t)
            if request.on_delta:
                pending = request.on_delta(delta)
                if pending is not None:
                    await pending
        self._check(t)
        return self._adapter.last_telemetry

    async def _expire(self, key):
        try:
            await asyncio.sleep(self._tail)
            if not self._closed and self._last == key and self._turn is None:
                self._warmup = None
                _log.info("lazy_transport_idle_disconnect key=%s tail_s=%.1f", key, self._tail)
                await self._adapter.disconnect_idle()
        finally:
            if self._idle is asyncio.current_task():
                self._idle = None

    def mark_cancelled(self, epoch: int, *, clear_audio: bool = False) -> None:
        """Publish cancellation on the owner loop before its authority or epoch changes."""
        self._cancelled = max(epoch, self._cancelled)
        t = self._turn
        if t and t.key[0] <= epoch:
            t.preserve_socket = clear_audio and not t.committing

    async def clear_uncommitted_audio(self, epoch: int):
        """Discard uncommitted pre-streamed audio on `epoch` while keeping the warm WS open."""
        self.mark_cancelled(epoch, clear_audio=True)
        t = None
        retire = False
        detached_ws = None
        async with self._lock:
            cand = self._turn
            if not cand or cand.key[0] > epoch:
                return
            t = cand
            self._turn = None
            if t.committing:
                current = getattr(self._adapter, "_ws", None)
                if self._turn_owns_socket(t, current):
                    if hasattr(self._adapter, "detach_socket"):
                        detached_ws = self._adapter.detach_socket(abort=True, preserve_goal=True)
                    else:
                        retire = True
                t.task.cancel("clear_audio")
            else:
                t.preserve_socket = True
                t.task.cancel("clear_audio")
                await asyncio.gather(t.task, return_exceptions=True)
                current = getattr(self._adapter, "_ws", None)
                if self._turn_owns_socket(t, current):
                    await self._adapter.clear_live_audio()
                    self._arm_idle(t.key)
                return
        if detached_ws is not None:
            await ws_close_bounded(detached_ws, timeout_s=WS_CLOSE_TIMEOUT_S)
        elif retire:
            await self._retire_turn_socket(t, reason="clear_audio")
        await asyncio.gather(t.task, return_exceptions=True)

    async def cancel(self, epoch: int, reason: str):
        self.mark_cancelled(epoch)
        t = None
        detached_ws = None
        need_retire = False
        async with self._lock:
            cand = self._turn
            if cand and cand.key[0] > epoch:
                return
            if self._warmup and self._warmup.epoch <= epoch:
                warmup, self._warmup = self._warmup, None
                warmup.task.cancel(reason)
                await asyncio.gather(warmup.task, return_exceptions=True)
                # We took ownership from _warmed, possibly after open already finished.
                if not cand and not self._closed and getattr(self._adapter, "_ws", None) is not None:
                    self._arm_idle(self._last)
            if not cand:
                return
            _log.info("lazy_transport_cancel epoch=%s key=%s reason=%s", epoch, cand.key, reason)
            self._turn = None
            t = cand
            current = getattr(self._adapter, "_ws", None)
            if self._turn_owns_socket(t, current):
                if hasattr(self._adapter, "detach_socket"):
                    detached_ws = self._adapter.detach_socket(abort=True, preserve_goal=True)
                else:
                    need_retire = True
            t.task.cancel(reason)
        # Close old socket and wait for pump teardown OUTSIDE self._lock so new epochs never block.
        if detached_ws is not None:
            await ws_close_bounded(detached_ws, timeout_s=WS_CLOSE_TIMEOUT_S)
        elif need_retire:
            await self._retire_turn_socket(t, reason=reason)
        await asyncio.gather(t.task, return_exceptions=True)

    async def close(self):
        self._closed = True
        epoch = max(self._last[0], self._warmup.epoch) if self._warmup else self._last[0]
        await self.cancel(epoch, "close")
        if self._idle:
            idle, self._idle = self._idle, None
            idle.cancel()
            await asyncio.gather(idle, return_exceptions=True)
        await self._adapter.close()
