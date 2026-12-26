"""Exercise speech holds at the desktop boundary with an offline realtime peer."""

import asyncio
import json
import threading

import pytest

pytest.importorskip("numpy")

from test_fastbrain_full_duplex_e2e import SILENCE, BusyClient, live, until, uploaded  # noqa: E402
from test_mac_speaker_lock import OTHER, OWNER, make_lock  # noqa: E402
from test_qwen_live_control import Client  # noqa: E402
from test_skydive_ws_window import _Peer, _Turn  # noqa: E402


class PausedReply(_Peer):
    def __init__(self, *replies):
        super().__init__([_Turn(reply) for reply in replies])
        self.started = asyncio.Event()
        self.send_delta = asyncio.Event()
        self.send_done = asyncio.Event()
        self.send_done.set()
        self.reading_done = asyncio.Event()
        self.done_read = asyncio.Event()

    async def recv(self):
        raw = await super().recv()
        kind = json.loads(raw)["type"]
        if self._turn == 1:
            if kind == "response.text.delta":
                self.started.set()
                await self.send_delta.wait()
            elif kind == "response.done":
                self.reading_done.set()
                await self.send_done.wait()
                self.done_read.set()
        return raw


@pytest.mark.parametrize("terminal", ["done", "ask"])
def test_reply_and_observations_finish_while_mic_stays_open(monkeypatch, terminal):
    async def run():
        peer = PausedReply("note alpha\ndraw_label 100 200 这里\nclear\nwait 0\n", f"{terminal} 已记录\n")
        async with live(monkeypatch, [peer]) as (agent, client, mic, _):
            await mic.say("看一下")
            await peer.started.wait()
            await mic.feed(200)
            peer.send_delta.set()
            async with asyncio.timeout(1):
                await asyncio.shield(agent.turn)
            assert agent.duplex.gate.state == "open"
            assert client.answers == ["已记录"]
            assert "alpha" in agent.context._live_notes
            assert agent.stats["draws_emitted"] >= 1
            assert not client.commands

    asyncio.run(run())


@pytest.mark.parametrize("text", ["", "嗯。", "停", "改成右边"])
def test_unresolved_speech_holds_click_until_local_verdict(monkeypatch, text):
    async def run():
        peer = PausedReply("click 500 500\n", "done 好")
        lock = make_lock(lambda _: OWNER)
        async with live(monkeypatch, [peer], lock) as (agent, client, mic, _):
            await mic.say("开始任务", n=50)
            await peer.started.wait()
            old = agent.turn
            original = uploaded(peer)
            await mic.feed(12 if text == "停" else 50)
            peer.send_delta.set()
            await until(peer.done_read.is_set)
            assert not client.commands and not old.done()
            assert uploaded(peer) == original
            mic.text = text
            agent.flush_audio()
            await agent.duplex.events.join()
            await until(old.done)
            if text in ("", "嗯。"):
                assert client.commands == ["click 320 200"]
                assert agent.stats["barge_ins"] == 0
            else:
                if text == "改成右边":
                    await until(lambda: agent.turn is not old and agent.turn.done())
                    assert client.answers == ["好"]
                assert not client.commands and agent.stats["barge_ins"] == 1

    asyncio.run(run())


def test_borderline_bystander_does_not_wait_for_end_of_speech_or_upload(monkeypatch):
    async def run():
        peer = PausedReply("click 500 500\n", "done 好")
        borderline = OWNER * 0.4 + OTHER * (1 - 0.4**2) ** 0.5
        scores = iter([OWNER, borderline, OTHER])
        lock = make_lock(lambda _: next(scores))
        async with live(monkeypatch, [peer], lock) as (agent, client, mic, _):
            await mic.say("开始任务", n=50)
            await peer.started.wait()
            original = uploaded(peer)
            # Let the first verification finish before advancing the virtual
            # mic another 14 seconds. Keep all 750 packets and the real queue limit.
            await mic.feed(50)
            assert lock.state.reason == "borderline_deferred"
            await mic.feed(700)
            peer.send_delta.set()
            await until(agent.turn.done)
            assert client.commands == ["click 320 200"]
            assert client.answers == ["好"] and agent.duplex.gate.state == "open"
            agent.flush_audio()
            await agent.duplex.events.join()
            assert lock.state.status == "rejected"
            assert uploaded(peer) == original + bytes(1280)
            assert not agent.stats["barge_ins"]

    asyncio.run(run())


def test_delayed_speaker_check_cannot_freeze_owner_input(monkeypatch):
    async def run():
        peer = PausedReply("click 500 500\n", "done 好")
        checking, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()

        def verify(_):
            loop.call_soon_threadsafe(checking.set)
            assert release.wait(5)
            return OTHER

        lock = make_lock(verify)
        async with live(monkeypatch, [peer], lock) as (agent, client, mic, _):
            agent.submit_text("整理清单")
            await peer.started.wait()
            feeding = asyncio.create_task(mic.feed(50))
            try:
                await checking.wait()
                peer.send_delta.set()
                async with asyncio.timeout(3):
                    await asyncio.shield(agent.turn)
                assert client.commands == ["click 320 200"]
                assert uploaded(peer) == bytes(2 * 1280)
            finally:
                release.set()
                await feeding
            assert lock.state.status == "rejected" and not agent.stats["barge_ins"]

    asyncio.run(run())


@pytest.mark.parametrize("text", ["", "改成右边", "停"])
def test_long_open_mic_checks_for_correction_before_resuming_click(monkeypatch, text):
    async def run():
        peer = PausedReply("click 500 500\n", "done 好")
        async with live(monkeypatch, [peer]) as (agent, client, mic, _):
            await mic.say("开始任务")
            await peer.started.wait()
            old = agent.turn
            original = uploaded(peer)
            mic.text = text
            await mic.feed(150)
            peer.send_delta.set()
            done, _ = await asyncio.wait([old], timeout=3)
            assert old in done
            assert agent.duplex.gate.state == "open"
            assert client.commands == ([] if text else ["click 320 200"])
            await mic.feed(50)
            agent.flush_audio()
            await agent.duplex.events.join()
            if text == "改成右边":
                await until(lambda: agent.turn is not old and agent.turn.done())
                assert client.answers == ["好"]
                assert len(uploaded(peer)) == len(original) + 200 * 640
            assert agent.stats["barge_ins"] == int(bool(text))

    asyncio.run(run())


def test_resuming_filler_during_onset_check_keeps_inflight_click(monkeypatch):
    async def run():
        peer = PausedReply("click 500 500\n", "done 好")
        async with live(monkeypatch, [peer]) as (agent, client, mic, _):
            await mic.say("开始任务")
            await peer.started.wait()
            old = agent.turn
            probing, resume = asyncio.Event(), asyncio.Event()

            async def delayed_filler(pcm, rate):
                probing.set()
                await resume.wait()
                return "嗯"

            mic.transcribe = delayed_filler
            await mic.feed(12)
            loop = asyncio.get_running_loop()
            clock = loop.time
            monkeypatch.setattr(loop, "time", lambda: clock() + 1.5)
            await mic.feed(10, SILENCE)
            await probing.wait()
            # Cross the onset deadline while the 200 ms pause probe is pending.
            monkeypatch.setattr(loop, "time", lambda: clock() + 2)
            crossed = asyncio.Event()
            loop.call_later(0, crossed.set)
            await crossed.wait()
            await mic.feed(5)
            resume.set()
            peer.send_delta.set()
            await until(old.done)
            assert not agent.stats["barge_ins"]
            assert client.commands == ["click 320 200"] and client.answers == ["好"]

    asyncio.run(run())


@pytest.mark.parametrize("verdict", ["停", "改成右边", "嗯"])
def test_older_onset_filler_cannot_release_a_later_pause(monkeypatch, verdict):
    async def run():
        peer = PausedReply("click 500 500\n", "done 好")
        async with live(monkeypatch, [peer]) as (agent, client, mic, _):
            await mic.say("开始任务")
            await peer.started.wait()
            old = agent.turn
            onset, pause = asyncio.Event(), asyncio.Event()
            resolve_onset, resolve_pause = asyncio.Event(), asyncio.Event()

            async def transcribe(pcm, rate):
                if not onset.is_set():
                    onset.set()
                    await resolve_onset.wait()
                    return "嗯"
                pause.set()
                await resolve_pause.wait()
                return verdict

            mic.transcribe = transcribe
            await mic.feed(20)
            loop = asyncio.get_running_loop()
            clock = loop.time
            monkeypatch.setattr(loop, "time", lambda: clock() + 2)
            await onset.wait()
            owner = next(iter(agent.duplex.holds.values()))
            await mic.feed(12)
            await mic.feed(10, SILENCE)
            await pause.wait()
            peer.send_delta.set()
            await peer.done_read.wait()
            resolve_onset.set()
            await owner
            assert agent.holding_input() and not client.commands
            resolve_pause.set()
            await until(old.done)
            assert client.commands == (["click 320 200"] if verdict == "嗯" else [])
            assert agent.stats["barge_ins"] == int(verdict != "嗯")

    asyncio.run(run())


@pytest.mark.parametrize("verdict", ["嗯", "改成右边", None], ids=["filler", "correction", "resumed"])
def test_repeated_short_pauses_do_not_restart_onset_hold(monkeypatch, verdict):
    async def run():
        peer = PausedReply("click 500 500\n", "done 好")
        async with live(monkeypatch, [peer]) as (agent, client, mic, _):
            await mic.say("开始任务")
            await peer.started.wait()
            old = agent.turn
            mic.text = "嗯"
            await mic.feed(20)
            loop = asyncio.get_running_loop()
            clock = loop.time
            monkeypatch.setattr(loop, "time", lambda: clock() + 2)
            await until(lambda: not agent.holding_input())
            await mic.feed(10, SILENCE)
            await mic.feed(12)
            probing, resolve = asyncio.Event(), asyncio.Event()

            async def delayed_probe(pcm, rate):
                probing.set()
                await resolve.wait()
                return verdict

            mic.transcribe = delayed_probe
            await mic.feed(10, SILENCE)
            await probing.wait()
            peer.send_delta.set()
            await until(peer.done_read.is_set)
            assert not client.commands
            if verdict is None:
                await mic.feed(5)
            else:
                resolve.set()
            async with asyncio.timeout(0.5):
                await until(old.done)
            assert agent.duplex.gate.state == "open"
            corrected = verdict == "改成右边"
            assert client.commands == ([] if corrected else ["click 320 200"])
            assert agent.stats["barge_ins"] == int(corrected)

    asyncio.run(run())


def test_response_usage_arrives_before_slow_click_returns(monkeypatch):
    async def run():
        peer = PausedReply("click 500 500\n", "done 好")
        peer.send_delta.set()
        peer.send_done.clear()
        async with live(monkeypatch, [peer], client=BusyClient()) as (agent, client, mic, _):
            await mic.say("开始任务")
            await client.waiting.wait()
            peer.send_done.set()
            await until(lambda: agent.adapter.last_telemetry.output_tokens == 8)
            assert not client.commands and peer.done_read.is_set()
            client.release.set()
            await until(agent.turn.done)
            assert client.commands == ["click 320 200"] and client.answers == ["好"]

    asyncio.run(run())


def test_read_failure_during_receipt_does_not_block_correction(monkeypatch):
    async def run():
        client = Client("takeover")
        closing, release = asyncio.Event(), asyncio.Event()

        class DroppedPeer(_Peer):
            async def recv(self):
                try:
                    return await super().recv()
                except ConnectionResetError:
                    await client.sent.wait()
                    raise

            async def close(self):
                closing.set()
                await release.wait()

        old = DroppedPeer([_Turn("click 500 500\n", drop=ConnectionResetError(), drop_after_delta=True)])
        new = _Peer([_Turn("done 已纠正")])
        async with live(monkeypatch, [old, new], client=client) as (agent, _, mic, dial):
            try:
                await mic.say("开始任务")
                await until(lambda: closing.is_set() or old.transport.abort.called)
                assert not closing.is_set()
                old.transport.abort.assert_called_once()
                await mic.say("改成右边")
                await until(lambda: client.answers and agent.turn.done())
                assert client.commands == ["click 320 200"]
                assert client.answers == ["已纠正"] and dial.call_count == 2
            finally:
                release.set()

    asyncio.run(run())


def test_steering_drains_old_response_before_reusing_connection(monkeypatch):
    async def run():
        peer = PausedReply("click 500 500\n", "done 已纠正")
        peer.send_done.clear()
        async with live(monkeypatch, [peer]) as (agent, client, mic, dial):
            await mic.say("开始任务")
            await peer.started.wait()
            old = agent.turn
            await mic.feed(15)
            peer.send_delta.set()
            await peer.reading_done.wait()
            mic.text = "改成右边"
            agent.flush_audio()
            await agent.duplex.events.join()
            await until(old.done)
            assert not client.commands and peer._turn == 1
            peer.send_done.set()
            await until(lambda: agent.turn is not old and agent.turn.done())
            assert peer.done_read.is_set() and dial.call_count == 1
            assert not client.commands and client.answers == ["已纠正"]

    asyncio.run(run())


def test_response_cancelled_while_click_held_cannot_dispatch_after_filler(monkeypatch):
    async def run():
        peer = PausedReply("click 500 500\n", "done 好")
        peer._turns[0].status = "cancelled"
        peer.send_done.clear()
        async with live(monkeypatch, [peer]) as (agent, client, mic, _):
            await mic.say("开始任务")
            await peer.started.wait()
            await mic.feed(15)
            peer.send_delta.set()
            await peer.reading_done.wait()
            peer.send_done.set()
            await until(peer.done_read.is_set)
            mic.text = "嗯"
            agent.flush_audio()
            await agent.duplex.events.join()
            await until(agent.turn.done)
            assert not client.commands and agent.stats["last_error"] == "response_cancelled"

    asyncio.run(run())


def test_dropped_response_while_click_held_cannot_dispatch_after_filler(monkeypatch):
    class Dropped(PausedReply):
        async def recv(self):
            raw = await super().recv()
            if self.done_read.is_set():
                raise ConnectionResetError()
            return raw

    async def run():
        peer = Dropped("click 500 500\n")
        peer.send_done.clear()
        async with live(monkeypatch, [peer]) as (agent, client, mic, _):
            await mic.say("开始任务")
            await peer.started.wait()
            await mic.feed(15)
            held = asyncio.Event()
            wait_for_speech = agent.wait_for_speech

            async def waiting():
                if agent.holding_input():
                    held.set()
                await wait_for_speech()

            monkeypatch.setattr(agent, "wait_for_speech", waiting)
            peer.send_delta.set()
            await until(held.is_set)
            peer.send_done.set()
            await until(lambda: peer.transport.abort.called)
            assert not client.commands
            mic.text = "嗯"
            agent.flush_audio()
            await agent.duplex.events.join()
            await until(agent.turn.done)
            assert not client.commands and agent.stats["last_error"] == "ConnectionResetError"

    asyncio.run(run())
