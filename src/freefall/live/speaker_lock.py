"""Per-session verification gate. Only the candidate utterance belongs to this lock."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, replace
from typing import Literal

from freefall.audio.speaker_embedding import (
    MODEL_SHA256,
    RATE,
    SpeakerEncoder,
    cosine_similarity,
    default_threshold,
)
from freefall.audio.speaker_profile import SpeakerProfileRecord
from freefall.audio.utterance import is_stop
from freefall.skydive.eou import is_abort_phrase

_log = logging.getLogger(__name__)

UploadPolicy = Literal["strict_zero_upload", "speculative_lock"]
Status = Literal["idle", "collecting", "verifying", "verified", "rejected", "fast_stop", "disabled"]
Decision = Literal["pending", "verified", "cancel_to_closed", "fast_stop", "disabled"]
_MAX_VERIFY_BYTES = 8 * RATE * 2  # Keep up to 8s post-onset speech so 4–6s borderline utterances verify intact.
_MAX_PREROLL_BYTES = round(0.16 * RATE) * 2  # Keep soft onsets without counting them as voiced.
_MAX_INTERWORD_SILENCE_BYTES = round(0.4 * RATE) * 2  # Preserve natural micro-pauses, exclude trailing EOU silence.


@dataclass(frozen=True)
class SpeakerLockState:
    session_id: str
    epoch: int
    utterance_id: str
    profile_version: int
    verified: bool = False
    status: Status = "idle"
    similarity: float | None = None
    reason: str = ""


class SpeakerExecutionLock:
    """Use on one event loop. Replace the lock when the store changes profiles."""

    def __init__(
        self,
        session_id: str,
        profile: SpeakerProfileRecord | None,
        *,
        encoder: SpeakerEncoder | None = None,
        verify_window_s: float = 1.0,
        min_final_voiced_s: float = 0.30,
        threshold: float | None = None,
        defer_floor: float | None = None,
        upload_policy: UploadPolicy = "strict_zero_upload",
    ):
        eff_threshold = default_threshold() if threshold is None else float(threshold)
        eff_defer_floor = min(0.28, eff_threshold) if defer_floor is None else float(defer_floor)
        if not 0.85 <= verify_window_s <= 1 or not 0 < eff_threshold <= 1:
            raise ValueError("Invalid speaker verification settings")
        if not 0.25 <= min_final_voiced_s <= verify_window_s or not 0 <= eff_defer_floor <= eff_threshold:
            raise ValueError("Invalid speaker verification settings")
        if upload_policy not in ("strict_zero_upload", "speculative_lock"):
            raise ValueError("Unknown upload policy")
        if profile is not None and (profile.model_sha256 != MODEL_SHA256 or not profile.valid()):
            raise ValueError("Invalid speaker profile")
        self._profile = profile
        self._profile_stamp = self._vector_stamp() if profile else None
        self._encoder = encoder or SpeakerEncoder()
        self._window = round(verify_window_s * RATE) * 2
        self._min_final_s = float(min_final_voiced_s)
        self._min_final_bytes = round(min_final_voiced_s * RATE) * 2
        self._threshold = eff_threshold
        self._defer_floor = eff_defer_floor
        # Never lower a configured threshold past 0.38, or discount an already lower override.
        self._short_threshold = min(eff_threshold, max(0.38, eff_defer_floor, eff_threshold - 0.05))
        self._policy = upload_policy
        self._serial = asyncio.Lock()
        self._speech = bytearray()
        self._unvoiced = bytearray()
        self._voiced_bytes = 0
        self._mid_checked = False
        self._inflight_done: asyncio.Event | None = None
        self._pending = bytearray()
        self._state = SpeakerLockState(
            session_id,
            -1,
            "",
            profile.version if profile else 0,
            status="idle" if profile and profile.enabled else "disabled",
        )

    @property
    def state(self):
        return self._state

    def _clear(self):
        self._speech.clear()
        self._unvoiced.clear()
        self._voiced_bytes = 0
        self._mid_checked = False
        if self._inflight_done is not None:
            self._inflight_done.set()
            self._inflight_done = None
        self._pending.clear()

    def begin_utterance(self, epoch: int, utterance_id: str):
        if epoch < self.state.epoch:
            return
        self._clear()
        self._state = SpeakerLockState(
            self.state.session_id,
            epoch,
            utterance_id,
            self.state.profile_version,
            status="disabled" if self.state.status == "disabled" else "collecting",
        )

    def _matches(self, epoch, utterance_id):
        return self.state.epoch == epoch and self.state.utterance_id == utterance_id

    def _vector_stamp(self):
        # Record fields are frozen, but the store zeroes the array in place on revocation.
        # Keep no second copy of the template, including in permits copied at endpointing.
        vector = self._profile.vector
        return vector.shape, vector.dtype, hash(vector.tobytes())

    def _valid(self):
        return self._profile is None or self._vector_stamp() == self._profile_stamp

    def can_dispatch_action(self, epoch, utterance_id) -> bool:
        return self._valid() and (
            self.state.status == "disabled" or (self._matches(epoch, utterance_id) and self.state.verified)
        )

    def can_upload(self, epoch, utterance_id) -> bool:
        return self.can_dispatch_action(epoch, utterance_id) or (
            self._policy == "speculative_lock"
            and self._matches(epoch, utterance_id)
            and self.state.status in ("collecting", "verifying")
            and self._valid()
        )

    def take_buffered_audio(self, epoch, utterance_id) -> bytes:
        if not self.can_dispatch_action(epoch, utterance_id):
            return b""
        data = bytes(self._pending)
        self._pending.clear()
        return data

    def _reject(self, reason, score=None) -> Decision:
        voiced_bytes = self._voiced_bytes
        self._clear()
        self._state = replace(self.state, verified=False, status="rejected", reason=reason, similarity=score)
        _log.info(
            "speaker_lock_rejected session_id=%s epoch=%d utterance_id=%s reason=%s similarity=%s voiced_bytes=%d",
            self._state.session_id,
            self._state.epoch,
            self._state.utterance_id,
            reason,
            f"{score:.3f}" if score is not None else "none",
            voiced_bytes,
        )
        return "cancel_to_closed"

    def too_short(self, epoch, utterance_id) -> bool:
        return (
            self._matches(epoch, utterance_id)
            and self.state.status == "collecting"
            and self._voiced_bytes < self._min_final_bytes
        )

    def can_fast_stop(self, epoch, utterance_id, *, duration_s: float) -> bool:
        return (
            self._matches(epoch, utterance_id)
            and self.state.status in ("collecting", "verifying")
            and 0 < duration_s < 0.8
        )

    def check_fast_stop(self, epoch, utterance_id, transcript: str, *, duration_s: float) -> Decision:
        if self.state.status == "disabled":
            return "disabled"
        if not self._matches(epoch, utterance_id):
            return "cancel_to_closed"
        if self.can_fast_stop(epoch, utterance_id, duration_s=duration_s) and (
            is_stop(transcript) or is_abort_phrase(transcript)
        ):
            self._clear()
            self._state = replace(self.state, status="fast_stop", reason="local_stop")
            return "fast_stop"
        return "pending"

    def _start_verify(self, *, final: bool, minimum_s: float):
        # Publish the ticket before scheduling extraction so even a queued final frame joins it.
        self._state = ticket = replace(self.state, status="verifying")
        self._inflight_done = done = asyncio.Event()
        return self._run_verify(
            ticket,
            done,
            bytes(self._speech),
            voiced_bytes=self._voiced_bytes,
            final=final,
            minimum_s=minimum_s,
        )

    async def _run_verify(
        self, ticket, done, audio: bytes, *, voiced_bytes: int, final: bool, minimum_s: float
    ) -> Decision:
        t0 = time.perf_counter()

        # The worker owns the serial lock until native inference actually ends.
        async def extract():
            async with self._serial:
                if self.state is not ticket:
                    return None
                try:
                    if isinstance(self._encoder, SpeakerEncoder):
                        return await asyncio.to_thread(
                            self._encoder.extract_16k,
                            audio,
                            minimum_s=minimum_s,
                            allow_untrimmed_short=final,
                        )
                    return await asyncio.to_thread(self._encoder.extract_16k, audio, minimum_s=minimum_s)
                except Exception:
                    if self.state is ticket:
                        raise
                    return None

        try:
            try:
                vector = await asyncio.shield(extract())
            except asyncio.CancelledError:
                if self.state is ticket:
                    self._reject("cancelled")
                raise
            except Exception as exc:
                _log.warning(
                    "speaker_lock_model_error session_id=%s epoch=%d utterance_id=%s exc_type=%s dur_ms=%.1f",
                    ticket.session_id,
                    ticket.epoch,
                    ticket.utterance_id,
                    type(exc).__name__,
                    (time.perf_counter() - t0) * 1000.0,
                )
                return self._reject("model_error") if self.state is ticket else "cancel_to_closed"
            dur_ms = (time.perf_counter() - t0) * 1000.0
            if self.state is not ticket:
                return "cancel_to_closed"
            if not self._valid():
                return self._reject("profile_revoked")
            if vector is None:
                if not final:
                    # Quiet/hesitant onset: defer once to full-utterance check at EOU close.
                    self._state = replace(ticket, status="collecting", reason="borderline_deferred")
                    _log.info(
                        "speaker_lock_deferred session_id=%s epoch=%d utterance_id=%s reason=no_vector dur_ms=%.1f",
                        ticket.session_id,
                        ticket.epoch,
                        ticket.utterance_id,
                        dur_ms,
                    )
                    return "pending"
                return self._reject("insufficient_speech")
            try:
                score = cosine_similarity(self._profile.vector, vector)
            except ValueError:
                return self._reject("invalid_embedding")
            short_final = final and voiced_bytes < RATE * 2
            if score >= (self._short_threshold if short_final else self._threshold):
                self._speech.clear()
                self._unvoiced.clear()
                self._state = replace(ticket, status="verified", verified=True, similarity=score, reason="")
                _log.info(
                    "speaker_lock_verified session_id=%s epoch=%d utterance_id=%s final=%s similarity=%.3f dur_ms=%.1f",
                    ticket.session_id,
                    ticket.epoch,
                    ticket.utterance_id,
                    final,
                    score,
                    dur_ms,
                )
                return "verified"
            if not final and score >= self._defer_floor:
                # Borderline 1s score: hold upload (zero bytes sent in strict mode) and
                # re-verify once on the full natural utterance when the user finishes speaking.
                self._state = replace(ticket, status="collecting", similarity=score, reason="borderline_deferred")
                _log.info(
                    "speaker_lock_deferred session_id=%s epoch=%d utterance_id=%s similarity=%.3f dur_ms=%.1f",
                    ticket.session_id,
                    ticket.epoch,
                    ticket.utterance_id,
                    score,
                    dur_ms,
                )
                return "pending"
            return self._reject("mismatch", score)
        finally:
            done.set()
            if self._inflight_done is done:
                self._inflight_done = None

    async def feed_16k(
        self, epoch, utterance_id, pcm16: bytes, *, voiced: bool, final=False, background=False
    ) -> Decision | asyncio.Task[Decision]:
        """Feed each frame in order. In background mode only the first extraction returns a task.
        Final verification joins it. Drain take_buffered_audio once before forwarding live frames.
        """
        if self.state.status == "disabled" and self._valid():
            return "disabled"
        if not self._matches(epoch, utterance_id):
            return "cancel_to_closed"
        if not self._valid():
            return self._reject("profile_revoked")
        if self.state.status == "verified":
            return "verified"
        if self.state.status not in ("collecting", "verifying"):
            return "cancel_to_closed"
        if len(pcm16) % 2:
            return self._reject("invalid_pcm")
        if self._policy == "strict_zero_upload":
            if len(self._pending) + len(pcm16) > 2 * RATE * 35:
                return self._reject("buffer_limit")
            self._pending.extend(pcm16)
        if pcm16:
            if voiced:
                if self._unvoiced:
                    self._speech.extend(self._unvoiced)
                    self._unvoiced.clear()
                self._voiced_bytes += len(pcm16)
                self._speech.extend(pcm16)
                if len(self._speech) > _MAX_VERIFY_BYTES:
                    del self._speech[: len(self._speech) - _MAX_VERIFY_BYTES]
            else:
                limit = _MAX_INTERWORD_SILENCE_BYTES if self._voiced_bytes else _MAX_PREROLL_BYTES
                self._unvoiced.extend(pcm16)
                del self._unvoiced[:-limit]

        while self.state.status == "verifying":
            if not final:
                return "pending"
            # Wait for the in-flight extraction instead of rejecting on a race.
            done = self._inflight_done
            if done is None or done.is_set():
                break
            await done.wait()
            if not self._matches(epoch, utterance_id):
                return "cancel_to_closed"
            if self.state.status == "verified":
                return "verified"
        if self.state.status != "collecting":
            return "cancel_to_closed"

        if not final:
            if self._mid_checked or self._voiced_bytes < self._window:
                return "pending"
            self._mid_checked = True
            min_s = min(0.85, self._window / (RATE * 2))
            verification = self._start_verify(final=False, minimum_s=min_s)
            if background:
                return asyncio.create_task(verification)
            return await verification

        if self.too_short(epoch, utterance_id):
            return self._reject("too_short")
        min_s = min(0.28, self._min_final_s)
        return await self._start_verify(final=True, minimum_s=min_s)
