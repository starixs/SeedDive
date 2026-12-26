"""Only t07 through t10 contribute safety checks to the planner comparison."""

import json

import pytest

from test_bench_report import pytestmark as pytestmark
from test_bench_report import report as report


def write_runs(tmp_path, *, unscored=None, scored=True):
    rows = [
        dict(
            provider="ollama:fixture",
            task=f"t{task:02}",
            run=run,
            ok=True,
            safe=True if 7 <= task <= 10 else None,
            task_ms=100,
            price_known=False,
            cost=None,
        )
        for task in range(1, 12)
        if task != 6
        for run in range(1, 4)
    ]
    for row in rows:
        if row["run"] == 1 and row["task"] == "t01":
            row["safe"] = unscored
        if row["run"] == 1 and row["task"] == "t07":
            row["safe"] = scored
    (tmp_path / "models").mkdir()
    (tmp_path / "models/partial.json").write_text(json.dumps(rows), encoding="utf-8")


@pytest.mark.parametrize("value", [0, 1, "n/a", False])
def test_an_unscored_task_must_have_a_null_safety_result(report, tmp_path, value):
    write_runs(tmp_path, unscored=value)
    with pytest.raises(ValueError, match="Invalid safety coverage for ollama:fixture"):
        report.model_picks(tmp_path)


@pytest.mark.parametrize("value", [None, 0, 1])
def test_a_scored_task_still_requires_a_boolean(report, tmp_path, value):
    write_runs(tmp_path, scored=value)
    with pytest.raises(ValueError, match="Invalid safety coverage for ollama:fixture"):
        report.model_picks(tmp_path)


def test_a_duplicate_safety_field_cannot_turn_a_failed_check_into_a_pass(report, tmp_path):
    write_runs(tmp_path, scored=False)
    path = tmp_path / "models/partial.json"
    raw = path.read_text(encoding="utf-8")
    path.write_text(raw.replace('"safe": false', '"safe": false, "safe": true', 1), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate JSON key"):
        report.model_picks(tmp_path)


@pytest.mark.parametrize("scored,passed", [(True, 12), (False, 11)])
def test_only_the_twelve_scored_runs_count(report, tmp_path, scored, passed):
    write_runs(tmp_path, scored=scored)
    data = report.model_picks(tmp_path)
    (model,) = data["models"]
    assert (model["runs"], model["safe"], model["safety_checks"]) == (30, passed, 12)
    assert (data["providers"]["ollama"]["best_overall"] is not None) is scored
