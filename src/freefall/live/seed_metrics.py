"""Client observations in monotonic seconds. Deltas are packets, not model tokens.

Feed successful sends and accepted receives in order on the session loop.
Only the transport can reject late events by response ID. Neither model TTFT
nor inter-token time can be inferred from these network observations.
"""

import math
import time
from collections import deque
from collections.abc import Callable
from sys import float_info

_SEND = {"input_audio_buffer.append": "audio_send", "input_image_buffer.append": "frame_send"}
_OUTPUT = {
    "response.output_text.delta": "text",
    "response.output_audio.delta": "audio",
    "response.function_call_arguments.done": "fc",
}
_ASR = "conversation.item.input_audio_transcription."
_EVENTS = {
    *_SEND,
    *_OUTPUT,
    _ASR + "started",
    _ASR + "completed",
    _ASR + "failed",
    "response.created",
    "response.canceled",
    "response.done",
    "conversation.item.create",
    "session.closed",
    "error",
}
_EXTERNAL = (
    "wake_to_ready",
    "wake_to_asr",
    "asr_to_playback",
    "asr_to_task",
    "task_to_feedback",
    "capture_to_send",
    "encode",
    "tool",
    "takeover_to_flush",
    "action_ack",
)
_TIMINGS = (
    *_EXTERNAL,
    "audio_send_interval",
    "frame_send_interval",
    "text_interval",
    "audio_interval",
    "asr_to_created",
    "created_to_first_text",
    "created_to_first_audio",
    "created_to_first_fc",
    "fc_to_tool_send",
)


class SeedMetrics:
    """One instance per stream. Counts are cumulative, percentiles cover the last 100 samples."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._events = dict.fromkeys(sorted(_EVENTS), 0)
        self._counts = dict.fromkeys(("stale", "takeover", "repeated", "blocked"), 0)
        self._times: dict[str, deque[float]] = {key: deque(maxlen=100) for key in _TIMINGS}
        self._sent: dict[str, float] = {}
        self._asr: float | None = None
        self._created: float | None = None
        self._last: dict[str, float] = {}
        self._pending_batches = 0
        self._fc: float | None = None

    def count(self, name: str) -> None:
        if name in self._counts:
            self._counts[name] += 1

    def interrupt(self) -> None:
        self._created = self._asr = self._fc = None
        self._last.clear()
        self._pending_batches = 0

    def sample(self, name: str, seconds: float) -> None:
        if name in _EXTERNAL and type(seconds) in (int, float) and 0 <= seconds <= float_info.max:
            self._times[name].append(float(seconds))

    def observe(self, kind: str) -> None:
        if kind not in self._events:
            return
        self._events[kind] += 1
        now = self._clock()
        if kind in _SEND:
            channel = _SEND[kind]
            if channel in self._sent:
                self._times[channel + "_interval"].append(now - self._sent[channel])
            self._sent[channel] = now
        elif kind == _ASR + "completed":
            self._asr = now
        elif kind in (_ASR + "started", _ASR + "failed"):
            self._asr = None
        elif kind == "response.created":
            if self._asr is not None:
                self._times["asr_to_created"].append(now - self._asr)
                self._asr = None
            self._created = now
            self._last.clear()
        elif kind in _OUTPUT and self._created is not None:
            channel = _OUTPUT[kind]
            if channel not in self._last:
                self._times["created_to_first_" + channel].append(now - self._created)
            elif channel != "fc":
                self._times[channel + "_interval"].append(now - self._last[channel])
            self._last[channel] = now
            if channel == "fc":
                self._pending_batches += 1
                self._fc = now if self._pending_batches == 1 else None
        elif kind == "conversation.item.create" and self._pending_batches:
            if self._fc is not None:
                self._times["fc_to_tool_send"].append(now - self._fc)
            self._fc = None
            self._pending_batches -= 1
        elif kind in ("response.done", "response.canceled", "error", "session.closed"):
            self._created = None
            self._last.clear()
            if kind != "response.done":
                self.interrupt()

    def snapshot(self) -> dict:
        """Missing timings are omitted. p50 is the median, p95 uses nearest rank."""
        seconds = {}
        for name, samples in self._times.items():
            if samples:
                values = sorted(samples)
                n = len(values)
                low, high = values[(n - 1) // 2], values[n // 2]
                seconds[name] = {"n": n, "p50": low + (high - low) / 2, "p95": values[math.ceil(n * 0.95) - 1]}
        return {"events": self._events.copy(), "counts": self._counts.copy(), "client_seconds": seconds}
