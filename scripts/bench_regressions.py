"""Check benchmark accounting and deterministic controls without running models.

By default verify the published raw files, rendered page and model picks.
--suite adds exact assertions over local JSON reports. No command in a report is run.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

if __package__:
    from . import bench_report, bench_semantic
    from .bench_compare import SPEED_CASES, unique_json_keys
else:
    import bench_report
    import bench_semantic
    from bench_compare import SPEED_CASES, unique_json_keys

ROOT = Path(__file__).resolve().parents[1]
CLOCKS = ("endpoint_ms", "feedback_ms", "pointer_ms", "action_ms", "answer_ms", "done_ms")

REPLAY_CASES = SPEED_CASES | {"pause", "trailing", "scroll+fan", "scroll+cough"}

# Language and expected requests in the generated controls. Each tuple
# bounds the audible start and end, not the detector's measured latency.
SPEECH = {
    "single-en": ("en", [(0, 480)]),
    "single-zh": ("zh", [(0, 480)]),
    "pause-zh": ("zh", [(0, 1520)]),
    "two-zh": ("zh", [(0, 480), (1200, 1680)]),
    "silence": ("zh", []),
}


def finite(raw):
    v = float(raw)
    if not math.isfinite(v):
        raise ValueError("non-finite measurement")
    return v


def decode(text):
    return json.loads(text, object_pairs_hook=unique_json_keys, parse_constant=finite, parse_float=finite)


def read(path):
    return decode(path.read_text(encoding="utf-8"))


def require(condition, why):
    if not condition:
        raise ValueError(why)


def raw(data):
    """A recorded task failure is data. A dropped trial is a broken report."""
    args = data["args"]
    expected = args["runs"]
    require(type(expected) is int and expected > 0, "invalid run count")
    require(isinstance(data["results"], dict) and data["results"], "no scenarios")
    endpoint = args.get("replay", False)
    require(type(endpoint) is bool, "invalid replay flag")
    if not endpoint and args.get("scenario", "all") != "all":
        require(set(data["results"]) == {args["scenario"]}, "unexpected scenario")
    observed = failed = 0
    for name, trials in data["results"].items():
        require(isinstance(trials, list) and len(trials) == expected, f"{name}: planned count mismatch")
        indices = set()
        for n, r in enumerate(trials, 1):
            where = f"{name} trial {n}"
            for clock in CLOCKS:
                v = r.get(clock)
                require(v is None or (type(v) in (int, float) and math.isfinite(v)), f"{where}: invalid {clock}")
            if endpoint:
                require(type(r["cut_off"]) is bool and type(r["no_end"]) is bool, f"{where}: invalid outcome")
                require((r["endpoint_ms"] is None) == r["no_end"], f"{where}: endpoint missingness")
                require(not (r["cut_off"] and r["no_end"]), f"{where}: conflicting endpoint outcomes")
                failed += r["cut_off"] or r["no_end"]
            else:
                require(
                    type(r["run"]) is int and 1 <= r["run"] <= expected and r["run"] not in indices,
                    f"{where}: duplicate or invalid run",
                )
                indices.add(r["run"])
                require(type(r["ok"]) is bool, f"{where}: missing task outcome")
                require("action_ms" in r and "feedback_ms" in r, f"{where}: omitted clock")
                failed += not r["ok"]
            observed += 1
    return dict(samples=observed, recorded_failures=failed)


def check_values(doc, values):
    """Keys and list indices only, with type-sensitive equality. No expressions."""
    require(isinstance(values, list) and values, "empty assertions")
    for n, rule in enumerate(values, 1):
        require(set(rule) in ({"path", "equals"}, {"path", "length"}), f"invalid assertion {n}")
        require(isinstance(rule["path"], list), f"invalid path {n}")
        v = doc
        for key in rule["path"]:
            if isinstance(v, dict) and isinstance(key, str) and key in v:
                v = v[key]
            elif isinstance(v, list) and type(key) is int and 0 <= key < len(v):
                v = v[key]
            else:
                raise ValueError(f"assertion {n}: absent field or index")
        if "length" in rule:
            require(
                isinstance(v, (dict, list)) and type(rule["length"]) is int and len(v) == rule["length"],
                f"assertion {n}: unexpected length",
            )
        else:
            require(
                json.dumps(v, sort_keys=True, allow_nan=False)
                == json.dumps(rule["equals"], sort_keys=True, allow_nan=False),
                f"assertion {n}: unexpected value",
            )


def local_checks(path):
    spec = read(path)
    require(set(spec) == {"checks"} and isinstance(spec["checks"], list) and spec["checks"], "invalid suite")
    seen = set()
    rows = []
    root = path.parent.resolve()
    for test in spec["checks"]:
        name = test["id"]
        require(
            set(test) == {"id", "file", "values"} and isinstance(name, str) and name and name not in seen,
            "invalid or duplicate control",
        )
        seen.add(name)
        target = (root / test["file"]).resolve()
        require(target.is_relative_to(root) and target.suffix == ".json", "report outside suite")
        try:
            check_values(read(target), test["values"])
            rows.append(dict(id=name, passed=True))
        except OSError:
            rows.append(dict(id=name, passed=False, reason="report unavailable"))
        except ValueError as exc:
            rows.append(dict(id=name, passed=False, reason=str(exc)))
    return rows


def check_speech_events(row, requests):
    """Recheck the observed events independently of the report's verdict."""
    require(isinstance(row, dict), "production observation missing")
    starts, ends = row.get("starts_ms"), row.get("ends_ms")
    require(isinstance(starts, list) and isinstance(ends, list), "missing boundaries")
    require(len(starts) == len(ends) == len(requests), "unexpected utterance count")
    require(row.get("triggered") is bool(requests) and row.get("no_end") is (not requests), "wrong trigger state")
    require(row.get("count_ok") is True and row["cut_off"] is (False if requests else None), "wrong endpoint status")
    for start, end, (onset, last) in zip(starts, ends, requests, strict=True):
        require(all(type(t) in (int, float) and math.isfinite(t) for t in (start, end)), "invalid time")
        require(onset <= start < onset + 480 and last <= end <= last + 3000, "missed speech or early endpoint")
    if len(requests) == 2:
        require(ends[0] <= requests[1][0], "requests were not separated")


def speech_checks(doc):
    """Check only the fixed offline controls. Never load a backend from a report."""
    require(doc["schema"] == "speech-endpoints-v1" and doc["controls"] is True, "expected synthetic speech controls")
    if doc.get("voice_policy") != "available":
        return [dict(id="speech/voice", passed=False, reason="production voice policy unavailable")]
    cases = doc["cases"]
    require(isinstance(cases, dict) and cases.keys() == SPEECH.keys(), "wrong control set")
    rows = []
    for name, (language, requests) in SPEECH.items():
        case = cases[name]
        require(
            case["language"] == language
            and type(case["expected_utterances"]) is int
            and case["expected_utterances"] == len(requests),
            "wrong speech label",
        )
        require(case["last_voiced_ms"] == (requests[-1][1] if requests else None), "wrong end of speech")
        chunks = case["chunks"]
        require(set(chunks) == {"20", "30", "40"}, "wrong packet sizes")
        for ms in ("20", "30", "40"):
            key = f"speech/{name}/{ms}"
            try:
                check_speech_events(chunks[ms].get("voice"), requests)
            except ValueError as exc:
                rows.append(dict(id=key, passed=False, reason=str(exc)))
            except (KeyError, TypeError, AttributeError, OverflowError):
                rows.append(dict(id=key, passed=False, reason="invalid observation"))
            else:
                rows.append(dict(id=key, passed=True))
    return rows


def published(root):
    runs = root / "benchmarks"
    files = sorted(runs.glob("*.json"))
    expected = {s.run for section in bench_report.SECTIONS for s in section.steps}
    require({p.stem for p in files} == expected and files, "missing or unlisted run files")
    rows = []
    for path in files:
        try:
            doc = read(path)
            counts = raw(doc)
            # A whole missing scenario has no rows for raw() to count. Even
            # a freshly rendered page will agree with the shortened report.
            args = doc["args"]
            if args.get("replay") or args.get("scenario", "all") == "all":
                plan = REPLAY_CASES if args.get("replay") else SPEED_CASES
                groups = set(doc["results"])
                require(groups == plan, f"scenario mismatch: {', '.join(sorted(plan ^ groups))}")
            rows.append(dict(id=path.stem, passed=True, **counts))
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            rows.append(dict(id=path.stem, passed=False, reason=str(exc)))
    if all(r["passed"] for r in rows):
        picks = root / bench_report.PICKS.relative_to(bench_report.ROOT)
        current = picks.is_file() and picks.read_text(encoding="utf-8") == bench_report.render_picks(runs)
        rows.append(dict(id="published-model-picks", passed=current))
        same = bench_report.render(runs) == (root / "BENCHMARKS.md").read_text(encoding="utf-8")
        rows.append(dict(id="published-page", passed=same))
    return rows


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--suite", type=Path, help="additional local result assertions")
    p.add_argument("--speech-controls", type=Path, help="verify a generated --compare-endpoints report")
    p.add_argument("--semantic-index", type=Path, help="check a local calibrated v3 semantic benchmark index")
    args = p.parse_args(argv)
    try:
        checks = published(ROOT)
        if args.speech_controls:
            checks += speech_checks(read(args.speech_controls))
        if args.suite:
            checks += local_checks(args.suite)
        if args.semantic_index:
            payload = bench_semantic.index_payload(args.semantic_index.read_text(encoding="utf-8"))
            checks += bench_semantic.semantic_checks(decode(payload))
        require(len({r["id"] for r in checks}) == len(checks), "duplicate check name")
    except (KeyError, TypeError, ValueError, AttributeError, OSError, OverflowError, RecursionError):
        p.error("cannot read report set or invalid regression suite")
    passed = sum(r["passed"] for r in checks)
    print(json.dumps(dict(schema="benchmark-regression-v1", passed=passed, total=len(checks), checks=checks), indent=2))
    return int(passed != len(checks))


if __name__ == "__main__":
    raise SystemExit(main())
