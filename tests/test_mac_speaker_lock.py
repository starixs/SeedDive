import asyncio
import hashlib
import io
import sys
import threading

import pytest

np = pytest.importorskip("numpy")

from freefall.audio import speaker_embedding as emb  # noqa: E402
from freefall.audio.speaker_embedding import MODEL_SHA256, SpeakerEncoder, SpeakerModelUnavailableError  # noqa: E402
from freefall.audio.speaker_profile import (  # noqa: E402
    KeychainProfileBackend,
    MacSpeakerProfileStore,
    MemoryProfileBackend,
    SpeakerProfileError,
)
from freefall.live.speaker_lock import SpeakerExecutionLock  # noqa: E402

OWNER, OTHER = np.eye(192, dtype=np.float32)[:2]
FRAME = b"\x00\x20" * 320
SECOND = FRAME * 50
KEY = (1, "one")
EXPECTED = dict(expected_model_sha256=MODEL_SHA256)


@pytest.fixture(autouse=True)
def _clear_speaker_threshold_env(monkeypatch):
    monkeypatch.delenv("SKYDIVE_SPEAKER_THRESHOLD", raising=False)


def test_manifest_and_install(tmp_path, monkeypatch):
    assert MODEL_SHA256 == "eda0bf86422a9725a3523d5a1d3d75dedf340664e0ba65cfc1c7b2a78b6cf0b5"
    assert emb.MODELS[emb.VAD][0] == "2623a2953f6ff3d2c1e61740c6cdb7168133479b267dfef114a4a3cc5bdd788f"
    monkeypatch.setenv("FREEFALL_VOICE_MODEL_BASE", "https://local.invalid/")
    calls = []

    def fetch(url, timeout):
        calls.append(url)
        return io.BytesIO(b"ok" if url in {u for _, u in emb.MODELS.values()} else b"wrong")

    monkeypatch.setattr(emb, "urlopen", fetch)
    for name, (_, upstream) in emb.MODELS.items():
        assert emb.model_urls(name) == [
            f"https://local.invalid/{name}",
            upstream.replace("huggingface.co", "hf-mirror.com")
            if name in (emb.FIRERED, emb.CMVN)
            else f"https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/models/windows-speaker/{name}",
            upstream,
        ]
        monkeypatch.setitem(emb.MODELS, name, (hashlib.sha256(b"ok").hexdigest(), upstream))
    voice = tmp_path / "windows-voice"
    voice.mkdir()
    (voice / emb.VAD).write_bytes(b"ok")
    with pytest.raises(SpeakerModelUnavailableError):
        emb.checked(tmp_path, emb.VAD)
    emb.prepare_models(tmp_path)
    assert calls == [url for name in emb.MODELS for url in emb.model_urls(name)]
    path = emb.checked(tmp_path, emb.VAD)
    assert path.parent == tmp_path / "speaker-eres2netv2-v1"
    path.write_bytes(b"bad")
    with pytest.raises(SpeakerModelUnavailableError, match="SHA-256"):
        emb.checked(tmp_path, emb.VAD)


def test_missing_runtime(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "sherpa_onnx", None)
    with pytest.raises(SpeakerModelUnavailableError, match="sherpa_onnx"):
        SpeakerEncoder(tmp_path).extract_16k(SECOND)


def test_trim_normalize_and_enroll():
    seen = []

    def extract(samples):
        seen.append(samples)
        return OWNER * 3

    encoder = SpeakerEncoder(extractor=extract, voiced_samples=lambda x: 32000)
    quiet = bytes(6400)
    assert encoder.extract_16k(quiet + FRAME * 42 + quiet) is None
    assert encoder.extract_16k(quiet) is None
    assert not seen
    np.testing.assert_array_equal(encoder.extract_16k(quiet + SECOND + quiet), OWNER)
    assert seen[0].shape == (16000,) and np.all(seen[0] == 0.25)
    assert encoder.cosine_similarity(OWNER * 2, OTHER) == 0
    np.testing.assert_array_equal(encoder.enroll_16k(np.ones(64000, np.float32)), OWNER)
    for pcm in (SECOND * 3, SECOND * 16, b"x"):
        with pytest.raises(ValueError):
            encoder.enroll_16k(pcm)
    with pytest.raises(ValueError, match="Insufficient"):
        SpeakerEncoder(extractor=extract, voiced_samples=lambda x: 31999).enroll_16k(SECOND * 4)


def test_quiet_short_speech_survives_trimming():
    encoder = SpeakerEncoder(extractor=lambda _: OWNER)
    soft = np.full(320 * 17, 0.005, dtype=np.float32)
    np.testing.assert_array_equal(encoder.extract_16k(soft, minimum_s=0.28), OWNER)
    # Quiet consonants leave only 260 ms above the trim threshold: kept only for VAD-gated short segments.
    soft[:640] = soft[-640:] = 0.002
    assert encoder.extract_16k(soft, minimum_s=0.28) is None
    np.testing.assert_array_equal(encoder.extract_16k(soft, minimum_s=0.28, allow_untrimmed_short=True), OWNER)
    # AC zero crossings inside a 250 ms short clip must still pass when allow_untrimmed_short=True.
    ac = np.sin(np.linspace(0, 40 * np.pi, 4000, dtype=np.float32)) * 0.005
    ac[0] = ac[-1] = 0.002
    ac[100::50] = 0.0
    np.testing.assert_array_equal(encoder.extract_16k(ac, minimum_s=0.25, allow_untrimmed_short=True), OWNER)
    assert encoder.extract_16k(soft[:3200], minimum_s=0.28, allow_untrimmed_short=True) is None
    assert encoder.extract_16k(np.zeros_like(soft), minimum_s=0.28, allow_untrimmed_short=True) is None
    assert encoder.extract_16k(np.pad(soft[:3200], 1600), minimum_s=0.28, allow_untrimmed_short=True) is None


@pytest.mark.parametrize("bad", [np.zeros(192), np.ones(191), np.full(192, np.nan), np.full(192, np.inf)])
def test_invalid_embeddings(bad):
    assert SpeakerEncoder(extractor=lambda x: bad).extract_16k(SECOND) is None
    with pytest.raises(SpeakerProfileError):
        MacSpeakerProfileStore(MemoryProfileBackend()).save_enrollment(bad, model_sha256=MODEL_SHA256)


def test_store_round_trip_and_revocation():
    assert KeychainProfileBackend.service == "com.starixs.StarDive.speaker-profile"
    assert KeychainProfileBackend.account == "owner-cam-v1"
    backend = MemoryProfileBackend()
    store = MacSpeakerProfileStore(backend)
    assert store.status(**EXPECTED) == "missing"
    saved = store.save_enrollment(OWNER, model_sha256=MODEL_SHA256)
    assert not saved.enabled and store.status(**EXPECTED) == "disabled"
    loaded = MacSpeakerProfileStore(backend).load(**EXPECTED)
    np.testing.assert_array_equal(loaded.vector, OWNER)
    assert loaded.dim == 192 and loaded.version == 1 and not loaded.enabled
    active = store.set_enabled(True, **EXPECTED)
    assert not saved.vector.any() and store.status(**EXPECTED) == "enabled"
    current = store.load(**EXPECTED)
    store.delete()
    assert not current.vector.any() and not active.vector.any()
    assert backend.data is None and store.load(**EXPECTED) is None


def test_store_fail_closed(monkeypatch):
    backend = MemoryProfileBackend()
    store = MacSpeakerProfileStore(backend)
    with pytest.raises(SpeakerProfileError):
        store.save_enrollment(OWNER * 2, model_sha256=MODEL_SHA256)
    store.save_enrollment(OWNER, model_sha256=MODEL_SHA256)
    with pytest.raises(SpeakerProfileError, match="mismatch"):
        store.load(expected_model_sha256="0" * 64)
    raw = backend.data
    payload = raw[:-800] + (OWNER * 2).tobytes()
    for bad in (raw[:-1], bytes(len(raw)), payload + hashlib.sha256(payload).digest()):
        backend.data = bad
        with pytest.raises(SpeakerProfileError):
            store.load(**EXPECTED)

    def locked():
        raise SpeakerProfileError("locked")

    monkeypatch.setattr(backend, "read", locked)
    with pytest.raises(SpeakerProfileError, match="locked"):
        store.status(**EXPECTED)


def make_lock(extract, **kwargs):
    profile = MacSpeakerProfileStore(MemoryProfileBackend()).save_enrollment(
        OWNER, model_sha256=MODEL_SHA256, enabled=True
    )
    return SpeakerExecutionLock("session", profile, encoder=SpeakerEncoder(extractor=extract), **kwargs)


def test_disabled():
    lock = SpeakerExecutionLock("s", None, encoder=SpeakerEncoder(extractor=lambda x: pytest.fail()))
    lock.begin_utterance(*KEY)
    assert lock.state.status == "disabled" and lock.can_dispatch_action(*KEY) and lock.can_upload(*KEY)
    assert asyncio.run(lock.feed_16k(*KEY, SECOND, voiced=True)) == "disabled"


@pytest.mark.parametrize("policy", ["strict_zero_upload", "speculative_lock"])
def test_upload_and_execution(policy):
    calls = []

    def extract(x):
        calls.append(len(x))
        return OWNER

    lock = make_lock(extract, upload_policy=policy)
    assert lock.state.status == "idle" and not calls
    lock.begin_utterance(*KEY)
    strict = policy == "strict_zero_upload"
    assert lock.can_upload(*KEY) == (not strict)

    async def run():
        silence = bytes(len(FRAME))
        await lock.feed_16k(*KEY, silence, voiced=False)
        for _ in range(49):
            assert await lock.feed_16k(*KEY, FRAME, voiced=True) == "pending"
        assert not calls and not lock.can_dispatch_action(*KEY)
        assert lock.take_buffered_audio(*KEY) == b""
        assert await lock.feed_16k(*KEY, FRAME, voiced=True) == "verified"
        assert lock.can_dispatch_action(*KEY) and lock.can_upload(*KEY)
        assert lock.take_buffered_audio(*KEY) == (silence + SECOND if strict else b"")
        assert lock.take_buffered_audio(*KEY) == b""
        await lock.feed_16k(*KEY, SECOND, voiced=True)
        assert calls == [16000]
        lock.begin_utterance(1, "two")
        assert not lock.can_dispatch_action(*KEY) and not lock.can_dispatch_action(1, "two")
        assert await lock.feed_16k(1, "two", FRAME, voiced=True, final=True) == "cancel_to_closed"

    asyncio.run(run())


def embedding_at(score):
    return OWNER * score + OTHER * np.sqrt(1 - score**2)


@pytest.mark.parametrize(
    "frames,score,reason",
    [
        (10, 1.0, "too_short"),
        (14, 1.0, "too_short"),
        (15, 0.42, ""),
        (17, 0.42, ""),
        (22, 0.42, ""),
        (26, 0.33, "mismatch"),
        (26, 0.39, "mismatch"),
        (49, 0.42, ""),
        (50, 0.42, "mismatch"),
        (50, 0.46, ""),
        (60, 0.44, "mismatch"),
    ],
)
def test_final_threshold_uses_only_voiced_duration(frames, score, reason):
    lock = make_lock(lambda _: embedding_at(score))
    lock.begin_utterance(*KEY)
    prefix = FRAME * 8

    async def run():
        assert await lock.feed_16k(*KEY, prefix, voiced=False) == "pending"
        assert await lock.feed_16k(*KEY, FRAME * (frames - 1), voiced=True) == "pending"
        assert not lock.can_upload(*KEY) and lock.take_buffered_audio(*KEY) == b""
        result = await lock.feed_16k(*KEY, FRAME, voiced=True, final=True)
        assert result == ("cancel_to_closed" if reason else "verified")
        assert lock.state.reason == reason
        assert lock.can_dispatch_action(*KEY) == lock.can_upload(*KEY) == (not reason)
        assert lock.take_buffered_audio(*KEY) == (b"" if reason else prefix + FRAME * frames)

    asyncio.run(run())


@pytest.mark.parametrize(
    "score,first,final",
    [
        (0.25, "cancel_to_closed", "cancel_to_closed"),
        (0.29, "pending", "cancel_to_closed"),
        (0.42, "pending", "verified"),
        (0.46, "verified", "verified"),
    ],
)
def test_short_discount_applies_only_at_final(score, first, final):
    lock = make_lock(lambda _: embedding_at(score), verify_window_s=0.85)
    lock.begin_utterance(*KEY)
    assert asyncio.run(lock.feed_16k(*KEY, FRAME * 43, voiced=True)) == first
    if first == "pending":
        assert lock.state.reason == "borderline_deferred"
        assert not lock.can_upload(*KEY) and not lock.take_buffered_audio(*KEY)
    assert asyncio.run(lock.feed_16k(*KEY, b"", voiced=False, final=True)) == final
    assert lock.state.similarity == pytest.approx(score)
    if final == "cancel_to_closed":
        assert lock.state.reason == "mismatch" and not lock.can_dispatch_action(*KEY)
        assert not lock.can_upload(*KEY) and not lock.take_buffered_audio(*KEY)


@pytest.mark.parametrize(
    "frames,score,settings,decision",
    [
        (17, 0.54, {}, "cancel_to_closed"),
        (17, 0.56, {}, "verified"),
        (50, 0.56, {}, "cancel_to_closed"),
        (50, 0.61, {}, "verified"),
        (17, 0.37, {"threshold": 0.40}, "cancel_to_closed"),
        (17, 0.52, {"threshold": 0.55}, "verified"),
        (17, 0.52, {"threshold": 0.55, "defer_floor": 0.53}, "cancel_to_closed"),
        (13, 0.61, {"min_final_voiced_s": 0.25}, "verified"),
    ],
)
def test_threshold_overrides(monkeypatch, frames, score, settings, decision):
    monkeypatch.setenv("SKYDIVE_SPEAKER_THRESHOLD", "0.60")
    lock = make_lock(lambda _: embedding_at(score), **settings)
    lock.begin_utterance(*KEY)
    assert asyncio.run(lock.feed_16k(*KEY, FRAME * frames, voiced=True, final=True)) == decision


def test_borderline_recovers_on_full_utterance():
    async def run():
        scores = iter([0.29, 0.60])
        lock = make_lock(lambda _: embedding_at(next(scores)))
        lock.begin_utterance(*KEY)
        assert await lock.feed_16k(*KEY, SECOND, voiced=True) == "pending"
        assert lock.state.reason == "borderline_deferred"
        assert not lock.can_upload(*KEY) and not lock.can_dispatch_action(*KEY)
        assert await lock.feed_16k(*KEY, FRAME * 30, voiced=True) == "pending"
        assert await lock.feed_16k(*KEY, b"", voiced=False, final=True) == "verified"
        assert lock.can_dispatch_action(*KEY) and lock.state.similarity == pytest.approx(0.60)

    asyncio.run(run())


def test_final_awaits_inflight_mid_verification():
    """final=True arriving while 1s verification is still running must await it instead of rejecting."""

    async def run():
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()

        def slow_owner(_samples):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return OWNER

        lock = make_lock(slow_owner)
        lock.begin_utterance(*KEY)
        mid = asyncio.create_task(lock.feed_16k(*KEY, SECOND, voiced=True))
        await asyncio.wait_for(entered.wait(), 5)
        fin = asyncio.create_task(lock.feed_16k(*KEY, b"", voiced=False, final=True))
        await asyncio.sleep(0.02)
        assert not fin.done()
        release.set()
        assert await mid == "verified"
        assert await fin == "verified"
        assert lock.can_dispatch_action(*KEY)

    asyncio.run(run())


def test_failure_preserves_main_task():
    def fail(x):
        raise SpeakerModelUnavailableError()

    async def run():
        main = asyncio.create_task(asyncio.Event().wait())
        for extract in (fail, lambda x: OTHER):
            lock = make_lock(extract, upload_policy="speculative_lock")
            lock.begin_utterance(*KEY)
            assert await lock.feed_16k(*KEY, SECOND, voiced=True) == "cancel_to_closed"
            assert not lock.can_upload(*KEY) and not lock.can_dispatch_action(*KEY)
            assert not main.done() and not main.cancelling()
        main.cancel()
        await asyncio.gather(main, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("new", [(2, "one"), (1, "two")])
def test_serial_late_result(new):
    async def run():
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()
        calls = []

        def extract(x):
            calls.append(1)
            if len(calls) == 1:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(5)
                return OWNER
            return OTHER

        lock = make_lock(extract)
        lock.begin_utterance(*KEY)
        old = asyncio.create_task(lock.feed_16k(*KEY, SECOND, voiced=True))
        await asyncio.wait_for(entered.wait(), 5)
        assert not lock.can_dispatch_action(*KEY)
        assert await lock.feed_16k(*KEY, SECOND, voiced=True) == "pending"
        lock.begin_utterance(*new)

        async def unblock():
            assert lock.state.status == "verifying" and len(calls) == 1
            release.set()

        unblocker = asyncio.create_task(unblock())
        assert await lock.feed_16k(*new, SECOND, voiced=True) == "cancel_to_closed"
        await unblocker
        assert await old == "cancel_to_closed"
        assert len(calls) == 2 and lock.state.reason == "mismatch"
        assert not lock.can_dispatch_action(*new)

    asyncio.run(run())


@pytest.mark.parametrize(
    "text,duration,stop",
    [
        ("停", 0.799, True),
        ("停", 0.8, False),
        ("确认", 0.5, False),
        ("点它", 0.5, False),
        ("停止然后点击", 0.4, False),
        ("选择", 0.6, False),
    ],
)
def test_stop_only(text, duration, stop):
    lock = make_lock(lambda x: pytest.fail())
    lock.begin_utterance(*KEY)
    result = lock.check_fast_stop(*KEY, text, duration_s=duration)
    assert (result == "fast_stop") == stop
    assert not lock.state.verified and not lock.can_dispatch_action(*KEY)
    assert asyncio.run(lock.feed_16k(*KEY, FRAME, voiced=True, final=True)) == "cancel_to_closed"


@pytest.mark.parametrize("event", ["delete", "cancel", "stop"])
def test_revoke_in_flight(event):
    async def run():
        store = MacSpeakerProfileStore(MemoryProfileBackend())
        profile = store.save_enrollment(OWNER, model_sha256=MODEL_SHA256, enabled=True)
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()

        def extract(samples):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return OWNER

        lock = SpeakerExecutionLock("s", profile, encoder=SpeakerEncoder(extractor=extract))
        lock.begin_utterance(*KEY)
        task = asyncio.create_task(lock.feed_16k(*KEY, SECOND, voiced=True))
        await asyncio.wait_for(entered.wait(), 5)
        try:
            if event == "delete":
                store.delete()
            elif event == "cancel":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                assert lock.check_fast_stop(*KEY, "停", duration_s=0.5) == "fast_stop"
        finally:
            release.set()
        if event != "cancel":
            assert await task == "cancel_to_closed"
        assert not lock.can_dispatch_action(*KEY)
        assert not lock.take_buffered_audio(*KEY)


def test_env_threshold_below_default_defer_floor_never_crashes(monkeypatch):
    """SKYDIVE_SPEAKER_THRESHOLD in [0.25, 0.30) must not crash lock init (on or off)."""
    for raw in ("0.25", "0.28", "0.29"):
        monkeypatch.setenv("SKYDIVE_SPEAKER_THRESHOLD", raw)
        disabled = SpeakerExecutionLock("s", None, encoder=SpeakerEncoder(extractor=lambda _: OWNER))
        assert disabled.state.status == "disabled"
        enabled = make_lock(lambda _: embedding_at(0.285))
        enabled.begin_utterance(*KEY)
        result = asyncio.run(enabled.feed_16k(*KEY, SECOND, voiced=True))
        assert result == ("pending" if raw == "0.29" else "verified")
    # Explicit invalid defer_floor > threshold still raises.
    with pytest.raises(ValueError, match="Invalid speaker verification settings"):
        make_lock(lambda _: OWNER, threshold=0.30, defer_floor=0.40)


def test_long_borderline_utterance_preserves_head_and_drops_trailing_silence():
    """4–6s borderline utterances keep their spoken head intact while dropping trailing EOU silence."""
    captured_lengths: list[int] = []
    scores = [0.40, 0.62]

    def extract(samples):
        captured_lengths.append(len(samples))
        s = scores.pop(0)
        return OWNER * s + OTHER * np.sqrt(1 - s**2)

    async def run():
        lock = make_lock(extract)
        lock.begin_utterance(*KEY)
        # 1.0s voiced -> borderline deferred (0.40)
        assert await lock.feed_16k(*KEY, SECOND, voiced=True) == "pending"
        assert lock.state.reason == "borderline_deferred"
        # 0.2s natural inter-word pause + 4.0s more voiced speech (5.2s total spoken span)
        assert await lock.feed_16k(*KEY, FRAME * 10, voiced=False) == "pending"
        for _ in range(4):
            assert await lock.feed_16k(*KEY, SECOND, voiced=True) == "pending"
        # 1.2s trailing EOU silence must NOT enter _speech or evict the head
        for _ in range(60):
            assert await lock.feed_16k(*KEY, FRAME, voiced=False) == "pending"
        assert await lock.feed_16k(*KEY, b"", voiced=False, final=True) == "verified"
        assert captured_lengths == [16000, 16000 * 5 + 3200]  # 5.0s voiced + 0.2s inter-word pause, 0s tail silence

    asyncio.run(run())


def test_concurrent_final_calls_converge_to_verified():
    """Concurrent final=True calls during final verification must await and converge to verified."""

    async def run():
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()

        def slow_owner(_samples):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return OWNER

        lock = make_lock(slow_owner)
        lock.begin_utterance(*KEY)
        for _ in range(30):
            assert await lock.feed_16k(*KEY, FRAME, voiced=True) == "pending"
        fin1 = asyncio.create_task(lock.feed_16k(*KEY, b"", voiced=False, final=True))
        await asyncio.wait_for(entered.wait(), 5)
        fin2 = asyncio.create_task(lock.feed_16k(*KEY, b"", voiced=False, final=True))
        await asyncio.sleep(0.02)
        assert not fin2.done()
        release.set()
        assert await fin1 == "verified"
        assert await fin2 == "verified"
        assert lock.can_dispatch_action(*KEY)

    asyncio.run(run())

    asyncio.run(run())
