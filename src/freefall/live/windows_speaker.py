"""One local speaker reference per Windows gateway call. No new service or API."""

from __future__ import annotations

import asyncio
import re

from ..audio.utterance import clean_transcript, is_stop
from ..audio.windows_speaker import THRESHOLD, VAD_THRESHOLD, Speaker, SpeechGate
from ..windows_timing import mark as timeline_mark
from . import ark

# Well below the acceptance threshold. The uncertain band still holds input.
BACKGROUND_CEILING = 0.25


class SpeakerConversation(ark.ArkConversation):
    def __init__(self, session, spec, *, saved, **kwargs):
        super().__init__(session, spec, **kwargs)
        self.speaker = Speaker(saved)
        self._reference_kind = "saved" if self.speaker.reference is not None else "session"
        self.vad = SpeechGate(self.vad)
        self._checking = asyncio.Event()
        self._checking.set()
        self._timer = None
        self._serial = asyncio.Lock()
        self._words = []
        self._command_clip = None
        self._count = 0
        self._batch = False
        # Monotonic per call, including later clips queued behind slow ASR.
        self.ready = 0
        self._early = None
        self._tested_pause = False
        self._probe = None
        self._next_probe = 0

    def _maybe_preview(self, samples, scope):
        super()._maybe_preview(samples, scope)
        if not self.vad.quiet_tail:
            self._tested_pause = False
        if self._serial.locked() or (self._probe and not self._probe.done()):
            return
        if self.local_asr and self._early is None and self.vad.quiet_tail and not self._tested_pause:
            self._tested_pause = True
            self._probe = self._spawn(self._prepare_text(self.ready, self.vad.utterance()))
        elif (self._running() or self._words) and self.vad.clip_samples >= self._next_probe:
            self._next_probe = self.vad.clip_samples + self.rate
            self._probe = self._spawn(self._check_background(self.ready, self.vad.utterance()))

    def _probe_current(self, clip, generation):
        return clip == self.ready and self._preview_scope() is not None and self._valid(generation)

    async def _prepare_text(self, clip, pcm):
        # Only a verified local speaker. If speech resumes, decode the full clip.
        generation = self.generation
        async with self._serial:
            vector = await asyncio.to_thread(self.speaker.extract, pcm, minimum=0.32)
            if not (self._probe_current(clip, generation) and self.vad.quiet_tail and self.speaker.accepts(vector)):
                return
            timeline_mark("local_asr_early")
            self._early = (clip, pcm, self._spawn(self._early_text(pcm)))

    async def _early_text(self, pcm):
        try:
            async with asyncio.timeout(self.timeout):
                return await self.local_asr.transcribe(pcm, self.rate)
        except Exception:
            return None

    async def _final_text(self, clip, pcm):
        early = self._early
        if early and early[0] == clip:
            self._early = None
            _, prefix, task = early
            tail = pcm[len(prefix) :]
            # Even a single peak above -54 dBFS invalidates the early decode.
            if pcm.startswith(prefix) and all(abs(x) <= 64 for x in memoryview(tail).cast("h")):
                if text := await task:
                    timeline_mark("local_asr_reused")
                    return text
        return await self._recognize(pcm)

    async def _check_background(self, clip, pcm):
        # Require strong negative evidence across both halves and the whole
        # candidate. Ambiguous or short interruptions still wait for final VAD.
        async with self._serial:
            generation = self.generation
            mid = len(pcm) // 4 * 2
            for part in (pcm[:mid], pcm[mid:], pcm):
                vector = await asyncio.to_thread(self.speaker.extract, part, minimum=0.8)
                score = self.speaker.similarity(vector)
                if score is None or not score < BACKGROUND_CEILING:
                    return
            if not self._probe_current(clip, generation) or not self.vad.drop_background(len(pcm)):
                return
            timeline_mark("speaker_other_early")
            timeline_mark("speech_rejected")
            self._notice("other")
            try:
                await self._submit_checked(generation, clip)
            except Exception:
                if generation == self.generation:
                    self._abort("error")

    def _check_voice(self, clip, pcm, vector, *, preview=False):
        score = self.speaker.similarity(vector)
        accepted = self.speaker.accepts(vector)
        if vector is None:
            reason = "short"
        elif score is None:
            reason = "pending"
        else:
            reason = "matched" if accepted else "other"
        timeline_mark(
            "voice_preview" if preview else "voice_check",
            voice=dict(
                clip=clip,
                batch=self.generation,
                ms=len(pcm) * 1000 // (2 * self.rate),
                score=score,
                threshold=THRESHOLD,
                vad=VAD_THRESHOLD,
                reason=reason,
                reference=self._reference_kind if self.speaker.reference is not None else "pending",
            ),
        )
        return accepted

    def _action(self, clip, reason, **details):
        timeline_mark("voice_action", voice=dict(clip=clip, batch=self.generation, reason=reason, **details))

    def _running(self):
        return self.job is not None and self.s.job is self.job and not self.job.done()

    def _cancel_voice_job(self, clip, reason):
        running = self._running() and not self.s.stopping and not self.job.cancelling()
        self._cancel_job()
        self._action(clip, reason, cancelled=running and bool(self.job.cancelling()))

    def _preview_scope(self):
        if self._batch and self.speaker.reference is not None and self.confirmation is None and self.vad.in_utterance:
            return self.scope
        return None

    async def _preview_audio(self, pcm):
        # Serialize use of the speaker extractor with final recognition. A
        # preview may never enroll a speaker, interrupt a job or dispatch text.
        if self._serial.locked() or self.speaker.reference is None:
            return None
        async with self._serial:
            clip = self.ready
            vector = await asyncio.to_thread(self.speaker.extract, pcm, minimum=0.32)
            if (
                clip == self.ready
                and self.speaker.reference is not None
                and self._check_voice(clip, pcm, vector, preview=True)
            ):
                return pcm
        return None

    def _notice(self, state):
        self.s.desktop.send("speaker", state=state)

    def _valid(self, generation):
        s = self.s
        return (
            generation == self.generation
            and not self.closed
            and s.live is self
            and not s.stopping
            and not s.guard_tripped()
            and self.scope == self._scope()
            and self.previous_job is s.job
            and (not s.turn_busy() or (s.job is not None and self.job is s.job and not s.job.cancelling()))
        )

    def holding_input(self):
        return not self._checking.is_set() and self.job is not None and self.job is self.s.job

    async def wait_for_speech(self):
        while self.holding_input():
            await self._checking.wait()

    def _release(self):
        self._early = None
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._checking.set()
        self._caption_seq += 1
        self._words.clear()
        self._command_clip = None
        self._count = 0
        self._batch = False

    def _begin(self):
        # Desktop confirmations always use the native dialog, never a voice sample.
        s = self.s
        if (
            self.confirmation is not None
            or s.stopping
            or s.guard_tripped()
            or (s.turn_busy() and (not self.job or s.job is not self.job))
        ):
            self.vad.clear_utterance()
            self.discard = self._pause_left > 0
            return
        if self._batch and (not self._valid(self.generation) or self._count >= 4):
            self._abort("batch_limit" if self._count >= 4 else "invalid")
            return
        if not self._batch:
            self.generation += 1
            self.scope, self.previous_job = self._scope(), s.job
            self._batch = True
            self._timer = asyncio.get_running_loop().call_later(
                self.max_seconds + self.timeout + 2, self._abort, "timeout"
            )
        self._count += 1
        self.ready += 1
        self._next_probe = self.vad.clip_samples + 2 * self.rate
        self._tested_pause = False
        self._early = None
        if self._running():
            self._action(self.ready, "held")
        # Do not emit interrupted, clear playback or cancel a task at VAD onset.
        # Pause pending input until the candidate has been checked.
        self._checking.clear()
        self._caption_seq += 1
        self._preview_samples = 0
        self._pause_preview = False
        self._stage("onset")

    def _abort(self, reason="aborted", *, detail=""):
        self._cancel_voice_job(self.ready, reason)
        self.generation += 1
        self._release()
        super()._discard_audio(gap=True)
        self._stage("ignored")
        if detail:
            self.s.desktop.send("speaker", state="retry", text=detail)
        else:
            self._notice("retry")

    async def _finish(self, generation, ready, pcm):
        async with self._serial:
            if generation != self.generation:
                return
            if not self._valid(generation) or pcm is None:
                self._abort("too_long" if pcm is None else "invalid")
                return
            try:
                await self._check_clip(generation, ready, pcm)
            except Exception as exc:
                if generation == self.generation:
                    # Still cancel and release the batch. Only the current clip can report its status.
                    current = ready == self.ready and self.confirmation is None and self._valid(generation)
                    detail = exc.notice if current and isinstance(exc, ark.SpeechGatewayError) else ""
                    self._abort("timeout" if isinstance(exc, TimeoutError) else "error", detail=detail)
            finally:
                if generation == self.generation and ready == self.ready and self._batch:
                    self._abort()

    async def _check_clip(self, generation, ready, pcm):
        s = self.s
        timeline_mark("filter_start")
        if ready == self.ready:
            self._stage("checking")
        candidate = await asyncio.to_thread(
            self.speaker.extract, pcm, minimum=0.85 if self.speaker.reference is None else 0.32
        )
        timeline_mark("filter_end")
        if not self._valid(generation):
            return
        accepted = self._check_voice(ready, pcm, candidate)
        if candidate is None:
            timeline_mark("speech_rejected")
            self._notice("short")
        elif not accepted:
            timeline_mark("speech_rejected")
            self._notice("other")
        else:
            # First candidate must pass the existing addressed-to-assistant
            # decision before enrollment. Unmatched later clips stay local.
            self._notice("recognizing")
            if ready == self.ready:
                self._stage("recognizing")
            async with asyncio.timeout(self.timeout) as deadline:
                text = clean_transcript(await self._final_text(ready, pcm))
            if deadline.expired():
                raise TimeoutError
            if not self._valid(generation):
                return
            if is_stop(text):
                self._stage("understood", text)
                self._cancel_voice_job(ready, "stop")
                self.generation += 1
                self._release()
                super()._discard_audio()
                await s.emit("live.activity", who="user", active=True, interrupted=True)
                await self._drain(self.job, self.task_id)
                if s.live is self:
                    await s.emit("live.transcript", role="user", final=True, text=text[:400])
                return
            if (
                text
                and not self._echo(text)
                and not re.fullmatch(r"[嗯呃唔，。！、\s]+", text)
                and not ark._ALLOW_ONCE.fullmatch(text.lower())
            ):
                if self.speaker.reference is None:
                    self.speaker.reference = candidate
                    self._action(ready, "locked")
                    self._notice("locked")
                else:
                    self._notice("matched")
                self._words.append(text)
                self._command_clip = ready
            else:
                self._action(ready, "filtered" if text else "empty")
                timeline_mark("speech_rejected")
                self._notice("ignored")
        await self._submit_checked(generation, ready)

    async def _submit_checked(self, generation, ready):
        s = self.s
        if ready != self.ready:
            return
        if not self._words:
            self._stage("ignored")
            self._release()
            return
        # An idle first command isn't an interruption. The final user
        # transcript already supersedes any completed reply in the bridge.
        if self._running():
            self._cancel_voice_job(self._command_clip, "replaced")
            s.desktop.send("speech_cancelled_job")
            await s.emit("live.activity", who="user", active=True, interrupted=True)
            await self._drain(self.job, self.task_id)
        if not self._current(generation) or ready != self.ready:
            return
        text = " ".join(self._words)
        self._caption_seq += 1
        self._stage("understood", text)
        timeline_mark("speech_accepted")
        timeline_mark("fresh_requested")
        await s.fresh()
        frame = await s.ring.wait_for(lambda f: s.clock.now() - f.t <= 4, 2)
        if not self._current(generation) or ready != self.ready:
            return
        if frame is None:
            self._abort("no_frame")
            return
        await s.emit("live.transcript", role="user", final=True, text=text[:400])
        if not self._current(generation) or ready != self.ready:
            return
        timeline_mark("fresh_ready")
        # The new batch must reference the newly launched job if audio
        # arrives while start() is waiting on the existing service.
        self._release()
        timeline_mark("planner_submit")
        await s.start(text, provider=self.backend.name)
        self.job, self.task_id = s.job, s.current
        if generation != self.generation and self._batch:
            self.previous_job = s.job

    def _discard_audio(self, *, gap=False):
        if gap and self._batch:
            self._abort("gap")
            return
        super()._discard_audio(gap=gap)

    def cancel_tools(self):
        self._release()
        return super().cancel_tools()

    async def close(self, *, keep_task: bool = False):
        try:
            await super().close(keep_task=keep_task)
        finally:
            self.speaker.clear()
