"""Per-session verification gate. Only the candidate utterance belongs to this lock."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from typing import Literal

from freefall.audio.speaker_embedding import MODEL_SHA256, RATE, THRESHOLD, SpeakerEncoder, cosine_similarity
from freefall.audio.speaker_profile import SpeakerProfileRecord
from freefall.audio.utterance import is_stop
from freefall.skydive.eou import is_abort_phrase

UploadPolicy = Literal["strict_zero_upload", "speculative_lock"]
Status = Literal["idle", "collecting", "verifying", "verified", "rejected", "fast_stop", "disabled"]
Decision = Literal["pending", "verified", "cancel_to_closed", "fast_stop", "disabled"]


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
        threshold: float = THRESHOLD,
        upload_policy: UploadPolicy = "strict_zero_upload",
    ):
        if not 0.85 <= verify_window_s <= 1 or not 0 < threshold <= 1:
            raise ValueError("Invalid speaker verification settings")
        if upload_policy not in ("strict_zero_upload", "speculative_lock"):
            raise ValueError("Unknown upload policy")
        if profile is not None and (profile.model_sha256 != MODEL_SHA256 or not profile.valid()):
            raise ValueError("Invalid speaker profile")
        self._profile = profile
        self._encoder = encoder or SpeakerEncoder()
        self._window = round(verify_window_s * RATE) * 2
        self._threshold = threshold
        self._policy = upload_policy
        self._serial = asyncio.Lock()
        self._speech = bytearray()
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

    def _valid(self):
        return self._profile is None or self._profile.valid()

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
        self._clear()
        self._state = replace(self.state, verified=False, status="rejected", reason=reason, similarity=score)
        return "cancel_to_closed"

    def check_fast_stop(self, epoch, utterance_id, transcript: str, *, duration_s: float) -> Decision:
        if self.state.status == "disabled":
            return "disabled"
        if not self._matches(epoch, utterance_id):
            return "cancel_to_closed"
        if (
            self.state.status in ("collecting", "verifying")
            and 0 < duration_s < 0.8
            and (is_stop(transcript) or is_abort_phrase(transcript))
        ):
            self._clear()
            self._state = replace(self.state, status="fast_stop", reason="local_stop")
            return "fast_stop"
        return "pending"

    async def feed_16k(self, epoch, utterance_id, pcm16: bytes, *, voiced: bool, final=False) -> Decision:
        """Call once per frame with the local VAD verdict. Sample can_upload BEFORE feeding.
        On verification drain take_buffered_audio once, then forward live frames normally.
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
        if self.state.status == "verifying":
            return "pending"
        if voiced:
            self._speech.extend(pcm16[: self._window - len(self._speech)])
        if len(self._speech) < self._window:
            return self._reject("too_short") if final else "pending"

        self._state = ticket = replace(self.state, status="verifying")
        audio = bytes(self._speech)
        self._speech.clear()

        # The worker owns the serial lock until native inference actually ends.
        async def extract():
            async with self._serial:
                if self.state is not ticket:
                    return None
                try:
                    return await asyncio.to_thread(self._encoder.extract_16k, audio)
                except Exception:
                    if self.state is ticket:
                        raise
                    return None

        try:
            vector = await asyncio.shield(extract())
        except asyncio.CancelledError:
            if self.state is ticket:
                self._reject("cancelled")
            raise
        except Exception:
            return self._reject("model_error") if self.state is ticket else "cancel_to_closed"
        if self.state is not ticket:
            return "cancel_to_closed"
        if not self._valid():
            return self._reject("profile_revoked")
        if vector is None:
            return self._reject("insufficient_speech")
        try:
            score = cosine_similarity(self._profile.vector, vector)
        except ValueError:
            return self._reject("invalid_embedding")
        if score < self._threshold:
            return self._reject("mismatch", score)
        self._state = replace(ticket, status="verified", verified=True, similarity=score)
        return "verified"
