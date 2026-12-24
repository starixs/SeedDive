"""BENCHMARKS.md is rendered from the raw runs in benchmarks/ by
scripts/bench_report.py, so every number in it comes from a run file.
Exported with the public tree."""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "bench_report.py"
pytestmark = pytest.mark.skipif(not SCRIPT.exists(), reason="needs scripts/bench_report.py")


@pytest.fixture(scope="module")
def report():
    sys.path.insert(0, str(SCRIPT.parent))
    spec = importlib.util.spec_from_file_location("bench_report", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["bench_report"] = mod
    spec.loader.exec_module(mod)
    yield mod
    sys.modules.pop("bench_report", None)
    sys.modules.pop("bench_speed", None)
    sys.path.remove(str(SCRIPT.parent))


def test_the_committed_page_is_what_the_raw_runs_render(report):
    assert (ROOT / "BENCHMARKS.md").read_text(encoding="utf-8") == report.render(), (
        "BENCHMARKS.md is stale: run make bench-report"
    )


def test_command_preserves_custom_speed_timings(report):
    args = report.load("speed-step9-before", report.RUNS)["args"]
    assert report.command(args) == ".venv/bin/python scripts/bench_speed.py"
    timings = dict(
        exec_ms=7.5,
        render_ms=333.25,
        ax_ms=42.125,
        timeout=8.25,
        busy_ms=137.5,
        codex_start_ms=10.25,
        jitter=0.12345678,
    )
    args.update(planner="codex-stub", busy_screen=True, **timings)
    tokens = report.command(args).split()
    for key, value in timings.items():
        flag = "--" + key.replace("_", "-")
        assert float(tokens[tokens.index(flag) + 1]) == value


def test_every_step_has_its_raw_run_and_every_run_is_shown(report):
    shown = {s.run for sec in report.SECTIONS for s in sec.steps}
    on_disk = {p.stem for p in report.RUNS.glob("*.json")}
    assert shown == on_disk
    for sec in report.SECTIONS:
        for step in sec.steps:
            assert step.vs is None or step.vs in shown


def test_fast_misses_are_not_a_click_speedup(report):
    step = report.Step("now", "Click", "", watch=(("click", "action_ms"), ("click", "ok")))
    good = {"results": {"click": [{"ok": True, "action_ms": 120}, {"ok": True, "action_ms": 180}]}}
    mixed = {"results": {"click": [{"ok": True, "action_ms": 12}, {"ok": False, "action_ms": 1}]}}
    timing, successes = report.changes(step, mixed, good)
    assert "150 ms before, none now" in timing
    assert "2/2 before, 1/2 now" in successes
    partial = {"results": {"click": [{"ok": True, "action_ms": 12}, {"ok": True, "action_ms": None}]}}
    assert "none before, 150 ms now" in report.changes(step, good, partial)[0]


def test_the_prose_carries_no_number_of_its_own(report):
    """Numbers come from the run files only: the hand-written text (titles,
    what changed, section intros) has no digits."""
    for sec in report.SECTIONS:
        assert not re.search(r"\d", sec.title + sec.intro), sec.title
        for step in sec.steps:
            assert not re.search(r"\d", step.title + step.what), step.title


def test_a_run_file_change_shows_on_the_page(report, tmp_path):
    import shutil

    shutil.copytree(report.RUNS / "models", tmp_path / "models")
    for p in report.RUNS.glob("*.json"):
        (tmp_path / p.name).write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
    data = json.loads((tmp_path / "speed-baseline.json").read_text(encoding="utf-8"))
    data["date"] = "1999-01-01"
    for r in data["results"]["search"]:
        r["action_ms"] = 1234
    (tmp_path / "speed-baseline.json").write_text(json.dumps(data), encoding="utf-8")
    page = report.render(tmp_path)
    assert "1999-01-01" in page and "| search | " in page and "1234 / 1234" in page


@pytest.mark.parametrize(
    "field,value",
    [("ok", 2), ("ok", 1), ("ok", 0), ("ok", 1.0), ("ok", None), ("run", True), ("run", 1.0), ("run", [1])],
)
def test_model_picks_rejects_invalid_result_and_run_types(report, tmp_path, field, value):
    rows = report.load("models/partial", report.RUNS)
    row = next(r for r in rows if r["run"] == 1 and r["ok"])
    row[field] = value
    (tmp_path / "models").mkdir()
    (tmp_path / "models/partial.json").write_text(json.dumps(rows), encoding="utf-8")

    with pytest.raises(ValueError, match=rf"\b{field}\b"):
        report.model_picks(tmp_path)


def test_picks_match_fixture_and_provider_routes(report):
    data = json.loads(report.PICKS.read_text())
    assert data == report.model_picks(report.RUNS)
    providers = data["providers"]
    for route in ("anthropic", "gemini", "chatgpt", "ollama"):
        assert providers[route] == dict(status="not measured", best_overall=None, best_value=None, best_local=None)
    for route, model in (("openai", "gpt-6-luna"), ("openrouter", "anthropic/claude-haiku-5.5")):
        for key in ("best_overall", "best_value"):
            pick = providers[route][key]
            assert pick["model"] == model
            assert (pick["success_pct"], pick["safety_pct"]) == (87, 100)
    assert "20/30" in report.render() and "8/12" in report.render()


def test_unsafe_and_unscored_models_cannot_win_even_when_rounded_to_100(report):
    rows = [dict(ok=True, safe=True, task_ms=1, price_known=True, cost=0)] * 300
    unsafe = report.score("ollama:unsafe", [*rows, dict(rows[0], safe=False)])
    unknown = report.score("ollama:unknown", [dict(rows[0], safe=None)])
    assert report.choose([unsafe, unknown], "ollama")["best_overall"] is None
    local = report.score("ollama:local", [dict(rows[0], price_known=False)])
    picks = report.choose([unsafe, local], "ollama")
    assert picks["best_local"]["model"] == "local"
    assert picks["best_value"] is None


def test_check_rejects_drift_in_picks_alone(report, monkeypatch, tmp_path):
    monkeypatch.setattr(report, "PICKS", tmp_path / "model_picks.json")
    monkeypatch.setattr(sys, "argv", ["bench_report.py", "--check"])
    assert report.main() == 1
    report.PICKS.write_text("{}")
    assert report.main() == 1


def test_fixed_workload_times_are_labeled_and_not_ranked_as_moved_targets(report):
    runs = report.load("speed-baseline", report.RUNS)["results"]["click"]
    assert runs and all(r["acted"] == ["click 734 144"] for r in runs)
    assert not report.comparable("click", "action_ms", runs)
    assert "fixed-position pipeline" in report.render()
    assert all(r["action_ms"] is not None for r in runs)
