"""Single-owner, single-turn realtime uplink. All methods run on one event loop."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from freefall.redact import error_text, redact_provider_text
from freefall.skydive.adapters.base import TurnTelemetry
from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter
from freefall.skydive.audio import CHUNK_BYTES
from freefall.skydive.context import ContextManager
from freefall.skydive.vision import ScaledFrame

_log = logging.getLogger(__name__)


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
    queue: asyncio.Queue[bytes | _Commit] = field(default_factory=asyncio.Queue)
    size: int = 0
    pending_bytes: int = 0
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
    ):
        if not 15 <= hot_tail_s <= 30:
            raise ValueError("hot tail must be 15–30 seconds")
        if handshake_timeout_s <= 0:
            raise ValueError("handshake timeout must be positive")
        self._adapter = adapter
        self._context = context
        self._allowed = allowed
        self._tail = hot_tail_s
        self._handshake_timeout_s = float(handshake_timeout_s)
        self._max_pending_bytes = max_pending_bytes
        self._turn: _Turn | None = None
        self._warmup: _Warmup | None = None
        self._last = (-1, -1)
        self._cancelled = -1
        self._idle: asyncio.Task | None = None
        self._closed = False
        self._lock = asyncio.Lock()

    def _check(self, t: _Turn):
        if self._turn is not t or self._closed or t.key[0] <= self._cancelled:
            raise asyncio.CancelledError
        if not self._allowed(*t.key):
            raise PermissionError("audio scope expired")

    def _begin(self, key, start):
        if self._closed or key[0] <= self._cancelled or key <= self._last:
            raise ValueError("retired turn")
        if not self._allowed(*key):
            raise PermissionError("audio scope expired")
        if self._idle:
            self._idle.cancel()
            self._idle = None
        self._last = key
        self._turn = t = _Turn(
            key,
            start,
            asyncio.get_running_loop().time() + self._handshake_timeout_s,
            ws=getattr(self._adapter, "_ws", None),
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
        if self._idle:
            self._idle.cancel()
            self._idle = None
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
        # A local decision may leave the connection unused. Keep any refusal for
        # the requesting utterance, without replaying it on a later command.
        failed = not task.cancelled() and task.exception() is not None
        if not self._warmup or self._warmup.task is not task:
            return
        if not failed:
            self._warmup = None
        if self._turn is None and (failed or self._adapter._ws is not None):
            self._idle = asyncio.create_task(self._expire(self._last))

    async def _open(self, deadline):
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("handshake expired")
        async with asyncio.timeout_at(deadline):
            await self._adapter.open(self._context.system_prompt)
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

    async def send(self, epoch: int, utterance_id: int, sample_start: int, pcm16: bytes):
        if not pcm16 or len(pcm16) % 2 or sample_start < 0:
            raise ValueError("invalid PCM interval")
        key = (epoch, utterance_id)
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
            t = t or self._begin(key, sample_start)
            if key != t.key or t.committing:
                raise ValueError("inactive turn")
            self._check(t)
            if sample_start != t.end:
                raise ValueError("non-contiguous utterance")
            if self._max_pending_bytes is not None and t.pending_bytes + len(pcm16) > self._max_pending_bytes:
                raise BufferError("audio send backlog exceeded")
            t.pending_bytes += len(pcm16)
            t.size += len(pcm16)
            t.end += len(pcm16) // 2
            t.queue.put_nowait(pcm16)

    async def _retire_turn_socket(self, t: _Turn):
        current = getattr(self._adapter, "_ws", None)
        if current is None or (t.ws is not None and current is not t.ws):
            return
        await self._adapter.retire_socket(abort=True)

    async def _pump(self, t):
        try:
            self._check(t)
            warmup, self._warmup = self._warmup, None
            if warmup and (not warmup.task.done() or warmup.utterance_id == t.key[1]):
                await warmup.task
                self._check(t)
            # A superseded warmup may never dial. open() checks readiness under
            # the session lock and also waits for an idle prompt refresh.
            await self._open(t.deadline)
            t.ws = getattr(self._adapter, "_ws", None)
            self._check(t)
            step = CHUNK_BYTES * 10
            while isinstance(packet := await t.queue.get(), bytes):
                for off in range(0, len(packet), step):
                    self._check(t)
                    part = packet[off : off + step]
                    if not await self._adapter.push_live_audio(part):
                        raise ConnectionError("audio socket retired")
                    t.pending_bytes -= len(part)
            return await self._finish(t, packet)
        except asyncio.CancelledError:
            _log.info("lazy_transport_pump_cancelled key=%s", t.key)
            if not t.preserve_socket:
                await self._retire_turn_socket(t)
            raise
        except Exception as exc:
            t.failure = exc
            _log.warning(
                "lazy_transport_pump_failed key=%s exc_type=%s err=%s",
                t.key,
                type(exc).__name__,
                redact_provider_text(error_text(exc, limit=256))[:200],
            )
            await self._retire_turn_socket(t)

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
                if not t.failure and not t.task.cancelled():
                    self._idle = asyncio.create_task(self._expire(t.key))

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
        await asyncio.sleep(self._tail)
        if self._last == key and self._turn is None:
            self._warmup = None
            await self._adapter.disconnect_idle()

    def mark_cancelled(self, epoch: int, *, clear_audio: bool = False) -> None:
        """Publish cancellation on the owner loop before its authority or epoch changes."""
        self._cancelled = max(epoch, self._cancelled)
        t = self._turn
        if t and t.key[0] <= epoch:
            t.preserve_socket = clear_audio and not t.committing

    async def clear_uncommitted_audio(self, epoch: int):
        """Discard uncommitted pre-streamed audio on `epoch` while keeping the warm WS open."""
        self.mark_cancelled(epoch, clear_audio=True)
        async with self._lock:
            t = self._turn
            if not t or t.key[0] > epoch:
                return
            if t.committing:
                self._turn = None
                t.task.cancel("clear_audio")
                await self._retire_turn_socket(t)
                await asyncio.gather(t.task, return_exceptions=True)
                return
            self._turn = None
            t.task.cancel("clear_audio")
            await asyncio.gather(t.task, return_exceptions=True)
            if t.ws is not None and self._adapter._ws is t.ws:
                await self._adapter.clear_live_audio()
                self._idle = asyncio.create_task(self._expire(t.key))

    async def cancel(self, epoch: int, reason: str):
        self.mark_cancelled(epoch)
        async with self._lock:
            t = self._turn
            if t and t.key[0] > epoch:
                return
            if self._warmup and self._warmup.epoch <= epoch:
                warmup, self._warmup = self._warmup, None
                warmup.task.cancel(reason)
                await asyncio.gather(warmup.task, return_exceptions=True)
                # We took ownership from _warmed, possibly after open already finished.
                if not t and not self._closed and self._adapter._ws is not None:
                    self._idle = asyncio.create_task(self._expire(self._last))
            if not t:
                return
            _log.info("lazy_transport_cancel epoch=%s key=%s reason=%s", epoch, t.key, reason)
            self._turn = None
            t.task.cancel(reason)
            await self._retire_turn_socket(t)
            await asyncio.gather(t.task, return_exceptions=True)

    async def close(self):
        self._closed = True
        epoch = max(self._last[0], self._warmup.epoch) if self._warmup else self._last[0]
        await self.cancel(epoch, "close")
        if self._idle:
            self._idle.cancel()
            await asyncio.gather(self._idle, return_exceptions=True)
        await self._adapter.close()
