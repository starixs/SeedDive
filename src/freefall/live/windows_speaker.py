"""One local speaker reference per Windows gateway call. No new service or API."""

from __future__ import annotations

import asyncio
import re

from ..audio.utterance import clean_transcript, is_stop
from ..audio.windows_speaker import Speaker, SpeechGate
from . import ark


class SpeakerConversation(ark.ArkConversation):
    def __init__(self, session, spec, *, saved, **kwargs):
        super().__init__(session, spec, **kwargs)
        self.speaker = Speaker(saved)
        self.vad = SpeechGate(self.vad)
        self._checking = asyncio.Event()
        self._checking.set()
        self._timer = None
        self._serial = asyncio.Lock()
        self._words = []
        self._count = 0
        self._batch = False
        self.ready = None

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
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._checking.set()
        self._words.clear()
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
            self._abort()
            return
        if not self._batch:
            self.generation += 1
            self.scope, self.previous_job = self._scope(), s.job
            self._batch = True
            self._timer = asyncio.get_running_loop().call_later(self.max_seconds + self.timeout + 2, self._abort)
        self._count += 1
        self.ready = object()
        # Do not emit interrupted, clear playback or cancel a task at VAD onset.
        # Pause pending input until the candidate has been checked.
        self._checking.clear()

    def _abort(self):
        self.generation += 1
        self._cancel_job()
        self._release()
        super()._discard_audio(gap=True)
        self._notice("retry")

    async def _finish(self, generation, ready, pcm):
        async with self._serial:
            if generation != self.generation:
                return
            if not self._valid(generation) or pcm is None:
                self._abort()
                return
            try:
                await self._check_clip(generation, ready, pcm)
            except Exception:
                if generation == self.generation:
                    self._abort()
            finally:
                if generation == self.generation and ready is self.ready and self._batch:
                    self._abort()

    async def _check_clip(self, generation, ready, pcm):
        s = self.s
        candidate = await asyncio.to_thread(
            self.speaker.extract, pcm, minimum=0.85 if self.speaker.reference is None else 0.32
        )
        if not self._valid(generation):
            return
        if candidate is None:
            self._notice("short")
        elif not self.speaker.accepts(candidate):
            self._notice("other")
        else:
            # First candidate must pass the existing addressed-to-assistant
            # decision before enrollment. Unmatched later clips stay local.
            self._notice("recognizing")
            async with asyncio.timeout(self.timeout) as deadline:
                text = clean_transcript(await ark.recognize(self.backend, pcm, self.rate))
            if deadline.expired():
                raise TimeoutError
            if not self._valid(generation):
                return
            if is_stop(text):
                self._cancel_job()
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
                    self._notice("locked")
                else:
                    self._notice("matched")
                self._words.append(text)
            else:
                self._notice("ignored")
        if ready is not self.ready:
            return
        if not self._words:
            self._release()
            return
        await s.emit("live.activity", who="user", active=True, interrupted=True)
        if not self._valid(generation) or ready is not self.ready:
            return
        if self.job is not None and s.job is self.job and not self.job.done():
            self._cancel_job()
            s.desktop.send("speech_cancelled_job")
            await self._drain(self.job, self.task_id)
        if not self._current(generation) or ready is not self.ready:
            return
        text = " ".join(self._words)
        await s.fresh()
        frame = await s.ring.wait_for(lambda f: s.clock.now() - f.t <= 4, 2)
        if not self._current(generation) or ready is not self.ready:
            return
        if frame is None:
            self._abort()
            return
        await s.emit("live.transcript", role="user", final=True, text=text[:400])
        if not self._current(generation) or ready is not self.ready:
            return
        # The new batch must reference the newly launched job if audio
        # arrives while start() is waiting on the existing service.
        self._release()
        await s.start(text, provider=self.backend.name)
        self.job, self.task_id = s.job, s.current
        if generation != self.generation and self._batch:
            self.previous_job = s.job

    def _discard_audio(self, *, gap=False):
        if gap and self._batch:
            self._abort()
            return
        super()._discard_audio(gap=gap)

    def cancel_tools(self):
        self._release()
        return super().cancel_tools()

    async def close(self):
        try:
            await super().close()
        finally:
            self.speaker.clear()
