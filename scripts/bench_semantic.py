"""Reconcile human-calibrated semantic benchmark counts without scoring the recording."""

from collections import Counter
from html.parser import HTMLParser

_TASK_TYPES = ("单步任务", "多步任务", "纠错任务", "长程任务")
_LAYERS = ("语音理解", "视觉定位", "任务规划", "运行时解析", "客户端执行", "结果核验")
_OUTCOMES = {"pass", "partial", "fail", "unknown"}
_VERDICTS = {
    "understanding": _OUTCOMES,
    "grounding": _OUTCOMES | {"na"},
    "task_completion": _OUTCOMES,
    "misoperation": {"none", "minor", "major", "unknown"},
    "efficiency": {"efficient", "redundant", "stalled", "aborted", "unknown"},
}
_TOTALS = {
    "steps": "total_model_steps",
    "cmds": "total_client_commands",
    "ink_draws": "total_overlay_ink_draws",
    "waits": "total_wait_steps",
}


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


class _Index(HTMLParser):
    """Only read the inline JSON. Never execute the page or follow its links."""

    payload = None
    reading = False

    def handle_starttag(self, tag, attrs):
        props = dict(attrs)
        if props.get("id") == "benchData":
            _require(tag == "script" and props.get("type") == "application/json" and "src" not in props, "invalid data")
            _require(self.payload is None and len(attrs) == len(props), "duplicate data")
            self.payload = ""
            self.reading = True

    def handle_data(self, data):
        if self.reading:
            self.payload += data

    def handle_endtag(self, tag):
        if tag == "script":
            self.reading = False


def index_payload(html: str) -> str:
    index = _Index()
    index.feed(html)
    index.close()
    _require(index.payload and not index.reading, "missing data")
    return index.payload


def _number(value):
    _require(type(value) is int and value >= 0, "invalid count")
    return value


def _check_counts(record, expected):
    for key, value in expected.items():
        _require(_number(record[key]) == value, "inconsistent count")


def _check_level(level, rows):
    _check_counts(level, {"total": len(rows)})
    for dimension, allowed in _VERDICTS.items():
        counts = Counter(row[dimension] for row in rows)
        stats = level[dimension]
        reported = stats["counts"]
        _require(counts.keys() <= allowed, "invalid verdict")
        _require(isinstance(reported, dict) and reported.keys() == counts.keys(), "invalid categories")
        _check_counts(reported, counts)
        applicable = len(rows) - counts["na"]
        _check_counts(stats, {"known": applicable - counts["unknown"], "unknown": counts["unknown"]})
        if dimension == "grounding":
            _check_counts(stats, {"applicable": applicable})
        if dimension == "misoperation":
            _check_counts(
                stats, {"major_misop_count": counts["major"], "any_misop_count": counts["minor"] + counts["major"]}
            )


def _check_attributions(summary, scope, rows):
    # A task can have several primary causes. Count labels independently of outcomes.
    counts = {severity: dict.fromkeys(_LAYERS, 0) for severity in ("primary", "secondary")}
    for row in rows:
        labels = row["attributions"]
        _require(isinstance(labels, list), "invalid attributions")
        for item in labels:
            severity, layer = item["severity"], item["layer"]
            _require(severity in counts and layer in _LAYERS, "invalid attribution")
            counts[severity][layer] += 1
    for severity, expected in counts.items():
        reported = summary[f"{scope}_{severity}"]
        _require(isinstance(reported, dict) and reported.keys() == expected.keys(), "invalid layers")
        _check_counts(reported, expected)


def _check_splits(generalization):
    dev = generalization["dev_cases"]
    holdout = generalization["holdout_cases"]
    _require(isinstance(dev, list) and isinstance(holdout, list), "invalid splits")
    ids = set()
    horizons = Counter()
    for case in dev:
        case_id = case["case_id"]
        _require(isinstance(case_id, str) and case_id.strip() and case_id not in ids, "invalid dev id")
        ids.add(case_id)
        _require(case["split"] == "dev_generalization", "invalid dev split")
        _require(case["horizon"] in ("short", "true_long_horizon"), "invalid horizon")
        horizons[case["horizon"]] += 1

    validation = generalization["manifest"]["validation"]
    # Blind cases are opaque. Only their list length can corroborate manifest totals.
    short = _number(validation["holdout_short_count"])
    long = _number(validation["holdout_true_long_horizon_count"])
    _require(short + long == len(holdout), "inconsistent holdout horizons")
    _check_counts(
        validation,
        {
            "dev_count": len(dev),
            "dev_short_count": horizons["short"],
            "dev_true_long_horizon_count": horizons["true_long_horizon"],
            "blind_holdout_count": len(holdout),
            "id_overlap": 0,
            "screen_overlap": 0,
            "speech_overlap": 0,
            "private_utterance_leaks": 0,
        },
    )
    return len(dev), len(holdout)


def semantic_checks(data: dict) -> list[dict]:
    summary = data["summary"]
    _require(summary["schema"] == "semantic-bench-summary-v3-human-calibrated", "invalid schema")
    segments, tasks = data["segments"], data["tasks"]
    _require(isinstance(segments, list) and isinstance(tasks, list) and tasks, "invalid records")
    owners = {}
    valid = []
    totals = dict.fromkeys(_TOTALS.values(), 0)
    for index, segment in enumerate(segments, 1):
        sid = segment["seg_id"]
        _require(sid == f"S{index:03d}" and _number(segment["speech"]) == index, "invalid sequence")
        evaluation = segment["eval"]
        noise = segment["task_id"] == "NOISE"
        _require(
            evaluation["excluded_noise"] is noise and (segment["task_type"] == "静音误触") == noise,
            "invalid noise label",
        )
        if noise:
            continue
        owners[sid] = (segment["task_id"], segment["task_type"])
        valid.append(evaluation)
        for field, total in _TOTALS.items():
            totals[total] += _number(segment["actual"][field])

    seen = set()
    groups = {kind: [] for kind in _TASK_TYPES}
    for task in tasks:
        tid, kind = task["task_id"], task["task_type"]
        _require(isinstance(tid, str) and tid.strip() and tid not in seen, "invalid task id")
        seen.add(tid)
        _require(kind in groups, "invalid task type")
        ids = task["segment_ids"]
        _require(isinstance(ids, list) and ids, "empty task")
        _check_counts(task, {"segment_count": len(ids)})
        for sid in ids:
            _require(owners.pop(sid, None) == (tid, kind), "invalid segment ownership")
        groups[kind].append(task["verdicts"])
    _require(not owners, "unassigned segments")

    verdicts = [task["verdicts"] for task in tasks]
    _check_level(summary["segment_level"], [{key: row[key]["verdict"] for key in _VERDICTS} for row in valid])
    _check_level(summary["task_level"], verdicts)
    _check_attributions(summary["attribution_6layer"], "segment", valid)
    _check_attributions(summary["attribution_6layer"], "task", tasks)
    for kind, rows in groups.items():
        _check_level(summary["by_task_type"][kind], rows)
    noise_count = len(segments) - len(valid)
    totals.update(
        total_recorded_segments=len(segments),
        valid_segments=len(valid),
        excluded_noise_segments=noise_count,
        total_tasks=len(tasks),
    )
    _check_counts(summary["execution_efficiency_quant"], totals)
    dev, holdout = _check_splits(data["generalization"])
    return [
        {
            "id": "semantic-accounting",
            "passed": True,
            "valid_segments": len(valid),
            "noise_segments": noise_count,
            "tasks": len(tasks),
            "completed_tasks": sum(row["task_completion"] == "pass" for row in verdicts),
            "major_misoperations": sum(row["misoperation"] == "major" for row in verdicts),
            "dev_cases": dev,
            "holdout_cases": holdout,
        }
    ]
