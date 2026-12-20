#!/usr/bin/env python3
"""Classify changed files for CI path filtering. Stdlib only.

Emits GitHub Actions job switches so PRs only run the platforms and test suites
affected by their diff, while push-to-main and manual runs always run the full
merge gate.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ALL_PYTHON_MATRIX = [
    {"name": "macos", "os": "macos-latest"},
    {"name": "ubuntu", "os": "ubuntu-latest"},
    {"name": "windows", "os": "windows-latest"},
]

ALL_RUST_MATRIX = [
    {"name": "macos", "os": "macos-latest"},
    {"name": "ubuntu", "os": "ubuntu-latest"},
    {"name": "windows", "os": "windows-latest"},
]

GLOBAL_CI_FILES = {
    ".github/workflows/ci.yml",
    "Makefile",
    "pyproject.toml",
    "scripts/ci/detect_changes.py",
}

AUDIT_FILES = {
    "pyproject.toml",
    "scripts/brain-lock.txt",
    "scripts/brain-lock-windows.txt",
    "scripts/ci/requirements-tools.txt",
    "scripts/ci/gate.py",
    "scripts/ci/tools.sh",
    "clients/Cargo.toml",
    "clients/Cargo.lock",
    "clients/deny.toml",
    "Makefile",
    ".github/workflows/ci.yml",
}

MSI_EXACT_FILES = {
    "clients/Cargo.toml",
    "clients/Cargo.lock",
    "pyproject.toml",
    "scripts/brain-lock-windows.txt",
    "scripts/ci/check_msi.py",
    ".github/workflows/ci.yml",
    "scripts/ci/detect_changes.py",
}


def _matches_prefix(path: str, prefixes: tuple[str, ...]) -> bool:
    return any(path == p.rstrip("/") or path.startswith(p) for p in prefixes)


def classify(paths: list[str] | None) -> dict[str, object]:
    """Compute CI job flags and OS matrices from changed repo-relative paths.

    Passing None means "run everything" (used for push to main, workflow_dispatch,
    or when git diff cannot determine the PR base commit).
    """
    if paths is None:
        return {
            "schema": True,
            "python_matrix": ALL_PYTHON_MATRIX,
            "has_python": True,
            "rust_matrix": ALL_RUST_MATRIX,
            "has_rust": True,
            "linux_e2e": True,
            "swift": True,
            "install": True,
            "msi": True,
            "audit": True,
            "workflows": True,
        }

    norm = [p.strip().removeprefix("./") for p in paths if p.strip()]
    if not norm:
        return {
            "schema": False,
            "python_matrix": [],
            "has_python": False,
            "rust_matrix": [],
            "has_rust": False,
            "linux_e2e": False,
            "swift": False,
            "install": False,
            "msi": False,
            "audit": False,
            "workflows": False,
        }

    global_hit = any(p in GLOBAL_CI_FILES or _matches_prefix(p, ("protocol/",)) for p in norm)
    src_hit = any(_matches_prefix(p, ("src/",)) for p in norm)
    tests_hit = any(_matches_prefix(p, ("tests/",)) for p in norm)
    scripts_hit = any(_matches_prefix(p, ("scripts/",)) for p in norm)
    app_hit = any(_matches_prefix(p, ("app/",)) for p in norm)
    app_sources_hit = any(_matches_prefix(p, ("app/Sources/",)) for p in norm)
    clients_hit = any(_matches_prefix(p, ("clients/",)) for p in norm)
    clients_windows_hit = any(_matches_prefix(p, ("clients/windows/",)) for p in norm)
    clients_linux_hit = any(_matches_prefix(p, ("clients/linux/",)) for p in norm)
    clients_shared_hit = any(
        _matches_prefix(p, ("clients/",)) and not _matches_prefix(p, ("clients/windows/", "clients/linux/"))
        for p in norm
    )

    schema = (
        global_hit
        or src_hit
        or "tests/test_protocol_spec.py" in norm
        or "app/Sources/FreefallCore/Protocol.swift" in norm
    )

    # Python static tests inspect app/Sources/*.swift and clients/* fixtures/scripts,
    # so python-ubuntu covers those cross-directory assertions without consuming a macOS slot.
    python_macos = global_hit or src_hit or tests_hit or scripts_hit
    python_ubuntu = python_macos or app_sources_hit or clients_hit
    python_windows = python_macos or clients_windows_hit

    python_matrix = [
        entry
        for entry, enabled in (
            (ALL_PYTHON_MATRIX[0], python_macos),
            (ALL_PYTHON_MATRIX[1], python_ubuntu),
            (ALL_PYTHON_MATRIX[2], python_windows),
        )
        if enabled
    ]

    # Rust client tests launch the Python brain (src/) for end-to-end tests.
    rust_ubuntu = global_hit or src_hit or clients_hit
    rust_macos = global_hit or src_hit or clients_shared_hit
    rust_windows = global_hit or src_hit or clients_shared_hit or clients_windows_hit

    rust_matrix = [
        entry
        for entry, enabled in (
            (ALL_RUST_MATRIX[0], rust_macos),
            (ALL_RUST_MATRIX[1], rust_ubuntu),
            (ALL_RUST_MATRIX[2], rust_windows),
        )
        if enabled
    ]

    linux_e2e = global_hit or src_hit or clients_shared_hit or clients_linux_hit
    swift = global_hit or app_hit
    install = global_hit or app_hit or src_hit or "scripts/install.sh" in norm
    msi = (
        global_hit
        or src_hit
        or any(p in MSI_EXACT_FILES for p in norm)
        or any(
            _matches_prefix(
                p,
                (
                    "clients/windows/",
                    "clients/core/",
                    "clients/protocol/",
                    "clients/brain/",
                ),
            )
            for p in norm
        )
    )
    audit = any(p in AUDIT_FILES for p in norm)
    workflows = any(_matches_prefix(p, (".github/", "scripts/ci/")) or p == "Makefile" for p in norm)

    return {
        "schema": schema,
        "python_matrix": python_matrix,
        "has_python": bool(python_matrix),
        "rust_matrix": rust_matrix,
        "has_rust": bool(rust_matrix),
        "linux_e2e": linux_e2e,
        "swift": swift,
        "install": install,
        "msi": msi,
        "audit": audit,
        "workflows": workflows,
    }


def changed_paths_from_git(cwd: Path) -> list[str] | None:
    """Return paths changed in the PR merge commit (HEAD^1..HEAD), or None on fallback."""
    # Require a 2-parent merge commit (refs/pull/N/merge) so a multi-commit PR
    # checked out as a single branch tip never silently diffs only its last commit.
    for rev in ("HEAD^1", "HEAD^2"):
        verify = subprocess.run(
            ["git", "rev-parse", "--verify", rev],
            cwd=cwd,
            capture_output=True,
            text=True,
        )
        if verify.returncode != 0:
            return None
    diff = subprocess.run(
        ["git", "diff", "--name-only", "HEAD^1", "HEAD"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return [line for line in diff.stdout.splitlines() if line.strip()]


def format_github_outputs(result: dict[str, object]) -> list[str]:
    lines = []
    for key, value in result.items():
        if isinstance(value, bool):
            encoded = "true" if value else "false"
        else:
            encoded = json.dumps(value, separators=(",", ":"))
        lines.append(f"{key}={encoded}")
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--event", default=os.environ.get("GITHUB_EVENT_NAME", ""))
    ap.add_argument("--github-output", type=Path, default=None)
    args = ap.parse_args(argv)

    root = Path(__file__).resolve().parent.parent.parent
    paths = changed_paths_from_git(root) if args.event == "pull_request" else None
    result = classify(paths)
    output_lines = format_github_outputs(result)

    if paths is None:
        print(f"detect_changes: event={args.event or 'manual'} -> full matrix")
    else:
        print(f"detect_changes: {len(paths)} changed file(s)")
    for line in output_lines:
        print(f"  {line}")

    out_path = args.github_output
    if out_path is None and os.environ.get("GITHUB_OUTPUT"):
        out_path = Path(os.environ["GITHUB_OUTPUT"])
    if out_path is not None:
        with out_path.open("a", encoding="utf-8") as fh:
            for line in output_lines:
                fh.write(line + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
