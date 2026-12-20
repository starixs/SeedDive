import json

import pytest

from freefall.live.seed_metrics import SeedMetrics

ASR = "conversation.item.input_audio_transcription.completed"
TEXT = "response.output_text.delta"
AUDIO = "response.output_audio.delta"
FC = "response.function_call_arguments.done"
RESULT = "conversation.item.create"
FRAME = "input_image_buffer.append"
MIC = "input_audio_buffer.append"


def replay(*events):
    metrics = SeedMetrics(clock=iter(t for t, _ in events).__next__)
    for _, kind in events:
        metrics.observe(kind)
    return metrics.snapshot()


def single(seconds):
    return {"n": 1, "p50": seconds, "p95": seconds}


def test_interleaved_sends_and_response_packets_have_distinct_clocks():
    report = replay(
        (0, MIC),
        (0.125, FRAME),
        (0.25, MIC),
        (0.5, ASR),
        (0.75, "response.created"),
        (1, TEXT),
        (1.125, FRAME),
        (1.25, AUDIO),
        (1.5, FC),
        (1.625, TEXT),
        (2, AUDIO),
        (2.25, "response.done"),
        (2.5, RESULT),
    )
    assert report["events"][FRAME] == 2
    assert report["client_seconds"] == {
        "audio_send_interval": single(0.25),
        "frame_send_interval": single(1),
        "asr_to_created": single(0.25),
        "created_to_first_text": single(0.25),
        "created_to_first_audio": single(0.5),
        "created_to_first_fc": single(0.75),
        "text_interval": single(0.625),
        "audio_interval": single(0.75),
        "fc_to_tool_send": single(1),
    }


@pytest.mark.parametrize("end", ["response.canceled", "error", "session.closed"])
def test_cut_discards_pending_result_and_ignores_late_packets(end):
    report = replay(
        (0, "response.created"),
        (1, FC),
        (2, end),
        (3, RESULT),
        (4, AUDIO),
        (5, TEXT),
    )
    assert report["events"][end] == 1
    assert report["client_seconds"] == {"created_to_first_fc": single(1)}


def test_no_intervals_across_responses_or_reuse_of_transcription():
    report = replay(
        (0, ASR),
        (1, "response.created"),
        (2, TEXT),
        (3, "response.done"),
        (4, TEXT),
        (10, "response.created"),
        (13, TEXT),
        (20, "response.created"),
        (25, TEXT),
    )
    assert report["client_seconds"] == {
        "asr_to_created": single(1),
        "created_to_first_text": {"n": 3, "p50": 3, "p95": 5},
    }


def test_ambiguous_batches_skipped_then_next_batch_is_measurable():
    report = replay((0, "response.created"), (1, FC), (2, FC), (3, RESULT), (4, RESULT), (5, FC), (8, RESULT))
    assert report["client_seconds"] == {"created_to_first_fc": single(1), "fc_to_tool_send": single(3)}


def test_snapshot_has_only_fixed_keys_and_finite_numbers():
    metrics = SeedMetrics()
    empty = metrics.snapshot()
    assert empty["client_seconds"] == {}
    for i in range(2000):
        unknown = f"/private/synthetic-{i}"
        metrics.observe(unknown)
        metrics.count(unknown)
        metrics.sample(unknown, 1)
    for invalid in (-1, float("nan"), float("inf"), True, "private"):
        metrics.sample("tool", invalid)
    assert metrics.snapshot() == empty
    for key in ("takeover", "stale", "blocked", "repeated"):
        metrics.count(key)
    for name in ("capture_to_send", "tool", "action_ack", "takeover_to_flush", "encode"):
        metrics.sample(name, 0)
    report = json.loads(json.dumps(metrics.snapshot(), allow_nan=False))
    assert report["counts"] == {"takeover": 1, "stale": 1, "blocked": 1, "repeated": 1}
    assert len(report["client_seconds"]) == 5
    assert all(value == single(0) for value in report["client_seconds"].values())
    assert empty["counts"]["takeover"] == 0


def test_rolling_percentiles_use_only_latest_hundred_samples():
    metrics = SeedMetrics()
    for i in range(1, 1001):
        metrics.sample("tool", i)
    assert metrics.snapshot()["client_seconds"]["tool"] == {"n": 100, "p50": 950.5, "p95": 995}


def test_large_numeric_inputs_cannot_overflow_json():
    metrics = SeedMetrics()
    for value in (10**500, 1e308, 1e308):
        metrics.sample("tool", value)
    assert json.loads(json.dumps(metrics.snapshot(), allow_nan=False))["client_seconds"]["tool"] == {
        "n": 2,
        "p50": 1e308,
        "p95": 1e308,
    }
