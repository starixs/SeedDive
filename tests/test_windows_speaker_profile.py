"""Offline regression tests for Windows DPAPI ERes2NetV2 profiles, strict VAD filter, and EOU speedup."""

from __future__ import annotations

import asyncio
import hashlib
import io
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

np = pytest.importorskip("numpy")

from freefall.audio import speaker_embedding as emb  # noqa: E402
from freefall.audio.silero import SileroDetector  # noqa: E402
from freefall.audio.speaker_profile import (  # noqa: E402
    LEGACY_WINDOWS_CAM_FILE,
    LEGACY_WINDOWS_FILTER_DIR,
    WINDOWS_PROFILE_NAME,
    DpapiProfileBackend,
    MacSpeakerProfileStore,
    MemoryProfileBackend,
    SpeakerProfileError,
    SpeakerProfileStore,
    WindowsVoiceFilter,
    cleanup_legacy_windows_profiles,
    has_legacy_windows_profile,
)
from freefall.config import Config, RAIXIS_SEED, RAIXIS_SKYDIVE  # noqa: E402
from freefall.live.speaker_lock import SpeakerExecutionLock  # noqa: E402
from freefall.server import session as session_mod  # noqa: E402
from freefall.skydive.audio_gate import AudioGate  # noqa: E402
from freefall.skydive.eou import EOUController, EOUState, evaluate_semantic_closure  # noqa: E402

OWNER, OTHER = np.eye(emb.DIM, dtype=np.float32)[:2]
ROOT = Path(__file__).resolve().parents[1]


def _xor_protect(data: bytes, *, protect: bool) -> bytes:
    prefix = b"DPAPI-TEST-V1:"
    if protect:
        return prefix + bytes(b ^ 0x5A for b in data)
    if not data.startswith(prefix):
        raise OSError("corrupt dpapi blob")
    return bytes(b ^ 0x5A for b in data[len(prefix) :])


def test_dpapi_backend_round_trip_tamper_mismatch_and_non_regular(tmp_path):
    assert MacSpeakerProfileStore is SpeakerProfileStore
    path = tmp_path / WINDOWS_PROFILE_NAME
    backend = DpapiProfileBackend(path, protect_fn=_xor_protect)
    store = SpeakerProfileStore(backend)

    assert store.status(expected_model_sha256=emb.MODEL_SHA256) == "missing"
    saved = store.save_enrollment(OWNER, model_sha256=emb.MODEL_SHA256, enabled=True)
    assert saved.enabled and path.is_file()
    raw = path.read_bytes()
    assert OWNER.astype("<f4").tobytes() not in raw

    loaded = SpeakerProfileStore(DpapiProfileBackend(path, protect_fn=_xor_protect)).load(
        expected_model_sha256=emb.MODEL_SHA256
    )
    assert loaded is not None and loaded.enabled
    np.testing.assert_array_equal(loaded.vector, OWNER)

    # Model digest mismatch fails closed.
    with pytest.raises(SpeakerProfileError, match="mismatch"):
        store.load(expected_model_sha256="0" * 64)

    # Tampered ciphertext fails closed.
    path.write_bytes(raw[:-2] + bytes([raw[-2] ^ 0xFF, raw[-1]]))
    with pytest.raises(SpeakerProfileError):
        store.load(expected_model_sha256=emb.MODEL_SHA256)

    # Corrupt non-DPAPI bytes fail closed.
    path.write_bytes(b"not-a-valid-dpapi-blob")
    with pytest.raises(SpeakerProfileError):
        store.load(expected_model_sha256=emb.MODEL_SHA256)

    # Delete removes the file and zeroes in-memory vector.
    store.delete()
    assert not path.exists()

    # Non-regular path (directory) is rejected for read/write.
    dir_path = tmp_path / "dir-as-profile"
    dir_path.mkdir()
    dir_backend = DpapiProfileBackend(dir_path, protect_fn=_xor_protect)
    with pytest.raises(SpeakerProfileError, match="non-regular"):
        dir_backend.read()
    with pytest.raises(SpeakerProfileError, match="non-regular"):
        dir_backend.write(b"abc")


@pytest.mark.skipif(sys.platform != "win32", reason="real Windows DPAPI only runs on Windows")
def test_real_windows_dpapi_round_trip(tmp_path):
    path = tmp_path / WINDOWS_PROFILE_NAME
    store = SpeakerProfileStore(DpapiProfileBackend(path))
    saved = store.save_enrollment(OWNER, model_sha256=emb.MODEL_SHA256, enabled=True)
    assert path.is_file()
    assert OWNER.astype("<f4").tobytes() not in path.read_bytes()

    reloaded = SpeakerProfileStore(DpapiProfileBackend(path)).load(expected_model_sha256=emb.MODEL_SHA256)
    assert reloaded is not None and reloaded.enabled
    np.testing.assert_array_equal(reloaded.vector, OWNER)
    store.delete()
    assert not path.exists() and not saved.vector.any()


def test_legacy_windows_profile_detection_and_safe_cleanup(tmp_path):
    assert not has_legacy_windows_profile(tmp_path)

    cam_file = tmp_path / LEGACY_WINDOWS_CAM_FILE
    legacy_dir = tmp_path / LEGACY_WINDOWS_FILTER_DIR
    legacy_dir.mkdir()
    (legacy_dir / "profile.bin").write_bytes(b"old-profile")
    (legacy_dir / "cam.onnx").write_bytes(b"old-cam")
    (legacy_dir / "turns.onnx").write_bytes(b"old-turns")
    cam_file.write_bytes(b"old-cam-profile")
    keep_new = tmp_path / WINDOWS_PROFILE_NAME
    keep_new.write_bytes(b"new-eres2netv2-profile")
    keep_other = tmp_path / "memory-raixis.bin"
    keep_other.write_bytes(b"keep-memory")

    assert has_legacy_windows_profile(tmp_path)
    removed = cleanup_legacy_windows_profiles(tmp_path)
    assert set(removed) == {LEGACY_WINDOWS_CAM_FILE, LEGACY_WINDOWS_FILTER_DIR}
    assert not cam_file.exists() and not legacy_dir.exists()
    assert not has_legacy_windows_profile(tmp_path)
    assert keep_new.read_bytes() == b"new-eres2netv2-profile"
    assert keep_other.read_bytes() == b"keep-memory"


def test_windows_speaker_encoder_hot_reloads_dpapi_changes(tmp_path, monkeypatch):
    """Lazy-loading reads the DPAPI file fresh on each live_start so Settings changes take effect immediately."""
    path = tmp_path / WINDOWS_PROFILE_NAME
    monkeypatch.setattr(
        session_mod,
        "_default_windows_speaker_store",
        lambda data_dir=None: SpeakerProfileStore(DpapiProfileBackend(path, protect_fn=_xor_protect)),
    )
    monkeypatch.setattr(emb, "_sherpa", lambda: object())
    monkeypatch.setattr(emb, "models_ready", lambda root: True)

    assert session_mod._windows_speaker_encoder(None, data_dir=tmp_path) is None

    writer = SpeakerProfileStore(DpapiProfileBackend(path, protect_fn=_xor_protect))
    writer.save_enrollment(OWNER, model_sha256=emb.MODEL_SHA256, enabled=True)
    loaded = session_mod._windows_speaker_encoder(None, data_dir=tmp_path)
    assert loaded is not None
    profile, encoder = loaded
    assert profile.enabled and isinstance(encoder, emb.SpeakerEncoder)

    writer.set_enabled(False, expected_model_sha256=emb.MODEL_SHA256)
    assert session_mod._windows_speaker_encoder(None, data_dir=tmp_path) is None

    writer.set_enabled(True, expected_model_sha256=emb.MODEL_SHA256)
    monkeypatch.setattr(emb, "models_ready", lambda root: False)
    with pytest.raises(emb.SpeakerModelUnavailableError):
        session_mod._windows_speaker_encoder(None, data_dir=tmp_path)


def test_windows_voice_filter_strict_vad_and_owner_check(tmp_path, monkeypatch):
    # 1. Missing FireRedVAD fails closed (zero degradation).
    monkeypatch.setenv("SKYDIVE_FIRERED_VAD_DIR", str(tmp_path / "missing"))
    monkeypatch.setattr(emb, "bundled_vad_dirs", lambda: [tmp_path / "no-bundled"])
    pcm24k = b"\x00\x20" * 24000  # 1 second @ 24 kHz
    with pytest.raises(SpeakerProfileError, match="FireRedVAD"):
        WindowsVoiceFilter().process(pcm24k)

    # 2. Silence rejected even when profile is disabled.
    silent_det = SileroDetector(probability=lambda _: 0.1)
    assert WindowsVoiceFilter(detector=silent_det).process(pcm24k) == b""

    # 3. Voiced clip without profile passes through unchanged.
    voiced_det = SileroDetector(probability=lambda _: 0.9)
    assert WindowsVoiceFilter(detector=voiced_det).process(pcm24k) == pcm24k

    # 4. With enabled ERes2NetV2 profile: owner passes, non-owner rejected.
    profile = SpeakerProfileStore(MemoryProfileBackend()).save_enrollment(
        OWNER, model_sha256=emb.MODEL_SHA256, enabled=True
    )
    owner_enc = emb.SpeakerEncoder(extractor=lambda _: OWNER)
    other_enc = emb.SpeakerEncoder(extractor=lambda _: OTHER)
    assert WindowsVoiceFilter(profile=profile, encoder=owner_enc, detector=voiced_det).process(pcm24k) == pcm24k
    assert WindowsVoiceFilter(profile=profile, encoder=other_enc, detector=voiced_det).process(pcm24k) == b""


def test_models_ready_recognizes_bundled_firered_without_silero(tmp_path, monkeypatch):
    bundled = tmp_path / "bundled-firered"
    bundled.mkdir()
    model_root = tmp_path / "models"
    (model_root / "speaker-eres2netv2-v1").mkdir(parents=True)

    for name, content in ((emb.SPEAKER, b"eres"), (emb.FIRERED, b"fr"), (emb.CMVN, b"cmvn")):
        monkeypatch.setitem(emb.MODELS, name, (hashlib.sha256(content).hexdigest(), emb.MODELS[name][1]))

    (model_root / "speaker-eres2netv2-v1" / emb.SPEAKER).write_bytes(b"eres")
    (bundled / emb.FIRERED).write_bytes(b"fr")
    (bundled / emb.CMVN).write_bytes(b"cmvn")
    monkeypatch.setattr(emb, "bundled_vad_dirs", lambda: [bundled])

    # Silero is intentionally absent; bundled FireRedVAD + ERes2NetV2 is ready.
    assert emb.firered_dir(model_root) == bundled
    assert emb.models_ready(model_root) is True

    # prepare_models(..., names=(SPEAKER,)) downloads only the requested subset.
    fresh_root = tmp_path / "fresh-models"
    downloaded_urls: list[str] = []

    def fake_urlopen(url, timeout):
        downloaded_urls.append(url)
        return io.BytesIO(b"eres")

    monkeypatch.setattr(emb, "urlopen", fake_urlopen)
    emb.prepare_models(fresh_root, names=(emb.SPEAKER,))
    assert len(downloaded_urls) == 1 and emb.SPEAKER in downloaded_urls[0]
    assert emb.checked(fresh_root, emb.SPEAKER).is_file()


def test_windows_eou_fast_speculation_and_short_silence():
    def frame(c, pcm=b"", ms=20, epoch=1):
        return c.on_frame(voiced=bool(pcm), chunk_ms=ms, pcm_chunk=pcm or b"_", now_ts=2.0, epoch=epoch, frame_ts=1.5)

    # 1. With speculate_without_probe=True and default_silence_ms=450:
    #    - 200 ms -> probe_asr
    #    - 300 ms -> start_speculation even before probe returns
    #    - 450 ms -> commit_utterance (instead of 600 ms)
    c = EOUController(default_silence_ms=450, speculate_without_probe=True)
    frame(c, b"a")
    [probe] = frame(c, ms=200)
    assert probe.kind == "probe_asr" and c.state == EOUState.PAUSE_PROBING
    [start] = frame(c, ms=100)
    assert start.kind == "start_speculation" and c.state == EOUState.SPECULATIVE_RUNNING
    assert not frame(c, ms=130)
    [commit] = frame(c, ms=20)
    assert commit.kind == "commit_utterance" and commit.spec_id == start.spec_id

    # 2. Late probe returning "extend" postpones commit to 900 ms; resuming cancels speculation cleanly.
    c2 = EOUController(default_silence_ms=450, speculate_without_probe=True)
    frame(c2, b"a")
    [probe2] = frame(c2, ms=200)
    [start2] = frame(c2, ms=100)
    assert not c2.on_semantic_probe(probe2.utterance_id, evaluate_semantic_closure("帮我打开飞书，然后…"))
    assert not frame(c2, ms=200)  # 500 ms silence does NOT prematurely commit an extended clause
    [cancel] = frame(c2, b"b")
    assert cancel.kind == "cancel_speculation_and_merge" and cancel.spec_id == start2.spec_id

    # 3. Late probe returning fast stop aborts speculation and drops held writes.
    c3 = EOUController(default_silence_ms=450, speculate_without_probe=True)
    frame(c3, b"a")
    [probe3] = frame(c3, ms=200)
    frame(c3, ms=100)
    assert c3.hold_mutating_action("delete")
    [abort] = c3.on_semantic_probe(probe3.utterance_id, evaluate_semantic_closure("停，别点"))
    assert abort.kind == "commit_utterance" and not abort.released_actions and c3.run.status == "aborted"


def test_windows_ws_eou_speculation_respects_speaker_lock(monkeypatch, tmp_path):
    """Windows WS fast-brain enables 450 ms EOU + 300 ms speculation while NEVER bypassing SpeakerExecutionLock."""
    from brain_host import as_brain_host
    from test_lazy_transport import Peer

    as_brain_host(monkeypatch, "windows")

    class _FakeWS:
        async def send(self, _raw):
            return None

    async def run():
        cfg = Config(provider=RAIXIS_SEED, live_provider=RAIXIS_SKYDIVE, decider="local", stt="none")
        cfg.data_dir = str(tmp_path)
        s = session_mod.Session(cfg, _FakeWS())
        s.owner = True
        s.owner_proof = "a" * 64
        s.platform = "windows"
        s.capabilities.update({"ax.query", "live", "voice.out"})
        store = SpeakerProfileStore(MemoryProfileBackend())
        store.save_enrollment(OWNER, model_sha256=emb.MODEL_SHA256, enabled=True)
        s.windows_speaker_store = store

        peer = Peer()
        monkeypatch.setattr("freefall.skydive.adapters.qwen_realtime.ws_connect", AsyncMock(return_value=peer))
        monkeypatch.setattr(
            session_mod.Session,
            "_make_windows_audio_gate",
            lambda self, settings: AudioGate(
                SileroDetector(probability=lambda _: 1.0),
                profile=settings,
                allow_fallback=False,
            ),
        )
        await s.live_start(RAIXIS_SKYDIVE, speak=False)
        try:
            duplex = s.live.duplex
            assert duplex.eou_default_silence_ms == 450
            assert duplex.eou_speculate_without_probe is True
            assert isinstance(duplex.speaker, SpeakerExecutionLock)
            # While speaker lock is collecting (unverified), can_dispatch_action stays False -> preview never runs.
            duplex.speaker.begin_utterance(1, "1")
            assert duplex.speaker.can_dispatch_action(1, "1") is False
        finally:
            await s.close()

    asyncio.run(run())


def test_windows_build_ps1_bundles_firered_and_drops_cam_plus_plus():
    script = (ROOT / "clients/windows-app/build.ps1").read_text(encoding="utf-8")
    assert "firered_vad.onnx" in script
    assert "cmvn.json" in script
    assert "brain/models/firered-vad" in script
    assert "SileroDetector(require_firered=True)" in script
    assert "3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx" not in script
    assert "windows_speaker" not in script
    assert "windows_frontend" not in script
