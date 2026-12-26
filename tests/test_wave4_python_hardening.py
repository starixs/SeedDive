"""Offline regression tests for Wave 4 Python server, fast-brain, boot, and CI hardening."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from freefall.audio import speaker_embedding as emb
from freefall.audio import speaker_profile as sp
from freefall.audio.silero import SileroDetector
from freefall.config import Config, RAIXIS_SEED, RAIXIS_SKYDIVE
from freefall.live import qwen_direct, qwen_duplex
from freefall.live.speaker_lock import SpeakerExecutionLock
from freefall.server import session as session_mod
from freefall.server.session import LiveStartError, Session
from freefall.skydive import audio_gate, eou, memory_policy
from freefall.skydive.adapters import qwen_realtime
from freefall.skydive.context import ColdMemoryStore, ContextManager
from freefall.skydive.lazy_transport import LazyTransport
from freefall.skydive.vision import PixelDiffTracker
from freefall.types import Frame
from test_lazy_transport import Peer, run_virtual
from test_skydive_ws_window import _Peer, _Turn, _frame

ROOT = Path(__file__).resolve().parents[1]


def _make_jpeg(size: tuple[int, int] = (128, 96), color: tuple[int, int, int] = (30, 60, 90)) -> bytes:
    im = Image.new("RGB", size, color)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def _make_local_session(tmp_path: Path | None = None) -> Session:
    cfg = Config(decider="local", stt="off")
    if tmp_path is not None:
        cfg.data_dir = str(tmp_path)
    return Session(cfg, ws=SimpleNamespace(send=AsyncMock()))


# ---------------------------------------------------------------------------
# P0-1: 600s utterance cap on macOS/Windows AudioGate & QwenDuplex.feed()
# ---------------------------------------------------------------------------


def test_p0_1_macos_windows_audio_gates_and_duplex_feed_enforce_600s_cap(monkeypatch, tmp_path):
    # ADR 0002: direct unit constructors keep unbounded None defaults.
    assert audio_gate.AudioGate(detector=None, allow_fallback=True).max_samples is None
    assert eou.EOUController().max_utterance_ms is None

    # Fake a strict FireRedVAD-ready detector so real production gate constructors succeed offline.
    class _FakeFireRedDetector:
        def __init__(self, *, require_firered: bool = False):
            assert require_firered is True
            self.available = True
            self.backend = "firered"
            self.reason = ""

        def reset(self) -> None:
            pass

        def feed(self, _pcm: bytes) -> float:
            return 1.0

    from freefall.audio import silero as silero_mod

    monkeypatch.setattr(silero_mod, "SileroDetector", _FakeFireRedDetector)

    s = _make_local_session(tmp_path)
    mac_gate = Session._real_make_macos_audio_gate(s, None)
    win_gate = Session._real_make_windows_audio_gate(s, None)
    expected_samples = 16 * audio_gate.DEFAULT_PRODUCTION_MAX_UTTERANCE_MS
    assert audio_gate.DEFAULT_PRODUCTION_MAX_UTTERANCE_MS == 600_000
    assert mac_gate.max_samples == expected_samples
    assert win_gate.max_samples == expected_samples

    async def run():
        from test_qwen_direct_session import _StubAdapter

        agent = qwen_direct.QwenDirectLiveAgent(s, adapter=_StubAdapter(["done ok"]), idle_disconnect_s=None)
        try:
            gate = audio_gate.AudioGate(
                detector=SileroDetector(probability=lambda _: 1.0),
                allow_fallback=False,
                max_utterance_ms=audio_gate.DEFAULT_PRODUCTION_MAX_UTTERANCE_MS,
            )
            duplex = qwen_duplex.QwenDuplex(
                agent,
                SpeakerExecutionLock("sid", None),
                gate,
                None,
                eou_default_silence_ms=450,
                eou_speculate_without_probe=True,
            )
            # Feed 5 voiced packets (100 ms onset) to trigger an "open" event in QwenDuplex.feed().
            voice = b"\x00\x04" * 320
            for seq in range(1, 6):
                duplex.feed(voice, seq=seq, ts=seq * 0.02)
            await duplex.events.join()
            assert duplex.current is not None
            assert duplex.current.eou.max_utterance_ms == audio_gate.DEFAULT_PRODUCTION_MAX_UTTERANCE_MS
            assert duplex.current.eou.default_silence_ms == 450
            assert duplex.current.eou.speculate_without_probe is True
            await duplex.close()
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# P0-2: _bound_hold must not release _speech_ready while finish(c) is in-flight
# ---------------------------------------------------------------------------


def test_p0_2_bound_hold_does_not_release_speech_ready_while_finish_verifies_stop(monkeypatch, tmp_path):
    async def run():
        from test_qwen_direct_session import _StubAdapter

        monkeypatch.setattr(qwen_duplex, "_ONSET_HOLD_S", 0.05)
        monkeypatch.setattr(qwen_duplex, "ARBITER_PROBE_WAIT_S", 1.0)
        s = _make_local_session(tmp_path)
        agent = qwen_direct.QwenDirectLiveAgent(s, adapter=_StubAdapter(["done ok"]), idle_disconnect_s=None)
        asr_started = asyncio.Event()
        asr_release = asyncio.Event()

        class _SlowStopRecognizer:
            async def transcribe(self, _pcm: bytes, _rate: int) -> str:
                asr_started.set()
                await asr_release.wait()
                return "停"

        interrupted_stops: list[bool] = []
        orig_interrupt = agent._interrupt_for_voice

        def spy_interrupt(*, stop: bool = False):
            interrupted_stops.append(stop)
            return orig_interrupt(stop=stop)

        monkeypatch.setattr(agent, "_interrupt_for_voice", spy_interrupt)
        duplex = qwen_duplex.QwenDuplex(
            agent,
            SpeakerExecutionLock("sid", None),
            None,
            _SlowStopRecognizer(),
        )
        try:
            agent._busy = True
            speech = qwen_duplex.Speech(agent._capture_authority(), (0, "1"), 1.0, busy=True)
            speech.eou.pcm_buf.extend(b"\x01\x00" * 16000)
            duplex.current = speech
            duplex._hold(speech)
            assert not agent._speech_ready.is_set()
            hold_task = duplex.holds[1]

            # User finishes saying "停" before _bound_hold fires -> finish() moves speech to self.finishing.
            finish_task = asyncio.create_task(duplex.finish(speech))
            await asyncio.wait_for(asr_started.wait(), 1.0)
            assert duplex.current is None
            assert duplex.finishing is speech

            # Wait for _bound_hold (0.05s) to wake up while finish() is still awaiting ASR.
            await asyncio.wait_for(asyncio.shield(hold_task), 1.0)
            assert hold_task.done()
            # Critical P0-2 invariant: _bound_hold must NOT release _speech_ready while finish(c) owns the hold.
            assert not agent._speech_ready.is_set()
            assert 1 in duplex.holds

            # Release slow ASR -> finish() issues stop and releases _speech_ready in finally.
            asr_release.set()
            await asyncio.wait_for(finish_task, 1.0)
            assert agent._speech_ready.is_set()
            assert interrupted_stops == [True]
        finally:
            asr_release.set()
            await duplex.close()
            await agent.close()
            await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# P1-3: update_system_prompt during prestreaming flushes on subsequent idle turns
# ---------------------------------------------------------------------------


def test_p1_3_deferred_system_prompt_flushes_after_prestream_completes(monkeypatch):
    async def run():
        peer = _Peer([_Turn(reply="done turn1"), _Turn(reply="done turn2")])
        monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        ctx = ContextManager("prompt v1")
        try:
            await adapter.open("prompt v1")
            assert adapter._acked_system_prompt == "prompt v1"

            # Start prestreaming audio, then update system prompt mid-prestream.
            pcm = b"\x01\x00" * 3200
            assert await adapter.push_live_audio(pcm) is True
            assert len(adapter._prestreamed) == len(pcm)

            await adapter.update_system_prompt("prompt v2")
            assert adapter._system_prompt == "prompt v2"
            assert adapter._acked_system_prompt == "prompt v1"
            updates = [ev["session"]["instructions"] for ev in peer.sent if ev.get("type") == "session.update"]
            assert updates == ["prompt v1"]

            # Finish turn 1 (clears _prestreamed).
            ctx.system_prompt = "prompt v2"
            t1 = ctx.start_turn(user_text="", frame=_frame(1))
            out1 = "".join(
                [
                    d
                    async for d in adapter.stream_turn(
                        context=ctx,
                        frame=_frame(1),
                        user_text="",
                        audio_pcm=pcm,
                        prestreamed_audio=True,
                    )
                ]
            )
            assert out1 == "done turn1"
            ctx.finish_turn(t1, out1, "ok")
            assert not adapter._prestreamed

            # Next turn enters idle stream_turn without another update_system_prompt() call -> MUST flush prompt v2.
            t2 = ctx.start_turn(user_text="next", frame=_frame(2))
            out2 = "".join(
                [
                    d
                    async for d in adapter.stream_turn(
                        context=ctx,
                        frame=_frame(2),
                        user_text="next",
                        audio_pcm=None,
                    )
                ]
            )
            assert out2 == "done turn2"
            ctx.finish_turn(t2, out2, "ok")
            updates_after = [ev["session"]["instructions"] for ev in peer.sent if ev.get("type") == "session.update"]
            assert updates_after == ["prompt v1", "prompt v2"]
            assert adapter._acked_system_prompt == "prompt v2"

            # Also verify update_system_prompt("prompt v3") deferred during prestream flushes on idle update call.
            assert await adapter.push_live_audio(pcm) is True
            await adapter.update_system_prompt("prompt v3")
            assert adapter._acked_system_prompt == "prompt v2"
            await adapter.clear_live_audio()
            await adapter.update_system_prompt("prompt v3")
            updates_final = [ev["session"]["instructions"] for ev in peer.sent if ev.get("type") == "session.update"]
            assert updates_final == ["prompt v1", "prompt v2", "prompt v3"]
            assert adapter._acked_system_prompt == "prompt v3"
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# P1-4: LazyTransport 3 async state-machine concurrency regressions
# ---------------------------------------------------------------------------


def test_p1_4a_arm_idle_cancels_prior_task_and_never_arms_after_close(monkeypatch):
    async def run(advance):
        peer = Peer()
        monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))
        ctx = ContextManager()
        adapter = qwen_realtime.QwenRealtimeAdapter("offline")
        transport = LazyTransport(adapter, ctx, hot_tail_s=15)
        try:
            await adapter.open("sys")
            transport._arm_idle((1, 1))
            first_idle = transport._idle
            assert first_idle is not None
            transport._arm_idle((1, 2))
            second_idle = transport._idle
            assert second_idle is not None and second_idle is not first_idle
            await asyncio.sleep(0)
            assert first_idle.cancelled()

            # Once closed, _arm_idle and _warmed must NEVER create a new _idle task.
            await transport.close()
            assert transport._idle is None
            transport._arm_idle((2, 1))
            assert transport._idle is None
            fake_done = asyncio.create_task(asyncio.sleep(0))
            await fake_done
            transport._warmup = SimpleNamespace(epoch=2, utterance_id=1, task=fake_done)
            adapter._ws = peer
            transport._warmed(fake_done)
            assert transport._idle is None
            adapter._ws = None
        finally:
            await transport.close()
            ctx.store.close()

    run_virtual(run)


def test_p1_4b_stale_prewarm_failure_does_not_poison_next_utterance_and_recovers_can_prewarm(monkeypatch):
    async def run():
        gate_fail = asyncio.Event()
        good_peer = _Peer([_Turn(reply="done ok")])
        attempts = 0

        async def flaky_connect(*_args, **_kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                await gate_fail.wait()
                raise TimeoutError("stale prewarm dial timed out")
            return good_peer

        monkeypatch.setattr(qwen_realtime, "ws_connect", flaky_connect)
        ctx = ContextManager()
        adapter = qwen_realtime.QwenRealtimeAdapter("offline")
        transport = LazyTransport(adapter, ctx, handshake_timeout_s=2.0)
        try:
            # 1. Utterance 1 starts a slow prewarm that will fail with TimeoutError.
            transport.prewarm(1, 1)
            assert not transport.can_prewarm
            await asyncio.sleep(0)

            # 2. Utterance 2 begins while utterance 1's warmup is still in-flight.
            await transport.send(2, 2, 0, b"\x01\x00" * 320)
            gate_fail.set()
            await transport.commit(2, 2, audio_pcm=b"\x01\x00" * 320)
            assert attempts == 2
            assert adapter._ws is good_peer

            # 3. Failed standalone prewarm clears self._warmup immediately so can_prewarm recovers.
            await adapter.disconnect_idle()
            attempts = 0
            gate_fail.set()
            transport.prewarm(3, 3)
            await asyncio.sleep(0.05)
            assert transport._warmup is None
            assert transport.can_prewarm is True
        finally:
            await transport.close()
            ctx.store.close()

    asyncio.run(run())


@pytest.mark.parametrize("preserve", [False, True])
def test_p1_4c_cancel_preempting_handshake_before_turn_ws_assigned_does_not_leak(monkeypatch, preserve):
    async def run(advance):
        peer = Peer()
        ctx = ContextManager()
        adapter = qwen_realtime.QwenRealtimeAdapter("offline")
        transport = LazyTransport(adapter, ctx, hot_tail_s=15)
        published = asyncio.Event()
        resume_open = asyncio.Event()

        async def slow_return_open(prompt: str):
            # Simulate _connect publishing adapter._ws right before cancel preempts _pump.
            adapter._ws = peer
            adapter._system_prompt = prompt
            adapter._acked_system_prompt = prompt
            published.set()
            await resume_open.wait()

        monkeypatch.setattr(adapter, "open", slow_return_open)
        try:
            await transport.send(1, 1, 0, b"\x01\x00" * 320)
            await published.wait()
            turn = transport._turn
            assert turn is not None
            assert turn.ws is None and turn.initial_ws is None
            assert adapter._ws is peer

            if preserve:
                # Preserving clear_uncommitted_audio keeps warm WS open and arms idle expiry.
                resume_open.set()
                await transport.clear_uncommitted_audio(1)
                assert adapter._ws is peer
                assert any(e["type"] == "input_audio_buffer.clear" for e in peer.sent)
                assert transport._idle is not None
                await asyncio.sleep(0)
                advance(15)
                await transport._idle
                assert adapter._ws is None and peer.closed
            else:
                # Non-preserving cancel ("abort"/"scope_changed") retires the socket immediately (no leak).
                await transport.cancel(1, "scope_changed")
                resume_open.set()
                assert adapter._ws is None
                assert peer.closed
        finally:
            resume_open.set()
            await transport.close()
            ctx.store.close()

    run_virtual(run)


# ---------------------------------------------------------------------------
# P1-5: brain_boot.py "stardive" resists CWD file hijack and sets sys.argv early
# ---------------------------------------------------------------------------


def test_p1_5_brain_boot_stardive_ignores_cwd_file_and_sets_argv_before_import(tmp_path):
    from freefall import __version__ as bundled_ver

    patch_ver = f"{bundled_ver}.1"
    brain_dir = tmp_path / "brain"
    brain_dir.mkdir()
    boot = brain_dir / "boot.py"
    boot.write_text((ROOT / "scripts" / "brain_boot.py").read_text(encoding="utf-8"), encoding="utf-8")
    deps_sha = "3" * 64
    (brain_dir / "manifest.json").write_text(
        json.dumps({"freefall": {"version": bundled_ver}, "deps_sha256": deps_sha}),
        encoding="utf-8",
    )

    patch_root = tmp_path / "patches"
    overlay = patch_root / "versions" / patch_ver / "freefall"
    overlay.mkdir(parents=True)
    (overlay / "__init__.py").write_text(f'__version__ = "{patch_ver}"\n', encoding="utf-8")
    (overlay / "cli.py").write_text(
        "import sys\n"
        "IMPORT_ARGV = list(sys.argv)\n"
        "def main(argv=None):\n"
        "    print('IMPORT_ARGV=' + ','.join(IMPORT_ARGV))\n"
        "    print('RUN_ARGV=' + ','.join(sys.argv))\n"
        "    return 0\n",
        encoding="utf-8",
    )
    (patch_root / "active.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "patch_version": patch_ver,
                "base_version": bundled_ver,
                "deps_sha256": deps_sha,
                "path": f"versions/{patch_ver}",
                "failures": 0,
                "healthy": False,
            }
        ),
        encoding="utf-8",
    )

    # Plant an attacker-controlled regular file named "stardive" in CWD.
    cwd_dir = tmp_path / "untrusted-cwd"
    cwd_dir.mkdir()
    (cwd_dir / "stardive").write_text("raise SystemExit('HIJACKED_BY_CWD_FILE')\n", encoding="utf-8")

    out = subprocess.run(
        [sys.executable, "-I", "-B", str(boot), "--patch-root", str(patch_root), "stardive", "doctor", "--json"],
        cwd=str(cwd_dir),
        capture_output=True,
        text=True,
        check=True,
    )
    lines = out.stdout.strip().splitlines()
    assert lines == [
        "IMPORT_ARGV=stardive,doctor,--json",
        "RUN_ARGV=stardive,doctor,--json",
    ]


# ---------------------------------------------------------------------------
# P2-8.1: DpapiProfileBackend read/write hardening & WindowsVoiceFilter encoder cache
# ---------------------------------------------------------------------------


def test_p2_dpapi_backend_size_cap_fstat_symlink_parent_fsync_retry_and_filter_cache(tmp_path, monkeypatch):
    np = pytest.importorskip("numpy")

    def xor_protect(data: bytes, *, protect: bool) -> bytes:
        prefix = b"T:"
        if protect:
            return prefix + bytes(b ^ 0x33 for b in data)
        if not data.startswith(prefix):
            raise OSError("bad blob")
        return bytes(b ^ 0x33 for b in data[len(prefix) :])

    # 1. read() rejects files larger than 64 KiB.
    big = tmp_path / "oversized.bin"
    big.write_bytes(b"T:" + b"\x00" * (sp.MAX_DPAPI_PROFILE_BYTES + 16))
    with pytest.raises(sp.SpeakerProfileError, match="size limit"):
        sp.DpapiProfileBackend(big, protect_fn=xor_protect).read()

    # 2. write() rejects a symlink parent directory.
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    sym_dir = tmp_path / "sym_dir"
    try:
        sym_dir.symlink_to(real_dir, target_is_directory=True)
    except (OSError, NotImplementedError):
        sym_dir = None
    if sym_dir is not None:
        with pytest.raises(sp.SpeakerProfileError, match="symlink"):
            sp.DpapiProfileBackend(sym_dir / "speaker.bin", protect_fn=xor_protect).write(b"payload")
        with pytest.raises(sp.SpeakerProfileError, match="symlink"):
            sp.DpapiProfileBackend(sym_dir / "nested" / "speaker.bin", protect_fn=xor_protect).write(b"payload")

    # 3. write() calls os.fsync and retries WinError 32 sharing conflicts via _while_shared.
    target = tmp_path / "ok" / sp.WINDOWS_PROFILE_NAME
    fsync_calls = 0
    orig_fsync = os.fsync

    def spy_fsync(fd: int):
        nonlocal fsync_calls
        fsync_calls += 1
        return orig_fsync(fd)

    replace_attempts = 0
    orig_replace = os.replace

    def flaky_replace(src, dst):
        nonlocal replace_attempts
        replace_attempts += 1
        if replace_attempts == 1:
            err = PermissionError("sharing violation")
            err.winerror = 32
            raise err
        return orig_replace(src, dst)

    monkeypatch.setattr(sp.os, "fsync", spy_fsync)
    monkeypatch.setattr(sp.os, "replace", flaky_replace)
    backend = sp.DpapiProfileBackend(target, protect_fn=xor_protect)
    backend.write(b"hello-dpapi")
    assert fsync_calls == 1
    assert replace_attempts == 2
    assert backend.read() == b"hello-dpapi"

    # 4. WindowsVoiceFilter.process() caches lazily constructed SpeakerEncoder on self._encoder.
    owner = np.eye(emb.DIM, dtype=np.float32)[0]
    profile = sp.SpeakerProfileStore(sp.MemoryProfileBackend()).save_enrollment(
        owner, model_sha256=emb.MODEL_SHA256, enabled=True
    )
    created_encoders = []

    class _CountingEncoder:
        def __init__(self):
            created_encoders.append(self)

        def extract_16k(self, _pcm16k: bytes, *, minimum_s: float = 0.35):
            return owner

    monkeypatch.setattr(emb, "SpeakerEncoder", _CountingEncoder)
    filt = sp.WindowsVoiceFilter(profile=profile, encoder=None, detector=SileroDetector(probability=lambda _: 0.9))
    pcm24k = b"\x00\x20" * 24000
    assert filt.process(pcm24k) == pcm24k
    assert filt.process(pcm24k) == pcm24k
    assert len(created_encoders) == 1
    assert filt._encoder is created_encoders[0]


# ---------------------------------------------------------------------------
# P2-8.2: QwenDuplex supersede verification cancel, discarded task exception, no 4s double-hold
# ---------------------------------------------------------------------------


def test_p2_duplex_supersede_cancels_verification_consumes_discarded_exc_and_no_double_hold(
    monkeypatch, tmp_path, caplog
):
    async def run():
        from test_qwen_direct_session import _StubAdapter

        monkeypatch.setattr(qwen_duplex, "_ONSET_HOLD_S", 0.03)
        s = _make_local_session(tmp_path)
        agent = qwen_direct.QwenDirectLiveAgent(s, adapter=_StubAdapter(["done ok"]), idle_disconnect_s=None)
        duplex = qwen_duplex.QwenDuplex(agent, SpeakerExecutionLock("sid", None), None, None)
        try:
            # 1. _supersede_finishing cancels f.verification.
            blocker = asyncio.create_task(asyncio.Event().wait())
            fin = qwen_duplex.Speech(agent._capture_authority(), (0, "10"), 1.0, busy=True)
            fin.verification = blocker
            duplex.finishing = fin
            duplex._supersede_finishing("superseded")
            await asyncio.gather(blocker, return_exceptions=True)
            assert blocker.cancelled()

            # 2. _verification_done consumes exception in discard branch and logs redacted warning.
            async def boom():
                raise RuntimeError("verify exploded")

            failed_task = asyncio.create_task(boom())
            await asyncio.gather(failed_task, return_exceptions=True)
            stale_q: asyncio.Queue = asyncio.Queue()
            stale_q.put_nowait(("dummy", None))
            stale_speech = qwen_duplex.Speech(agent._capture_authority(), (0, "11"), 1.0, busy=False)
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="freefall.live.qwen_duplex"):
                duplex._verification_done(stale_q, stale_speech, failed_task)
            assert "duplex_discarded_verification_failed" in caplog.text
            assert "RuntimeError" in caplog.text

            # 3. Once initial _bound_hold expires, late "verified" must NOT re-arm a second 1.9s hold.
            agent._busy = True
            c = qwen_duplex.Speech(agent._capture_authority(), (0, "12"), 1.0, busy=True)
            duplex.current = c
            monkeypatch.setattr(duplex, "_can_interrupt", lambda _cand: False)
            duplex._hold(c)
            hold_task = duplex.holds[12]
            await asyncio.wait_for(asyncio.shield(hold_task), 1.0)
            assert c.onset_hold_expired is True
            assert agent._speech_ready.is_set()
            assert 12 not in duplex.holds

            # Simulate late speaker verification returning "verified".
            ok_task = asyncio.create_task(asyncio.sleep(0, result="verified"))
            await ok_task
            duplex.put("speaker", (c, ok_task))
            await duplex.events.join()
            assert 12 not in duplex.holds
            assert agent._speech_ready.is_set()
        finally:
            await duplex.close()
            await agent.close()
            await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# P2-8.3: Windows speaker init failures log redacted warning before LiveStartError
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("live_spec, expected_path", [(RAIXIS_SKYDIVE, "skydive"), (RAIXIS_SEED, "ark")])
def test_p2_windows_speaker_init_failure_logs_redacted_warning(monkeypatch, tmp_path, caplog, live_spec, expected_path):
    from brain_host import as_brain_host
    from freefall import raixis_auth

    as_brain_host(monkeypatch, "windows")

    async def run():
        cfg = Config(provider=RAIXIS_SEED, live_provider=live_spec, decider="local", stt="none")
        cfg.data_dir = str(tmp_path)
        s = Session(cfg, ws=SimpleNamespace(send=AsyncMock()))
        s.owner = True
        s.owner_proof = "a" * 64
        s.platform = "windows"
        s.capabilities.update({"ax.query", "live", "voice.out"})
        monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)

        def fail_speaker(_store, *, data_dir=None):
            raise sp.SpeakerProfileError("SENSITIVE_SECRET_TOKEN_SHOULD_NOT_APPEAR")

        monkeypatch.setattr(session_mod, "_windows_speaker_encoder", fail_speaker)
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="freefall.server.session"):
            with pytest.raises(LiveStartError, match="个人声纹"):
                await s.live_start(live_spec, speak=False)
        assert "session_windows_speaker_init_failed" in caplog.text
        assert f"path={expected_path}" in caplog.text
        assert "SpeakerProfileError" in caplog.text
        assert "SENSITIVE_SECRET_TOKEN_SHOULD_NOT_APPEAR" not in caplog.text
        await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# P2-8.4: Multi-frame PixelDiffTracker JPEG verification offloads off event loop
# ---------------------------------------------------------------------------


def test_p2_pixel_diff_may_decode_jpeg_and_multiframe_offloads_via_run_vision(monkeypatch, tmp_path):
    raw_jpg = _make_jpeg((128, 96), (20, 20, 20))
    changed_jpg = _make_jpeg((128, 96), (220, 220, 220))
    # click_norm=(500, 500) maps to row=16, col=16 -> tile_idx=528 on the 32x32 grid.
    f0 = Frame(seq=1, t=1.0, width=128, height=96, jpeg=raw_jpg, meta={})
    f1 = Frame(seq=2, t=1.1, width=128, height=96, jpeg=changed_jpg, meta={"diff_tiles": [[528, 40, 80, 12, 12]]})
    f2 = Frame(seq=3, t=1.2, width=128, height=96, jpeg=changed_jpg, meta={"diff_tiles": [[528, 40, 80, 12, 12]]})
    f2_same = Frame(seq=3, t=1.2, width=128, height=96, jpeg=raw_jpg, meta={"diff_tiles": [[528, 40, 80, 12, 12]]})

    # Fast paths stay inline (no JPEG decode needed).
    assert PixelDiffTracker.may_decode_jpeg([f1], f0) is False
    assert PixelDiffTracker.may_decode_jpeg([f1, f2_same], f0) is False
    # Multi-frame with distinct raw vs latest JPEG signals offload.
    assert PixelDiffTracker.may_decode_jpeg([f1, f2], f0) is True

    async def run():
        from test_qwen_direct_session import _StubAdapter

        s = _make_local_session(tmp_path)
        agent = qwen_direct.QwenDirectLiveAgent(s, adapter=_StubAdapter(["done ok"]), idle_disconnect_s=None)
        loop_tid = threading.get_ident()
        seen_tids: list[int] = []
        orig_classify = agent.pixel_diff.classify_change

        def spy_classify(*args, **kwargs):
            seen_tids.append(threading.get_ident())
            return orig_classify(*args, **kwargs)

        try:
            res = await agent._run_vision(spy_classify, [f1, f2], now=2.0, click_norm=(500, 500), raw_frame=f0)
            assert res == (True, True)
            assert seen_tids and seen_tids[-1] != loop_tid

            # Also verify _sleep_cancelable (switched from asyncio.wait_for to asyncio.timeout).
            assert await agent._sleep_cancelable(0.01) is True
            agent._cancel_event.set()
            assert await agent._sleep_cancelable(1.0) is False
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# CI-7: ColdMemoryStore.__init__ closes sqlite connection on DatabaseError
# ---------------------------------------------------------------------------


def test_ci_cold_memory_store_closes_connection_on_corrupt_db_error(tmp_path, monkeypatch):
    corrupt = tmp_path / "corrupt.sqlite"
    corrupt.write_bytes(b"NOT A VALID SQLITE FILE" * 20)

    closed_flags: list[bool] = []
    real_connect = sqlite3.connect

    class _TrackedConn:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            return self._inner.__enter__()

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def close(self):
            closed_flags.append(True)
            return self._inner.close()

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: _TrackedConn(real_connect(*a, **kw)))
    with pytest.raises(sqlite3.DatabaseError):
        ColdMemoryStore(corrupt, encrypt=False)
    assert closed_flags == [True]

    # open_managed_cold_store quarantines and recreates cleanly even when unlink sees a transient WinError 32.
    unlink_calls = 0
    orig_unlink = Path.unlink

    def flaky_unlink(self: Path, *args, **kwargs):
        nonlocal unlink_calls
        if self == corrupt:
            unlink_calls += 1
            if unlink_calls == 1:
                err = PermissionError("in use")
                err.winerror = 32
                raise err
        return orig_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    store = memory_policy.open_managed_cold_store(corrupt, encrypt=False)
    try:
        assert store.path == str(corrupt)
        assert unlink_calls >= 2
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Code Review Blocking & Non-blocking regressions
# ---------------------------------------------------------------------------


def test_review_b1_old_turn_cancel_unwinding_does_not_kill_new_prewarm_socket(monkeypatch):
    async def run():
        ws_prewarm = Peer()
        ctx = ContextManager()
        adapter = qwen_realtime.QwenRealtimeAdapter("offline")
        transport = LazyTransport(adapter, ctx, hot_tail_s=15)
        t1_entered = asyncio.Event()
        t1_cancelled = asyncio.Event()
        allow_t1_unwind = asyncio.Event()
        calls = 0

        async def staged_open(prompt: str):
            nonlocal calls
            calls += 1
            if calls == 1:
                t1_entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    t1_cancelled.set()
                    # Wait until new epoch prewarm(2, 2) has already published ws_prewarm.
                    await allow_t1_unwind.wait()
                    raise
            adapter._ws = ws_prewarm
            adapter._system_prompt = prompt
            adapter._acked_system_prompt = prompt

        monkeypatch.setattr(adapter, "open", staged_open)
        try:
            await transport.send(1, 1, 0, b"\x01\x00" * 320)
            await t1_entered.wait()

            cancel_task = asyncio.create_task(transport.cancel(1, "abort"))
            await t1_cancelled.wait()
            # cancel() has released self._lock and is awaiting t1.task unwind.
            # New epoch prewarm(2, 2) now opens ws_prewarm on adapter._ws.
            transport.prewarm(2, 2)
            while adapter._ws is not ws_prewarm:
                await asyncio.sleep(0)
            assert transport._last_prewarm_key == (2, 2)

            # Let t1 finish unwinding through _open.finally and _pump except CancelledError.
            allow_t1_unwind.set()
            await cancel_task

            # Old turn t1 must NOT kill the newer prewarm socket ws_prewarm.
            assert adapter._ws is ws_prewarm
            assert not ws_prewarm.closed
        finally:
            allow_t1_unwind.set()
            await transport.close()
            ctx.store.close()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["cancel", "deadline"])
def test_review_b2_warm_ws0_reconnecting_to_ws1_retires_ws1_on_cancel_and_deadline(monkeypatch, mode):
    async def run(advance):
        ws0 = Peer()
        ws1 = Peer()
        ctx = ContextManager()
        adapter = qwen_realtime.QwenRealtimeAdapter("offline")
        adapter._ws = ws0
        transport = LazyTransport(adapter, ctx, hot_tail_s=15, handshake_timeout_s=1.0)
        ws1_published = asyncio.Event()
        resume_open = asyncio.Event()

        async def reconnect_open(prompt: str):
            # Retire stale warm ws0 and establish replacement ws1 during open().
            adapter._ws = ws1
            adapter._system_prompt = prompt
            adapter._acked_system_prompt = prompt
            ws1_published.set()
            if mode == "cancel":
                await resume_open.wait()
            else:
                advance(1.5)  # Exceed handshake deadline right after ws1 is published.

        monkeypatch.setattr(adapter, "open", reconnect_open)
        try:
            await transport.send(1, 1, 0, b"\x01\x00" * 320)
            await ws1_published.wait()
            turn = transport._turn
            assert turn is not None
            assert turn.initial_ws is ws0

            if mode == "cancel":
                await transport.cancel(1, "abort")
                resume_open.set()
            else:
                with pytest.raises(TimeoutError, match="handshake expired"):
                    await transport.commit(1, 1, audio_pcm=b"\x01\x00" * 320)

            assert adapter._ws is None
            assert ws1.closed
        finally:
            resume_open.set()
            await transport.close()
            ctx.store.close()

    run_virtual(run)


def test_review_b3_blocked_committed_speech_releases_hold_and_stale_speaker_exc_consumed(monkeypatch, tmp_path, caplog):
    async def run():
        from test_qwen_direct_session import _StubAdapter

        monkeypatch.setattr(qwen_duplex, "_ONSET_HOLD_S", 0.03)
        s = _make_local_session(tmp_path)
        agent = qwen_direct.QwenDirectLiveAgent(s, adapter=_StubAdapter(["done ok"]), idle_disconnect_s=None)
        duplex = qwen_duplex.QwenDuplex(agent, SpeakerExecutionLock("sid", None), None, None)
        try:
            agent._busy = True
            speech = qwen_duplex.Speech(agent._capture_authority(), (0, "21"), 1.0, busy=True)
            speech.eou.commit()
            assert speech.eou.state == eou.EOUState.COMMITTED
            # Simulate audio() marking c.blocked and returning early before calling finish(c).
            speech.blocked = "scope_changed"
            duplex.current = speech
            assert duplex.finishing is None and speech.finalizing is False
            assert duplex._can_interrupt(speech) is False

            duplex._hold(speech)
            assert not agent._speech_ready.is_set()
            hold_task = duplex.holds[21]
            await asyncio.wait_for(asyncio.shield(hold_task), 1.0)
            assert speech.onset_hold_expired is True
            assert agent._speech_ready.is_set()
            assert 21 not in duplex.holds

            # Non-blocking: stale queued "speaker" event with self.current=None still consumes task.exception().
            duplex.current = None

            async def fail_verify():
                raise RuntimeError("stale queued speaker error")

            failed = asyncio.create_task(fail_verify())
            await asyncio.gather(failed, return_exceptions=True)
            caplog.clear()
            with caplog.at_level(logging.WARNING, logger="freefall.live.qwen_duplex"):
                duplex.put("speaker", (speech, failed))
                await duplex.events.join()
            assert "duplex_discarded_verification_failed" in caplog.text
            assert "RuntimeError" in caplog.text
        finally:
            await duplex.close()
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_review_nb1_dpapi_read_fstat_oserror_raises_speaker_profile_error_and_closes_fd(tmp_path, monkeypatch):
    target = tmp_path / sp.WINDOWS_PROFILE_NAME
    target.write_bytes(b"T:payload")
    opened_fds: list[int] = []
    closed_fds: list[int] = []
    orig_open = os.open
    orig_fstat = os.fstat
    orig_close = os.close

    def spy_open(path, flags, *args, **kwargs):
        fd = orig_open(path, flags, *args, **kwargs)
        if Path(path) == target:
            opened_fds.append(fd)
        return fd

    def spy_close(fd: int):
        if fd in opened_fds:
            closed_fds.append(fd)
        return orig_close(fd)

    def fail_fstat(fd: int):
        if fd in opened_fds:
            raise OSError("fstat failed")
        return orig_fstat(fd)

    monkeypatch.setattr(sp.os, "open", spy_open)
    monkeypatch.setattr(sp.os, "fstat", fail_fstat)
    monkeypatch.setattr(sp.os, "close", spy_close)
    with pytest.raises(sp.SpeakerProfileError, match="Cannot stat speaker template"):
        sp.DpapiProfileBackend(target, protect_fn=lambda d, *, protect: d).read()
    assert len(opened_fds) == 1
    assert closed_fds == opened_fds
