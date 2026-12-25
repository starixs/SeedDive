"""20 ms ingress. Only open/audio events carry uploadable PCM."""

from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Literal

from ..audio.silero import SileroDetector
from ..live.base import resample_pcm16
from .audio import pcm_rms, pcm_zcr

GateState = Literal["closed", "open"]


@dataclass(frozen=True)
class GateEvent:
    kind: Literal["open", "audio", "close", "drop_stale", "overflow", "reset"]
    utterance_id: int
    pcm16: bytes
    sample_start: int
    sample_end: int
    speech_ts: float | None
    silent_ms: int
    reason: str = ""


class AudioGate:
    """client_ts + clock_offset_s must be in the injected clock's seconds.
    pending_bytes counts queued ingress excluding this packet, never dial backlog.
    """

    def __init__(
        self,
        detector: SileroDetector | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        clock_offset_s: float = 0,
        max_pending_bytes: int | None = None,
        max_utterance_ms: int | None = None,
    ):
        self.detector = detector if detector is not None else SileroDetector()
        self.clock = clock
        self.clock_offset_s = clock_offset_s
        self.max_pending_bytes = max_pending_bytes
        if max_utterance_ms is not None and max_utterance_ms < 100:
            raise ValueError("utterance limit must include the 100 ms onset")
        self.max_samples = None if max_utterance_ms is None else 16 * max_utterance_ms
        self.sample_pos = 0
        self.utterance_id = 0
        self._levels = deque(maxlen=38)
        self._pre = bytearray()
        self.reset()

    def reset(self):
        self._last_ts = self._last_now = None
        self._pending_bytes = 0
        self.noise_floor = 0.0
        self._levels.clear()
        self._close()

    def _close(self):
        self.state: GateState = "closed"
        self._pre.clear()
        self._hits = self._silent = 0
        self._escaped = False
        self._speech_ts = None
        self.detector.reset()

    def _event(self, kind, pcm=b"", reason="", *, end=None):
        end = self.sample_pos if end is None else end
        return GateEvent(
            kind,
            self.utterance_id,
            pcm,
            end - len(pcm) // 2,
            end,
            self._speech_ts,
            self._silent,
            reason,
        )

    def _voice(self, pcm: bytes) -> bool:
        level = pcm_rms(pcm)
        self._levels.append(level)
        neural = self.detector.available
        detected = self.detector.feed(pcm) >= 0.5 if neural else False
        if not detected and len(self._levels) == 38:
            mean = sum(self._levels) / 38
            if sum((x - mean) ** 2 for x in self._levels) <= 38 * (0.20 * mean) ** 2:
                self.noise_floor = mean
                self._escaped = self.state == "open" and not neural and mean >= 300
        if neural:
            return level >= 300 and detected
        return level >= max(300, self.noise_floor * 1.5) and 0.012 <= pcm_zcr(pcm) <= 0.38

    def feed_packet(
        self,
        pcm16: bytes,
        client_ts: float | None = None,
        *,
        pending_bytes: int = 0,
        target_silence_ms: int | None = None,
    ) -> list[GateEvent]:
        if len(pcm16) not in (640, 960) or pending_bytes < 0:
            raise ValueError("expected one 20 ms PCM16 packet and non-negative backlog")
        now = self.clock()
        ts = now if client_ts is None else client_ts + self.clock_offset_s
        if not math.isfinite(ts) or not math.isfinite(now):
            raise ValueError("invalid audio timestamp")
        self._pending_bytes = pending_bytes + len(pcm16)
        limit = self.max_pending_bytes if self.max_pending_bytes is not None else 25 * len(pcm16)
        if self._pending_bytes > limit or now > ts + 0.5:
            event = self._event("overflow" if self._pending_bytes > limit else "drop_stale", reason="ingress")
            self.reset()
            return [event]
        events = []
        if self._last_ts is not None and (
            ts < self._last_ts or ts > self._last_ts + 0.5 or now < self._last_now or now > self._last_now + 0.5
        ):
            events.append(self._event("reset", reason="clock"))
            self.reset()
        self._last_ts, self._last_now = ts, now
        pcm = resample_pcm16(pcm16, 24000, 16000) if len(pcm16) == 960 else pcm16
        self._pending_bytes = 0
        self.sample_pos += 320
        try:
            voice = self._voice(pcm)
        except RuntimeError:
            events.append(self._event("reset", reason="inference"))
            self.reset()
            return events
        if self.state == "closed":
            self._pre.extend(pcm)
            del self._pre[:-min(8000, 2 * (self.max_samples or 4000))]
            threshold = max(300, self.noise_floor * 1.5)
            self._hits = self._hits + 1 if voice and self._levels[-1] >= threshold else 0
            # The first 32 ms verdict covers the entire first 20 ms packet too.
            if (
                self._hits == 1 and self.detector.available and self.detector.backend != "firered"
                and len(self._pre) == 1280 and self._levels[-2] >= threshold
            ):
                self._hits += 1
            if self._hits >= 5:
                levels = list(self._levels)[-5:]
                if (
                    not self.detector.available
                    and max(levels) <= min(levels) * 2
                    and not (self.noise_floor and max(levels) > self.noise_floor * 2)
                ):
                    return events
                self.state = "open"
                self.utterance_id += 1
                self._speech_ts = ts - 0.08
                self._start = self.sample_pos - len(self._pre) // 2
                events.append(self._event("open", bytes(self._pre)))
                self._pre.clear()
                if self.sample_pos - self._start == self.max_samples:
                    events.append(self._event("close", reason="limit"))
                    self._close()
            return events
        self._silent = 0 if voice else self._silent + 20
        limit_end = self._start + self.max_samples if self.max_samples is not None else None
        end = min(self.sample_pos, limit_end) if limit_end is not None else self.sample_pos
        if end < self.sample_pos:
            pcm = pcm[: -2 * (self.sample_pos - end)]
        events.append(self._event("audio", pcm, end=end))
        hard = end == limit_end
        if hard or self._escaped or self._silent >= (650 if target_silence_ms is None else target_silence_ms):
            reason = "limit" if hard else "steady" if self._escaped else "silence"
            events.append(self._event("close", reason=reason, end=end))
            self._close()
        return events
