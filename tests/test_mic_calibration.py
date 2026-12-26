import asyncio
import importlib.util
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

np = pytest.importorskip("numpy")

from freefall import cli  # noqa: E402
from freefall.audio import read_wav, speaker_embedding, speaker_profile  # noqa: E402
from freefall.audio.mic_calibration import (  # noqa: E402
    AudioEvalLog,
    GateProfile,
    MicAcousticProfile,
    MicProfileStore,
    analyze_calibration,
    gate_profile_for,
    summarize_eval_log,
    format_eval_report,
)
from freefall.audio.silero import SileroDetector  # noqa: E402
from freefall.config import Config  # noqa: E402
from freefall.skydive.audio_gate import AudioGate  # noqa: E402
from test_fastbrain_audio_gate import tone, gate  # noqa: E402
from test_fastbrain_full_duplex_e2e import Client, live, _Peer, _Turn, until, SILENCE  # noqa: E402


def test_mic_models():
    clean = analyze_calibration(tone(30) * 150, tone(1200) * 500)
    noisy = analyze_calibration(tone(550) * 150, tone(1200) * 500)
    assert clean["nearfield_rms_threshold"] < noisy["nearfield_rms_threshold"]
    assert clean["snr_db"] > 18 and clean["isolation_grade"] == "high_nearfield"
    assert noisy["snr_db"] < 10 and noisy["isolation_grade"] == "farfield_overlap"
    assert "声纹" in noisy["diagnosis"]
    p = MicAcousticProfile("mic", "internal", calibrated=True, **noisy)
    for model, levels in ((None, [160, 300, 520]), (p, None)):
        profiles = [gate_profile_for(model, mode_override=m) for m in ("quiet", "auto", "nearfield")]
        starts = [x.min_rms for x in profiles]
        assert starts == sorted(set(starts))
        if levels:
            assert starts == levels
        assert [x.vad_threshold for x in profiles] == [0.45, 0.5, 0.62]
        assert all(x.adaptive_floor and x.calibrated == bool(model) for x in profiles)
    for kwargs in (
        dict(min_rms=float("inf")),
        dict(noise_margin=0.9),
        dict(hold_min_rms=301),
        dict(sensitivity_mode="bad"),
    ):
        with pytest.raises(ValueError):
            GateProfile(**kwargs)


@pytest.mark.parametrize("a,s", [(63998, 320000), (96001, 320000), (96000, 480002), (96000, 128001), (96000, 320000)])
def test_invalid(a, s):
    with pytest.raises(ValueError):
        analyze_calibration(bytes(a), bytes(s))


def test_noise_tracking():
    prob = 0
    g = AudioGate(
        SileroDetector(probability=lambda _: prob), profile=GateProfile(adaptive_floor=True, initial_noise_floor=42)
    )

    def feed(n, level):
        for _ in range(n):
            g.feed_packet(tone(level), target_silence_ms=2000)

    feed(100, 700)
    assert 490 < g.noise_floor < 500
    feed(180, 100)
    assert 68 < g.noise_floor < 75
    prob = 1
    feed(15, 3000)
    assert g.state == "open"
    floor = g.noise_floor
    prob = 0
    feed(60, 3000)
    assert g.state == "open"
    assert g.noise_floor == floor
    g.reset()
    assert g.noise_floor == 42


@pytest.mark.parametrize(
    "mode,level,field", [("quiet", 300, "calibrated_only_opens"), ("nearfield", 550, "shadow_only_opens")]
)
def test_pair(mode, level, field):
    analysis = analyze_calibration(tone(550 if mode == "nearfield" else 25) * 150, tone(1200) * 500)
    profile = MicAcousticProfile("usb", "USB", calibrated=True, **analysis)
    g = gate(profile=gate_profile_for(profile, mode_override=mode))
    for _ in range(100):
        g.feed_packet(tone(level), target_silence_ms=2000)
    m = g.drain_window_metrics()
    assert m[field] == 0 and m["frames_total"] == 100
    assert m["opens"] + m["shadow_default_opens"] == 1
    g.reset()
    assert g.drain_window_metrics()[field] == 1
    g.reset()
    assert g.drain_window_metrics()[field] == 0


@pytest.mark.parametrize("mode,start", [("quiet", 300), ("nearfield", 550)])
@pytest.mark.parametrize("delay", range(1, 8))
def test_rising_onsets_across_windows(mode, start, delay):
    g = gate(profile=gate_profile_for(None, mode_override=mode))
    # One threshold is crossed first. Drain while only that gate is open.
    for i in range(delay + 5):
        g.feed_packet(tone(start + 10 * i if i < delay else 1000))
        if i == 4:
            assert (g.state == "open") != g.shadow_open
            first = g.drain_window_metrics()
            assert first["shadow_only_opens"] == first["calibrated_only_opens"] == 0
    assert g.state == "open" and g.shadow_open
    for _ in range(33):
        g.feed_packet(bytes(640))
    assert g.state == "closed" and not g.shadow_open
    last = g.drain_window_metrics()
    assert last["shadow_only_opens"] == last["calibrated_only_opens"] == 0


def assert_private(path, mode):
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == mode
        return
    # Windows stat bits report the read-only attribute. Inspect the DACL
    # instead, including inherited grants on the rotated and replaced files.
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    check = """
        $ErrorActionPreference = 'Stop'
        # Do not depend on module autoloading in a child of a different
        # PowerShell version. Read the same DACL through .NET Framework.
        $path = $env:TEST_MIC_FILE
        if ([System.IO.Directory]::Exists($path)) {
            $acl = [System.IO.Directory]::GetAccessControl($path)
        } else {
            $acl = [System.IO.File]::GetAccessControl($path)
        }
        $sid = [System.Security.Principal.SecurityIdentifier]
        $current = [System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value
        $owner = $acl.GetOwner($sid).Value
        # Current account, SYSTEM, built-in administrators and OWNER RIGHTS.
        $private = @($current, 'S-1-5-18', 'S-1-5-32-544', 'S-1-3-4')
        if ($owner -notin $private) { throw 'unexpected file owner' }
        $grants = 0
        foreach ($rule in $acl.GetAccessRules($true, $true, $sid)) {
            if ($rule.AccessControlType -ne [System.Security.AccessControl.AccessControlType]::Allow) { continue }
            $grants += 1
            if ($rule.IdentityReference.Value -notin $private) { throw 'access granted outside the private profile' }
        }
        if ($grants -eq 0) { throw 'missing access rules' }
    """
    subprocess.run(
        [str(shell), "-NoProfile", "-NonInteractive", "-Command", check],
        env={**os.environ, "TEST_MIC_FILE": str(path)},
        check=True,
        timeout=15,
    )


def test_profile_priority_and_recovery(tmp_path, monkeypatch):
    store = MicProfileStore(tmp_path / "data")
    monkeypatch.setenv("FREEFALL_MIC_UID", "env")
    assert store.get_profile().mic_uid == "env"
    store.set_mode("first", "quiet")
    store.select_mic("second", "USB")
    assert store.get_profile().mic_uid == "second"
    assert store.get_profile("first").sensitivity_mode == "quiet"
    assert_private(store.path.parent, 0o700)
    assert_private(store.path, 0o600)
    doc = json.loads(store.path.read_text())
    doc["profiles"]["second"]["sensitivity_mode"] = "not-a-mode"
    store.path.write_text(json.dumps(doc))
    assert store.resolve_gate_profile()[0] == gate_profile_for(None)


def test_local_vad_and_pair():
    if not os.getenv("SKYDIVE_FIRERED_VAD_DIR"):
        pytest.skip("optional local weights")

    def vad():
        detector = SileroDetector()
        assert detector.backend == "firered"
        return detector

    paths = sorted(
        p for p in (Path(__file__).parent / "fixtures").glob("voice*/*.wav") if p.stem not in ("silence", "cough")
    )
    pcm = b"".join(read_wav(p)[0] for p in paths)[:320000]
    data = analyze_calibration(bytes(96000), pcm, vad=vad())
    profile = MicAcousticProfile("test", "mic", calibrated=True, **data)
    g = AudioGate(vad(), profile=gate_profile_for(profile))
    for i in range(0, len(pcm), 640):
        g.feed_packet(pcm[i : i + 640])
    m = g.drain_window_metrics()
    assert m["opens"] and m["shadow_default_opens"]

    assert len(paths) >= 14
    for mode in ("quiet", "nearfield"):
        g = AudioGate(vad(), profile=gate_profile_for(None, mode_override=mode))
        offsets = []
        for path in paths:
            pcm, rate = read_wav(path)
            assert rate == 16000
            pcm += bytes(-len(pcm) % 640 + 50 * 640)
            actual = shadow = None
            for i in range(0, len(pcm), 640):
                g.feed_packet(pcm[i : i + 640])
                if actual is None and g.state == "open":
                    actual = i // 640
                if shadow is None and g.shadow_open:
                    shadow = i // 640
            m = g.drain_window_metrics()
            assert m["opens"] == m["shadow_default_opens"] == 1, (mode, path.name)
            assert g.state == "closed" and not g.shadow_open
            assert m["shadow_only_opens"] == m["calibrated_only_opens"] == 0, (mode, path.name)
            offsets.append(actual - shadow)
        assert any(1 <= abs(offset) <= 7 for offset in offsets)


def test_eval(monkeypatch, tmp_path):
    path = tmp_path / "metrics" / "audio-eval.jsonl"
    secret = "不要把这句话写到评估里"
    log = AudioEvalLog(
        path,
        meta=dict(
            mic_uid="private-uid",
            device_name="built-in",
            calibrated=False,
            sensitivity_mode="auto",
            vad_backend="injected",
            profile_snr_db=0,
            effective_min_rms=300,
            effective_vad_threshold=0.5,
            speaker_lock_enabled=False,
        ),
    )

    async def run():
        peer = _Peer([_Turn("done 好", secret)])
        async with live(monkeypatch, [peer]) as (a, client, mic, dial):
            a.duplex.audio_eval = log
            await mic.feed(3000, SILENCE)
            assert json.loads(path.read_text())["duration_s"] == 60
            a.duplex.rebind = True
            await mic.say(secret)
            await until(lambda: a.turn and a.turn.done())

    asyncio.run(run())
    raw = path.read_text()
    assert secret not in raw and "private-uid" not in raw and "transcript" not in raw
    rows = [json.loads(x) for x in raw.splitlines()]
    assert [r["kind"] for r in rows] == ["window", "utterance", "window"]
    assert rows[1]["speech_rms_p50"] > 0
    for db in (-40, -25):
        log.write("window", dict(rows[0], ambient_dbfs_p50=db))
    summary = summarize_eval_log(path)
    assert {r["noise_bucket"] for r in summary} == {"安静", "日常", "嘈杂"}
    assert "影子独开" in format_eval_report(summary)
    log.write("utterance", dict(rows[1], close_reason="speaker_rejected", outcome="discarded"))
    assert sum(g["speaker_rejections"] for g in summarize_eval_log(path)) == 1
    for spk_reason in ("buffer_limit", "invalid_pcm"):
        log.write(
            "utterance",
            dict(rows[1], close_reason="speaker_rejected", outcome="discarded", speaker_reason=spk_reason),
        )
        assert json.loads(path.read_text().splitlines()[-1])["speaker_reason"] == spk_reason
    with path.open("ab") as f:
        f.write((raw.encode() * (2100000 // len(raw.encode()) + 1)))
    log.write("window", rows[0])
    assert 1000000 < path.stat().st_size < 1200000
    assert_private(path, 0o600)
    assert all(json.loads(x)["kind"] for x in path.read_text().splitlines())


def test_cli(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("FREEFALL_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("SKYDIVE_FIRERED_VAD_DIR", raising=False)
    monkeypatch.setattr(speaker_embedding, "models_ready", lambda _: True)
    monkeypatch.setattr(
        speaker_embedding.SpeakerEncoder,
        "enroll_16k",
        lambda self, pcm: np.ones(speaker_embedding.DIM, dtype=np.float32) / np.sqrt(speaker_embedding.DIM),
    )
    backend = speaker_profile.MemoryProfileBackend()
    monkeypatch.setattr(speaker_profile, "KeychainProfileBackend", lambda: backend)
    orig = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda n: True if n == "sherpa_onnx" else orig(n))

    def run(*args):
        assert cli.main(["mic-calibrate", *args]) == 0
        return json.loads(capsys.readouterr().out)

    assert not run("status")["calibrated"]
    assert run("select", "--mic-uid", "usb", "--mic-name", "无线")["device_name"] == "无线"
    assert run("set-mode", "quiet")["sensitivity_mode"] == "quiet"
    store = speaker_profile.MacSpeakerProfileStore()
    for enabled in (False, True):
        if enabled:
            store.set_enabled(True, expected_model_sha256=speaker_embedding.MODEL_SHA256)
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(bytes(144000) + tone(1200) * 750)))
        result = run("calibrate", "--mic-uid", "usb", "--also-enroll-speaker")
        assert result["speaker_updated"] and result["calibrated"]
        assert store.load(expected_model_sha256=speaker_embedding.MODEL_SHA256).enabled == enabled
    assert run("status")["sensitivity_mode"] == "quiet"
    assert not run("delete", "--mic-uid", "usb")["calibrated"]
    assert run("report", "--days", "1", "--json") == []
    assert_private(tmp_path / "data/mic-profiles.json", 0o600)


def test_session(monkeypatch, tmp_path):
    async def run():
        s = Client("success").session
        s.owner = True
        s.platform = "macos"
        s.cfg.data_dir = str(tmp_path)
        store = MicProfileStore(tmp_path)
        store.set_mode("usb", "nearfield")
        monkeypatch.setattr(Config, "api_key", lambda *args: "offline")
        for mode in ("nearfield", "auto"):
            await s.live_start("qwen-direct:qwen3.8-omni-flash-realtime")
            try:
                assert s.live.duplex.gate.profile.sensitivity_mode == mode
                assert s.live.duplex.audio_eval.path.parent == tmp_path
            finally:
                await s.live_stop()
            store.path.write_text("{broken")

    asyncio.run(run())


def test_fallback_fan_gust(tmp_path):
    def fan(rms, count, seed):
        x = np.random.default_rng(seed).standard_normal(count * 320 + 20)
        y = np.convolve(x, np.ones(12) / 12, mode="valid")[: count * 320]
        pcm = np.round(y / np.sqrt(np.mean(y**2)) * rms).clip(-32768, 32767).astype("<i2")
        return [frame.tobytes() for frame in pcm.reshape(-1, 320)]

    frames = fan(450, 150, 42) + fan(305, 1, 1) + fan(630, 5, 2) + fan(450, 50, 3)
    for profile in (None, gate_profile_for(None, mode_override="auto")):
        g = AudioGate(SileroDetector(tmp_path / "missing"), profile=profile)
        assert not g.detector.available
        for i, frame in enumerate(frames, 1):
            assert not g.feed_packet(frame)
            if i == 38:
                assert g.noise_floor > 350
        assert g.noise_floor == pytest.approx(444, abs=2)
    metrics = g.drain_window_metrics()
    assert metrics["ambient_rms_p50"] > 350
    log = AudioEvalLog(
        tmp_path / "eval",
        meta=dict(mic_uid="test", device_name="mic", calibrated=False, sensitivity_mode="auto", vad_backend="fallback"),
    )
    log.write("window", metrics)
    assert summarize_eval_log(log.path)[0]["noise_bucket"] == "日常"


@pytest.mark.parametrize("action", ["semantic", "discard", "flush"])
def test_utterance_preserves_room(monkeypatch, action):
    async def run():
        async with live(monkeypatch, [_Peer([_Turn("done 好", "停")])]) as (a, _, mic, _):
            duplex = a.duplex
            prob = 0
            g = duplex.gate = AudioGate(
                SileroDetector(probability=lambda _: prob), clock=lambda: mic.now, profile=gate_profile_for(None)
            )
            await mic.feed(100, tone(849))
            floor = g.noise_floor
            assert floor == pytest.approx(600, abs=2)
            prob = 1
            mic.text = "停"
            await mic.feed(12)
            assert g.state == "open"
            if action == "semantic":
                prob = 0
                await mic.feed(11, SILENCE)
                await until(lambda: g.state == "closed")
            elif action == "discard":
                await duplex.discard(duplex.current, "speaker_rejected")
            else:
                a.flush_audio()
                await duplex.events.join()
            assert g.state == "closed" and g.shadow_open
            assert g.noise_floor == floor

    asyncio.run(run())


def test_eval_partial_tail_and_device_privacy(tmp_path):
    log = AudioEvalLog(
        tmp_path / "audio-eval.jsonl",
        meta=dict(
            mic_uid="uid", device_name="line1\rline2", calibrated=False, sensitivity_mode="auto", vad_backend="test"
        ),
    )
    log.write("utterance", dict(outcome="finished", close_reason="silence", snr_db_live=12))
    log.write("window", dict(ambient_dbfs_p50=-40, ambient_rms_p50=330, ambient_rms_p95=350, opens=2))
    with log.path.open("a") as f:
        row = dict(kind="utterance", session_id=log.session_id, ts=time.time())
        for value in (True, "bad", float("nan"), float("inf")):
            print(json.dumps(dict(row, snr_db_live=value)), file=f)
        print(json.dumps(dict(row, close_reason="speaker_rejected")), file=f)
    (group,) = summarize_eval_log(log.path)
    assert group["opens"] == 2 and group["speaker_rejections"] == 1
    assert group["snr_db_live"] == 12
    assert group["device_name"] == "麦克风" and "line1" not in log.path.read_text()


@pytest.mark.parametrize("queued", [False, True])
def test_close_during_speech(monkeypatch, tmp_path, queued):
    path = tmp_path / "audio-eval.jsonl"
    secret = "敏感转写内容"

    async def run():
        async with live(monkeypatch, [_Peer([])]) as (a, _, mic, _):
            a.duplex.audio_eval = AudioEvalLog(
                path,
                meta=dict(
                    mic_uid="private-uid",
                    device_name="mic",
                    calibrated=False,
                    sensitivity_mode="quiet",
                    vad_backend="injected",
                ),
            )
            a.duplex.gate.profile = gate_profile_for(None, mode_override="quiet")
            if queued:
                for seq in range(1, 13):
                    a.feed_audio_packet(tone(300), seq, 0.0)
                assert a.duplex.current is None and a.duplex.gate.state == "open"
                await a.duplex.close()
                return
            await mic.feed(12, tone(300))
            assert a.duplex.gate.state == "open"
            a.duplex.current.transcript = secret

    asyncio.run(run())
    raw = path.read_text()
    assert secret not in raw and "private-uid" not in raw and "transcript" not in raw
    rows = [json.loads(line) for line in raw.splitlines()]
    (u,) = [r for r in rows if r["kind"] == "utterance"]
    assert (u["outcome"], u["close_reason"]) == ("discarded", "cancelled")
    (window,) = [r for r in rows if r["kind"] == "window"]
    assert window["opens"] == window["calibrated_only_opens"] == 1


def test_detector_warmup_after_early_close():
    g = gate()
    for _ in range(50):
        g.feed_packet(tone(3000))
    assert g.state == "open"
    g.close_utterance()
    for _ in range(5):
        g.feed_packet(tone(3000))
    assert g.state == "open"
    assert g.noise_floor == g.shadow_noise_floor == 0


def test_cancelled_queued_utterance_never_inherits_prior_speaker_verdict(monkeypatch, tmp_path):
    """A newly opened utterance cancelled before speaker.begin_utterance must not inherit the prior mismatch."""
    from test_fastbrain_full_duplex_e2e import OTHER, OWNER, SILENCE, VOICE, live, make_lock

    path = tmp_path / "audio-eval.jsonl"
    log = AudioEvalLog(
        path,
        meta=dict(
            mic_uid="mic-1",
            device_name="MacBook Mic",
            calibrated=False,
            sensitivity_mode="auto",
            vad_backend="injected",
            speaker_lock_enabled=True,
        ),
    )
    bystander = OWNER * 0.25 + OTHER * np.sqrt(1 - 0.25**2)

    async def run():
        async with live(monkeypatch, [], make_lock(lambda _: bystander)) as (a, _client, mic, _dial):
            a.duplex.audio_eval = log
            await mic.say(None, 52)
            for _ in range(5):
                mic.now += 0.02
                a.feed_audio_packet(SILENCE, round(mic.now * 50), mic.now)
            # Open utterance 2 synchronously without yielding so speaker.begin_utterance has not run yet.
            for _ in range(6):
                mic.now += 0.02
                a.feed_audio_packet(VOICE, round(mic.now * 50), mic.now)
            assert a.duplex.gate.state == "open" and a.duplex.gate.utterance_id == 2
            # Stale packet cancels utterance 2 before process() runs begin_utterance.
            mic.now += 0.02
            a.feed_audio_packet(VOICE, round(mic.now * 50), mic.now - 0.6)
            await asyncio.sleep(0)

    asyncio.run(run())
    rows = [json.loads(ln) for ln in path.read_text().splitlines() if ln.strip()]
    utts = [r for r in rows if r["kind"] == "utterance"]
    assert len(utts) == 2
    assert utts[0]["close_reason"] == "speaker_rejected" and utts[0]["speaker_reason"] == "mismatch"
    assert utts[1]["close_reason"] == "cancelled"
    assert "speaker_reason" not in utts[1] and "speaker_similarity" not in utts[1]
