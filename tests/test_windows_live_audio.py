import base64
import asyncio
from types import SimpleNamespace

from freefall.server import windows_ui


def test_windows_tools_use_upstream_view_lifetime(monkeypatch):
    from test_seed_control import desktop
    from freefall.live.seed_agent import MAX_AGE_S

    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct"}) as d:
            a = d.s.live
            events = []
            d.s.desktop = SimpleNamespace(send=lambda event, **data: events.append(data))
            d.s.platform = "windows"
            a._views[-1].frame.t -= MAX_AGE_S + 1
            for tool in ("inspect",):
                d.call(tool, tool)
                assert (await d.result(tool))["error"] == "stale_view"
            assert not d.commands
            await d.picture(2, "blue")
            d.call("fresh", "inspect")
            assert (await d.result("fresh"))["ok"]
            assert [e["status"] for e in events if e.get("kind") == "view"] == ["stale", "ready"]
            assert not d.commands
            d.s.desktop = None

    asyncio.run(run())


def test_windows_new_observation_never_rebases_old_click(monkeypatch):
    from test_seed_control import desktop
    from freefall.live.seed_agent import MAX_AGE_S

    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct"}) as d:
            a = d.s.live
            d.s.platform = "windows"
            d.s.desktop = SimpleNamespace(send=lambda *args, **kw: None)
            a._views[-1].frame.t -= MAX_AGE_S + 1
            await d.picture(2, "blue")
            d.call("expired", "cua_run_code", view=1, code="cua.click(60,250);")
            assert (await d.result("expired"))["error"] == "stale_view"
            assert not d.commands
            d.s.desktop = None

    asyncio.run(run())


def test_burst_recovery_stale_packet_and_overflow(monkeypatch):
    from collections import deque
    from unittest.mock import AsyncMock

    async def run():
        events, received = [], []
        agent = SimpleNamespace(
            mic_packets=deque(),
            mic_task=None,
            mic_overflow=False,
            windows_input=SimpleNamespace(push=lambda packet: packet),
            feed_audio=received.append,
        )
        s = SimpleNamespace(live=agent, owner=True, _closed=False, live_stop=AsyncMock())
        monkeypatch.setattr(windows_ui, "_session", s)
        monkeypatch.setattr(windows_ui, "send", lambda event, **kw: events.append(event))
        causes = []

        def record(stage, **kw):
            events.append(stage)
            if stage == "mic_overflow":
                causes.append(kw["reason"])
                assert kw["clocks"]["queue_age"] >= 0

        monkeypatch.setattr(windows_ui, "timeline_mark", record)
        monkeypatch.setenv("STARDIVE_LIVE", "1")

        def push(n):
            windows_ui._receive({"pcm": base64.b64encode(bytes([n]) * 2048).decode()})

        for n in range(12):
            push(n)
        await agent.mic_task
        assert [p[0] for p in received] == list(range(12))
        assert "mic_delayed" in events and "mic_recovered" in events
        s.live_stop.assert_not_awaited()

        agent._generation = 1
        agent.audio_backpressured = lambda size: True
        push(14)
        async with asyncio.timeout(1):
            while "seed_send_wait" not in events:
                await asyncio.sleep(0.001)
        agent.audio_backpressured = None
        agent._generation += 1
        await asyncio.wait_for(agent.mic_task, 1)
        assert len(received) == 12  # takeover invalidates queued speech
        waits = iter([True, True, False])
        agent.audio_backpressured = lambda size: next(waits)
        push(15)
        await asyncio.wait_for(agent.mic_task, 1)
        assert received.pop()[0] == 15 and "seed_send_resume" in events
        agent.mic_packets.append((0, bytes(2048), agent._generation))
        await windows_ui._filter_packets(s, agent)
        await asyncio.sleep(0)
        s.live_stop.assert_awaited_once()
        assert agent.mic_overflow and len(received) == 12

        agent.mic_overflow = False
        for n in range(windows_ui._MIC_LIMIT + 2):
            push(n)
        await asyncio.sleep(0)
        assert s.live_stop.await_count == 2 and not agent.mic_packets and len(received) == 12
        assert events.count("mic_overflow") == 2
        assert causes == ["queue_expired", "queue_full"]

    asyncio.run(run())


def test_windows_audio_pipe_is_bound_to_current_owner(monkeypatch):
    chunks = []
    session = SimpleNamespace(_closed=False, owner=True, live=SimpleNamespace(feed_audio=chunks.append))
    monkeypatch.setattr(windows_ui, "_session", session)
    sample = {"pcm": base64.b64encode(bytes(2048)).decode()}
    monkeypatch.delenv("STARDIVE_LIVE", raising=False)
    windows_ui._receive(sample)
    monkeypatch.setenv("STARDIVE_LIVE", "1")
    session.owner = False
    windows_ui._receive(sample)
    session.owner = True
    windows_ui._receive({"pcm": "!" * 2732})
    windows_ui._receive({"pcm": base64.b64encode(bytes(2049)).decode()})
    windows_ui._receive(sample)
    session._closed = True
    windows_ui._receive(sample)
    assert chunks == [bytes(2048)]


def test_unrelated_receipts_do_not_grant_pending_confirmations(monkeypatch):
    import asyncio

    async def run():
        session = object()
        monkeypatch.setattr(windows_ui, "_session", session)

        def answer(event, id):
            windows_ui._receive({"id": id, "outcome": "verified", "ok": False})

        monkeypatch.setattr(windows_ui, "send", answer)
        assert await windows_ui.ask_ui(session, "other", 1) is False

    asyncio.run(run())


def test_prepare_planner_only_builds_pool(monkeypatch):
    from freefall.providers import _http

    async def run():
        url = "https://example.invalid"
        stages = []
        monkeypatch.setattr(windows_ui, "timeline_mark", stages.append)
        cfg = SimpleNamespace(base_url=lambda vendor: url)
        try:
            await windows_ui.prepare_planner(cfg)
            pool = _http.client(url)._pool
            assert pool and pool.users == 0
            await windows_ui.prepare_planner(cfg)
            assert _http.client(url)._pool is pool
            assert stages == ["planner_pool_start", "planner_pool_ready"] * 2
        finally:
            await _http.aclose_all()

    asyncio.run(run())


def test_windows_ws_20ms_fastbrain_wires_audio_gate_speaker_lock_and_decouples_wire_gate(monkeypatch, tmp_path):
    """Owner-proof Windows WS live sessions (raixis: & ark:) get AudioGate + SpeakerExecutionLock
    + stream_audio_live=True over 20 ms binary frames while keeping WireGate(direct=False)."""
    from unittest.mock import AsyncMock

    import numpy as np
    from brain_host import as_brain_host

    as_brain_host(monkeypatch, "windows")

    from freefall.audio import speaker_embedding as spk
    from freefall.audio.speaker_profile import MacSpeakerProfileStore, MemoryProfileBackend
    from freefall.config import ARK_SEED, Config, RAIXIS_SEED, RAIXIS_SKYDIVE
    from freefall.live.speaker_lock import SpeakerExecutionLock
    from freefall.server.dispatch import WireGate
    from freefall.server.session import HEADER, Session
    from freefall.skydive.audio_gate import AudioGate
    from test_lazy_transport import Peer
    from test_qwen_direct_session import _jpeg, _pcm24k_tone

    class _RecordingWS:
        def __init__(self):
            self.sent_text = []
            self.sent_binary = []

        async def send(self, raw):
            if isinstance(raw, bytes):
                self.sent_binary.append(raw)
            else:
                self.sent_text.append(raw)

    async def _check_provider(provider_spec: str, live_spec: str):
        ws = _RecordingWS()
        cfg = Config(provider=provider_spec, live_provider=live_spec, decider="local", stt="none")
        cfg.data_dir = str(tmp_path)
        s = Session(cfg, ws)
        s.owner = True
        s.owner_proof = "a" * 64
        s.platform = "windows"
        s.modes = {"drive", "background"}
        s.mode = "drive"
        s.capabilities.update({"ax.query", "live", "voice.out"})

        # Attach a synthetic enabled ERes2NetV2 profile to verify SpeakerExecutionLock wiring.
        store = MacSpeakerProfileStore(MemoryProfileBackend())
        vec = np.zeros(spk.DIM, dtype="<f4")
        vec[0] = 1.0
        store.save_enrollment(vec, model_sha256=spk.MODEL_SHA256, enabled=True)
        s.windows_speaker_store = store

        peer = Peer()
        dial = AsyncMock(return_value=peer)
        monkeypatch.setattr("freefall.skydive.adapters.qwen_realtime.ws_connect", dial)
        monkeypatch.setattr(Config, "api_key", lambda self, vendor: "offline")
        monkeypatch.setattr(
            "freefall.server.session.Session._make_windows_audio_gate",
            lambda self, settings: AudioGate(
                __import__("freefall.audio.silero", fromlist=["SileroDetector"]).SileroDetector(
                    probability=lambda samples: 1.0
                ),
                profile=settings,
            ),
        )

        # Verify decoupling before live_start: stream_audio_live is allowed, WireGate direct stays False.
        assert s.stream_audio_live_client is True
        assert s.direct_live_client is False
        b = s.brain(planning=False, live_step=1)
        assert isinstance(b.gate, WireGate)
        assert b.gate.direct is False

        await s.live_start(live_spec, speak=False)
        try:
            agent = s.live
            assert agent is not None
            assert agent.stream_audio_live is True
            assert getattr(agent, "windows_input", None) is None
            assert agent.duplex is not None
            assert isinstance(agent.duplex.gate, AudioGate)
            assert isinstance(agent.speaker_lock, SpeakerExecutionLock)
            assert agent.speaker_lock.state.status == "idle"

            # Feed a screen frame + 20 ms (960 B) WS binary AudioIn frames (kind 2).
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg(640, 400))
            pcm = _pcm24k_tone(320)
            for seq, off in enumerate(range(0, len(pcm), 960), start=1):
                chunk = pcm[off : off + 960]
                if len(chunk) == 960:
                    s.media(HEADER.pack(2, 0.2 + seq * 0.02, seq) + chunk)
            await agent.duplex.events.join()
            assert agent.duplex.gate.state == "open"

            # Verify downlink VoiceOut (kind 3) emits raw binary WS frame (no 500 ms Base64 chunking).
            await s.emit_media(3, bytes(960))
            assert len(ws.sent_binary) == 1
            kind, _ts, seq, payload = HEADER.unpack_from(ws.sent_binary[0]) + (ws.sent_binary[0][HEADER.size :],)
            assert kind == 3 and seq == 1 and len(payload) == 960
        finally:
            await s.close()

    asyncio.run(_check_provider(RAIXIS_SEED, RAIXIS_SKYDIVE))
    asyncio.run(_check_provider(ARK_SEED, "qwen-direct:qwen3.8-omni-flash-realtime"))
    # Without owner_proof, stream_audio_live_client stays False.
    s_unverified = Session(Config(provider=ARK_SEED, decider="local", stt="none"))
    s_unverified.owner = True
    s_unverified.owner_proof = None
    s_unverified.platform = "windows"
    s_unverified.capabilities.update({"live", "voice.out"})
    assert s_unverified.stream_audio_live_client is False
    assert s_unverified.direct_live_client is False
