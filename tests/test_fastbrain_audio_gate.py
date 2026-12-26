import math
import struct

import pytest

from freefall.audio.silero import SileroDetector
from freefall.skydive.audio_gate import AudioGate

QUIET = bytes(640)


def tone(level, fan=0):
    return struct.pack(
        "<320h", *(int(level * math.sin(i * math.pi / 20) + fan * math.sin(i * math.pi / 80)) for i in range(320))
    )


def gate(**kw):
    return AudioGate(SileroDetector(probability=lambda x: 1), clock=lambda: 1, **kw)


@pytest.mark.parametrize("age", [499, 500, 501])
def test_age(age):
    g = gate(clock_offset_s=-1)
    events = g.feed_packet(bytes(960), 2 - age / 1000)
    assert [e.kind for e in events] == (["drop_stale"] if age > 500 else [])
    assert g.sample_pos == (0 if events else 320)


def test_overflow_and_discontinuity():
    g = gate()
    for _ in range(5):
        g.feed_packet(tone(900), 1)
    assert g.state == "open"
    assert g.feed_packet(QUIET, pending_bytes=15361)[0].kind == "overflow"
    assert g.state == "closed"
    for _ in range(4):
        g.feed_packet(tone(900), 1)
    assert [e.kind for e in g.feed_packet(tone(900), 0.99)] == ["reset"]
    assert g.state == "closed"


def test_24khz_backlog_accepts_25_packets_and_rejects_the_next():
    g = gate()
    packet = bytes(960)
    assert not any(event.kind == "overflow" for event in g.feed_packet(packet, pending_bytes=24 * len(packet)))
    events = g.feed_packet(packet, pending_bytes=25 * len(packet))
    assert [event.kind for event in events] == ["overflow"]
    assert g.state == "closed"


def test_exact_intervals_and_tail():
    g = gate()
    packets = [struct.pack("<320h", *([i] * 320)) for i in range(15)] + [tone(1200)] * 7
    for p in packets[:19]:
        assert not g.feed_packet(p)
    events = [g.feed_packet(p)[0] for p in packets[19:]]
    assert [(e.kind, e.sample_start, e.sample_end) for e in events] == [
        ("open", 2400, 6400),
        ("audio", 6400, 6720),
        ("audio", 6720, 7040),
    ]
    assert b"".join(e.pcm16 for e in events) == b"".join(packets)[4800:]
    for _ in range(20):
        assert len(g.feed_packet(QUIET)) == 1
    assert g.feed_packet(QUIET, target_silence_ms=420)[-1].kind == "close"


def test_click_and_hard_stop():
    g = gate(max_utterance_ms=25_000)
    for p in [tone(1100)] * 4 + [QUIET]:
        assert not g.feed_packet(p)
    g.reset()
    events = [e for _ in range(1250) for e in g.feed_packet(tone(900))]
    assert events[-1].reason == "limit" and g.state == "closed"
    assert sum(len(e.pcm16) for e in events) == 800000


@pytest.mark.parametrize("fan", [600, 1000, 1600])
def test_fallback_fan(tmp_path, fan):
    g = AudioGate(SileroDetector(tmp_path / "missing"))
    assert not g.detector.available and g.detector.backend == "unavailable" and g.detector.reason
    for _ in range(37):
        assert not g.feed_packet(tone(0, fan))
    assert not g.noise_floor
    assert not g.feed_packet(tone(0, fan))
    assert g.noise_floor > 0
    for _ in range(60):
        assert not g.feed_packet(tone(0, fan))
    for level in [2600, 4400, 3000, 4800, 2900]:
        events = g.feed_packet(tone(level, fan))
    assert events[0].kind == "open"
    for _ in range(32):
        assert len(g.feed_packet(tone(0, fan))) == 1
    assert g.feed_packet(tone(0, fan))[-1].silent_ms == 660
    assert g.state == "closed"


def test_neural_veto_and_window_reset(tmp_path):
    calls = []
    d = SileroDetector(probability=lambda x: calls.append(len(x)) or 0)
    g = AudioGate(d)
    for _ in range(9):
        assert not g.feed_packet(tone(1100))
    d.reset()
    d.feed(QUIET)
    assert calls == [512] * 5
    path = tmp_path / "invalid"
    path.write_bytes(b"invalid")
    assert "SHA" in SileroDetector(path).reason


def test_voice_fixtures_with_fan(tmp_path):
    from pathlib import Path
    import os

    np = pytest.importorskip("numpy")
    from freefall.audio import read_wav
    from test_vad_noise_escape import fan

    paths = sorted(
        p for p in (Path(__file__).parent / "fixtures").glob("voice*/*.wav") if p.stem not in ("silence", "cough")
    )
    assert len(paths) >= 14
    noise = np.frombuffer(fan(6), "<i2").astype("i")
    detectors = [SileroDetector(tmp_path / "missing")]
    if os.getenv("SKYDIVE_SILERO_ONNX") or os.getenv("SKYDIVE_FIRERED_VAD_DIR"):
        detectors.append(SileroDetector())
        detector = detectors[-1]
        assert detector.available, detector.reason
        if os.getenv("SKYDIVE_FIRERED_VAD_DIR"):
            assert detector.backend == "firered", detector.reason
        pcm, _ = read_wav(paths[0])
        voice = np.frombuffer(pcm, "<i2").astype("i")
        start = max(0, int(np.argmax(np.abs(voice))) - 640)
        for frames in range(1, 5):
            n = frames * 320
            mixed = noise[:64000].copy()
            mixed[32000 : 32000 + n] += voice[start : start + n]
            gate = AudioGate(detector)
            for frame in mixed.clip(-32768, 32767).astype("<i2").reshape(-1, 320):
                assert not gate.feed_packet(frame.tobytes()), (detector.backend, frames)
    for detector in detectors:
        misses = []
        for path in paths:
            g = AudioGate(detector)
            pcm, rate = read_wav(path)
            assert rate == 16000
            signal = np.frombuffer(pcm, "<i2")
            mixed = noise.copy()
            mixed[32000 : 32000 + len(signal)] += signal
            events = [
                e
                for frame in mixed.clip(-32768, 32767).astype("<i2").reshape(-1, 320)
                for e in g.feed_packet(frame.tobytes())
                if e.kind == "open"
            ]
            assert all(32000 < e.sample_end <= 32000 + len(signal) + 4000 for e in events), (
                detector.backend,
                path.name,
                [e.sample_end for e in events],
            )
            if not events:
                misses.append(path.name)
        assert not misses, (detector.backend, misses)


def test_steady_escape_during_turn(tmp_path):
    g = AudioGate(SileroDetector(tmp_path / "missing"))
    for level in [2000, 6000, 3000, 5100, 7500]:
        events = g.feed_packet(tone(level))
    assert events[0].kind == "open"
    for _ in range(37):
        assert len(g.feed_packet(tone(900))) == 1
    assert g.feed_packet(tone(900))[-1].reason == "steady"
    assert g.state == "closed" and g.noise_floor > 0


def test_neural_spike_cannot_use_fan_as_speech():
    windows = iter(range(1, 26))
    g = AudioGate(SileroDetector(probability=lambda _: float(next(windows) == 10)))
    for _ in range(25):
        assert not g.feed_packet(tone(0, 600))


def test_neural_fan_requires_five_voiced_packets():
    detected = False
    g = AudioGate(SileroDetector(probability=lambda _: float(detected)))
    for _ in range(80):
        assert not g.feed_packet(tone(0, 600))
    detected = True
    for packet in [tone(3000, 600)] * 4 + [tone(0, 600)] * 5 + [tone(3000, 600)] * 4:
        assert not g.feed_packet(packet)
    assert g.feed_packet(tone(3000, 600))[0].kind == "open"


def test_firered_packet_boundaries_reset_and_fallback(monkeypatch, tmp_path):
    import hashlib
    import sys
    from types import SimpleNamespace

    np = pytest.importorskip("numpy")

    from freefall.audio import silero, speaker_embedding as emb
    from freefall.audio.firered_vad import _fbank

    monkeypatch.setenv("FREEFALL_MODELS_DIR", str(tmp_path))
    monkeypatch.setenv("SKYDIVE_FIRERED_VAD_DIR", str(tmp_path / "missing"))
    monkeypatch.delenv("SKYDIVE_SILERO_ONNX", raising=False)
    directory = emb.model_dir(tmp_path)
    directory.mkdir()
    stats = b'{"means":[0],"inv_stddevs":[1]}'
    for name, data in [(emb.FIRERED, b"model"), (emb.CMVN, stats), (emb.VAD, b"silero")]:
        (directory / name).write_bytes(data)
        monkeypatch.setitem(emb.MODELS, name, (hashlib.sha256(data).hexdigest(), "unused"))

    features = []

    def run(outputs, inputs):
        features.append(inputs["feat"][0])
        states = [inputs[f"cache_{i}"] for i in range(8)]
        assert all(s.shape == (1, 128, 10) and np.all(s == len(features) - 1) for s in states)
        return [np.ones((1, 2, 1)), *(s + 1 for s in states)]

    runtime = SimpleNamespace(
        SessionOptions=SimpleNamespace, InferenceSession=lambda *a, **kw: SimpleNamespace(run=run)
    )
    monkeypatch.setitem(sys.modules, "onnxruntime", runtime)
    detector = SileroDetector()
    assert detector.backend == "firered"
    first, second = tone(1900), tone(3900)
    for packet in (first, second):
        assert detector.feed(packet) == 1
    expected = _fbank(np.frombuffer(bytes(480) + first + second, "<i2").astype(np.float32))
    np.testing.assert_allclose(np.vstack(features), expected, atol=1e-5)
    initial = features[0]
    features.clear()
    detector.reset()
    detector.feed(first)
    np.testing.assert_array_equal(initial, features[-1])

    features.clear()
    g = AudioGate(detector)
    for _ in range(4):
        assert not g.feed_packet(first)
    assert g.feed_packet(first)[0].kind == "open"

    monkeypatch.setattr(silero, "SHA256", emb.MODELS[emb.VAD][0])
    monkeypatch.setattr(silero, "_Sherpa", lambda path: lambda samples: 0.75)
    (directory / emb.CMVN).write_bytes(b"corrupt")
    fallback = SileroDetector()
    assert fallback.backend == "sherpa_onnx" and fallback.feed(bytes(1024)) == 0.75
