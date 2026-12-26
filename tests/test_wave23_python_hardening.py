"""Consolidated offline regressions for Wave 2 (stability/concurrency/security) & Wave 3 (observability)."""

from __future__ import annotations

import asyncio
import ctypes as ct
import io
import json
import logging
import os
import stat
import subprocess
import threading
import time
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from freefall import agent_trace, cli, config, raixis_auth, redact
from freefall.audio.mic_calibration import AudioEvalLog
from freefall.audio.speaker_embedding import MODEL_SHA256
from freefall.audio.speaker_profile import DIM, KeychainProfileBackend, SpeakerProfileRecord
from freefall.brain.loop import Brain, BrainConfig
from freefall.commands import parse_line
from freefall.config import Config
from freefall.live import (
    base as live_base,
    interactions,
    openai as live_openai,
    qwen_direct,
    qwen_duplex,
    seed_realtime,
)
from freefall.live.speaker_lock import SpeakerExecutionLock
from freefall.providers import _http, gemini_live, openai_realtime
from freefall.providers.base import ProviderError
from freefall.safety import gate
from freefall.server import dispatch, session as session_mod
from freefall.server.session import DisplayInbox, Session
from freefall.skydive import arbiter, audio as skydive_audio, audio_gate, eou, flywheel, lazy_transport, private_replay
from freefall.skydive.adapters import doubao_realtime, qwen_realtime
from freefall.skydive.context import ColdMemoryStore, ContextManager
from freefall.types import Frame


def _make_jpeg(size: tuple[int, int] = (320, 240), color: tuple[int, int, int] = (40, 80, 120)) -> bytes:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def _make_local_session() -> Session:
    return Session(Config(decider="local", stt="off"), ws=SimpleNamespace(send=AsyncMock()))


# ---------------------------------------------------------------------------
# Wave 2.1: Main event-loop offload & hot-path efficiency
# ---------------------------------------------------------------------------


def test_qwen_direct_and_duplex_scale_frame_runs_off_event_loop(monkeypatch):
    async def run():
        from test_qwen_direct_session import _StubAdapter

        loop_tid = threading.get_ident()
        seen_tids: list[int] = []
        orig_scale = qwen_direct.scale_frame

        def spy_scale(*args, **kwargs):
            seen_tids.append(threading.get_ident())
            return orig_scale(*args, **kwargs)

        monkeypatch.setattr(qwen_direct, "scale_frame", spy_scale)
        monkeypatch.setattr(qwen_duplex, "scale_frame", spy_scale)

        s = _make_local_session()
        agent = qwen_direct.QwenDirectLiveAgent(s, adapter=_StubAdapter(["done ok"]), idle_disconnect_s=None)
        try:
            # Verify agent._run_vision offloads scale_frame onto worker thread.
            scaled = await agent._run_vision(qwen_direct.scale_frame, _make_jpeg(), frame_ts=1.0, seq=1)
            assert scaled.width > 0
            assert seen_tids and seen_tids[-1] != loop_tid

            # Verify QwenDuplex.preview() also offloads scale_frame via agent._run_vision.
            frame = Frame(seq=1, t=1.0, width=320, height=240, jpeg=_make_jpeg(), meta={})
            s.ring.push(frame)
            agent.duplex = qwen_duplex.QwenDuplex(agent, SpeakerExecutionLock("sid", None), None, None)

            async def fake_commit(epoch, uid, **kwargs):
                assert kwargs["frame"].width > 0

            agent.duplex.transport.commit = fake_commit
            speech = qwen_duplex.Speech(agent._capture_authority(), (0, "1"), 1.0, False)
            speech.eou.pcm_buf.extend(b"\x00" * 640)
            agent.duplex.preview(speech)
            assert speech.preview is not None
            await speech.preview
            assert len(seen_tids) == 2 and seen_tids[1] != loop_tid
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_brain_visual_progress_async_runs_off_event_loop(monkeypatch):
    async def run():
        loop_tid = threading.get_ident()
        seen_tids: list[int] = []
        orig_compute = Brain._compute_visual_progress

        def spy_compute(*args, **kwargs):
            seen_tids.append(threading.get_ident())
            return orig_compute(*args, **kwargs)

        monkeypatch.setattr(Brain, "_compute_visual_progress", staticmethod(spy_compute))
        brain = Brain.__new__(Brain)
        brain.ring = SimpleNamespace(changes=2)
        brain._turn_frames = []
        brain._quiet_looks = []
        brain._turn_acted = True
        brain.cfg = BrainConfig()
        brain._watch_turn = lambda: None

        f1 = Frame(seq=1, t=1.0, width=160, height=120, jpeg=_make_jpeg((160, 120), (10, 10, 10)), meta={})
        f2 = Frame(seq=2, t=1.1, width=160, height=120, jpeg=_make_jpeg((160, 120), (240, 240, 240)), meta={})
        moved, reason = await brain._visual_progress_async(f1, f2, changes0=1)
        assert moved is True and reason == "visual_progress"
        assert len(seen_tids) == 1 and seen_tids[0] != loop_tid
        # Sync signature remains intact and runs on calling thread.
        moved_sync, _ = brain._visual_progress(f1, f2, changes0=1)
        assert moved_sync is True and seen_tids[-1] == loop_tid

    asyncio.run(run())


def test_audio_eval_log_async_fifo_and_rotation_off_event_loop(tmp_path):
    async def run():
        path = tmp_path / "audio_eval.jsonl"
        meta = {
            "mic_uid": "test-mic-uid",
            "device_name": "Test Mic",
            "calibrated": True,
            "sensitivity_mode": "auto",
            "vad_backend": "firered",
        }
        log = AudioEvalLog(path, meta=meta)
        loop_tid = threading.get_ident()
        tids: list[int] = []
        orig_write = log.write

        def spy_write(kind, data):
            tids.append(threading.get_ident())
            orig_write(kind, data)

        log.write = spy_write
        try:
            for i in range(10):
                log.write_background(
                    "utterance",
                    {"utterance_id": i, "outcome": "finished", "close_reason": "silence", "duration_ms": 200},
                )
            await log.write_async("window", {"frames_total": 3000})
            await log.flush_async()
        finally:
            await log.aclose()

        assert tids and all(tid != loop_tid for tid in tids)
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert [r["utterance_id"] for r in rows[:-1]] == list(range(10))
        assert rows[-1]["kind"] == "window"
        # Sync write still works after aclose().
        log.write("utterance", {"utterance_id": 99, "outcome": "finished", "close_reason": "flush", "duration_ms": 100})
        rows_after = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert rows_after[-1]["utterance_id"] == 99

    asyncio.run(run())


def test_qwen_direct_flywheel_avoids_duplicate_resample_pcm16(monkeypatch, tmp_path):
    async def run():
        from test_qwen_direct_session import _StubAdapter

        calls = 0
        orig_resample = live_base.resample_pcm16

        def spy_resample(data, src, dst):
            nonlocal calls
            calls += 1
            return orig_resample(data, src, dst)

        monkeypatch.setattr(qwen_direct, "resample_pcm16", spy_resample)
        monkeypatch.setattr(audio_gate, "resample_pcm16", spy_resample)

        s = _make_local_session()
        rec = flywheel.FlywheelRecorder(root_dir=tmp_path, episode_id="no-dup-resample")
        rec.start()
        agent = qwen_direct.QwenDirectLiveAgent(s, adapter=_StubAdapter(["done ok"]), idle_disconnect_s=None)
        agent.flywheel = rec
        agent.duplex = qwen_duplex.QwenDuplex(
            agent,
            SpeakerExecutionLock("sid", None),
            audio_gate.AudioGate(detector=None, allow_fallback=True),
            None,
        )
        try:
            # Feed 3 packets of 20ms @ 24kHz (960B each): must call resample_pcm16 ONCE per packet, not twice.
            for seq in range(1, 4):
                agent.feed_audio_packet(b"\x00" * 960, seq=seq, client_ts=seq * 0.02)
            assert calls == 3
        finally:
            await agent.close()
            await rec.close()
            await s.close()

    asyncio.run(run())


def test_dispatch_patch_changed_imagechops_and_stale_async_offload():
    # Identical images -> False
    a = Image.new("RGB", (64, 64), (200, 200, 200))
    b = a.copy()
    assert dispatch._patch_changed(a, b, single_point=True) is False

    # Narrow blinking caret (<=4px wide, <=68px) exempted on single_point=True, NOT on drag (single_point=False)
    caret = a.copy()
    ImageDraw.Draw(caret).rectangle((30, 20, 32, 36), fill=(10, 10, 10))
    assert dispatch._patch_changed(a, caret, single_point=True) is False
    assert dispatch._patch_changed(a, caret, single_point=False) is True

    # Wide UI mutation (>4px wide) always detected
    mutated = a.copy()
    ImageDraw.Draw(mutated).rectangle((10, 10, 40, 40), fill=(10, 10, 10))
    assert dispatch._patch_changed(a, mutated, single_point=True) is True

    # _stale_async offloads pixel comparison off the event loop
    async def run():
        loop_tid = threading.get_ident()
        seen_tids: list[int] = []
        orig_stale = dispatch.stale

        def spy_stale(cmd, frame, latest, now):
            seen_tids.append(threading.get_ident())
            return orig_stale(cmd, frame, latest, now)

        f1 = Frame(seq=1, t=1.0, width=100, height=100, jpeg=_make_jpeg((100, 100), (20, 20, 20)), meta={"display": 0})
        f2 = Frame(
            seq=2, t=1.1, width=100, height=100, jpeg=_make_jpeg((100, 100), (220, 220, 220)), meta={"display": 0}
        )
        cmd = parse_line("click 50 50")
        prev = dispatch.stale
        dispatch.stale = spy_stale
        try:
            assert await dispatch._stale_async(cmd, f1, f2, now=3.0) is True
            assert seen_tids and seen_tids[0] != loop_tid
        finally:
            dispatch.stale = prev

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Wave 2.2: Audio buffer OOM hard caps & O(N^2) copy elimination
# ---------------------------------------------------------------------------


def test_production_entrypoints_wire_oom_caps_while_unit_constructors_keep_none():
    async def run():
        from test_qwen_direct_session import _StubAdapter

        # ADR 0002: direct unit constructors keep unbounded None defaults.
        assert audio_gate.AudioGate(detector=None, allow_fallback=True).max_samples is None
        assert eou.EOUController().max_utterance_ms is None
        lt = lazy_transport.LazyTransport(SimpleNamespace(), ContextManager())
        assert lt._max_pending_bytes is None

        # Production wiring in QwenDuplex configures 600s utterance cap & 4 MiB LazyTransport backlog cap.
        s = _make_local_session()
        agent = qwen_direct.QwenDirectLiveAgent(s, adapter=_StubAdapter(["done ok"]), idle_disconnect_s=None)
        try:
            duplex = qwen_duplex.QwenDuplex(agent, SpeakerExecutionLock("sid", None), None, None)
            assert audio_gate.DEFAULT_PRODUCTION_MAX_UTTERANCE_MS == 600_000
            assert duplex.gate.max_samples == 16 * 600_000
            assert duplex.transport._max_pending_bytes == 4 * 1024 * 1024
            speech = qwen_duplex.Speech(agent._capture_authority(), (0, "1"), 0.0, False)
            assert speech.eou.max_utterance_ms == 600_000
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_lazy_transport_bounded_queue_raises_buffer_error(monkeypatch):
    async def run():
        monkeypatch.setattr(lazy_transport, "MAX_TURN_QUEUE_ITEMS", 4)
        gate_ev = asyncio.Event()

        async def slow_open(*args, **kwargs):
            await gate_ev.wait()

        adapter = SimpleNamespace(
            is_connected=False,
            open=slow_open,
            push_live_audio=AsyncMock(return_value=True),
            retire_socket=AsyncMock(),
            close=AsyncMock(),
        )
        lt = lazy_transport.LazyTransport(adapter, ContextManager())
        try:
            # First call spawns pump (which blocks in slow_open), remaining 2 fit before reserving commit slot.
            for seq in range(3):
                await lt.send(1, 1, seq * 320, b"\x00" * 640)
            with pytest.raises(BufferError, match="queue"):
                await lt.send(1, 1, 3 * 320, b"\x00" * 640)
        finally:
            gate_ev.set()
            await lt.close()

    asyncio.run(run())


def test_qwen_realtime_prestreamed_32mb_cap_raises_buffer_error():
    async def run():
        adapter = qwen_realtime.QwenRealtimeAdapter(
            api_key="test-key",
            max_prestreamed_bytes=4096,
        )
        assert qwen_realtime.MAX_PRESTREAMED_BYTES == 32 * 1024 * 1024

        class DummyWS:
            async def send(self, raw):
                pass

            async def close(self):
                pass

        adapter._ws = DummyWS()
        assert await adapter.push_live_audio(b"\x01" * 2048) is True
        assert await adapter.push_live_audio(b"\x02" * 2048) is True
        with pytest.raises(BufferError, match="prestreamed"):
            await adapter.push_live_audio(b"\x03" * 640)

    asyncio.run(run())


def test_flywheel_and_private_replay_bounded_queue_drops_oldest(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    async def run():
        # FlywheelRecorder: fill queue before starting worker so oldest records are dropped cleanly.
        rec = flywheel.FlywheelRecorder(root_dir=tmp_path, episode_id="cap-fw", max_queue_size=4)
        for i in range(10):
            rec.record_event("tick", {"i": i})
        assert rec.dropped_records == 6
        rec.start()
        await asyncio.sleep(0.02)  # let worker drain remaining 4 before close sentinel
        manifest = await rec.close()
        assert manifest["dropped_records"] == 6

        # PrivateReplay inherits bounded queue (default maxsize=256) + drop-oldest accounting.
        rep = private_replay.PrivateReplay(model="qwen", mode="drive", capture="screen")
        assert rep._queue.maxsize == 256
        for i in range(260):
            rep.detail("note", idx=i)
        assert rep.dropped_records == 4
        rep.start()
        await asyncio.sleep(0.05)
        manifest_pr = await rep.close()
        assert manifest_pr["dropped_records"] == 4

    asyncio.run(run())


def test_eou_probe_asr_sends_trailing_12s_window_only():
    ctrl = eou.EOUController(probe_window_bytes=eou.PROBE_ASR_WINDOW_BYTES)
    assert eou.PROBE_ASR_WINDOW_BYTES == 16000 * 2 * 12 == 384_000
    # Feed 20s of speech (1000 packets of 20ms @ 16kHz = 640_000 bytes), each marked distinctly.
    for i in range(1000):
        chunk = bytes([i % 251]) * 640
        ctrl.on_frame(voiced=True, chunk_ms=20, pcm_chunk=chunk, now_ts=i * 0.02, epoch=1, frame_ts=i * 0.02)
    # Feed silence >= probe_ms (200ms) to trigger probe_asr.
    probe_actions = []
    for j in range(15):
        ts = 20.0 + j * 0.02
        actions = ctrl.on_frame(voiced=False, chunk_ms=20, pcm_chunk=b"\x00" * 640, now_ts=ts, epoch=1, frame_ts=ts)
        probe_actions.extend(a for a in actions if a.kind == "probe_asr")
        if probe_actions:
            break
    assert probe_actions, "expected at least one probe_asr action"
    probe_pcm = probe_actions[0].pcm16
    assert len(probe_pcm) == eou.PROBE_ASR_WINDOW_BYTES
    assert probe_pcm == bytes(ctrl.pcm_buf[-eou.PROBE_ASR_WINDOW_BYTES :])
    # Full buffer still retained for commit_utterance (ADR 0002).
    assert len(ctrl.pcm_buf) > 640_000


# ---------------------------------------------------------------------------
# Wave 2.3: WS timeouts, 6x 3xx redirect blocking, reconnect storm convergence
# ---------------------------------------------------------------------------


def test_no_redirect_ws_connect_blocks_3xx_and_wired_across_all_6_sites():
    conn = _http.no_redirect_ws_connect("wss://example.com/ws")
    assert isinstance(conn, _http.NoRedirectWebSocketConnect)
    sentinel = RuntimeError("302 redirect")
    assert conn.process_redirect(sentinel) is sentinel

    # All 6 WebSocket call sites must bind to no_redirect_ws_connect.
    assert openai_realtime.connect is _http.no_redirect_ws_connect
    assert live_openai.connect is _http.no_redirect_ws_connect
    assert gemini_live.connect is _http.no_redirect_ws_connect
    assert interactions.connect is _http.no_redirect_ws_connect
    assert doubao_realtime.ws_connect is _http.no_redirect_ws_connect
    assert skydive_audio.ws_connect is _http.no_redirect_ws_connect


def test_openai_realtime_rejects_cleartext_non_loopback_base_url():
    with pytest.raises(ProviderError, match="https://|wss://|encrypted|loopback"):
        openai_realtime._validated_ws_url("http://evil.example.com/v1", "gpt-realtime")
    with pytest.raises(ProviderError, match="https://|wss://|encrypted|loopback"):
        openai_realtime._validated_ws_url("ws://evil.example.com/v1", "gpt-realtime")

    # Also verify stream() enforces it end-to-end before touching the network.
    async def run():
        prov = openai_realtime.OpenAIRealtime("gpt-realtime", api_key="sk-test", base_url="http://evil.example.com/v1")
        with pytest.raises(ProviderError):
            async for _ in prov.stream([]):
                pass

    asyncio.run(run())
    # Loopback cleartext remains permitted for local mock/dev servers.
    url = openai_realtime._validated_ws_url("http://127.0.0.1:8080/v1", "gpt-realtime")
    assert url.startswith("ws://127.0.0.1:8080/")


def test_ws_send_and_close_bounded_abort_transport_on_timeout():
    async def run():
        aborted = []

        class HangingWS:
            def __init__(self):
                self.transport = SimpleNamespace(abort=lambda: aborted.append("aborted"))

            async def send(self, data):
                await asyncio.sleep(5)

            async def close(self):
                await asyncio.sleep(5)

        ws = HangingWS()
        with pytest.raises(TimeoutError):
            await _http.ws_send_bounded(ws, "hello", timeout_s=0.02)
        assert aborted == ["aborted"]

        await _http.ws_close_bounded(ws, timeout_s=0.02)
        assert aborted == ["aborted", "aborted"]

    asyncio.run(run())


def test_lazy_transport_cancel_closes_old_socket_outside_lock():
    async def run():
        close_started = asyncio.Event()
        release_close = asyncio.Event()

        class SlowWS:
            def __init__(self):
                self.transport = SimpleNamespace(abort=lambda: None)

            async def close(self):
                close_started.set()
                await release_close.wait()

        class SlowCloseAdapter:
            def __init__(self):
                self._ws = SlowWS()
                self.is_connected = True

            def detach_socket(self, *, abort=False, preserve_goal=True):
                ws, self._ws = self._ws, None
                self.is_connected = False
                return ws

            async def open(self, system_prompt):
                self._ws = SlowWS()
                self.is_connected = True

            async def push_live_audio(self, pcm):
                return True

            async def retire_socket(self, *, abort=False, preserve_goal=True):
                close_started.set()
                await release_close.wait()

            async def close(self):
                self._ws = None
                self.is_connected = False

        adapter = SlowCloseAdapter()
        lt = lazy_transport.LazyTransport(adapter, ContextManager())
        await lt.send(1, 1, 0, b"\x00" * 640)
        cancel_task = asyncio.create_task(lt.cancel(1, "barge_in"))
        try:
            await asyncio.wait_for(close_started.wait(), timeout=1.0)
            # While the slow old socket close is still pending, _lock MUST NOT be held!
            assert not lt._lock.locked()
            async with asyncio.timeout(0.5):
                async with lt._lock:
                    assert lt._turn is None
        finally:
            release_close.set()
            await cancel_task
            await lt.close()

    asyncio.run(run())


def test_gemini_live_send_json_reads_ws_inside_send_lock():
    async def run():
        sess = gemini_live.GeminiLiveSession(model="gemini-live", api_key="test-key")
        sess._closed = True
        sess._ws = None
        with pytest.raises(ProviderError, match="not connected"):
            await sess._send_json({"ping": True})

        # Even if _ws becomes None while waiting on _send_lock, _send_json raises ProviderError (not AttributeError).
        sess._closed = False
        sess._ws = SimpleNamespace(send=AsyncMock())
        await sess._send_lock.acquire()
        send_task = asyncio.create_task(sess._send_json({"ping": True}))
        await asyncio.sleep(0)
        sess._ws = None
        sess._closed = True
        sess._send_lock.release()
        with pytest.raises(ProviderError, match="not connected"):
            await send_task

    asyncio.run(run())


def test_qwen_realtime_asr_transcribe_stream_total_timeout(monkeypatch):
    async def run():
        class StalledWS:
            def __init__(self):
                self.transport = SimpleNamespace(abort=lambda: None)

            async def send(self, data):
                pass

            async def recv(self):
                await asyncio.sleep(5)

            async def close(self):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        monkeypatch.setattr(skydive_audio, "ws_connect", lambda *a, **kw: StalledWS())
        asr = skydive_audio.QwenRealtimeASR(api_key="test-key")
        with pytest.raises(TimeoutError):
            await asr.transcribe_stream(b"\x00" * 640, total_timeout_s=0.05)

    asyncio.run(run())


def test_gemini_live_and_interactions_stop_on_unrecoverable_close_codes_and_reconnect_storm_with_backoff():
    async def run():
        now = [100.0]
        slept: list[float] = []
        connect_calls = 0

        sess = gemini_live.GeminiLiveSession(model="gemini-live", api_key="test-key", clock=lambda: now[0])
        sess.state.resumption_handle = "handle-1"
        sess.state.resumption_handle_at = 100.0

        async def fake_connect(*a, **kw):
            nonlocal connect_calls
            connect_calls += 1

        async def fake_wait_backoff(delay_s: float) -> bool:
            slept.append(delay_s)
            return True

        sess.connect = fake_connect
        sess._wait_backoff = fake_wait_backoff

        # 1. GeminiLiveSession: unrecoverable close codes 1003, 1008, 4001, 4401 abort immediately.
        for bad_code in (1003, 1008, 4001, 4401):
            assert await sess._rotate(close_code=bad_code) is False
        assert connect_calls == 0

        # Exponential backoff (0.5 -> 1.0 -> 2.0 -> 4.0) and storm cutoff on 5th disconnect within 60s.
        for _ in range(4):
            assert await sess._rotate(close_code=1006, proactive=False) is True
        assert slept == [0.5, 1.0, 2.0, 4.0]
        with pytest.raises(ProviderError, match="rapid disconnects"):
            await sess._rotate(close_code=1006, proactive=False)

        # 2. GeminiInteractionsBackend: unrecoverable codes & storm cutoff + exponential backoff.
        ib_slept: list[float] = []
        ib = interactions.GeminiInteractionsBackend(
            api_key="test-key",
            model="gemini-live-duplex-1",
            clock=lambda: now[0],
        )
        ib.interaction_id = "int-1"
        ib._attach = AsyncMock()

        async def fake_ib_backoff(delay_s: float) -> bool:
            ib_slept.append(delay_s)
            return True

        ib._wait_backoff = fake_ib_backoff

        for bad_code in (1003, 1008, 4004):
            assert await ib._reconnect(close_code=bad_code) is False
        assert ib._attach.await_count == 0

        for _ in range(4):
            assert await ib._reconnect(close_code=1006, proactive=False) is True
        assert ib_slept == [0.5, 1.0, 2.0, 4.0]
        with pytest.raises(ProviderError, match="rapid disconnects"):
            await ib._reconnect(close_code=1006, proactive=False)

        # Verify events() emits error + closed on unrecoverable 1008 without reconnecting.
        class Drop1008WS:
            async def recv(self):
                raise ConnectionClosedError(Close(1008, "policy violation"), None)

        ib._ws = Drop1008WS()
        ib._disconnect_times.clear()
        ib._attach.reset_mock()
        evs = [ev async for ev in ib.events()]
        assert [ev.kind for ev in evs] == ["error", "closed"]
        assert ib._attach.await_count == 0

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Wave 2.4: High-risk security & concurrency fixes
# ---------------------------------------------------------------------------


def test_qwen_direct_fast_lane_blocks_readonly_secondary_display():
    async def run():
        from test_qwen_direct_session import _StubAdapter

        s = _make_local_session()
        s.display_inbox = DisplayInbox(
            [
                {"id": 1, "origin": [0, 0], "scale": 2.0, "width_pt": 1280, "height_pt": 800},
                {"id": 2, "origin": [1280, 0], "scale": 2.0, "width_pt": 1280, "height_pt": 800},
            ]
        )
        # Foreground operational display is 1; latest frame came from read-only secondary display 2.
        s.display_inbox.foreground = 1
        ro_frame = Frame(
            seq=1,
            t=1.0,
            width=1280,
            height=800,
            jpeg=_make_jpeg((1280, 800)),
            meta={"display": 2},
        )
        s.ring.push(ro_frame)
        live_act_mock = AsyncMock(return_value=[("click 500 500", "ok")])
        s.live_act = live_act_mock

        agent = qwen_direct.QwenDirectLiveAgent(s, adapter=_StubAdapter(["done ok"]), idle_disconnect_s=None)
        try:
            handled = await agent._try_local_fast_lane(
                "向下滚动",
                pointer=(640, 400),
                text_input=True,
                readonly=False,
            )
            assert handled is True
            assert live_act_mock.await_count == 0
            assert agent.stats["readonly_blocks"] == 1
            assert agent.stats["last_error"] == "read_only_display"
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_qwen_duplex_committed_speech_survives_ambient_noise_open():
    async def run():
        from test_qwen_direct_session import _StubAdapter

        s = _make_local_session()
        s.ring.push(Frame(seq=1, t=1.0, width=320, height=240, jpeg=_make_jpeg(), meta={}))
        agent = qwen_direct.QwenDirectLiveAgent(s, adapter=_StubAdapter(["done ok"]), idle_disconnect_s=None)

        asr_started = asyncio.Event()
        release_asr = asyncio.Event()

        class SlowRecognizer:
            async def transcribe(self, pcm, rate):
                asr_started.set()
                await release_asr.wait()
                return "点击确定"

        duplex = qwen_duplex.QwenDuplex(
            agent,
            SpeakerExecutionLock("sid", None),
            None,
            SlowRecognizer(),
        )
        agent.duplex = duplex
        try:
            # Speech 1 finishes and enters finish() (COMMITTED, awaiting local ASR while busy).
            c1 = qwen_duplex.Speech(agent._capture_authority(), (0, "1"), 1.0, busy=True)
            c1.eou.on_frame(voiced=True, chunk_ms=20, pcm_chunk=b"\x10\x00" * 320, now_ts=1.0, epoch=1, frame_ts=1.0)
            c1.eou.commit()
            duplex.current = c1
            finish_task = asyncio.create_task(duplex.finish(c1))
            await asyncio.wait_for(asr_started.wait(), timeout=1.0)

            # Speech 1 is now in `duplex.finishing`, NOT `duplex.current`.
            assert duplex.finishing is c1
            assert duplex.current is None

            # Ambient noise opens a new gate while c1 is still awaiting ASR:
            # reset_candidate("superseded", include_finishing=False) MUST NOT cancel c1!
            duplex.reset_candidate("superseded", include_finishing=False)
            assert duplex.finishing is c1
            noise = qwen_duplex.Speech(agent._capture_authority(), (0, "2"), 1.2, busy=True)
            duplex.put("begin", noise)
            assert duplex.finishing is c1

            # Release ASR -> c1 finishes cleanly and is NOT swallowed as superseded.
            release_asr.set()
            await asyncio.wait_for(finish_task, timeout=1.0)
            assert not agent._queue.empty()
        finally:
            release_asr.set()
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_session_stop_and_close_timeouts_guard_refresh_and_pending_futures(monkeypatch, caplog):
    async def run():
        monkeypatch.setattr(session_mod, "STOP_CANCEL_WAIT_TIMEOUT_S", 0.05)
        monkeypatch.setattr(session_mod, "CLOSE_DRAIN_WRITES_TIMEOUT_S", 0.05)

        s = _make_local_session()
        stop_release = asyncio.Event()

        async def stubborn_job():
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                await stop_release.wait()

        s.job = asyncio.create_task(stubborn_job())
        await asyncio.sleep(0)

        with caplog.at_level(logging.WARNING, logger="freefall.server.session"):
            await asyncio.wait_for(s.stop(notify=False), timeout=1.0)
        assert any("session_stop_cancel_timeout" in r.getMessage() for r in caplog.records)
        stop_release.set()

        # Prepare hanging live_write, active guard_refresh, and unfinished pending Future.
        write_release = asyncio.Event()

        async def hung_write():
            await write_release.wait()

        w_task = asyncio.create_task(hung_write())
        s._live_writes.add(w_task)
        guard_task = asyncio.create_task(asyncio.sleep(10))
        s.guard_refresh = guard_task
        pending_fut = asyncio.get_running_loop().create_future()
        s.pending["req-1"] = pending_fut

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="freefall.server.session"):
            await asyncio.wait_for(s.close(), timeout=1.0)

        assert any("session_close_drain_timeout" in r.getMessage() for r in caplog.records)
        assert guard_task.cancelled()
        assert s.guard_refresh is None
        assert pending_fut.cancelled()
        assert not s.pending
        write_release.set()
        await asyncio.gather(w_task, return_exceptions=True)

    asyncio.run(run())


def test_session_insert_answer_and_call_act_do_not_overwrite_label_after_stop_or_close():
    async def run():
        s = _make_local_session()
        labels: list[str] = []

        async def spy_label(text, **kw):
            labels.append(text)

        async def noop_fresh():
            return None

        s.label = spy_label
        s.fresh = noop_fresh

        # 1. insert_answer stopped mid-flight must NOT overwrite label back to "Listening".
        async def fake_raw_stop(lines):
            s.stopping = True
            return ["type hi (ok)"]

        s.brain = lambda direct=False: SimpleNamespace(raw=fake_raw_stop)
        s.ring.push(Frame(seq=1, t=1.0, width=100, height=100, jpeg=_make_jpeg((100, 100)), meta={}))
        job = await s.insert_answer("hello")
        await job
        assert "Listening" not in labels

        # 2. call("act") when session closes mid-flight must NOT emit "Listening".
        s.stopping = False
        labels.clear()

        async def fake_raw_close(lines):
            s._closed = True
            return ["click 50 50 (ok)"]

        s.brain = lambda direct=False: SimpleNamespace(raw=fake_raw_close)
        await s.call("act", lines=["click 50 50"])
        assert "Listening" not in labels
        await s.close()

    asyncio.run(run())


def test_session_call_strict_arg_whitelist_blocks_key_injection():
    async def run():
        s = _make_local_session()
        try:
            with pytest.raises(ValueError, match="unexpected argument"):
                await s.call("run_task", text="open notes", key="injected-key")
            with pytest.raises(ValueError, match="unexpected argument"):
                await s.call("run_task", text="open notes", voice_turn=True)
            with pytest.raises(ValueError, match="unexpected argument"):
                await s.call("stop", bogus=1)
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions only")
def test_cold_memory_store_hardens_parent_dir_and_wal_shm_permissions(tmp_path):
    parent = tmp_path / "cold_mem"
    parent.mkdir(mode=0o755)
    os.chmod(parent, 0o755)
    db_path = parent / "memory.db"
    store = ColdMemoryStore(db_path)
    try:
        store.upsert_task("t1", "demo")
        assert stat.S_IMODE(parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
        for suffix in ("-wal", "-shm"):
            sidecar = Path(f"{db_path}{suffix}")
            if sidecar.exists():
                assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600
    finally:
        store.close()


def test_speaker_profile_keychain_declares_64bit_safe_ctypes_signatures(monkeypatch):
    class FakeFunc:
        def __init__(self):
            self.argtypes = None
            self.restype = None

    class FakeLib:
        def __init__(self):
            self._funcs: dict[str, FakeFunc] = {}

        def __getattr__(self, name):
            return self._funcs.setdefault(name, FakeFunc())

    libs: dict[str, FakeLib] = {}

    def fake_cdll(path: str):
        lib = FakeLib()
        libs[path] = lib
        return lib

    monkeypatch.setattr(ct, "CDLL", fake_cdll)
    backend = KeychainProfileBackend()
    sec = backend._sec
    cf = backend._cf

    for name in (
        "SecKeychainFindGenericPassword",
        "SecKeychainAddGenericPassword",
        "SecKeychainItemModifyAttributesAndData",
        "SecKeychainItemDelete",
        "SecKeychainItemFreeContent",
    ):
        fn = sec._funcs[name]
        assert fn.argtypes is not None and len(fn.argtypes) >= 1
        assert fn.restype is ct.c_int32
    assert cf._funcs["CFRelease"].argtypes == [ct.c_void_p]
    assert cf._funcs["CFRelease"].restype is None


def test_seed_realtime_replies_seen_lru_eviction(monkeypatch):
    monkeypatch.setattr(seed_realtime, "_MAX_IDS", 4)
    replies = seed_realtime._Replies()
    assert isinstance(replies.seen, OrderedDict)
    assert replies.remember("event", "e1") is True
    assert replies.remember("event", "e2") is True
    assert replies.remember("event", "e3") is True
    assert replies.remember("event", "e4") is True
    # Duplicate still detected and refreshed in LRU.
    assert replies.remember("event", "e1") is False
    # 5th unique ID evicts oldest ("e2"), never raises ValueError.
    assert replies.remember("event", "e5") is True
    assert ("event", "e2") not in replies.seen
    assert ("event", "e1") in replies.seen
    assert len(replies.seen) == 4


def test_config_rejects_non_finite_floats_and_cwd_untrusted_resource_knobs(tmp_path, monkeypatch, capsys):
    bad_toml = tmp_path / "bad.toml"
    for bad_val in ("nan", "inf", "-inf"):
        bad_toml.write_text(f"fps = {bad_val}\n", encoding="utf-8")
        with pytest.raises(config.ConfigError, match="finite"):
            config.load_config(bad_toml)

    monkeypatch.setattr(config, "CONFIG_PATHS", [config.CWD_CONFIG])
    monkeypatch.chdir(tmp_path)
    (tmp_path / "stardive.toml").write_text(
        "max_tokens = 99999\nmax_turns = 99\nmax_seconds = 99999\n"
        "ring_size = 500\nfps = 30.0\nmax_edge = 4096\njpeg_quality = 65\n",
        encoding="utf-8",
    )
    cfg = config.load_config()
    defaults = Config()
    for key in ("max_tokens", "max_turns", "max_seconds", "ring_size", "fps", "max_edge"):
        assert key in config.CWD_CONFIG_UNTRUSTED
        assert getattr(cfg, key) == getattr(defaults, key)
    assert cfg.jpeg_quality == 65
    err = capsys.readouterr().err
    assert "ignoring" in err and "max_tokens" in err and "max_turns" in err


def test_cli_serve_rejects_non_loopback_unless_allow_remote_and_owner_token(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_config_from_args", lambda args: Config(decider="local", stt="off"))
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)
    monkeypatch.delenv("FREEFALL_EXIT_WITH_APP", raising=False)
    monkeypatch.delenv("FREEFALL_OWNER_TOKEN", raising=False)
    monkeypatch.setattr("socket.getaddrinfo", lambda *a, **kw: [])

    # 1. Non-loopback without --allow-remote -> rejected (exit 2).
    rc = cli.main(["serve", "--host", "0.0.0.0", "--port", "8765"])
    assert rc == 2
    assert "--allow-remote" in capsys.readouterr().err

    # 2. Non-loopback with --allow-remote but missing/short FREEFALL_OWNER_TOKEN -> rejected (exit 2).
    monkeypatch.setenv("FREEFALL_OWNER_TOKEN", "too-short")
    rc = cli.main(["serve", "--host", "0.0.0.0", "--port", "8765", "--allow-remote"])
    assert rc == 2
    assert "FREEFALL_OWNER_TOKEN" in capsys.readouterr().err

    # 3. Non-loopback with --allow-remote AND >=32-char FREEFALL_OWNER_TOKEN -> proceeds to serve().
    monkeypatch.setenv("FREEFALL_OWNER_TOKEN", "a" * 40)
    called: list[tuple[str, int]] = []

    async def fake_serve(host, port, cfg, on_ready=None):
        called.append((host, port))

    monkeypatch.setattr("freefall.server.serve", fake_serve)
    rc = cli.main(["serve", "--host", "0.0.0.0", "--port", "8765", "--allow-remote"])
    assert rc == 0
    assert called == [("0.0.0.0", 8765)]


# ---------------------------------------------------------------------------
# Wave 3.5: Redaction engine upgrade & agent_trace integration
# ---------------------------------------------------------------------------


def test_redact_single_quoted_dicts_new_keys_and_linear_time_no_redos():
    payload = (
        "{'refresh_token': 'rt_live_9876543210abcdef', "
        "'id_token': 'eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig1234567890', "
        "'client_secret': 'cs_secret_value_12345', "
        "'password': 'SuperSecretPassword!9', "
        "'cookie': 'session_id=abc123; sid=xyz789', "
        "'set-cookie': 'auth=tok987; HttpOnly; Secure'}"
    )
    out = redact.redact(payload)
    for secret in (
        "rt_live_9876543210abcdef",
        "eyJhbGciOiJSUzI1NiJ9",
        "cs_secret_value_12345",
        "SuperSecretPassword!9",
        "session_id=abc123",
        "auth=tok987",
    ):
        assert secret not in out
    assert redact.MARK in out

    # Adversarial long whitespace / repeated tokens must stay linear (<0.5s, no ReDoS).
    evil = "refresh_token" + (" " * 50_000) + "!\n" + "cookie" + (" " * 50_000) + "!\n" + ("a" * 50_000)
    t0 = time.monotonic()
    redact.redact(evil)
    assert time.monotonic() - t0 < 0.5


def test_agent_trace_scrub_diagnostic_line_reuses_redact_for_jwt_cloud_keys_and_refresh_token():
    jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ1c2VyMTIzIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    aws_key = "AKIAIOSFODNN7EXAMPLE"
    gh_tok = "ghp_1234567890abcdefghijklmnopqrstuvwxyz"
    raw = (
        f"agent.trace ev=step err=auth_fail jwt={jwt} aws={aws_key} "
        f"gh={gh_tok} 'refresh_token': 'rt_secret_abcdef123456'"
    )
    cleaned = agent_trace._scrub_diagnostic_line(raw)
    assert jwt not in cleaned
    assert aws_key not in cleaned
    assert gh_tok not in cleaned
    assert "rt_secret_abcdef123456" not in cleaned
    assert redact.MARK in cleaned


# ---------------------------------------------------------------------------
# Wave 3.6: Structured redacted logging & event-loop lag watchdog
# ---------------------------------------------------------------------------


def test_structured_redacted_logging_across_core_modules(tmp_path, monkeypatch, caplog):
    # 1. safety/gate.py: decider failure & confirm callback exception logged without leaking user text/secrets.
    async def run_gate():
        class BrokenDecider:
            name = "broken"

            async def decide(self, *args, **kwargs):
                raise RuntimeError("upstream bearer sk-secret1234567890123456")

        async def broken_confirm(cmd, verdict):
            raise RuntimeError("confirm boom")

        g = gate.SafetyGate(decider=BrokenDecider(), confirm=broken_confirm, fast_path=False)
        cmd = parse_line('type "my_private_secret_text"')
        frame = Frame(seq=1, t=1.0, width=100, height=100, jpeg=_make_jpeg((100, 100)), meta={})
        with caplog.at_level(logging.WARNING, logger="freefall.safety.gate"):
            res = await g.check(cmd, frame, "my_private_secret_text")
        assert res.action in ("allow", "confirm", "deny")
        msgs = [r.getMessage() for r in caplog.records if r.name == "freefall.safety.gate"]
        assert any("safety_decider_failed" in m for m in msgs)
        assert all("sk-secret1234567890123456" not in m and "my_private_secret_text" not in m for m in msgs)

    asyncio.run(run_gate())

    # 2. raixis_auth.py: Keychain exit 44 is silent; non-44 logs warning; insecure file perms log warning.
    caplog.clear()
    kc = raixis_auth.MacOSKeychainStore(service="test.svc", account="test.acc")
    with caplog.at_level(logging.WARNING, logger="freefall.raixis_auth"):
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(a[0], 44, stdout="", stderr="not found"),
        )
        assert kc.load() is None
        assert not [r for r in caplog.records if r.name == "freefall.raixis_auth"]

        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(a[0], 36, stdout="", stderr="user interaction not allowed"),
        )
        assert kc.load() is None
        msgs = [r.getMessage() for r in caplog.records if r.name == "freefall.raixis_auth"]
        assert any("raixis_keychain_load_failed" in m and "returncode=36" in m for m in msgs)

    if os.name == "posix":
        caplog.clear()
        cred = tmp_path / "cred.json"
        cred.write_text('{"access_token":"secret"}', encoding="utf-8")
        os.chmod(cred, 0o644)
        fs = raixis_auth.FileCredentialStore(cred)
        with caplog.at_level(logging.WARNING, logger="freefall.raixis_auth"):
            assert fs.load() is None
        msgs = [r.getMessage() for r in caplog.records if r.name == "freefall.raixis_auth"]
        assert any("raixis_cred_file_refused" in m and "insecure_permissions" in m for m in msgs)

    # 3. audio_gate.py: drop_stale emits structured warning.
    caplog.clear()
    t = [10.0]
    ag = audio_gate.AudioGate(detector=None, allow_fallback=True, clock=lambda: t[0])
    with caplog.at_level(logging.WARNING, logger="freefall.skydive.audio_gate"):
        evs = ag.feed_packet(b"\x00" * 640, client_ts=1.0)
    assert any(e.kind == "drop_stale" for e in evs)
    assert any("audio_gate_drop" in r.getMessage() and "kind=drop_stale" in r.getMessage() for r in caplog.records)

    # 4. eou.py: commit emits structured info log without leaking transcript text.
    caplog.clear()
    ctrl = eou.EOUController()
    ctrl.on_frame(voiced=True, chunk_ms=20, pcm_chunk=b"\x01\x00" * 320, now_ts=1.0, epoch=1, frame_ts=1.0)
    with caplog.at_level(logging.INFO, logger="freefall.skydive.eou"):
        ctrl.commit()
    assert any("eou_commit" in r.getMessage() for r in caplog.records)

    # 5. arbiter.py: decide emits structured branch/epoch log without leaking user utterance text.
    caplog.clear()
    arb = arbiter.BargeInArbiter()
    with caplog.at_level(logging.INFO, logger="freefall.skydive.arbiter"):
        dec = arb.decide("帮我打开秘密文档", is_busy=True, has_active_goal=True, epoch=3, speech_ts=1.0, frame_ts=1.0)
    assert dec.branch
    arb_msgs = [r.getMessage() for r in caplog.records if r.name == "freefall.skydive.arbiter"]
    assert any("arbiter_decision" in m and "epoch=3" in m for m in arb_msgs)
    assert all("秘密文档" not in m for m in arb_msgs)

    # 6. speaker_lock.py: rejection emits structured log with reason & duration, no raw audio/text.
    try:
        import numpy as np
    except ImportError:
        np = None

    if np is not None:

        async def run_speaker():
            caplog.clear()
            owner_vec = np.zeros(DIM, dtype=np.float32)
            owner_vec[0] = 1.0
            other_vec = np.zeros(DIM, dtype=np.float32)
            other_vec[1] = 1.0
            profile = SpeakerProfileRecord(version=1, model_sha256=MODEL_SHA256, enabled=True, vector=owner_vec)

            class StubEncoder:
                def extract_16k(self, samples, *, minimum_s=None):
                    return other_vec

            lock = SpeakerExecutionLock("sid", profile, encoder=StubEncoder())
            lock.begin_utterance(1, "42")
            with caplog.at_level(logging.INFO, logger="freefall.live.speaker_lock"):
                res = await lock.feed_16k(1, "42", b"\x10\x00" * 16000, voiced=True, final=True)
            assert res == "cancel_to_closed"
            spk_msgs = [r.getMessage() for r in caplog.records if r.name == "freefall.live.speaker_lock"]
            assert any("speaker_lock_rejected" in m and "reason=mismatch" in m for m in spk_msgs)

        asyncio.run(run_speaker())

    # 7. lazy_transport.py: dial & cancel emit structured timing and reason logs.
    async def run_lt_logs():
        caplog.clear()
        adapter = SimpleNamespace(
            is_connected=False,
            _ws=None,
            open=AsyncMock(),
            push_live_audio=AsyncMock(return_value=True),
            retire_socket=AsyncMock(),
            close=AsyncMock(),
        )
        lt = lazy_transport.LazyTransport(adapter, ContextManager())
        with caplog.at_level(logging.INFO, logger="freefall.skydive.lazy_transport"):
            await lt.send(1, 1, 0, b"\x00" * 640)
            await asyncio.sleep(0.02)
            await lt.cancel(1, "user_barge_in")
            await lt.close()
        lt_msgs = [r.getMessage() for r in caplog.records if r.name == "freefall.skydive.lazy_transport"]
        assert any("lazy_transport_connected" in m and "dial_ms=" in m for m in lt_msgs)
        assert any("lazy_transport_cancel" in m and "reason=user_barge_in" in m for m in lt_msgs)

    asyncio.run(run_lt_logs())

    # 8. seed_realtime.py: WebSocket close error emits redacted close code/reason log.
    async def run_seed_logs():
        caplog.clear()
        backend = seed_realtime.SeedRealtimeBackend(api_key="sk-seedsecret9876543210")

        class DropWS:
            async def recv(self):
                raise ConnectionClosedError(
                    Close(1008, "policy denied sk-seedsecret9876543210"),
                    None,
                )

        backend._ws = DropWS()
        with caplog.at_level(logging.WARNING, logger="freefall.live.seed_realtime"):
            evs = [ev async for ev in backend.events()]
        assert any(ev.kind == "error" for ev in evs)
        seed_msgs = [r.getMessage() for r in caplog.records if r.name == "freefall.live.seed_realtime"]
        assert any("seed_realtime_ws_closed" in m and "code=1008" in m for m in seed_msgs)
        assert all("sk-seedsecret9876543210" not in m for m in seed_msgs)

    asyncio.run(run_seed_logs())


def test_session_event_loop_lag_watchdog_warns_throttled_and_cancels_cleanly(caplog):
    async def run():
        s = _make_local_session()
        task = s._start_loop_lag_watchdog(interval_s=0.02, threshold_s=0.05, throttle_s=5.0)
        assert task is not None
        try:
            with caplog.at_level(logging.WARNING, logger="freefall.server.session"):
                await asyncio.sleep(0.01)
                # Intentionally block the event loop once (>50ms threshold) to trigger lag warning.
                time.sleep(0.09)
                await asyncio.sleep(0.04)
                # Second lag within throttle window (5.0s) must be throttled to 1 warning.
                time.sleep(0.09)
                await asyncio.sleep(0.04)
            lag_msgs = [
                r.getMessage()
                for r in caplog.records
                if r.name == "freefall.server.session" and "event_loop_lag" in r.getMessage()
            ]
            assert len(lag_msgs) == 1
            assert f"session_id={s.id}" in lag_msgs[0]
        finally:
            await s.close()
        assert task.done()
        assert s._lag_watchdog is None

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Code-Review Follow-up Regressions (6 Blocking + 6 Non-blocking)
# ---------------------------------------------------------------------------


def test_lazy_transport_cancel_during_open_does_not_retire_new_turn_ws(monkeypatch):
    async def run():
        open1_started = asyncio.Event()
        release_open1 = asyncio.Event()
        ws2 = SimpleNamespace(name="ws2", transport=SimpleNamespace(abort=lambda: None), close=AsyncMock())
        retired_sockets: list[object] = []

        class RacingAdapter:
            def __init__(self):
                self._ws = None
                self.open_calls = 0

            async def open(self, system_prompt):
                self.open_calls += 1
                if self.open_calls == 1:
                    open1_started.set()
                    try:
                        await release_open1.wait()
                    except asyncio.CancelledError:
                        # Simulate delayed cancellation teardown after turn 2 has already opened ws2.
                        await asyncio.sleep(0.02)
                        raise
                else:
                    self._ws = ws2

            async def push_live_audio(self, pcm):
                return self._ws is ws2

            async def retire_socket(self, *, abort=False, preserve_goal=True):
                retired_sockets.append(self._ws)
                self._ws = None

            async def close(self):
                self._ws = None

        adapter = RacingAdapter()
        lt = lazy_transport.LazyTransport(adapter, ContextManager())
        try:
            await lt.send(1, 1, 0, b"\x00" * 640)
            await asyncio.wait_for(open1_started.wait(), timeout=1.0)
            # Turn 1 is still inside open() (t1.ws is None). Cancel turn 1, then immediately start turn 2.
            cancel_task = asyncio.create_task(lt.cancel(1, "barge_in"))
            await asyncio.sleep(0)
            await lt.send(2, 2, 0, b"\x00" * 640)
            await asyncio.sleep(0.04)
            await cancel_task
            assert adapter._ws is ws2
            assert ws2 not in retired_sockets
        finally:
            release_open1.set()
            await lt.close()

        # Also verify QwenRealtimeAdapter._connect() never retires a newer self._ws on local handshake failure.
        aborted: list[str] = []
        ws1 = SimpleNamespace(
            transport=SimpleNamespace(abort=lambda: aborted.append("ws1")),
            recv=AsyncMock(side_effect=asyncio.CancelledError),
            close=AsyncMock(),
        )
        ws_newer = SimpleNamespace(transport=SimpleNamespace(abort=lambda: aborted.append("ws_newer")))
        qr = qwen_realtime.QwenRealtimeAdapter(api_key="test-key")
        qr._dial = AsyncMock(return_value=ws1)

        async def hijack_wait(ws, expected, *args, **kwargs):
            qr._ws = ws_newer
            raise asyncio.CancelledError

        monkeypatch.setattr(qwen_realtime, "wait_for_qwen_session", hijack_wait)
        with pytest.raises(asyncio.CancelledError):
            await qr._connect("sys")
        assert qr._ws is ws_newer
        assert aborted == ["ws1"]

    asyncio.run(run())


def test_lazy_transport_clear_uncommitted_audio_does_not_clear_concurrent_new_turn():
    async def run():
        events: list[str] = []
        clear_entered = asyncio.Event()
        release_clear = asyncio.Event()
        warm_ws = SimpleNamespace(transport=SimpleNamespace(abort=lambda: None), close=AsyncMock())

        class WarmAdapter:
            def __init__(self):
                self._ws = warm_ws

            async def open(self, system_prompt):
                self._ws = warm_ws

            async def push_live_audio(self, pcm):
                events.append(f"push:{len(pcm)}")
                return True

            async def clear_live_audio(self):
                events.append("clear_start")
                clear_entered.set()
                await release_clear.wait()
                events.append("clear_end")

            async def retire_socket(self, *, abort=False, preserve_goal=True):
                self._ws = None

            async def close(self):
                self._ws = None

        adapter = WarmAdapter()
        lt = lazy_transport.LazyTransport(adapter, ContextManager())
        try:
            await lt.send(1, 1, 0, b"\x00" * 640)
            await asyncio.sleep(0.01)
            clear_task = asyncio.create_task(lt.clear_uncommitted_audio(1))
            await asyncio.wait_for(clear_entered.wait(), timeout=1.0)
            # Concurrent turn 2 attempts to send while clear_live_audio() is still running:
            # clear_uncommitted_audio holds self._lock until clear_live_audio() completes.
            send2_task = asyncio.create_task(lt.send(2, 2, 0, b"\x01" * 1280))
            await asyncio.sleep(0.02)
            assert not send2_task.done()
            release_clear.set()
            await asyncio.gather(clear_task, send2_task)
            await asyncio.sleep(0.02)
            assert events.index("clear_end") < events.index("push:1280")
        finally:
            release_clear.set()
            await lt.close()

    asyncio.run(run())


def test_qwen_duplex_reset_candidate_preserving_finishing_releases_dropped_begin_holds():
    async def run():
        from test_qwen_direct_session import _StubAdapter

        s = _make_local_session()
        s.ring.push(Frame(seq=1, t=1.0, width=320, height=240, jpeg=_make_jpeg(), meta={}))
        agent = qwen_direct.QwenDirectLiveAgent(s, adapter=_StubAdapter(["done ok"]), idle_disconnect_s=None)
        asr_started = asyncio.Event()
        release_asr = asyncio.Event()

        class SlowRecognizer:
            async def transcribe(self, pcm, rate):
                asr_started.set()
                await release_asr.wait()
                return "点击保存"

        duplex = qwen_duplex.QwenDuplex(agent, SpeakerExecutionLock("sid", None), None, SlowRecognizer())
        agent.duplex = duplex
        try:
            c1 = qwen_duplex.Speech(agent._capture_authority(), (0, "1"), 1.0, busy=True)
            c1.eou.on_frame(voiced=True, chunk_ms=20, pcm_chunk=b"\x10\x00" * 320, now_ts=1.0, epoch=1, frame_ts=1.0)
            c1.eou.commit()
            duplex.holds.add(1)
            agent._speech_ready.clear()
            duplex.current = c1
            finish_task = asyncio.create_task(duplex.finish(c1))
            await asyncio.wait_for(asr_started.wait(), timeout=1.0)

            # Queue a second busy speech ("begin") that adds hold=2 and clears _speech_ready.
            c2 = qwen_duplex.Speech(agent._capture_authority(), (0, "2"), 1.2, busy=True)
            duplex.holds.add(2)
            agent._speech_ready.clear()
            duplex.events.put_nowait(("begin", c2))

            # Reset candidate while preserving finishing: MUST discard hold=2 from the dropped begin!
            duplex.reset_candidate("drop_stale", include_finishing=False)
            assert 2 not in duplex.holds
            assert duplex.finishing is c1

            release_asr.set()
            await asyncio.wait_for(finish_task, timeout=1.0)
            assert not duplex.holds
            assert agent._speech_ready.is_set()
        finally:
            release_asr.set()
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_qwen_direct_discard_audio_and_pause_audio_cancel_finishing_utterance():
    async def run():
        from test_qwen_direct_session import _StubAdapter

        for action in ("discard", "pause"):
            s = _make_local_session()
            s.ring.push(Frame(seq=1, t=1.0, width=320, height=240, jpeg=_make_jpeg(), meta={}))
            agent = qwen_direct.QwenDirectLiveAgent(s, adapter=_StubAdapter(["done ok"]), idle_disconnect_s=None)
            asr_started = asyncio.Event()
            release_asr = asyncio.Event()

            class SlowRecognizer:
                def __init__(self, started: asyncio.Event, release: asyncio.Event) -> None:
                    self._started = started
                    self._release = release

                async def transcribe(self, pcm, rate):
                    self._started.set()
                    await self._release.wait()
                    return "改成另一个目标"

            duplex = qwen_duplex.QwenDuplex(
                agent, SpeakerExecutionLock("sid", None), None, SlowRecognizer(asr_started, release_asr)
            )
            agent.duplex = duplex
            active_turn = asyncio.create_task(asyncio.sleep(5))
            agent._active_turn = active_turn
            try:
                c1 = qwen_duplex.Speech(agent._capture_authority(), (0, "1"), 1.0, busy=True)
                c1.eou.on_frame(
                    voiced=True, chunk_ms=20, pcm_chunk=b"\x10\x00" * 320, now_ts=1.0, epoch=1, frame_ts=1.0
                )
                c1.eou.commit()
                duplex.current = c1
                duplex.worker = asyncio.create_task(duplex.finish(c1))
                await asyncio.wait_for(asr_started.wait(), timeout=1.0)
                assert duplex.finishing is c1
                assert agent._is_speaking() is True

                if action == "discard":
                    agent.discard_audio()
                else:
                    assert agent.pause_audio() is True

                assert duplex.finishing is None
                assert agent._is_speaking() is False
                release_asr.set()
                await asyncio.sleep(0.02)
                assert agent._queue.empty()
                assert agent.stats["barge_ins"] == 0
            finally:
                release_asr.set()
                active_turn.cancel()
                await asyncio.gather(active_turn, return_exceptions=True)
                await agent.close()
                await s.close()

    asyncio.run(run())


def test_lazy_transport_send_buffer_error_leaves_no_zombie_turn():
    async def run():
        gate_ev = asyncio.Event()
        pushed: list[bytes] = []

        class GatedAdapter:
            def __init__(self):
                self._ws = None

            async def open(self, system_prompt):
                await gate_ev.wait()
                self._ws = object()

            async def push_live_audio(self, pcm):
                pushed.append(pcm)
                return True

            async def retire_socket(self, *, abort=False, preserve_goal=True):
                self._ws = None

            async def close(self):
                self._ws = None

        adapter = GatedAdapter()
        lt = lazy_transport.LazyTransport(adapter, ContextManager(), max_pending_bytes=2048)
        try:
            # 1. Oversized first packet raises BufferError BEFORE _begin(); no zombie _Turn left behind.
            with pytest.raises(BufferError, match="backlog"):
                await lt.send(1, 1, 0, b"\x00" * 4096)
            assert lt._turn is None

            # 2. Same key (1, 1) still works cleanly with valid chunk, then overflows on 2nd oversized push.
            await lt.send(1, 1, 0, b"\x01" * 1024)
            with pytest.raises(BufferError, match="backlog"):
                await lt.send(1, 1, 512, b"\x02" * 2048)
            assert lt._turn is None

            # 3. Subsequent turn (2, 2) starts and pumps cleanly with zero zombie residue.
            gate_ev.set()
            await lt.send(2, 2, 0, b"\x03" * 1024)
            await asyncio.sleep(0.02)
            assert pushed == [b"\x03" * 1024]
        finally:
            gate_ev.set()
            await lt.close()

    asyncio.run(run())


def test_qwen_duplex_stream_non_prestreamed_over_4mib_long_speech_succeeds():
    async def run():
        from test_qwen_direct_session import _StubAdapter

        pushed_total = 0

        class StreamingStubAdapter(_StubAdapter):
            def __init__(self):
                super().__init__(["done long dictation\n"])
                self._ws = None

            async def open(self, system_prompt):
                self._ws = object()

            async def push_live_audio(self, pcm):
                nonlocal pushed_total
                pushed_total += len(pcm)
                return True

            async def retire_socket(self, *, abort=False, preserve_goal=True):
                self._ws = None

            async def close(self):
                self._ws = None

        # Mark native stream path by overriding stream_turn only via QwenRealtimeAdapter-like signature.
        s = _make_local_session()
        adapter = StreamingStubAdapter()
        agent = qwen_direct.QwenDirectLiveAgent(s, adapter=adapter, idle_disconnect_s=None)
        duplex = qwen_duplex.QwenDuplex(agent, SpeakerExecutionLock("sid", None), None, None)
        duplex.native_stream = True
        # Use a tight 256 KiB cap and push 1 MiB non-prestreamed PCM (4x the cap) to exercise streaming backpressure.
        duplex.transport._max_pending_bytes = 256 * 1024
        agent.duplex = duplex
        long_pcm = b"\x01\x02" * (512 * 1024)  # 1 MiB (>4x backlog cap)

        async def fake_commit(epoch, uid, **kwargs):
            # Ensure pump drains all queued audio chunks before finishing.
            t = duplex.transport._turn
            assert t is not None
            await asyncio.sleep(0.02)
            assert t.size == len(long_pcm)
            on_delta = kwargs.get("on_delta")
            if on_delta:
                res = on_delta("done ok\n")
                if res is not None:
                    await res
            duplex.transport._turn = None

        duplex.transport.commit = fake_commit
        try:
            out = []
            async for delta in duplex.stream(
                {"audio_pcm": long_pcm, "frame": None, "user_text": ""},
                agent._capture_authority(),
            ):
                out.append(delta)
            assert "".join(out) == "done ok\n"
            assert pushed_total == len(long_pcm)
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_doubao_realtime_uses_ws_send_bounded_on_all_sends(monkeypatch):
    async def run():
        aborted: list[str] = []

        class HangingWS:
            def __init__(self):
                self.transport = SimpleNamespace(abort=lambda: aborted.append("aborted"))

            async def send(self, data):
                await asyncio.sleep(5)

            async def recv(self):
                await asyncio.sleep(5)

            async def close(self):
                pass

        monkeypatch.setattr(doubao_realtime, "WS_SEND_TIMEOUT_S", 0.02)
        monkeypatch.setattr(doubao_realtime, "ws_connect", AsyncMock(return_value=HangingWS()))
        adapter = doubao_realtime.DoubaoSeedRealtimeAdapter(api_key="test-key")
        with pytest.raises(TimeoutError):
            await adapter.open("sys")
        assert "aborted" in aborted

    asyncio.run(run())


@pytest.mark.skipif(os.name != "posix", reason="Unix sockets only")
def test_cleanup_stale_unix_socket_accepts_bytes_path():
    import socket
    import tempfile

    from freefall import server as server_pkg

    # Non-path mock int remains a no-op (compat with test_cli_ready.py).
    server_pkg._cleanup_stale_unix_socket(8799)

    # Dead Unix socket passed as `bytes` must be cleaned up without TypeError.
    # Keep path short (<104B AF_UNIX sun_path limit on macOS).
    with tempfile.TemporaryDirectory(prefix="sd_", dir="/tmp") as td:
        sock_path = Path(td) / "dead.sock"
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(str(sock_path))
        finally:
            srv.close()
        assert sock_path.exists()
        server_pkg._cleanup_stale_unix_socket(os.fsencode(sock_path))
        assert not sock_path.exists()


def test_review_non_blocking_hardening_invariants(tmp_path, monkeypatch, capsys):
    # 1. _run_vision rejects after close; AudioEvalLog.write_background is a safe no-op after aclose().
    async def run_async_checks():
        from test_qwen_direct_session import _StubAdapter

        s = _make_local_session()
        agent = qwen_direct.QwenDirectLiveAgent(s, adapter=_StubAdapter(["done ok"]), idle_disconnect_s=None)
        await agent.close()
        with pytest.raises(asyncio.CancelledError):
            await agent._run_vision(lambda: 1)
        assert agent._vision_executor is None
        await s.close()

        log = AudioEvalLog(
            tmp_path / "eval.jsonl",
            meta={
                "mic_uid": "u1",
                "device_name": "Mic",
                "calibrated": True,
                "sensitivity_mode": "auto",
                "vad_backend": "firered",
            },
        )
        await log.aclose()
        log.write_background("window", {"frames_total": 1})
        assert log._executor is None

    asyncio.run(run_async_checks())

    # 2. ColdMemoryStore rejects -wal/-shm symlinks on open.
    if os.name == "posix":
        target = tmp_path / "target.txt"
        target.write_text("x", encoding="utf-8")
        db_path = tmp_path / "symtest.db"
        Path(f"{db_path}-wal").symlink_to(target)
        with pytest.raises(OSError, match="symlink"):
            ColdMemoryStore(db_path)

    # 3. EOU probe_asr slice stays 2-byte aligned even if pcm_buf has odd length.
    ctrl = eou.EOUController(probe_window_bytes=16)
    ctrl.pcm_buf.extend(b"\x01\x02" * 10 + b"\xff")  # 21 bytes (odd)
    ev = ctrl._event("probe_asr")
    assert len(ev.pcm16) == 16 and len(ev.pcm16) % 2 == 0
    assert ev.pcm16 == bytes(ctrl.pcm_buf[4:20])

    # 4. _validated_ws_url rejects query/fragment & live.openai reuses it; no_redirect_ws_connect handles uppercase WSS:.
    with pytest.raises(ProviderError, match="query|fragment"):
        openai_realtime._validated_ws_url("https://api.openai.com/v1?foo=1", "gpt-realtime")
    with pytest.raises(ProviderError, match="query|fragment"):
        live_openai.OpenAIRealtimeBackend(api_key="k", base_url="https://api.openai.com/v1#frag").url()
    conn_upper = _http.no_redirect_ws_connect("WSS://example.com/ws")
    assert isinstance(conn_upper, _http.NoRedirectWebSocketConnect)

    # 5. cli.cmd_serve rejects whitespace-only FREEFALL_OWNER_TOKEN with --allow-remote.
    monkeypatch.setattr(cli, "_config_from_args", lambda args: Config(decider="local", stt="off"))
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)
    monkeypatch.delenv("FREEFALL_EXIT_WITH_APP", raising=False)
    monkeypatch.setenv("FREEFALL_OWNER_TOKEN", " " * 40)
    monkeypatch.setattr("socket.getaddrinfo", lambda *a, **kw: [])
    assert cli.main(["serve", "--host", "0.0.0.0", "--port", "8765", "--allow-remote"]) == 2
    assert "FREEFALL_OWNER_TOKEN" in capsys.readouterr().err
