"""Compare two raw StarDive benchmark reports without discarding failed trials."""

from __future__ import annotations

import argparse
import json
import math
import random
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

if __package__:
    from .bench_click_timing import click_timing, speed_click_timing
else:
    from bench_click_timing import click_timing, speed_click_timing

# Keep the published workload independent of later additions to bench_speed.
SPEED_CASES = {"search", "answer", "scroll", "find", "click"}


@dataclass(frozen=True)
class Sample:
    success: bool
    ms: float | None
    family: str
    outcome: str
    identity: tuple = ()
    withheld: str | None = None


def percentile(values, q):
    """Inclusive linear interpolation, including for native reports."""
    if not values:
        return None
    xs = sorted(values)
    i = (len(xs) - 1) * q
    f = math.floor(i)
    low, high, weight = xs[f], xs[math.ceil(i)], i - f
    # Opposite changes can both be finite while their span overflows.
    if low < 0 < high:
        return round(low * (1 - weight) + high * weight, 3)
    return round(low + (high - low) * weight, 3)


def normalize(data, select=None, metric=None):
    rows = {}
    complete = True

    def put(case, repeat, ok, t, family, reason, identity=(), *, withheld=None):
        if not isinstance(family, str) or not family or not isinstance(reason, str):
            raise ValueError("invalid family or status")
        if not isinstance(case, str) or not case or type(repeat) is not int or repeat < 1 or type(ok) is not bool:
            raise ValueError("invalid case, repetition or success flag")
        if t is not None and (type(t) not in (float, int) or not math.isfinite(t)):
            raise ValueError("invalid latency")
        key = (case, repeat)
        if key in rows:
            raise ValueError("duplicate trial")
        rows[key] = Sample(ok, None if withheld else t, family, reason, identity, withheld)

    if data.get("schema") == "click-v1":
        kind = "click"
        clock = "first_hit_ms"
        names = list(data["summary"])
        if select is None and len(names) == 1:
            select = names[0]
        if select not in names:
            raise ValueError("select one provider per side with --left and --right")
        signature = {k: data[k] for k in ("suite_sha256", "prompt_sha256", "seed", "timeout_s", "warmup")}
        trials = [r for r in data["trials"] if r["provider"] == select]
        withheld = click_timing(data, select, trials)
        for r in trials:
            if type(r["scripted"]) is not bool or type(r["first_correct"]) is not bool:
                raise ValueError("invalid click flags")
            ok = r["status"] == "passed"
            t = r[clock] if r["intent"] == "click" and r["first_correct"] else None
            if ok and r["intent"] == "click" and t is None:
                raise ValueError("missing latency for a successful click")
            put(
                r["case_id"],
                r["repeat"],
                ok,
                t,
                r["family"],
                r["status"],
                (r["frame_sha256"], r["intent"], r["family"], r["space"], r["scripted"]),
                withheld=withheld,
            )
        planned = data["summary"][select]["trials"]
        repeats = data["runs"]
        complete = (
            len(rows) == planned
            and all(i <= repeats for _, i in rows)
            and len({key for key, _ in rows}) * repeats == planned
        )
    elif "results" in data:
        kind = "speed"
        args = data["args"]
        if args.get("replay"):
            raise ValueError("endpoint-only reports have no task success flag")
        clock = metric or "action_ms"
        if clock not in ("feedback_ms", "pointer_ms", "action_ms", "answer_ms", "done_ms", "endpoint_ms"):
            raise ValueError("unsupported speed clock")
        signature = {k: v for k, v in args.items() if k not in ("label", "port", "runs", "scenario")}
        signature["machine"] = data.get("machine")
        # Both reports can lose the same scenario and still have identical row keys.
        if select is None and "scenario" in args:
            planned = SPEED_CASES if args["scenario"] == "all" else {args["scenario"]}
            complete = data["results"].keys() == planned
        for name, trials in data["results"].items():
            if select and select != name:
                continue
            full = len(trials) == args["runs"] and all(r["run"] <= args["runs"] for r in trials)
            complete &= full
            withheld = speed_click_timing(trials, complete=full) if name == "click" and clock == "action_ms" else None
            for r in trials:
                state = r.get("state", "unknown")
                if state is None and r["ok"] is False:
                    state = "incomplete"  # A clean close can leave the final state unset.
                put(name, r["run"], r["ok"], r.get(clock), name, state, withheld=withheld)
    elif "runs" in data and "summary" in data:
        kind = "live"
        clock = metric or "end_to_verified_ms"
        signature = {}
        groups = {r["mode"] + "/" + r.get("client", "headless"): r["runs"] for r in data["summary"]}
        if select is None and len(groups) == 1:
            select = next(iter(groups))
        if len(groups) != len(data["summary"]):
            raise ValueError("duplicate summary")
        if select not in groups:
            raise ValueError("select a mode/client pair, for example planner/headless")
        if clock not in (
            "end_to_verified_ms",
            "end_to_first_ms",
            "frame_to_decided_ms",
            "posted_to_acked_ms",
            "decided_to_posted_ms",
            "start_to_first_ms",
            "action_to_verified_ms",
        ):
            raise ValueError("unsupported live clock")
        for r in data["runs"]:
            if r["mode"] + "/" + r.get("client", "headless") == select:
                put(
                    select,
                    r["run"],
                    r["ok"],
                    r.get(clock),
                    select,
                    "verified" if r["ok"] else "unverified",
                )
        complete = len(rows) == groups[select]
    else:
        raise ValueError("unrecognized report format")
    if not rows or metric and metric != clock:
        raise ValueError("no selected trials or incompatible clock")
    return kind, clock, signature, rows, complete


def interval(groups, seed):
    """Resample whole case families together, including their repeated trials."""
    if len(groups) < 20:
        return None
    rng = random.Random(seed)
    blocks = [(sum(groups[k]), len(groups[k])) for k in sorted(groups)]
    estimates = []
    for _ in range(2000):
        sample = rng.choices(blocks, k=len(blocks))
        estimates.append(100 * sum(t for t, n in sample) / sum(n for t, n in sample))
    return [percentile(estimates, 0.025), percentile(estimates, 0.975)]


def describe(rows):
    times = [s.ms for s in rows.values() if s.success and s.ms is not None]
    result = dict(
        n=len(rows),
        passed=sum(s.success for s in rows.values()),
        timed=len(times),
        p50_ms=percentile(times, 0.50),
        p95_ms=percentile(times, 0.95),
        failures=Counter(s.outcome for s in rows.values() if not s.success),
    )
    withheld = {s.withheld for s in rows.values() if s.withheld}
    if withheld:
        result["timing_withheld"] = sorted(withheld)
    return result


def compare(left, right, seed=1):
    kind, clock, signature, a, complete_a = left
    other, other_clock, other_signature, b, complete_b = right
    if (kind, clock) != (other, other_clock):
        raise ValueError("different benchmark types or timing origins")
    # A Live run number is local to its mode/client. It does not identify a workload.
    common = set() if kind == "live" else a.keys() & b.keys()
    reasons = []
    if not complete_a or not complete_b:
        reasons.append("Live summary and row counts differ" if kind == "live" else "missing planned rows")
    if kind == "live":
        reasons.append(
            "Live reports lack workload IDs. Run numbers are local to each side. Paired estimates unavailable."
        )
    elif a.keys() != b.keys():
        reasons.append("unpaired cases")
    if signature != other_signature:
        reasons.append("different conditions")
    if any(a[k].identity != b[k].identity for k in common):
        reasons.append("different inputs or adapters")
    result = dict(
        kind=kind,
        clock=clock,
        quantile="linear",
        left=describe(a),
        right=describe(b),
        paired=len(common),
        left_only=sorted(a.keys() - common),
        right_only=sorted(b.keys() - common),
        warnings=reasons,
    )
    if reasons:
        return result
    if kind != "click":
        reasons.append("descriptive only: legacy files lack complete task and model metadata")
    transitions = Counter()
    regressions = []
    improvements = []
    blocks = defaultdict(list)
    times = []
    for k in sorted(common):
        x, y = a[k], b[k]
        change = int(y.success) - int(x.success)
        blocks[x.family].append(change)
        if change < 0:
            regressions.append(k)
        if change > 0:
            improvements.append(k)
        transitions[
            ("both_pass" if x.success else "both_fail") if not change else "improved" if change > 0 else "regressed"
        ] += 1
        if x.success and y.success and x.ms is not None and y.ms is not None:
            delta = y.ms - x.ms
            if not math.isfinite(delta):
                raise ValueError("paired latency difference out of range")
            times.append(delta)
    result.update(
        transitions=transitions,
        regressions=regressions,
        improvements=improvements,
        delta_pp=round(100 * (len(improvements) - len(regressions)) / len(common), 3),
        paired_times=len(times),
        median_delta_ms=percentile(times, 0.5),
        families=len(blocks),
        bootstrap_seed=seed,
        delta_pp_ci95=interval(blocks, seed),
    )
    return result


def markdown(data):
    def show(x):
        return "—" if x is None else str(x)

    lines = [
        f"## {data['kind']} · {data['clock']} (linear percentiles)",
        "",
        "| Side | Passed / attempted | Timed successes | p50 ms | p95 ms |",
        "|---|---:|---:|---:|---:|",
    ]
    for side in ("left", "right"):
        d = data[side]
        lines.append(
            f"| {side} | {d['passed']} / {d['n']} | {d['timed']} | {show(d['p50_ms'])} | {show(d['p95_ms'])} |"
        )
    lines.append("")
    if data["kind"] != "live":
        lines.append(
            f"Matched {data['paired']}, left only {len(data['left_only'])}, right only {len(data['right_only'])}."
        )
    for side in ("left", "right"):
        for reason in data[side].get("timing_withheld", []):
            lines.append(f"Some {side} timings were withheld ({reason}).")
    if "delta_pp" in data:
        lines.append(
            f"Right minus left: {data['delta_pp']} pp. Median paired latency change "
            f"{show(data['median_delta_ms'])} ms (n={data['paired_times']})."
        )
        lines.append(
            f"Independent family groups: {data['families']}. 95% bootstrap interval (pp): {show(data['delta_pp_ci95'])}."
        )
        lines.append(f"Regressions: {len(data['regressions'])}. Improvements: {len(data['improvements'])}.")
    return "\n".join(lines[:7]) + "\n" + "\n\n".join(lines[7:] + ["- " + w for w in data["warnings"]])


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("a", type=Path)
    p.add_argument("b", type=Path)
    p.add_argument("--left", help="provider, scenario or mode/client in the left file")
    p.add_argument("--right", help="provider, scenario or mode/client in the right file")
    p.add_argument("--metric", help="latency field in both reports")
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    try:
        a = normalize(json.loads(args.a.read_text(encoding="utf-8")), args.left, args.metric)
        b = normalize(json.loads(args.b.read_text(encoding="utf-8")), args.right, args.metric)
        data = compare(a, b, args.seed)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        p.error(str(exc) if type(exc) is ValueError else "invalid report or selector")
    print(json.dumps(data, indent=2) if args.json else markdown(data))
    return int("delta_pp" not in data)


if __name__ == "__main__":
    raise SystemExit(main())
