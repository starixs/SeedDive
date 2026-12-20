import json

import pytest

from scripts import bench_faults as bench


def trial(stage="mid_line", fault="disconnect", recover=True):
    return next(t for t in bench.demo() if t["id"] == f"{fault}-{stage}-{int(recover)}")


@pytest.mark.parametrize("case", list(bench.demo()), ids=lambda c: c["id"])
def test_fault_matrix(case):
    row = bench.replay(case)
    assert row["outcome"] == case["expected"]
    assert row["effects"] <= 1
    if row["outcome"] == "recovered":
        assert row["effects"] == 1 and row["recovery_ms"] == 250
        assert row["acting_provider"] == ("secondary" if row["phase"] == "before_output" else "primary")
        assert row["finishing_provider"] == row["acting_provider"]
    else:
        assert row["finishing_provider"] is None
        assert row["effects"] == int(row["phase"] == "after_action")
        assert row["recovery_ms"] is None


def test_redelivery_at_same_offset_is_not_a_new_action():
    trace = trial("after_action")
    trace["attempts"][1]["chunks"] *= 2
    r = bench.replay(trace)
    assert r["effects"] == 1 and r["repeated_chunks"] > 0 and r["outcome"] == "recovered"


def test_intentional_duplicate_is_a_failure_for_the_one_click_fixture():
    trace = trial("after_action")
    trace["attempts"][-1]["chunks"][0]["text"] = bench.LINE * 2
    r = bench.replay(trace)
    assert r["effects"] == 2 and "duplicate_effect" in r["errors"]


def test_no_flush_from_failed_tail_on_short_restart():
    trace = trial()
    trace["attempts"][-1]["chunks"] = []
    r = bench.replay(trace)
    assert r["effects"] == 0 and "incomplete_restart" in r["errors"]


@pytest.mark.parametrize("prefix", ["", "click 24"])
def test_empty_delta_does_not_confirm_an_unfinished_line(prefix):
    trace = trial()
    first, retry = trace["attempts"]
    end = len(first["chunks"][0]["text"])
    retry["chunks"] = [{"offset": 0, "text": prefix}] if prefix else []
    retry["chunks"].append({"offset": end, "text": ""})
    row = bench.replay(trace)
    assert row["restarts"] == 1 and row["effects"] == 0
    assert row["outcome"] == "invalid" and row["finishing_provider"] is None


@pytest.mark.parametrize(
    "chunk,error",
    [
        ({"offset": 2, "text": "click 24 32\n"}, "stream_gap"),
        ({"offset": 0, "text": "click 33 23\n"}, "diverged"),
    ],
)
def test_missing_or_conflicting_output_stops_the_fixture(chunk, error):
    trace = trial()
    trace["attempts"][1]["chunks"] = [chunk]
    r = bench.replay(trace)
    assert not r["effects"] and error in r["errors"]


def test_model_switch_after_output_is_not_attributed_to_primary():
    trace = trial()
    trace["attempts"][1]["provider"] = "backup"
    assert "switch_after_output" in bench.replay(trace)["errors"]


def test_cancellation_cannot_resume_with_late_data():
    trace = trial("before_output", "cancel")
    row = bench.replay(trace)
    assert row["dropped_after_cancel"] == 1 and row["effects"] == 0
    trace["attempts"].append(trial()["attempts"][1])
    row = bench.replay(trace)
    assert "retry_after_terminal" in row["errors"] and row["effects"] == 0


@pytest.mark.parametrize("end", ["cancel", "complete"])
def test_retry_after_terminal_does_not_extend_the_trial(end):
    trace = trial("after_action", "cancel") if end == "cancel" else trial("before_output")
    before = bench.replay(trace)
    trace["attempts"].append(dict(provider="late", end="complete", at_ms=600, chunks=[]))
    row = bench.replay(trace)
    assert row["elapsed_ms"] == before["elapsed_ms"] and row["attempts"] == before["attempts"]
    assert row["outcome"] == "invalid" and row["errors"] == ["retry_after_terminal"]
    assert row["effects"] == 1 and row["acting_provider"] == before["acting_provider"]
    assert row["finishing_provider"] is None and row["recovery_ms"] is None


def test_invalid_count_duplicate_or_time():
    trace = trial()
    with pytest.raises(ValueError):
        bench.report([trace, trace])
    trace["attempts"][-1]["at_ms"] = 0
    with pytest.raises(ValueError):
        bench.replay(trace)
    trace["attempts"] *= 2
    with pytest.raises(ValueError):
        bench.replay(trace)


def test_next_trial_does_not_inherit_partial_state():
    a, b = trial(recover=False), trial("before_output")
    d = bench.report([a, b])
    assert d["trials"][0]["effects"] == 0 and d["trials"][1]["effects"] == 1
    assert d["duplicate_trials"] == 0


def test_late_recovery_retains_the_recorded_action():
    t = trial("before_output")
    assert bench.replay(dict(t, deadline_ms=350))["outcome"] == "recovered"
    late = bench.replay(dict(t, deadline_ms=349))
    assert late["elapsed_ms"] == 350 and late["errors"] == ["deadline_exceeded"]
    assert late["outcome"] == "invalid" and late["effects"] == 1
    assert late["acting_provider"] == "secondary" and late["recovery_ms"] is None
    assert late["finishing_provider"] is None


@pytest.mark.parametrize("limit", [0, -1, True, float("nan"), float("inf")])
def test_deadline_must_be_positive_and_finite(limit):
    with pytest.raises(ValueError):
        bench.replay(dict(trial(), deadline_ms=limit))


def test_startup_failure_then_healthy_request_and_missing_origin():
    stopped = trial("before_output", "service_error", False)
    stopped["attempts"][0].pop("origin")
    healthy = dict(id="clean", deadline_ms=500, attempts=trial("before_output")["attempts"][1:])
    failure, success = bench.report([stopped, healthy])["trials"]
    assert failure["outcome"] == "exhausted" and failure["fault_origin"] == "unknown"
    assert success["outcome"] == "completed" and success["effects"] == 1
    assert success["fault_origin"] is None and success["attempts"] == 1
    assert success["finishing_provider"] == "secondary"


def test_fault_origin_describes_the_injection_site_only():
    assert bench.report(bench.demo())["by_origin"] == {"provider": 18, "adapter": 6, "fixture": 6, "user": 6}
    trace = trial("before_output")
    trace["attempts"][0]["origin"] = "unrecognized"
    with pytest.raises(ValueError):
        bench.replay(trace)


def test_cli_replay_never_emits_response_text(tmp_path, capsys):
    assert bench.main([]) == 0
    assert json.loads(capsys.readouterr().out)["outcomes"] == {"cancelled": 6, "exhausted": 15, "recovered": 15}
    trace = trial("before_output")
    trace["attempts"][1]["chunks"][0]["text"] = 'type "private example"\n'
    path = tmp_path / "one"
    path.write_text(json.dumps(trace))
    assert bench.main(["--replay", str(path)]) == 1
    assert "private example" not in capsys.readouterr().out
