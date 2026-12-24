"""Offline interruption races with real 20 ms VAD packets."""

import asyncio
import math
import struct

import pytest
from test_skydive_core import _FakeAdapter, _FakeEnv

from freefall.skydive.audio import EnergyVAD, SpectralSileroVAD
from freefall.skydive.dsl import ActionCommand
from freefall.skydive.runtime import SkydiveEventLoop, SkydiveRuntime

TONE = struct.pack("<320h", *(int(4500 * math.sin(2 * math.pi * 440 * i / 16000)) for i in range(320)))


def segment(loop, chunks):
    events = []
    for packet in [TONE] * chunks + [bytes(len(TONE))]:
        events.extend(loop.feed_audio_chunk(packet))
    return events


@pytest.mark.parametrize("vad", [EnergyVAD, SpectralSileroVAD])
@pytest.mark.parametrize("case", ["60ms", "80ms", "second_filler", "both_valid", "both_filler", "takeover"])
def test_overlapping_transcripts(vad, case):
    async def run():
        env = _FakeEnv()
        rt = SkydiveRuntime(_FakeAdapter([]), env)
        loop = SkydiveEventLoop(rt, vad=vad(silence_ms=20))
        loop._busy = True
        try:
            frame = await env.capture_frame()
            assert segment(loop, 5) == ["voice_onset", "transcript_pending"]
            first = loop.pending_interruption
            assert first is not None
            waiting = asyncio.create_task(rt._execute_command(ActionCommand("type", {"text": "old"}), frame))
            await asyncio.sleep(0)
            assert not waiting.done()
            events = segment(loop, {"60ms": 3, "80ms": 4}.get(case, 6))
            second = loop.pending_interruption
            if case == "takeover":
                loop.notify_physical_takeover()
            if case in ("60ms", "80ms"):
                loop.resolve_interruption(first, "停止")
                if second is not first:
                    loop.resolve_interruption(second, "")
            else:
                assert events == ["voice_onset", "transcript_pending"]
                assert second is not None and second is not first
                loop.resolve_interruption(second, "改一下" if case in ("both_valid", "takeover") else "嗯")
                if case in ("second_filler", "both_filler"):
                    await asyncio.sleep(0)
                    assert not waiting.done()
                loop.resolve_interruption(first, "" if case == "both_filler" else "停止")
            loop.resolve_interruption(first, "重复")
            _, action = await asyncio.wait_for(waiting, 1)
            assert action == ("continue" if case == "both_filler" else "cancelled")
            assert len(env.executed) == int(case == "both_filler")
            if case in ("60ms", "80ms"):
                assert events == [] and second is first
            if case == "takeover":
                assert loop.queue.get_nowait().kind == "physical_nack"
            elif case != "both_filler":
                for clip in [first, second] if case == "both_valid" else [first]:
                    assert loop.queue.get_nowait().kind == "voice_onset"
                    assert loop.queue.get_nowait().payload == clip.pcm
            assert loop.queue.empty() and loop.pending_interruption is None
        finally:
            rt.context.store.close()

    asyncio.run(run())


def test_next_episode_waits_for_remaining_clip_without_blocking_cancellation():
    async def run():
        held = asyncio.Event()

        class Runtime(SkydiveRuntime):
            async def _wait_for_dispatch(self):
                if not self._dispatch_allowed.is_set():
                    held.set()
                await super()._wait_for_dispatch()

        env = _FakeEnv()
        rt = Runtime(_FakeAdapter(["type fresh\n", "done ok\n"]), env, settle_delay_s=0)
        loop = SkydiveEventLoop(rt, vad_silence_ms=20)
        loop._busy = True
        try:
            frame = await env.capture_frame()
            segment(loop, 5)
            first = loop.pending_interruption
            segment(loop, 6)
            second = loop.pending_interruption
            assert first is not None and second is not None
            async with asyncio.timeout(2):
                loop.resolve_interruption(first, "停止")
                _, action = await rt._execute_command(ActionCommand("type", {"text": "old"}), frame)
                assert action == "cancelled"
                task = asyncio.create_task(loop.run_until_shutdown())
                await held.wait()
                assert not env.executed
                loop.resolve_interruption(second, "嗯")
                loop.request_shutdown()
                episodes = await task
            assert [ep.final_status for ep in episodes] == ["done"]
            assert [cmd[0] for cmd in env.executed] == ["type"]
        finally:
            rt.context.store.close()

    asyncio.run(run())
