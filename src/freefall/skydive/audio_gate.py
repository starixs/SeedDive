"""20 ms ingress. Only open/audio events carry uploadable PCM."""

from __future__ import annotations

import logging
import math
import time
from collections import Counter, deque
from statistics import median
from dataclasses import dataclass
from typing import Callable, Literal

from freefall.audio.mic_calibration import GateProfile, db, percentile, _COUNTERS
from freefall.audio.silero import SileroDetector
from freefall.live.base import resample_pcm16
from freefall.skydive.audio import pcm_rms, pcm_zcr

_log = logging.getLogger(__name__)
DEFAULT_PRODUCTION_MAX_UTTERANCE_MS = 600_000  # 10 min (~19.2 MiB @ 16kHz PCM16) OOM safety cap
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
    # Consecutive voiced packets which established onset, excluding silent pre-roll.
    onset_packets: int = 0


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
        profile: GateProfile | None = None,
        max_pending_bytes: int | None = None,
        max_utterance_ms: int | None = None,
        allow_fallback: bool = True,
    ):
        self.detector = detector if detector is not None else SileroDetector(require_firered=not allow_fallback)
        self.allow_fallback = allow_fallback
        if not self.allow_fallback and (
            not self.detector.available or self.detector.backend not in ("firered", "injected")
        ):
            raise RuntimeError(
                f"FireRedVAD required (fallback forbidden): {self.detector.reason or self.detector.backend}"
            )
        self.clock = clock
        self.clock_offset_s = clock_offset_s
        self.max_pending_bytes = max_pending_bytes
        if max_utterance_ms is not None and max_utterance_ms < 100:
            raise ValueError("utterance limit must include the 100 ms onset")
        self.max_samples = None if max_utterance_ms is None else 16 * max_utterance_ms
        self.sample_pos = 0
        self.utterance_id = 0
        self.profile = profile or GateProfile()
        self._stats = Counter()
        self._ambient = deque(maxlen=3000)
        self._room = deque(maxlen=50)
        self._voiced = []
        self._opening_floor = 0.0
        self._levels = deque(maxlen=38)
        self._pre = bytearray()
        self.state: GateState = "closed"
        self.shadow_open = False
        self.reset()

    def reset(self):
        self._warming = False
        self._last_ts = self._last_now = None
        self._pending_bytes = 0
        self.noise_floor = self.profile.initial_noise_floor
        self._room.clear()
        self.shadow_noise_floor = 0.0
        self._close_shadow()
        self._levels.clear()
        self._close()

    def _close_shadow(self):
        if self.shadow_open and not self._shadow_overlapped:
            self._stats["shadow_only_opens"] += 1
        self._shadow_overlapped = False
        self.shadow_open = False
        self.shadow_hits = self._shadow_silent = self._shadow_age = 0

    def close_intervals(self):
        """Settle both gates before the final window loses its room baseline."""
        self.close_utterance()
        self._close_shadow()

    def close_utterance(self):
        if self.state == "open":
            self._close()
            # Silero needs 512 samples. Its first 320 after reset carry no
            # verdict about the preceding speech still in the steady window.
            self._warming = self.detector.available and self.detector.backend != "firered"

    def _close(self):
        if self.state == "open" and not self._actual_overlapped:
            self._stats["calibrated_only_opens"] += 1
        self._actual_overlapped = False
        self.state = "closed"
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
            self._hits if kind == "open" else 0,
        )

    def drain_window_metrics(self):
        result = {k: self._stats[k] for k in _COUNTERS}
        ambient = percentile(self._ambient, 0.5) if self._ambient else self.noise_floor
        result.update(
            duration_s=result["frames_total"] * 0.02,
            ambient_rms_p50=ambient,
            ambient_rms_p95=percentile(self._ambient, 0.95) if self._ambient else self.noise_floor,
            ambient_dbfs_p50=db(ambient),
            noise_floor_end=self.noise_floor,
        )
        self._ambient.clear()
        self._stats.clear()
        return result

    def last_utterance_metrics(self):
        level = median(self._voiced) if self._voiced else 0.0
        return dict(
            speech_rms_p50=level, noise_floor_at_open=self._opening_floor, snr_db_live=db(level, self._opening_floor)
        )

    def _track(self, level):
        self._room.append(level)
        target = median(self._room)
        if not self.noise_floor:
            if len(self._room) >= 10:
                self.noise_floor = target
        else:
            self.noise_floor += (target - self.noise_floor) * (0.08 if target > self.noise_floor else 0.04)

    def _onset(self, hits, eligible, threshold, age, floor):
        if not eligible:
            return 0, False
        hits += 1
        if (
            hits == 1
            and self.detector.available
            and self.detector.backend != "firered"
            and age == 2
            and self._levels[-2] >= threshold
        ):
            hits += 1
        if hits < 5:
            return hits, False
        if not self.detector.available:
            levels = list(self._levels)[-5:]
            if max(levels) <= min(levels) * 2 and not (floor and max(levels) > floor * 2):
                return hits, False
        return hits, True

    def _voice(self, pcm, silence):
        level = pcm_rms(pcm)
        self._levels.append(level)
        neural = self.detector.available
        if not neural and not self.allow_fallback:
            raise RuntimeError(f"FireRedVAD unavailable (fallback forbidden): {self.detector.reason}")
        prob = self.detector.feed(pcm) if neural else float(0.012 <= pcm_zcr(pcm) <= 0.38)
        p = self.profile
        detected = prob >= p.vad_threshold
        mean = 0.0
        steady = False
        warming, self._warming = self._warming, False
        if not warming and len(self._levels) == 38 and (not neural or prob < max(0.5, p.vad_threshold)):
            mean = sum(self._levels) / 38
            steady = sum((x - mean) ** 2 for x in self._levels) <= 38 * (0.20 * mean) ** 2
            if steady:
                if not neural or not detected:
                    if not p.adaptive_floor:
                        self.noise_floor = mean
                    self._escaped = self.state == "open" and not neural and mean >= 300
                if not neural or prob < 0.5:
                    self.shadow_noise_floor = mean
        if not neural and level < min(p.hold_min_rms if self.state == "open" else p.min_rms, 300):
            detected = False
        self._stats["frames_total"] += 1
        self._stats["frames_vad_pos"] += int(detected)
        # Steady fan noise can pass the fallback zero-crossing test indefinitely.
        if self.state == "closed" and p.adaptive_floor and not neural and steady:
            self.noise_floor = mean
            self._ambient.append(level)
            self._room.append(level)
        elif self.state == "closed" and not detected and not warming:
            self._ambient.append(level)
            if p.adaptive_floor:
                self._track(level)

        # Replay the original onset and hangover on the same model verdict.
        threshold = max(300, self.shadow_noise_floor * 1.5)
        shadow_voice = prob >= 0.5 and level >= (300 if neural else threshold)
        if self.shadow_open:
            self._shadow_silent = 0 if shadow_voice else self._shadow_silent + 20
            if self._shadow_silent >= silence or (steady and not neural and mean >= 300):
                self._close_shadow()
        else:
            self._shadow_age += 1
            self.shadow_hits, self.shadow_open = self._onset(
                self.shadow_hits,
                shadow_voice and level >= threshold,
                threshold,
                self._shadow_age,
                self.shadow_noise_floor,
            )
            if self.shadow_open:
                self._stats["shadow_default_opens"] += 1
                if self.state == "open":
                    self._actual_overlapped = self._shadow_overlapped = True
        if self.state == "closed":
            self._stats["frames_blocked_by_rms"] += int(
                detected and level < max(p.min_rms, self.noise_floor * p.noise_margin)
            )
            return detected
        voice = detected and level >= p.hold_min_rms
        if not neural:
            voice = voice and level >= self.noise_floor * p.noise_margin
        if voice:
            self._voiced.append(level)
        return voice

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
            kind = "overflow" if self._pending_bytes > limit else "drop_stale"
            _log.warning(
                "audio_gate_drop kind=%s pending_bytes=%d limit=%d age_ms=%.1f",
                kind,
                self._pending_bytes,
                limit,
                (now - ts) * 1000.0,
            )
            event = self._event(kind, reason="ingress")
            self.reset()
            return [event]
        events = []
        if self._last_ts is not None and (
            ts < self._last_ts or ts > self._last_ts + 0.5 or now < self._last_now or now > self._last_now + 0.5
        ):
            _log.warning("audio_gate_reset reason=clock")
            events.append(self._event("reset", reason="clock"))
            self.reset()
        self._last_ts, self._last_now = ts, now
        pcm = resample_pcm16(pcm16, 24000, 16000) if len(pcm16) == 960 else pcm16
        self._pending_bytes = 0
        self.sample_pos += 320
        try:
            voice = self._voice(pcm, 650 if target_silence_ms is None else target_silence_ms)
        except RuntimeError:
            if not self.allow_fallback:
                self.reset()
                raise
            _log.warning("audio_gate_reset reason=inference")
            events.append(self._event("reset", reason="inference"))
            self.reset()
            return events
        if self.state == "closed":
            self._pre.extend(pcm)
            del self._pre[: -min(8000, 2 * (self.max_samples or 4000))]
            threshold = max(self.profile.min_rms, self.noise_floor * self.profile.noise_margin)
            previous = self._hits
            self._hits, opened = self._onset(
                self._hits, voice and self._levels[-1] >= threshold, threshold, len(self._pre) // 640, self.noise_floor
            )
            if previous and not self._hits:
                self._stats["false_bursts_suppressed"] += 1
            if opened:
                self._stats["opens"] += 1
                if self.shadow_open:
                    self._actual_overlapped = self._shadow_overlapped = True
                self._opening_floor = self.noise_floor
                self._voiced = list(self._levels)[-5:]
                self.state = "open"
                self.utterance_id += 1
                self._speech_ts = ts - 0.08
                self._start = self.sample_pos - len(self._pre) // 2
                _log.info(
                    "audio_gate_open utterance_id=%d floor=%.1f backend=%s",
                    self.utterance_id,
                    self._opening_floor,
                    self.detector.backend,
                )
                events.append(self._event("open", bytes(self._pre)))
                self._pre.clear()
                if self.sample_pos - self._start == self.max_samples:
                    _log.info(
                        "audio_gate_close utterance_id=%d reason=limit samples=%d silent_ms=%d",
                        self.utterance_id,
                        self.sample_pos - self._start,
                        self._silent,
                    )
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
            if self._escaped:
                self._stats["steady_escapes"] += 1
            reason = "limit" if hard else "steady" if self._escaped else "silence"
            _log.info(
                "audio_gate_close utterance_id=%d reason=%s samples=%d silent_ms=%d",
                self.utterance_id,
                reason,
                end - self._start,
                self._silent,
            )
            events.append(self._event("close", reason=reason, end=end))
            self._close()
        return events
