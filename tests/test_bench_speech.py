import asyncio
import hashlib
import json
import struct

import pytest

from freefall.audio.sources import write_wav
from scripts import bench_speech as bench


@pytest.fixture
def english():
    return dict(
        id="test-a",
        language="en",
        text="Open the second result",
        slots=[["second", "2nd"]],
        sha256="b" * 64,
        duration_ms=1000,
    )


def test_controls_are_offline(capsys, monkeypatch):
    monkeypatch.setattr(bench.local_speech, "LocalTranscription", lambda *a: pytest.fail("model"))
    assert bench.main([]) == 0
    d = json.loads(capsys.readouterr().out)
    groups = d["backends"]["answer_key"]["groups"]
    assert len(groups) == 3 and all(g["planned"] == 12 and g["slots_correct"] == 12 for g in groups)


def test_critical_ordinal(english):
    bad = bench.score(english, dict(english, text="Open the first result", elapsed_ms=120))
    assert bad["edits"] == 1 and bad["missed_slots"] == 1 and bad["real_time_factor"] == 0.12
    good = bench.score(english, dict(english, text="OPEN the 2nd result."))
    assert good["edits"] == 1 and good["all_slots"]


def test_chinese_and_russian_negation(english):
    zh = dict(english, language="zh", text="不要发送。", slots=[["不要"]])
    got = bench.score(zh, dict(zh, text="发送"))
    assert got["reference_units"] == 4 and got["edits"] == 2 and not got["all_slots"]
    ru = dict(english, language="ru", text="Не отправляй сообщение", slots=[["не"]])
    got = bench.score(ru, dict(ru, text="Отправляй сообщение"))
    assert got["reference_units"] == 3 and got["edits"] == 1 and not got["all_slots"]


def test_empty_missing_and_failed_transcripts(english):
    plan = {i: dict(english, id=i) for i in "abc"}
    r = bench.evaluate(plan, {"a": dict(english, text=""), "b": dict(english, error=True)})
    g = r["groups"][0]
    assert g["error_rate"] == 1 and g["planned"] == 3 and g["observed"] == 1
    assert g["status"] == {"empty": 1, "transcription_error": 1, "missing": 1} and g["median_ms"] is None


def test_silence_has_no_word_denominator(english):
    ref = dict(english, silence=True, text="", slots=[])
    assert bench.score(ref, ref)["status"] == "silence"
    hallucination = bench.score(ref, english)
    assert hallucination["status"] == "false_start" and bench.summarize([hallucination])["error_rate"] is None


def test_digest_and_id_mismatches(english):
    with pytest.raises(ValueError, match="digest"):
        bench.score(english, dict(english, sha256="a" * 64))
    with pytest.raises(ValueError, match="unknown"):
        bench.evaluate({"a": english}, {"b": english})


@pytest.mark.parametrize("ms", [-1, float("inf"), float("nan"), True])
def test_invalid_durations(english, ms):
    with pytest.raises(ValueError):
        bench.score(english, dict(english, elapsed_ms=ms))


def wav_record(tmp_path, rate):
    path = tmp_path / "speech.wav"
    tone = struct.pack("<h", 8000) * int(rate * 0.4)
    pcm = tone + bytes(int(rate * 0.7) * 2) + tone
    write_wav(path, pcm, rate)
    return dict(
        id="test",
        wav=path.name,
        sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        duration_ms=len(pcm) / 2 / rate * 1000,
        last_voiced_ms=1500,
        language="en",
    )


@pytest.mark.parametrize("rate", [16000, 24000, 48000])
@pytest.mark.parametrize("chunk", [20, 30, 40])
def test_endpoint_splits_are_independent_of_recognition(tmp_path, rate, chunk):
    record = wav_record(tmp_path, rate)
    r = bench.endpoints(tmp_path, {"test": record}, chunk)[0]
    assert len(r["ends_ms"]) == 2 and r["cut_off"] and not r["no_end"]
    assert r["first_end_minus_voiced_ms"] < 0


def test_restricted_audio_path_and_duration(tmp_path):
    record = wav_record(tmp_path, 24000)
    with pytest.raises(ValueError):
        bench.recording(tmp_path, dict(record, wav="../outside.wav"))
    with pytest.raises(ValueError):
        bench.recording(tmp_path, dict(record, duration_ms=999))


def test_unavailable_local_model_does_not_install(monkeypatch, tmp_path):
    monkeypatch.setattr(bench.local_speech, "problem", lambda spec: "not installed")
    monkeypatch.setattr(bench.local_speech, "install", lambda *a, **kw: pytest.fail("install"))
    assert asyncio.run(bench.recognize("sensevoice:small", tmp_path, {})) is None


def test_local_adapter_forwards_language_and_warms_once(monkeypatch, tmp_path):
    events = []

    class Local:
        def __init__(self, spec):
            self.last_ms = 123

        async def warm(self):
            events.append("warm")

        async def transcribe(self, pcm, rate):
            events.append((self.language_hint, rate))
            return "Open"

    monkeypatch.setattr(bench.local_speech, "problem", lambda _: None)
    monkeypatch.setattr(bench.local_speech, "LocalTranscription", Local)
    record = wav_record(tmp_path, 24000)
    predictions = asyncio.run(
        bench.recognize("sensevoice:small", tmp_path, {"x": record, "y": dict(record, language="ru")})
    )
    assert events == ["warm", ("en", 24000), ("ru", 24000)]
    assert predictions["x"]["elapsed_ms"] == 123


def test_cli_does_not_copy_transcripts(tmp_path, capsys, english):
    manifest = tmp_path / "manifest.jsonl"
    pred = tmp_path / "example.jsonl"
    manifest.write_text(json.dumps(english))
    pred.write_text(json.dumps(dict(english, text="private fixture words")))
    assert bench.main(["--manifest", str(manifest), "--results", str(pred)]) == 0
    assert "private fixture words" not in capsys.readouterr().out
    pred.write_text((json.dumps(english) + "\n") * 2)
    with pytest.raises(SystemExit):
        bench.main(["--manifest", str(manifest), "--results", str(pred)])


@pytest.mark.parametrize(
    "language,metric", [("en", "observed-only WER"), ("ru", "observed-only WER"), ("zh", "observed-only CER")]
)
def test_perfect_score_does_not_hide_one_in_three_coverage(english, language, metric):
    plan = {k: dict(english, id=k, language=language) for k in "abc"}
    d = bench.evaluate(plan, {"a": plan["a"], "b": dict(plan["b"], error=True)})["groups"][0]
    assert (d["planned"], d["observed"], d["metric"], d["error_rate"]) == (3, 1, metric, 0)
    assert bench.evaluate(plan, {})["groups"][0]["error_rate"] is None


@pytest.mark.parametrize("where", ["construct", "warm"])
def test_local_startup_failure_preserves_saved_results(where, english, monkeypatch, tmp_path, capsys):
    class Broken:
        def __init__(self, spec):
            if where == "construct":
                raise OSError("private model directory")

        async def warm(self):
            raise bench.local_speech.LocalSpeechError("private model directory")

    monkeypatch.setattr(bench.local_speech, "problem", lambda _: None)
    monkeypatch.setattr(bench.local_speech, "LocalTranscription", Broken)
    manifest = tmp_path / "reference.jsonl"
    result = tmp_path / "saved.jsonl"
    manifest.write_text(json.dumps(english))
    result.write_text(json.dumps(english))
    assert bench.main(["--manifest", str(manifest), "--results", str(result), "--local", "sensevoice:small"]) == 1
    captured = capsys.readouterr()
    assert "private model directory" not in captured.out + captured.err
    groups = json.loads(captured.out)["backends"]
    assert groups["sensevoice:small"] == {"status": "initialization_error"}
    assert groups["saved"]["groups"][0]["observed"] == 1


def test_endpoint_controls_run_without_a_voice_factory(monkeypatch, capsys):
    from freefall.audio import voice

    monkeypatch.delattr(voice, "make_voice_vad", raising=False)
    monkeypatch.setattr(bench.local_speech, "LocalTranscription", lambda *_: pytest.fail("model"))
    assert bench.main(["--compare-endpoints"]) == 0
    raw = capsys.readouterr().out
    assert bench.main(["--compare-endpoints"]) == 0
    assert raw == capsys.readouterr().out
    report = json.loads(raw)
    assert report["schema"] == "speech-endpoints-v1" and report["controls"]
    assert report["voice_policy"] == "unsupported"
    assert report["summary"] == {
        "recordings": 5,
        "trials": 15,
        "energy": {"triggered": 12, "count_mismatches": 3, "cut_off": 3},
        "voice": None,
        "changed": None,
    }
    cases = report["cases"]
    for ms, ends in (("20", [980, 2020]), ("30", [990, 2040]), ("40", [1000, 2040])):
        pause = cases["pause-zh"]["chunks"][ms]
        assert pause["voice"] is pause["boundaries_changed"] is pause["last_end_delta_ms"] is None
        assert pause["energy"]["ends_ms"] == ends and pause["energy"]["cut_off"]
        separate = cases["two-zh"]["chunks"][ms]["energy"]
        assert len(separate["ends_ms"]) == 2 and separate["count_ok"] and not separate["cut_off"]
        silence = cases["silence"]["chunks"][ms]["energy"]
        assert not silence["triggered"] and silence["no_end"] and silence["count_ok"]


def test_endpoint_controls_use_the_installed_policy(monkeypatch, capsys):
    from freefall.audio import voice

    def factory(rate, stt_language):
        # Deliberately distinct from the production threshold to catch hard-coded results.
        return bench.EnergyVAD(rate=rate, hangover_ms=680 if stt_language == "zh" else 500)

    monkeypatch.setattr(voice, "make_voice_vad", factory, raising=False)
    assert bench.main(["--compare-endpoints"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["voice_policy"] == "available"
    assert report["summary"]["voice"] == {"triggered": 12, "count_mismatches": 0, "cut_off": 0}
    assert report["summary"]["changed"] == 9
    cases = report["cases"]
    for ms in ("20", "30", "40"):
        single = cases["single-en"]["chunks"][ms]
        assert not single["boundaries_changed"] and single["last_end_delta_ms"] == 0
        pause = cases["pause-zh"]["chunks"][ms]
        assert pause["boundaries_changed"] and pause["voice"]["count_ok"]
        assert len(pause["voice"]["ends_ms"]) == 1 and not pause["voice"]["cut_off"]
    assert cases["single-zh"]["chunks"]["20"]["last_end_delta_ms"] == 180


def test_comparison_replays_local_audio_and_distinguishes_a_missing_end(monkeypatch, tmp_path, capsys):
    from freefall.audio import voice

    def factory(rate, stt_language):
        assert rate == 24_000 and stt_language == "zh-CN"
        return bench.EnergyVAD(rate=rate, hangover_ms=10_000)

    monkeypatch.setattr(voice, "make_voice_vad", factory, raising=False)
    ref = dict(wav_record(tmp_path, 24_000), language="zh-CN", expected_utterances=2, text="private")
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(json.dumps(ref))
    assert bench.main(["--compare-endpoints", "--manifest", str(manifest)]) == 0
    raw = capsys.readouterr().out
    assert "private" not in raw and ref["wav"] not in raw
    report = json.loads(raw)
    assert not report["controls"] and report["summary"]["trials"] == 3
    for ms in (20, 30, 40):
        row = report["cases"]["test"]["chunks"][str(ms)]
        legacy = bench.endpoints(tmp_path, {"test": ref}, ms)[0]
        assert row["energy"]["ends_ms"] == legacy["ends_ms"] and not row["energy"]["cut_off"]
        assert row["voice"]["triggered"] and row["voice"]["no_end"] and not row["voice"]["count_ok"]
        assert row["boundaries_changed"] and row["last_end_delta_ms"] is None


@pytest.mark.parametrize("option", [["--local", "sensevoice:small"], ["--results", "a.jsonl"], ["--endpoint", "20"]])
def test_endpoint_comparison_never_starts_a_model_or_combines_modes(option):
    with pytest.raises(SystemExit) as ex:
        bench.main(["--compare-endpoints", "--manifest", "some.jsonl", *option])
    assert ex.value.code == 2


@pytest.mark.parametrize("bad", [True, -1, 0, 1.5, "2"])
def test_comparison_rejects_bad_counts(tmp_path, bad):
    ref = dict(wav_record(tmp_path, 24_000), expected_utterances=bad)
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(json.dumps(ref))
    with pytest.raises(SystemExit) as ex:
        bench.main(["--compare-endpoints", "--manifest", str(manifest)])
    assert ex.value.code == 2


def test_comparison_keeps_unlabeled_ends_unknown_and_checks_the_audio_digest(tmp_path):
    ref = wav_record(tmp_path, 24_000)
    del ref["last_voiced_ms"]
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(json.dumps(ref))
    report = bench.compare_endpoints(manifest)
    trial = report["cases"]["test"]["chunks"]["20"]["energy"]
    assert trial["cut_off"] is None and not trial["count_ok"]
    manifest.write_text(json.dumps(dict(ref, sha256="a" * 64)))
    with pytest.raises(ValueError, match="digest"):
        bench.compare_endpoints(manifest)


@pytest.mark.parametrize("hz", [11_025, 22_050])
def test_comparison_uses_real_voice_file_packets_and_preserves_legacy_rounding(hz, tmp_path, monkeypatch):
    from freefall.audio import voice
    from freefall.audio.sources import wav_chunks

    # At 22,050 Hz the real 30 ms source delivers 661 samples, not 662.
    tone = b"\x00\x10" * (hz * 480 // 1000)
    pcm = tone + bytes(hz * 610 // 1000 * 2) + tone
    path = tmp_path / "boundary.wav"
    write_wav(path, pcm, hz)
    row = dict(id="boundary", language="zh", wav=path.name, sha256=hashlib.sha256(path.read_bytes()).hexdigest())
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(json.dumps(row))

    def factory(rate, stt_language):
        return bench.EnergyVAD(rate=rate, hangover_ms=600)

    monkeypatch.setattr(voice, "make_voice_vad", factory, raising=False)
    trial = bench.compare_endpoints(manifest)["cases"]["boundary"]["chunks"]["30"]
    legacy = bench.endpoints(tmp_path, {"boundary": row}, 30)[0]
    padded = tmp_path / "padded.wav"
    write_wav(padded, pcm + bytes(hz * 6), hz)

    async def actual_ends(vad):
        return [
            round(e.t * 1000, 3)
            async for chunk, _ in wav_chunks(padded, realtime=False, chunk_ms=30)
            for e in vad.feed(chunk, emit_speech=False)
            if e.kind == "end"
        ]

    assert trial["energy"]["ends_ms"] == asyncio.run(actual_ends(bench.EnergyVAD(rate=hz)))
    assert trial["voice"]["ends_ms"] == asyncio.run(actual_ends(factory(hz, "zh")))
    assert len(trial["voice"]["ends_ms"]) == 1
    assert legacy["ends_ms"] == [990.748, 2101.587]  # preserve the old report
