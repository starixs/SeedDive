import asyncio
import base64
import json

import pytest

from freefall.audio.silero import SileroDetector
from freefall.skydive.audio_gate import AudioGate
from freefall.skydive.adapters import qwen_realtime as wire
from freefall.skydive.context import ContextManager
from freefall.skydive.lazy_transport import LazyTransport
from test_skydive_hosted import Socket


class Peer(Socket):
    def __init__(self):
        super().__init__()
        self.appended = asyncio.Event()
        self.waiting = asyncio.Event()
        self.release = asyncio.Event()
        self.closed_event = asyncio.Event()

    async def recv(self):
        if self.events:
            return await super().recv()
        self.waiting.set()
        await self.release.wait()
        return json.dumps({"type": "response.done", "response": {"status": "completed"}})

    async def send(self, raw):
        await super().send(raw)
        if self.sent[-1]["type"] == "input_audio_buffer.append":
            self.appended.set()

    async def close(self):
        await super().close()
        self.closed_event.set()

    @property
    def audio(self):
        return b"".join(base64.b64decode(e["audio"]) for e in self.sent if e["type"] == "input_audio_buffer.append")


@pytest.fixture
def setup(monkeypatch):
    peers = []
    started = asyncio.Event()

    async def dial(*args, **kw):
        peer = Peer()
        peers.append(peer)
        started.set()
        await asyncio.sleep(0.3)
        return peer

    monkeypatch.setattr(wire, "ws_connect", dial)
    context = ContextManager()
    adapter = wire.QwenRealtimeAdapter("test")
    yield LazyTransport(adapter, context), peers, started, adapter
    context.store.close()


def run_virtual(test):
    async def run():
        loop = asyncio.get_running_loop()
        now = 0

        def advance(seconds):
            nonlocal now
            now += seconds

        loop.time = lambda: now
        await test(advance)

    with asyncio.Runner() as runner:
        runner.run(run())


@pytest.mark.parametrize("mode", ["cancel", "commit", "upload"])
def test_upload_error_ownership_and_cleanup(monkeypatch, mode, caplog):
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import Close

    async def run():
        errors = []

        def observe(name, code):
            errors.append((name, code))
            raise RuntimeError("diagnostics unavailable")

        class FailingPeer(Peer):
            async def send(self, raw):
                await super().send(raw)
                if self.sent[-1]["type"] == "input_audio_buffer.append":
                    await self.release.wait()
                    raise ConnectionClosedError(Close(4400, "synthetic-remote-detail"), None, None)

        peer = FailingPeer()

        async def dial(*args, **kwargs):
            return peer

        monkeypatch.setattr(wire, "ws_connect", dial)
        context = ContextManager()
        adapter = wire.QwenRealtimeAdapter("test")
        transport = LazyTransport(adapter, context, on_upload_error=observe)
        try:
            async with asyncio.timeout(3):
                await transport.send(1, 1, 0, b"aa")
                await peer.appended.wait()
                if mode == "cancel":
                    await transport.cancel(1, "cancelled")
                elif mode == "commit":
                    asyncio.get_running_loop().call_soon(peer.release.set)
                    with pytest.raises(ConnectionClosedError):
                        await transport.commit(1, 1, audio_pcm=b"aa")
                else:
                    peer.release.set()
                    await transport._turn.task
                    with pytest.raises(ConnectionClosedError):
                        await transport.send(1, 1, 1, b"bb")
                assert errors == ([("ConnectionClosedError", 4400)] if mode == "upload" else [])
                assert "synthetic-remote-detail" not in caplog.text
                assert transport._turn is None and adapter._ws is None
        finally:
            peer.release.set()
            await transport.close()
            context.store.close()

    asyncio.run(run())


def test_idle_prefix_tail_and_resume(setup):
    transport, peers, started, adapter = setup

    async def run(advance):
        advance(60)
        await asyncio.sleep(0)
        assert not peers
        await transport.send(1, 1, 0, b"aa")
        await started.wait()
        await transport.send(1, 1, 1, b"bb")
        assert len(peers) == 1 and not peers[0].audio
        advance(0.3)
        peer = peers[0]
        await peer.appended.wait()
        assert peer.audio == b"aabb"
        advance(0.4)
        peer.release.set()
        before = asyncio.get_running_loop().time()
        await transport.commit(1, 1, audio_pcm=b"aabbcc")
        assert asyncio.get_running_loop().time() == before
        assert peer.audio == b"aabbcc"
        assert sum(e["type"] == "input_audio_buffer.commit" for e in peer.sent) == 1
        with pytest.raises(ValueError):
            await transport.send(1, 1, 0, b"aa")
        adapter._active_voice_goal = "goal"
        await asyncio.sleep(0)
        advance(30)
        await peer.closed_event.wait()
        assert adapter._active_voice_goal == "goal"
        started.clear()
        await transport.send(2, 2, 9, b"xx")
        await started.wait()
        advance(0.3)
        await peers[1].appended.wait()
        assert peers[1].audio == b"xx"
        await transport.close()
        assert peers[1].closed

    run_virtual(run)


def test_full_preroll_at_limit(setup):
    transport, _, _, _ = setup
    gate = AudioGate(SileroDetector(probability=lambda _: 1), clock=lambda: 1, max_utterance_ms=25_000)
    for _ in range(13):
        assert not gate.feed_packet(bytes(640))

    async def run():
        total = 0
        start = None
        for _ in range(1250):
            for event in gate.feed_packet(b"\x00\x04" * 320):
                if event.kind == "close":
                    assert event.reason == "limit" and total == 800000
                    assert start is not None
                    assert event.sample_start == event.sample_end == start + 400000
                    await transport.close()
                    return
                if event.kind == "open":
                    assert len(event.pcm16) == 8000
                    start = event.sample_start
                assert event.sample_end - event.sample_start == len(event.pcm16) // 2
                await transport.send(1, event.utterance_id, event.sample_start, event.pcm16)
                total += len(event.pcm16)
        pytest.fail("missing limit close")

    asyncio.run(run())


@pytest.mark.parametrize("via_send", [False, True])
def test_deadline_includes_session_updated(setup, via_send):
    transport, peers, started, _ = setup

    async def run(advance):
        await transport.send(1, 1, 0, b"aa")
        await started.wait()
        peer = peers[0]
        peer.events.pop()
        advance(0.3)
        await peer.waiting.wait()
        advance(1.2)
        await peer.closed_event.wait()
        with pytest.raises(TimeoutError):
            if via_send:
                await transport.send(1, 1, 1, b"bb")
            else:
                await transport.commit(1, 1)
        assert not peer.audio
        started.clear()
        await transport.send(2, 1, 0, b"cc")
        await started.wait()
        advance(0.3)
        await peers[1].appended.wait()
        assert peers[1].audio == b"cc"
        await transport.close()

    run_virtual(run)


def test_cancel_generation(setup):
    transport, peers, started, _ = setup

    async def run(advance):
        await transport.send(1, 1, 0, b"xx")
        await started.wait()
        advance(0.3)
        commit = asyncio.create_task(transport.commit(1, 1))
        peer = peers[0]
        await peer.waiting.wait()
        advance(40)
        assert not peer.closed
        await transport.cancel(1, "takeover")
        peer.release.set()
        with pytest.raises(asyncio.CancelledError):
            await commit
        with pytest.raises(ValueError):
            await transport.send(1, 2, 0, b"xx")
        assert peer.closed and peer.audio == b"xx"
        await transport.close()

    run_virtual(run)


def test_cancel_late_dial(setup, monkeypatch):
    transport, peers, started, _ = setup

    async def stubborn(*args, **kwargs):
        peer = Peer()
        peers.append(peer)
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return peer

    monkeypatch.setattr(wire, "ws_connect", stubborn)

    async def run():
        await transport.send(1, 1, 0, b"aa")
        await started.wait()
        await transport.cancel(1, "takeover")
        assert peers[0].closed and not peers[0].sent
        with pytest.raises(ValueError):
            await transport.commit(1, 1)
        await transport.close()

    asyncio.run(run())


def test_mismatch_aborts_without_replay(setup):
    transport, peers, started, _ = setup

    async def run(advance):
        await transport.send(1, 1, 0, b"aa")
        await started.wait()
        advance(0.3)
        with pytest.raises(ValueError, match="prefix"):
            await transport.commit(1, 1, audio_pcm=b"bbaa")
        assert peers[0].closed and peers[0].audio == b"aa"
        assert not any(e["type"] == "input_audio_buffer.commit" for e in peers[0].sent)
        await transport.close()

    run_virtual(run)


def test_retired_prefix_never_redials(setup):
    transport, peers, started, adapter = setup

    async def run(advance):
        await transport.send(1, 1, 0, b"aa")
        await started.wait()
        advance(0.3)
        await peers[0].appended.wait()
        await adapter.retire_socket()
        with pytest.raises(ConnectionError, match="prefix"):
            await transport.commit(1, 1, audio_pcm=b"aabb")
        assert len(peers) == 1 and peers[0].audio == b"aa"
        await transport.close()

    run_virtual(run)


@pytest.mark.parametrize("seconds", [45, 61])
def test_continuous_speech_commits_once(setup, seconds):
    transport, peers, started, _ = setup
    gate = AudioGate(SileroDetector(probability=lambda _: 1), clock=lambda: 1)
    packet = b"\x00\x04" * 320

    async def run(advance):
        for _ in range(seconds * 50):
            for event in gate.feed_packet(packet):
                assert event.kind in ("open", "audio")
                await transport.send(1, event.utterance_id, event.sample_start, event.pcm16)
        await started.wait()
        advance(0.3)
        peer = peers[0]
        await peer.appended.wait()
        peer.release.set()
        pcm = packet * (seconds * 50)
        await transport.commit(1, 1, audio_pcm=pcm)
        assert peer.audio == pcm
        assert sum(e["type"] == "input_audio_buffer.commit" for e in peer.sent) == 1
        await transport.close()

    run_virtual(run)


def test_cancel_never_closes_replacement_socket(setup):
    transport, peers, started, adapter = setup

    async def run(advance):
        await transport.send(1, 1, 0, b"aa")
        await started.wait()
        advance(0.3)
        await peers[0].appended.wait()
        replacement = Peer()
        adapter._ws = replacement
        await transport.cancel(1, "memory_revoked")
        assert not replacement.closed
        adapter._ws = None
        await transport.close()

    run_virtual(run)


def test_revoke_mid_burst_stops_before_next_chunk(monkeypatch):
    """Revoking authorization during a large buffered burst must stop before the next 200ms slice."""

    class PausingPeer(Peer):
        def __init__(self):
            super().__init__()
            self.first_sent = asyncio.Event()
            self.unblock = asyncio.Event()

        async def send(self, raw):
            await super().send(raw)
            if self.sent[-1]["type"] == "input_audio_buffer.append" and not self.first_sent.is_set():
                self.first_sent.set()
                await self.unblock.wait()

    async def run():
        peer = PausingPeer()

        async def dial(*args, **kwargs):
            return peer

        monkeypatch.setattr(wire, "ws_connect", dial)
        context = ContextManager()
        adapter = wire.QwenRealtimeAdapter("test")
        allow = [True]
        transport = LazyTransport(adapter, context, allowed=lambda epoch, uid: allow[0])
        try:
            burst = b"\x01\x02" * (16000 * 5)  # 160,000 B = 25 chunks of 6,400 B
            await transport.send(1, 1, 0, burst)
            await asyncio.wait_for(peer.first_sent.wait(), 3)
            allow[0] = False
            peer.unblock.set()
            with pytest.raises(PermissionError, match="audio scope expired"):
                await transport.commit(1, 1, audio_pcm=burst)
            appends = [e for e in peer.sent if e["type"] == "input_audio_buffer.append"]
            assert len(appends) == 1
            assert len(peer.audio) == 6400
            assert not any(e["type"] == "input_audio_buffer.commit" for e in peer.sent)
        finally:
            await transport.close()
            context.store.close()

    asyncio.run(run())


def test_failed_prewarm_releases_ownership_without_logging_provider_text(setup, monkeypatch, caplog):
    transport, _, _, _ = setup
    private_reason = "synthetic line belonging only to the speaker"

    class Denied(Exception):
        status_code = 403

    async def failed(*args, **kwargs):
        raise Denied(private_reason)

    monkeypatch.setattr(wire, "ws_connect", failed)

    async def run():
        try:
            for epoch in (1, 2):
                transport.prewarm(epoch, 1)
                warmup = transport._warmup
                assert warmup and not transport.can_prewarm
                with pytest.raises(Denied):
                    await warmup.task
                assert transport._warmup is None and transport.can_prewarm
        finally:
            await transport.close()

    asyncio.run(run())
    assert caplog.text.count("lazy_transport_prewarm_failed") == 2
    assert caplog.text.count("exc_type=Denied code=403") == 2
    assert private_reason not in caplog.text
