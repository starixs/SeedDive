"""Single-owner, single-turn realtime uplink. All methods run on one event loop."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from .adapters.base import TurnTelemetry
from .adapters.qwen_realtime import QwenRealtimeAdapter
from .context import ContextManager
from .vision import ScaledFrame


@dataclass
class _Commit:
    audio_pcm: bytes | None
    frame: ScaledFrame | None
    user_text: str
    on_delta: Callable[[str], Awaitable[None] | None] | None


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
        max_pending_bytes: int | None = None,
        allowed: Callable[[int, int], bool] = lambda epoch, utterance_id: True,
    ):
        if not 15 <= hot_tail_s <= 30:
            raise ValueError("hot tail must be 15–30 seconds")
        self._adapter = adapter
        self._context = context
        self._allowed = allowed
        self._tail = hot_tail_s
        self._max_pending_bytes = max_pending_bytes
        self._turn: _Turn | None = None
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
            key, start, asyncio.get_running_loop().time() + 1.5, ws=getattr(self._adapter, "_ws", None)
        )
        t.task = asyncio.create_task(self._pump(t))
        return t

    async def send(self, epoch: int, utterance_id: int, sample_start: int, pcm16: bytes):
        if not pcm16 or len(pcm16) % 2 or sample_start < 0:
            raise ValueError("invalid PCM interval")
        key = (epoch, utterance_id)
        async with self._lock:
            t = self._turn or self._begin(key, sample_start)
            if key != t.key or t.committing:
                raise ValueError("inactive turn")
            if t.failure:
                self._turn = None
                raise t.failure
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
            if asyncio.get_running_loop().time() >= t.deadline:
                raise TimeoutError("handshake expired")
            async with asyncio.timeout_at(t.deadline):
                await self._adapter.open(self._context.system_prompt)
            t.ws = getattr(self._adapter, "_ws", None)
            if asyncio.get_running_loop().time() >= t.deadline:
                raise TimeoutError("handshake expired")
            self._check(t)
            while isinstance(packet := await t.queue.get(), bytes):
                self._check(t)
                if not await self._adapter.push_live_audio(packet):
                    raise ConnectionError("audio socket retired")
                t.pending_bytes -= len(packet)
            return await self._finish(t, packet)
        except asyncio.CancelledError:
            await self._retire_turn_socket(t)
            raise
        except Exception as exc:
            t.failure = exc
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
            await self._adapter.disconnect_idle()

    async def cancel(self, epoch: int, reason: str):
        async with self._lock:
            self._cancelled = max(epoch, self._cancelled)
            t = self._turn
            if not t or t.key[0] > epoch:
                return
            self._turn = None
            t.task.cancel(reason)
            await self._retire_turn_socket(t)
            await asyncio.gather(t.task, return_exceptions=True)

    async def close(self):
        self._closed = True
        await self.cancel(self._last[0], "close")
        if self._idle:
            self._idle.cancel()
            await asyncio.gather(self._idle, return_exceptions=True)
        await self._adapter.close()
