import json
from copy import deepcopy

import pytest

from scripts import bench_compare as cmp


def clicks(n=5):
    return dict(
        schema="click-v1",
        summary={"p": {"trials": n}},
        runs=1,
        suite_sha256="s",
        seed=1,
        timeout_s=10,
        warmup=False,
        prompt_sha256="p",
        trials=[
            dict(
                case_id=f"c{i}",
                family=f"f{i}",
                repeat=1,
                first_hit_ms=100 + i,
                first_correct=True,
                provider="p",
                frame_sha256=f"h{i}",
                intent="click",
                status="passed",
                space="pixels",
                scripted=True,
            )
            for i in range(n)
        ],
    )


def live(times):
    return dict(
        summary=[dict(mode="planner", client="headless", runs=len(times))],
        runs=[
            dict(mode="planner", client="headless", run=i + 1, ok=True, end_to_first_ms=t) for i, t in enumerate(times)
        ],
    )


def paired(a, b, clock=None):
    return cmp.compare(cmp.normalize(a, metric=clock), cmp.normalize(b, metric=clock))


def test_failures_and_paired_latency_use_different_denominators():
    a, b = clicks(), clicks()
    b["trials"][1].update(status="timeout", first_correct=False, first_hit_ms=None)
    b["trials"][2]["first_hit_ms"] = 1
    b["trials"].reverse()
    d = paired(a, b)
    assert d["right"]["passed"] == 4 and d["right"]["n"] == 5
    assert d["right"]["failures"] == {"timeout": 1}
    assert d["regressions"] == [("c1", 1)] and d["delta_pp"] == -20
    assert d["paired_times"] == 4 and d["median_delta_ms"] == 0
    assert d["delta_pp_ci95"] is None


def test_legacy_click_duration_cannot_be_negative_but_a_paired_delta_can():
    left, right = clicks(1), clicks(1)
    right["trials"][0]["first_hit_ms"] = 0
    assert paired(left, right)["median_delta_ms"] == -100
    right["trials"][0]["first_hit_ms"] = -1
    with pytest.raises(ValueError, match="invalid first-hit latency"):
        paired(left, right)


def test_opposite_latency_changes_keep_a_finite_midpoint():
    left, right = clicks(2), clicks(2)
    for row, ms in zip(left["trials"], [1e308, 0], strict=True):
        row["first_hit_ms"] = ms
    right["trials"][0]["first_hit_ms"] = 0
    right["trials"][1]["first_hit_ms"] = 1e308
    report = paired(left, right)
    assert report["paired_times"] == 2 and report["median_delta_ms"] == 0
    json.dumps(report, allow_nan=False)


def test_unrepresentable_paired_difference_is_rejected():
    def speed(ms):
        return dict(args={"runs": 1}, results={"search": [dict(run=1, ok=True, action_ms=ms)]})

    with pytest.raises(ValueError, match="paired latency"):
        paired(speed(-1e308), speed(1e308))


def test_speed_comparison_checks_the_plan_even_when_both_sides_lose_the_same_scenario():
    results = {name: [dict(run=1, ok=True)] for name in ("search", "answer", "scroll", "find", "click")}
    data = dict(args={"runs": 1, "scenario": "all"}, results=results)
    assert paired(data, data)["delta_pp"] == 0

    del results["find"]
    comparison = paired(data, data)
    assert comparison["warnings"] == ["missing planned rows"]
    assert "delta_pp" not in comparison and "median_delta_ms" not in comparison

    selected = cmp.normalize(data, select="search")
    assert cmp.compare(selected, selected)["delta_pp"] == 0


def test_speed_comparison_checks_a_named_scenario():
    data = dict(args={"runs": 1, "scenario": "find"}, results={"search": [dict(run=1, ok=True)]})
    assert "missing planned rows" in paired(data, data)["warnings"]
    data["args"]["scenario"] = "search"
    assert paired(data, data)["delta_pp"] == 0


def test_missing_failure_is_not_an_improvement():
    a, b = clicks(), clicks()
    b["trials"].pop()
    d = paired(a, b)
    assert d["left_only"] == [("c4", 1)]
    assert "missing planned rows" in d["warnings"]
    assert "delta_pp" not in d and "median_delta_ms" not in d


def test_duplicates_and_invalid_latency_are_errors():
    d = clicks()
    d["trials"].append(deepcopy(d["trials"][0]))
    with pytest.raises(ValueError, match="duplicate"):
        cmp.normalize(d)
    d = clicks()
    d["trials"][0]["first_hit_ms"] = float("nan")
    with pytest.raises(ValueError, match="latency"):
        cmp.normalize(d)


@pytest.mark.parametrize("field", ["seed", "timeout_s", "warmup", "suite_sha256", "prompt_sha256"])
def test_different_conditions_prevent_comparison(field):
    a, b = clicks(), clicks()
    b[field] = "changed"
    assert "delta_pp" not in paired(a, b)


@pytest.mark.parametrize("field,value", [("space", "norm1000"), ("frame_sha256", "other"), ("scripted", False)])
def test_different_input_is_detected(field, value):
    a, b = clicks(), clicks()
    b["trials"][0][field] = value
    assert "delta_pp" not in paired(a, b)


def test_reproducible_family_bootstrap():
    a, b = clicks(30), clicks(30)
    for row in b["trials"][:10]:
        row.update(status="miss", first_correct=False, first_hit_ms=None)
    d = paired(a, b)
    assert d["delta_pp_ci95"][0] < d["delta_pp"] < d["delta_pp_ci95"][1]
    b["trials"].reverse()
    assert paired(a, b) == d
    for data in (a, b):
        for r in data["trials"]:
            r["family"] = "same"
    assert paired(a, b)["delta_pp_ci95"] is None


def test_live_keeps_negative_and_missing_times_and_reports_linear_p95():
    d = paired(live([100, 200]), live([-10, None]), "end_to_first_ms")
    assert d["left"]["p95_ms"] == 195
    assert d["right"]["timed"] == 1 and d["right"]["p50_ms"] == -10
    assert d["paired"] == 0 and "median_delta_ms" not in d and d["warnings"]


def test_live_counts_rows_even_when_run_numbers_start_later():
    a, b = live([100, 200]), live([50, 80])
    for i, row in enumerate(b["runs"], 7):
        row["run"] = i
    data = paired(a, b, "end_to_first_ms")
    assert data["right_only"] == [("planner/headless", 7), ("planner/headless", 8)]
    assert data["right"]["n"] == 2 and len(data["warnings"]) == 1
    assert data["paired"] == 0 and "delta_pp" not in data
    b["summary"][0]["runs"] = 3
    partial = paired(a, b, "end_to_first_ms")
    assert partial["right"] == data["right"]
    assert "Live summary and row counts differ" in partial["warnings"]


@pytest.mark.parametrize("runs", [2, 3])
def test_live_run_numbers_are_local_to_each_side(tmp_path, capsys, runs):
    report = live([100, 200])
    report["runs"][0]["ok"] = False
    other = live([-10, 50, None][:runs])
    other["runs"][1]["ok"] = False
    for key in ("summary", "runs"):
        report[key].extend(dict(row, mode="live") for row in other[key])
    path = tmp_path / "results.json"
    path.write_text(json.dumps(report))
    args = [
        str(path),
        str(path),
        "--left",
        "planner/headless",
        "--right",
        "live/headless",
        "--metric",
        "end_to_first_ms",
    ]
    assert cmp.main([*args, "--json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data["left"]["n"] == 2 and data["left"]["passed"] == 1 and data["left"]["p50_ms"] == 200
    assert data["right"]["n"] == runs and data["right"]["passed"] == runs - 1
    assert data["right"]["timed"] == 1 and data["right"]["p50_ms"] == -10
    assert data["right"]["failures"] == {"unverified": 1}
    assert data["paired"] == 0
    assert data["left_only"] == [["planner/headless", 1], ["planner/headless", 2]]
    assert data["right_only"] == [["live/headless", i] for i in range(1, runs + 1)]
    assert (
        not {"delta_pp", "transitions", "regressions", "improvements", "median_delta_ms", "paired_times"} & data.keys()
    )
    assert cmp.main(args) == 1
    text = capsys.readouterr().out
    assert "workload IDs" in text and "Matched" not in text and "Right minus left" not in text


def test_incompatible_clocks_and_endpoint_only_data():
    with pytest.raises(ValueError, match="different benchmark"):
        paired(live([10]), clicks())
    with pytest.raises(ValueError, match="endpoint-only"):
        cmp.normalize(dict(results={}, args={"replay": True}))


def test_speed_keeps_a_run_that_closed_before_the_final_update():
    row = dict(
        run=1,
        ok=False,
        state=None,
        endpoint_ms=None,
        feedback_ms=None,
        pointer_ms=None,
        action_ms=None,
        answer_ms=None,
        done_ms=None,
        acted=[],
    )
    report = dict(args={"runs": 2}, results={"search": [row, dict(row, run=2, state="timeout")]})
    other = dict(
        args={"runs": 2}, results={"search": [dict(row, ok=True, state="done", action_ms=50), dict(run=2, ok=False)]}
    )
    data = paired(report, other)
    assert data["left"]["n"] == 2 and data["left"]["passed"] == data["left"]["timed"] == 0
    assert data["left"]["failures"] == {"incomplete": 1, "timeout": 1}
    assert data["right"]["failures"] == {"unknown": 1}
    assert data["improvements"] == [("search", 1)] and data["paired_times"] == 0
    assert row["state"] is None


@pytest.mark.parametrize(
    "fields",
    [dict(ok=True), dict(ok=0), dict(state=False), dict(action_ms="5"), dict(action_ms=float("inf"))],
    ids=["null-success", "integer-flag", "non-text-state", "text-time", "nonfinite-time"],
)
def test_incomplete_speed_rows_still_validate_fields(fields):
    row = dict({"run": 1, "ok": False, "state": None}, **fields)
    with pytest.raises(ValueError):
        cmp.normalize(dict(args={"runs": 1}, results={"search": [row]}))


def test_offline_report_and_machine_readable_diff(tmp_path, capsys):
    d = dict(
        machine="fixture",
        args=dict(label="run", runs=2, seed=1),
        results={
            "click": [
                dict(run=1, state="done", ok=True, action_ms=20),
                dict(run=2, state="timeout", ok=False, action_ms=None),
            ]
        },
    )
    path = tmp_path / "a.json"
    path.write_text(json.dumps(d))
    assert cmp.main([str(path), str(path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["transitions"] == {"both_pass": 1, "both_fail": 1}
    assert cmp.main([str(path), str(path)]) == 0
    assert "1 / 2" in capsys.readouterr().out


def test_multiple_providers_require_an_explicit_selection():
    data = clicks()
    data["summary"]["q"] = {"trials": 5}
    with pytest.raises(ValueError, match="select one"):
        cmp.normalize(data)
    assert len(cmp.normalize(data, "p")[3]) == 5


def checked(status="observed"):
    data = clicks(2)
    for row in data["trials"]:
        row["family"] = "search"
    if status == "no_passed_position_check":
        data["trials"][1].update(status="miss", first_correct=False, first_hit_ms=None)
    data["summary"]["p"].update(
        position_checks={"groups": int(status != "no_position_check"), "passed": int(status == "observed")},
        latency_status=status,
    )
    return data


@pytest.mark.parametrize("status", ["no_position_check", "no_passed_position_check"])
def test_a_position_failure_cannot_supply_side_or_paired_latency(status):
    report = checked()
    other = checked(status)
    report["summary"]["other"] = other["summary"]["p"]
    report["trials"].extend(dict(r, provider="other") for r in other["trials"])
    d = cmp.compare(cmp.normalize(report, "p"), cmp.normalize(report, "other"))
    assert d["left"]["timed"] == 2 and d["left"]["p50_ms"] == 100.5
    assert d["right"]["timed"] == d["paired_times"] == 0
    assert d["right"]["p50_ms"] is d["right"]["p95_ms"] is d["median_delta_ms"] is None
    assert d["right"]["passed"] == (1 if status == "no_passed_position_check" else 2)
    assert len(d["regressions"]) == 2 - d["right"]["passed"]
    assert status in cmp.markdown(d)


@pytest.mark.parametrize(
    "patch",
    [
        {"latency_status": "unknown"},
        {"latency_status": "no_position_check"},
        {"position_checks": None},
        {"position_checks": {"groups": 1, "passed": 2}},
        {"position_checks": {"groups": 1, "passed": True}},
        {"position_checks": {"groups": 1, "passed": 0}},
        {"position_checks": {"groups": 2, "passed": 1}},
        {"first_hits": 1},
        {"passed": 0},
    ],
)
def test_inconsistent_position_evidence_is_rejected(patch):
    data = checked()
    data["summary"]["p"].update(patch)
    with pytest.raises(ValueError):
        cmp.normalize(data)


@pytest.mark.parametrize("clock", [None, True, float("nan"), -1])
def test_corrupt_hit_clocks_are_checked_before_suppression(clock):
    data = checked("no_passed_position_check")
    data["trials"][0]["first_hit_ms"] = clock
    with pytest.raises(ValueError):
        cmp.normalize(data)


@pytest.mark.parametrize("case", ["single", "failed", "missing"])
def test_speed_click_requires_a_complete_series_only_for_its_action_clock(case):
    n = 1 if case == "single" else 2
    runs = [dict(run=i + 1, ok=True, action_ms=10, feedback_ms=7) for i in range(n)]
    if case == "failed":
        runs[1]["ok"] = False
    if case == "missing":
        runs[1].pop("action_ms")
    data = dict(args={"runs": n}, results={"click": runs})
    d = paired(data, data)
    assert d["left"]["passed"] == n - int(case == "failed")
    assert d["left"]["timed"] == d["paired_times"] == 0
    assert d["median_delta_ms"] is None
    assert paired(data, data, "feedback_ms")["paired_times"] == d["left"]["passed"]
    data["results"]["search"] = [dict(r, action_ms=90) for r in runs]
    mixed = paired(data, data)
    assert mixed["left"]["p50_ms"] == 90 and mixed["paired_times"] == d["left"]["passed"]


def test_complete_speed_click_series_retains_both_action_times():
    runs = [dict(run=1, ok=True, action_ms=10), dict(run=2, ok=True, action_ms=20)]
    data = dict(args={"runs": 2}, results={"click": runs})
    assert paired(data, data)["left"]["p50_ms"] == 15


def test_one_layout_repeated_cannot_claim_a_passed_position_group():
    data = checked()
    data["trials"][1].update(case_id="c0", repeat=2)
    data["runs"] = 2
    data["summary"]["p"]["position_checks"] = {"groups": 2, "passed": 1}
    with pytest.raises(ValueError):
        cmp.normalize(data)


def test_provider_with_missing_checks_cannot_borrow_an_observed_summary():
    data = checked()
    data["summary"]["other"] = {"trials": 2}
    data["trials"] += [dict(r, provider="other") for r in data["trials"]]
    with pytest.raises(ValueError):
        cmp.normalize(data, "other")
    assert cmp.describe(cmp.normalize(data, "p")[3])["timed"] == 2


@pytest.mark.parametrize(
    ("mode", "expected"), [("builtin", 0), ("fixed", 0), ("moved", 1), ("repeat", 1), ("all_hits", 2), ("negative", 1)]
)
def test_legacy_fixed_hits_keep_accuracy_without_a_speed_claim(mode, expected):
    provider = "fake:fixed" if mode == "builtin" else "legacy:example"
    doc = clicks(2)
    doc["summary"] = {provider: {"trials": 2}}
    first, second = doc["trials"]
    for row in doc["trials"]:
        row.update(provider=provider, intent="click", first_correct=True, frame_sha256="a" * 64, point_px=[734, 144])
    second.update(frame_sha256="b" * 64, first_correct=False, first_hit_ms=None, status="miss")
    if mode == "builtin":
        for row in doc["trials"]:
            row.pop("point_px")
    elif mode == "moved":
        second["point_px"] = [124, 144]
    elif mode == "repeat":
        second["frame_sha256"] = first["frame_sha256"]
    elif mode == "all_hits":
        second.update(first_correct=True, first_hit_ms=30, status="passed")
    elif mode == "negative":
        second["intent"] = "TARGET_ABSENT"
    result = paired(doc, doc)
    assert result["left"]["passed"] == 1 + int(mode == "all_hits")
    assert result["left"]["timed"] == result["paired_times"] == expected
    assert (result["median_delta_ms"] is None) == (expected == 0)


@pytest.mark.parametrize(
    "mode, timed",
    [
        ("fixed_grid", 0),
        ("fixed_pixels", 0),
        ("model_only", 0),
        ("moving", 1),
        ("single_frame", 1),
        ("negative", 1),
        ("no_miss", 2),
        ("mixed_spaces", 1),
        ("unknown_space", 1),
    ],
)
def test_legacy_grid_clicks_across_frame_sizes(mode, timed):
    doc = clicks(2)
    doc["summary"] = {"p": {"trials": 2}}
    first, second = doc["trials"]
    for row in doc["trials"]:
        row.update(space="norm1000", intent="click", first_correct=True, point_model=[840, 250])
    first.update(frame_sha256="a" * 64, point_px=[732, 144])
    second.update(frame_sha256="b" * 64, point_px=[1075, 200], status="miss", first_correct=False, first_hit_ms=None)
    if mode in ("moving", "fixed_pixels"):
        second["point_model"] = [572, 180]
        if mode == "fixed_pixels":
            second["point_px"] = first["point_px"]
    elif mode == "model_only":
        for row in doc["trials"]:
            row.pop("point_px")
    elif mode == "single_frame":
        second["frame_sha256"] = first["frame_sha256"]
    elif mode == "negative":
        second["intent"] = "TARGET_ABSENT"
    elif mode == "no_miss":
        second.update(status="passed", first_correct=True, first_hit_ms=31)
    elif mode == "mixed_spaces":
        second["space"] = "pixels"
    elif mode == "unknown_space":
        for row in doc["trials"]:
            row["space"] = ""
    result = paired(doc, doc)
    assert result["left"]["passed"] == 1 + int(mode == "no_miss")
    assert result["left"]["timed"] == result["paired_times"] == timed
    assert (result["median_delta_ms"] is None) == (timed == 0)
    assert ("legacy_fixed_point" in cmp.markdown(result)) == (timed == 0)


@pytest.mark.parametrize(
    "acted",
    [
        ["click 734 144"],
        ["click 735 144"],
        ["click 114 144 right"],
        ["click 114 144 x2"],
        ["double 114 144"],
        ["click 114 144", "click 114 144"],
        ["click 114 144 left x1 PRIVATE"],
        ["click 114 144 x1 left"],
        ["click +114 144"],
        ["click １１４ 144"],
        ["click 114.0 144"],
        ["click 114 168"],
        ["click 47 144"],
        ["click 180 144"],
        ["click 114 119"],
        ["click #2"],
        ["click " + "1" * 5000 + " 144"],
        [None],
        [],
        None,
        "click 114 144",
    ],
)
def test_recorded_speed_clicks_require_one_left_click_on_each_side(acted):
    runs = [
        dict(run=1, ok=True, action_ms=10, feedback_ms=3, acted=["click 734 144"]),
        dict(run=2, ok=True, action_ms=20, feedback_ms=4, acted=acted),
    ]
    doc = dict(args={"runs": 2}, results={"click": runs})
    original = json.dumps(doc)
    result = paired(doc, doc)
    assert result["left"]["passed"] == result["paired"] == 2
    assert result["left"]["timed"] == result["paired_times"] == 0
    assert result["left"]["p50_ms"] is result["left"]["p95_ms"] is result["median_delta_ms"] is None
    assert "unverified_click_positions" in cmp.markdown(result)
    assert paired(doc, doc, "feedback_ms")["paired_times"] == 2
    assert json.dumps(doc) == original
    doc["results"]["search"] = [dict(r, action_ms=90) for r in runs]
    mixed = paired(doc, doc)
    assert mixed["left"]["p50_ms"] == 90 and mixed["paired_times"] == 2


@pytest.mark.parametrize(
    "left, right",
    [
        ("click 114 144", "click 734 144"),
        ("click 48 120 left", "click 668 120 x1"),
        ("CLICK  179 167 LEFT X1", "click 799 167"),
    ],
)
def test_speed_retains_valid_placements_and_legacy_clocks_but_rejects_partial_actions(left, right):
    runs = [
        dict(run=1, ok=True, action_ms=10, acted=[left]),
        dict(run=2, ok=True, action_ms=20, acted=[right]),
    ]
    doc = dict(args={"runs": 2}, results={"click": runs})
    assert paired(doc, doc)["paired_times"] == 2
    runs[1].pop("acted")
    assert paired(doc, doc)["paired_times"] == 0
    runs[0].pop("acted")
    assert paired(doc, doc)["paired_times"] == 2


def test_two_valid_speed_placements_cannot_hide_a_bad_third_action():
    runs = [
        dict(run=i, ok=True, action_ms=i, acted=[line])
        for i, line in enumerate(("click 734 144", "click 114 144", "click 800 144"), 1)
    ]
    doc = dict(args={"runs": 3}, results={"click": runs})
    assert paired(doc, doc)["paired_times"] == 0
    runs[2]["acted"] = ["click 734 144"]
    assert paired(doc, doc)["paired_times"] == 3
