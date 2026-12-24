import json
from copy import deepcopy

import pytest

from scripts import bench_regressions
from scripts.bench_semantic import semantic_checks


class BlindCases(list):
    def __iter__(self):
        raise AssertionError("read blind cases")

    def __getitem__(self, index):
        raise AssertionError("read blind case")


def _level(total, completion, errors, efficiency):
    level = {
        "total": total,
        "understanding": {"counts": {"pass": total} if total else {}},
        "grounding": {"counts": {"na": total} if total else {}, "applicable": 0},
        "task_completion": {"counts": completion},
        "misoperation": {
            "counts": errors,
            "major_misop_count": errors.get("major", 0),
            "any_misop_count": errors.get("major", 0) + errors.get("minor", 0),
        },
        "efficiency": {"counts": efficiency},
    }
    for key in ("understanding", "grounding", "task_completion", "misoperation", "efficiency"):
        level[key].update(known=0 if key == "grounding" else total, unknown=0)
    return level


@pytest.fixture
def data():
    layers = dict.fromkeys(("语音理解", "视觉定位", "任务规划", "运行时解析", "客户端执行", "结果核验"), 0)

    def segment(n, tid, kind):
        return {
            "seg_id": f"S{n:03d}",
            "speech": n,
            "task_id": tid,
            "task_type": kind,
            "eval": {
                "excluded_noise": tid == "NOISE",
                "attributions": [{"layer": "客户端执行", "severity": "primary"}],
                "understanding": {"verdict": "pass"},
                "grounding": {"verdict": "na"},
                "task_completion": {"verdict": "partial"},
                "misoperation": {"verdict": "none"},
                "efficiency": {"verdict": "efficient"},
            },
            "actual": {"steps": 4, "cmds": 3, "ink_draws": 2, "waits": 1},
        }

    return {
        "segments": [
            segment(1, "T01", "多步任务"),
            segment(2, "NOISE", "静音误触"),
            segment(3, "T01", "多步任务"),
            segment(4, "T09", "单步任务"),
        ],
        "tasks": [
            {
                "task_id": "T01",
                "attributions": [
                    {"layer": "任务规划", "severity": "primary"},
                    {"layer": "客户端执行", "severity": "primary"},
                    {"layer": "结果核验", "severity": "secondary"},
                ],
                "task_type": "多步任务",
                "segment_ids": ["S001", "S003"],
                "segment_count": 2,
                "verdicts": dict(
                    understanding="pass",
                    grounding="na",
                    task_completion="fail",
                    misoperation="major",
                    efficiency="stalled",
                ),
            },
            {
                "task_id": "T09",
                "attributions": [],
                "task_type": "单步任务",
                "segment_ids": ["S004"],
                "segment_count": 1,
                "verdicts": dict(
                    understanding="pass",
                    grounding="na",
                    task_completion="pass",
                    misoperation="none",
                    efficiency="efficient",
                ),
            },
        ],
        "summary": {
            "schema": "semantic-bench-summary-v3-human-calibrated",
            "attribution_6layer": {
                "segment_primary": layers | {"客户端执行": 3},
                "segment_secondary": layers.copy(),
                "task_primary": layers | {"任务规划": 1, "客户端执行": 1},
                "task_secondary": layers | {"结果核验": 1},
            },
            "segment_level": _level(3, {"partial": 3}, {"none": 3}, {"efficient": 3}),
            "task_level": _level(2, {"fail": 1, "pass": 1}, {"major": 1, "none": 1}, {"stalled": 1, "efficient": 1}),
            "by_task_type": {
                "多步任务": _level(1, {"fail": 1}, {"major": 1}, {"stalled": 1}),
                "单步任务": _level(1, {"pass": 1}, {"none": 1}, {"efficient": 1}),
                "纠错任务": _level(0, {}, {}, {}),
                "长程任务": _level(0, {}, {}, {}),
            },
            "execution_efficiency_quant": dict(
                total_recorded_segments=4,
                valid_segments=3,
                excluded_noise_segments=1,
                total_tasks=2,
                total_model_steps=12,
                total_client_commands=9,
                total_overlay_ink_draws=6,
                total_wait_steps=3,
            ),
        },
        "generalization": {
            "dev_cases": [
                dict(case_id="a", horizon="short", split="dev_generalization"),
                dict(case_id="b", horizon="true_long_horizon", split="dev_generalization"),
            ],
            "holdout_cases": [None],
            "manifest": {
                "validation": dict(
                    dev_count=2,
                    dev_short_count=1,
                    dev_true_long_horizon_count=1,
                    blind_holdout_count=1,
                    holdout_short_count=0,
                    holdout_true_long_horizon_count=1,
                    id_overlap=0,
                    screen_overlap=0,
                    speech_overlap=0,
                    private_utterance_leaks=0,
                )
            },
        },
    }


def test_accounting_is_read_only_and_blind(data):
    original = deepcopy(data)
    data["generalization"]["holdout_cases"] = BlindCases([None])
    assert semantic_checks(data) == [
        dict(
            id="semantic-accounting",
            passed=True,
            valid_segments=3,
            noise_segments=1,
            tasks=2,
            completed_tasks=1,
            major_misoperations=1,
            dev_cases=2,
            holdout_cases=1,
        )
    ]
    assert data == original


def _inline(raw):
    return f'<script type="application/json" id="benchData">{raw}</script>'


def test_semantic_index_reads_only_inline_counts(data, tmp_path, capsys):
    path = tmp_path / "local run.html"
    data["segments"][0]["asr"] = {"refined": "private-marker"}
    path.write_text(
        "<script>throw Error()</script><!--" + _inline("{}") + "-->" + _inline(json.dumps(data, ensure_ascii=False)),
        encoding="utf-8",
    )
    assert bench_regressions.main(["--semantic-index", str(path)]) == 0
    output = capsys.readouterr()
    assert json.loads(output.out)["checks"][-1] == semantic_checks(data)[0]
    assert "private-marker" not in output.out + output.err
    assert "local run" not in output.out + output.err


@pytest.mark.parametrize(
    "damage",
    [
        lambda text: "<!--" + text + "-->",
        lambda text: text + text,
        lambda text: _inline("") + text,
        lambda text: text.replace("application/json", "text/javascript"),
        lambda text: text.replace("id=", 'src="other" id='),
        lambda text: text.removesuffix("</script>"),
        lambda text: text.replace("{", '{"unused":0,"unused":1,', 1),
        lambda text: text.replace("{", '{"unused":1e999,', 1),
    ],
)
def test_bad_index_is_rejected_without_exposing_path_or_content(data, tmp_path, capsys, damage):
    path = tmp_path / "private-marker.html"
    data["private-marker"] = "synthetic"
    path.write_text(damage(_inline(json.dumps(data))), encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        bench_regressions.main(["--semantic-index", str(path)])
    assert error.value.code == 2
    output = capsys.readouterr()
    assert not output.out
    assert "private-marker" not in output.err


def test_partial_is_not_a_strict_completion(data):
    data["tasks"][1]["verdicts"]["task_completion"] = "partial"
    summary = data["summary"]
    for level in (summary["task_level"], summary["by_task_type"]["单步任务"]):
        counts = level["task_completion"]["counts"]
        counts["partial"] = counts.pop("pass")
    assert semantic_checks(data)[0]["completed_tasks"] == 0


def test_unknown_grounding_is_applicable_but_not_known(data):
    data["tasks"][0]["verdicts"]["grounding"] = "unknown"
    summary = data["summary"]
    for level in (summary["task_level"], summary["by_task_type"]["多步任务"]):
        counts = {"unknown": 1}
        if level["total"] == 2:
            counts["na"] = 1
        level["grounding"].update(counts=counts, applicable=1, unknown=1)
    assert semantic_checks(data)[0]["tasks"] == 2


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("summary.schema", "private"),
        ("segments.0.speech", True),
        ("segments.2.seg_id", "S001"),
        ("segments.1.eval.excluded_noise", False),
        ("segments.0.eval.excluded_noise", 0),
        ("segments.1.task_type", "多步任务"),
        ("segments.0.task_id", "private"),
        ("segments.0.task_type", "单步任务"),
        ("segments.0.actual.waits", True),
        ("tasks.0.segment_ids.1", "S001"),
        ("tasks.0.segment_ids.1", "S002"),
        ("tasks.1.segment_count", True),
        ("tasks.1.task_id", "T01"),
        ("summary.segment_level.total", 4),
        ("summary.task_level.misoperation.counts.major", True),
        ("summary.task_level.misoperation.major_misop_count", 0),
        ("summary.task_level.misoperation.any_misop_count", 2),
        ("summary.task_level.task_completion.known", 1),
        ("summary.task_level.grounding.applicable", 1),
        ("summary.segment_level.efficiency.unknown", 1),
        ("summary.attribution_6layer.segment_primary.客户端执行", 4),
        ("summary.attribution_6layer.task_primary.任务规划", False),
        ("summary.attribution_6layer.task_secondary.结果核验", 0),
        ("tasks.0.attributions.0.severity", "private"),
        ("segments.0.eval.attributions.0.layer", "private"),
        ("summary.by_task_type.长程任务.efficiency.counts", {"unknown": 0}),
        ("summary.by_task_type.单步任务.grounding.counts", {"pass": 1}),
        ("summary.execution_efficiency_quant.total_model_steps", 16),
        ("summary.execution_efficiency_quant.excluded_noise_segments", True),
        ("generalization.dev_cases", {}),
        ("generalization.dev_cases.0.split", "private"),
        ("generalization.dev_cases.0.horizon", "true_long_horizon"),
        ("generalization.dev_cases.0.case_id", "b"),
        ("generalization.holdout_cases", "x"),
        ("generalization.manifest.validation.holdout_short_count", 1),
        ("generalization.manifest.validation.blind_holdout_count", True),
        ("generalization.manifest.validation.dev_short_count", 0),
        ("generalization.manifest.validation.id_overlap", 1),
        ("generalization.manifest.validation.screen_overlap", 1),
        ("generalization.manifest.validation.speech_overlap", 1),
        ("generalization.manifest.validation.private_utterance_leaks", False),
    ],
)
def test_reject_inconsistency(data, path, value):
    target = data
    *parents, field = [int(part) if part.isdigit() else part for part in path.split(".")]
    for key in parents:
        target = target[key]
    target[field] = value
    with pytest.raises(ValueError) as error:
        semantic_checks(data)
    assert "private" not in str(error.value)


def test_unassigned_segment(data):
    data["tasks"][0].update(segment_ids=["S001"], segment_count=1)
    with pytest.raises(ValueError):
        semantic_checks(data)


def test_invalid_verdict_even_when_summary_matches(data):
    for segment in data["segments"]:
        segment["eval"]["understanding"]["verdict"] = "na"
    data["summary"]["segment_level"]["understanding"]["counts"] = {"na": 3}
    with pytest.raises(ValueError):
        semantic_checks(data)
