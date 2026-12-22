"""The CI gate's own checks (scripts/ci/gate.py) and the Windows skip list (tests/conftest.py)."""

from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
GATE_PATH = ROOT / "scripts" / "ci" / "gate.py"

pytestmark = pytest.mark.skipif(sys.version_info < (3, 11), reason="gate.py needs tomllib")


@pytest.fixture(scope="module")
def gate():
    spec = importlib.util.spec_from_file_location("ci_gate", GATE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


GOOD = """\
name: x
on:
  pull_request:
permissions:
  contents: read
jobs:
  a:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1  # v7.0.1
      - run: echo ok
"""


def problems_of(gate, tmp_path, text):
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True, exist_ok=True)
    path = wf / "w.yml"
    path.write_text(text)
    gate.ROOT = tmp_path
    try:
        return gate.workflow_problems(path)
    finally:
        gate.ROOT = ROOT


def test_a_clean_workflow_passes(gate, tmp_path):
    assert problems_of(gate, tmp_path, GOOD) == []


@pytest.mark.parametrize(
    "change, expected",
    [
        (("  pull_request:", "  pull_request_target:"), "pull_request_target"),
        (("@3d3c42e5aac5ba805825da76410c181273ba90b1", "@v7"), "not pinned by full commit SHA"),
        (("    timeout-minutes: 5\n", ""), "has no timeout-minutes"),
        (("  contents: read", "  contents: write"), "top-level permissions must be read-only"),
        (("permissions:\n  contents: read\n", ""), "no top-level permissions"),
        (("    timeout-minutes: 5\n", "    timeout-minutes: 5\n    continue-on-error: true\n"), "continue-on-error"),
    ],
)
def test_each_policy_rule_is_enforced(gate, tmp_path, change, expected):
    problems = problems_of(gate, tmp_path, GOOD.replace(*change))
    assert any(expected in p for p in problems), problems


def test_local_actions_need_no_pin(gate, tmp_path):
    assert (
        problems_of(
            gate,
            tmp_path,
            GOOD.replace("actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1", "./.github/actions/local"),
        )
        == []
    )


def test_the_repo_workflows_pass_the_policy(gate):
    assert gate.workflows() == []


def test_every_python_dependency_is_pinned_exactly(gate, tmp_path):
    out = tmp_path / "pins.txt"
    assert gate.pins(out) == []
    lines = out.read_text().splitlines()
    assert lines and all("==" in line and ";" not in line for line in lines)


def test_leak_patterns(gate):
    home = "/" + "Users/" + "someone/project"
    assert gate.MACHINE_PATH.search(home)
    assert gate.MACHINE_PATH.search("/" + "home/" + "someone")
    assert not gate.MACHINE_PATH.search("/" + "Users/" + "Shared/x")
    mail = "someone" + "@" + "mail.test"
    assert gate.EMAIL.search(mail) and not gate.EMAIL_OK.search(mail)
    for ok in ("a" + "@" + "example.com", "1+a" + "@" + "users.noreply.github.com"):
        assert gate.EMAIL_OK.search(gate.EMAIL.search(ok).group(0))
    assert not gate.EMAIL.search("cargo-deny" + "@" + "0.22.1")  # a version, not an address


def test_iter_emails_matches_finditer_and_stays_linear(gate):
    import random
    import time

    def spans(fn, text):
        return [(m.start(), m.end(), m.group(0)) for m in fn(text)]

    at = "@"
    edge_cases = [
        "",
        "plain words without an at sign",
        f"{at}example.com",
        f"a{at}b.com+x{at}y.org",
        f"1+a{at}users.noreply.github.com+real{at}mail.test",
        f"a{at}bad{at}good.org",
        f"a{at}b.com.x{at}y.org",
        f"cargo-deny{at}0.22.1",
        f"caf\u00e9\u203fname{at}sub.mail.test",
        f"{at}{at}a{at}b.c{at}{at}d{at}e.f{at}",
    ]
    for sample in edge_cases:
        assert spans(gate._iter_emails, sample) == spans(gate.EMAIL.finditer, sample), sample

    rng = random.Random(1090)
    alphabet = list(f"ab12._+-{at}{at}! \u00e9\u203f")
    for _ in range(1500):
        sample = "".join(rng.choices(alphabet, k=rng.randint(0, 48)))
        assert spans(gate._iter_emails, sample) == spans(gate.EMAIL.finditer, sample), sample

    # Linear time on multi-million-character lines (public #1090).
    big_lines = [
        "a" * 1_000_000,
        "a" * 1_000_000 + f"{at}bad",
        ("a" * 1000 + f"{at}0.1 ") * 1000,
        "a" * 999_980 + f" user{at}mail.test",
    ]
    t0 = time.perf_counter()
    found = [m.group(0) for line in big_lines for m in gate._iter_emails(line)]
    elapsed = time.perf_counter() - t0
    assert found == [f"user{at}mail.test"]
    assert elapsed < 1.0, f"took {elapsed:.3f}s"


def test_conflict_markers_are_found(gate, tmp_path):
    ours, base, mid, theirs = "<" * 7, "|" * 7, "=" * 7, ">" * 7
    text = f"intro\n{ours} HEAD\nmine\n{base} base\nold\n{mid}\nyours\n{theirs} origin/main\nend\n"
    found = gate.conflict_problems(text, "docs/safety.md")
    assert [p.split(": ", 1)[0] for p in found] == ["docs/safety.md:2", "docs/safety.md:4", "docs/safety.md:8"]
    # A bare marker line with nothing after it counts too.
    assert gate.conflict_problems(f"{ours}\nx\n{theirs}\n", "a.py") != []
    # Markdown headings, diff hunks in prose and arrows are not markers.
    clean = f"Title\n{mid}\n\n    {ours} indented in a code block\nx <<<<<<<< y\n{'>' * 8} eight\n-> and >> stay\n"
    assert gate.conflict_problems(clean, "README.md") == []


def test_the_repo_has_no_conflict_markers(gate):
    assert gate.conflicts() == []


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "ci" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_release_fills_the_cask_version_and_sha256():
    fill = load_script("fill_cask").fill
    cask = 'cask "freefall" do\n  version "0.0.0"\n  sha256 "' + "0" * 64 + '"\nend\n'
    out = fill(cask, "1.2.3", "ab" * 32)
    assert '  version "1.2.3"' in out and '  sha256 "' + "ab" * 32 + '"' in out
    for bad in (("v1.2.3", "ab" * 32), ("1.2.3", "xyz"), ("1.2.3", "AB" * 32)):
        with pytest.raises(SystemExit):
            fill(cask, *bad)
    with pytest.raises(SystemExit):
        fill(cask.replace('  version "0.0.0"\n', ""), "1.2.3", "ab" * 32)


def test_the_real_cask_can_be_filled():
    cask = ROOT / "packaging" / "homebrew" / "stardive.rb"
    if not cask.is_file():
        pytest.skip("no Homebrew cask in this tree")
    out = load_script("fill_cask").fill(cask.read_text(), "1.2.3", "cd" * 32)
    assert 'version "1.2.3"' in out and "0" * 64 not in out


def test_windows_skip_list_names_only_tests_that_exist():
    """A stale entry would silently skip nothing; a typo would never skip. Both fail here."""
    conftest = ROOT / "tests" / "conftest.py"
    spec = importlib.util.spec_from_file_location("tests_conftest", conftest)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    missing = []
    for node_id, reason in mod.WINDOWS_KNOWN_FAILURES.items():
        assert reason.strip(), node_id
        rel, name = node_id.split("::")
        tree = ast.parse((ROOT / rel).read_text())
        names = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        if name not in names:
            missing.append(node_id)
    assert missing == []


@pytest.mark.parametrize("key", ["  a:  # the only job\n", "  a :\n"])
def test_a_job_key_written_plainly_still_needs_a_timeout(gate, tmp_path, key):
    """YAML lets a job key carry a comment or a space before the colon. The gate
    must still see the job, or a missing timeout hides behind that spelling."""
    text = GOOD.replace("  a:\n", key).replace("    timeout-minutes: 5\n", "")
    problems = problems_of(gate, tmp_path, text)
    assert any("job a has no timeout-minutes" in p for p in problems), problems


def test_detect_changes_full_matrix_when_paths_none():
    detect = load_script("detect_changes")
    res = detect.classify(None)
    assert res["schema"] is True
    assert res["swift"] is True
    assert res["install"] is True
    assert res["linux_e2e"] is True
    assert res["msi"] is True
    assert res["audit"] is True
    assert res["workflows"] is True
    assert res["skip_rust_backtracking"] is False
    assert [m["name"] for m in res["python_matrix"]] == ["macos", "ubuntu", "windows"]
    assert [m["name"] for m in res["rust_matrix"]] == ["macos", "ubuntu", "windows"]


def test_detect_changes_swift_only_uses_single_macos_slot_and_ubuntu_python():
    detect = load_script("detect_changes")
    res = detect.classify(["app/Sources/FreefallApp/AppState.swift", "app/Tests/FreefallAppTests/FooTests.swift"])
    assert res["swift"] is True
    assert res["install"] is False
    assert res["has_rust"] is False
    assert res["linux_e2e"] is False
    assert res["msi"] is False
    assert res["schema"] is False
    # Static Python tests inspect app/Sources/*.swift on ubuntu without taking a macOS slot.
    assert [m["name"] for m in res["python_matrix"]] == ["ubuntu"]


def test_detect_changes_protocol_swift_triggers_schema():
    detect = load_script("detect_changes")
    res = detect.classify(["app/Sources/FreefallCore/Protocol.swift"])
    assert res["schema"] is True
    assert res["swift"] is True


def test_detect_changes_src_or_tests_pr_runs_fast_ubuntu_only_without_macos_slots():
    detect = load_script("detect_changes")
    res = detect.classify(["src/freefall/cli.py", "tests/test_http_client_loops.py"])
    assert [m["name"] for m in res["python_matrix"]] == ["ubuntu"]
    assert res["has_rust"] is False
    assert res["swift"] is False
    assert res["install"] is False
    assert res["linux_e2e"] is False
    assert res["msi"] is False
    assert res["schema"] is True


def test_detect_changes_windows_client_skips_macos_and_linux_e2e():
    detect = load_script("detect_changes")
    res = detect.classify(["clients/windows/src/lib.rs"])
    assert [m["name"] for m in res["rust_matrix"]] == ["ubuntu", "windows"]
    assert [m["name"] for m in res["python_matrix"]] == ["ubuntu", "windows"]
    assert res["skip_rust_backtracking"] is True
    assert res["msi"] is True
    assert res["linux_e2e"] is False
    assert res["swift"] is False
    assert res["install"] is False


def test_detect_changes_rust_gate_change_enables_backtracking():
    detect = load_script("detect_changes")
    res = detect.classify(["clients/brain/gate/src/deny.rs"])
    assert [m["name"] for m in res["rust_matrix"]] == ["ubuntu", "windows"]
    assert res["skip_rust_backtracking"] is False


def test_detect_changes_docs_only_skips_all_heavy_jobs():
    detect = load_script("detect_changes")
    res = detect.classify(["README.md", "docs/index.md"])
    assert res["has_python"] is False
    assert res["has_rust"] is False
    assert res["swift"] is False
    assert res["install"] is False
    assert res["linux_e2e"] is False
    assert res["msi"] is False
    assert res["audit"] is False
    assert res["workflows"] is False


def test_detect_changes_ci_workflow_triggers_pr_checks_without_macos_python_or_rust():
    detect = load_script("detect_changes")
    for path in (".github/workflows/ci.yml", "./.github/workflows/ci.yml"):
        res = detect.classify([path])
        assert res["workflows"] is True
        assert res["audit"] is True
        assert res["swift"] is True
        assert res["install"] is True
        assert res["skip_rust_backtracking"] is False
        assert [m["name"] for m in res["python_matrix"]] == ["ubuntu", "windows"]
        assert [m["name"] for m in res["rust_matrix"]] == ["ubuntu", "windows"]


def test_detect_changes_aux_workflow_runs_only_workflows():
    detect = load_script("detect_changes")
    res = detect.classify([".github/workflows/cancel-closed-pr-ci.yml"])
    assert res["workflows"] is True
    assert res["has_python"] is False
    assert res["has_rust"] is False
    assert res["swift"] is False
    assert res["install"] is False


def test_detect_changes_falls_back_to_full_matrix_without_merge_parents(tmp_path):
    detect = load_script("detect_changes")
    assert detect.changed_paths_from_git(tmp_path) is None


def test_run_python_tests_partition_covers_every_file_once():
    runner = load_script("run_python_tests")
    files = runner.discover_test_files(ROOT / "tests")
    assert len(files) >= 100
    shards = runner.partition_files(files, 4)
    assert len(shards) == 4
    flattened = [p for shard in shards for p in shard]
    assert sorted(flattened) == files
    assert len(set(flattened)) == len(files)
