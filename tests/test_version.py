"""One version for a release: every copy matches pyproject.toml, and the Release
workflow refuses a tag that does not. A copy that lags makes a release that
reports the wrong version (stardive --version, the MSI, the Mac updater)."""

from __future__ import annotations

import plistlib
import re
import shutil
import subprocess
import sys
import textwrap
import tomllib
from pathlib import Path

import pytest

import freefall

ROOT = Path(__file__).resolve().parents[1]
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


def test_the_version_is_a_release_version():
    assert re.fullmatch(r"\d+\.\d+\.\d+", VERSION), VERSION


def test_the_package_reports_it():
    assert freefall.__version__ == VERSION


def test_the_client_crates_and_their_lock_entries_carry_it():
    cargo = tomllib.loads((ROOT / "clients" / "Cargo.toml").read_text(encoding="utf-8"))
    assert cargo["workspace"]["package"]["version"] == VERSION
    lock = tomllib.loads((ROOT / "clients" / "Cargo.lock").read_text(encoding="utf-8"))
    ours = {p["name"]: p["version"] for p in lock["package"] if p["name"].startswith("freefall-") and "source" not in p}
    assert ours, "no workspace crates in Cargo.lock"
    assert {name: VERSION for name in ours} == ours


def test_bump_updates_local_packages_in_the_desktop_lock(tmp_path):
    desktop = Path("clients/windows-app/src-tauri")
    for file in (
        "scripts/bump_version.py",
        "pyproject.toml",
        "src/freefall/__init__.py",
        "clients/Cargo.toml",
        "clients/Cargo.lock",
        "clients/windows/packaging/build-msi.ps1",
        "clients/windows/packaging/check-msi.ps1",
        desktop / "Cargo.toml",
        desktop / "Cargo.lock",
        desktop / "tauri.conf.json",
        "windows-ui/Setup.nsi",
    ):
        target = tmp_path / file
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / file, target)

    cmd = [sys.executable, "-I", "scripts/bump_version.py"]
    lock = tmp_path / desktop / "Cargo.lock"
    before = tomllib.loads(lock.read_text(encoding="utf-8"))["package"]
    subprocess.run([*cmd, "1.2.3"], cwd=tmp_path, check=True)
    after = tomllib.loads(lock.read_text(encoding="utf-8"))["package"]
    for old, new in zip(before, after, strict=True):
        assert new == (old if "source" in old else dict(old, version="1.2.3"))
    subprocess.run([*cmd, "--check"], cwd=tmp_path, check=True)
    pin = 'name = "freefall-protocol"\nversion = "1.2.3"'
    text = lock.read_text(encoding="utf-8")
    assert pin in text
    lock.write_text(text.replace(pin, pin.replace("1.2.3", "1.2.2"), 1), encoding="utf-8")
    failed = subprocess.run([*cmd, "--check"], cwd=tmp_path, capture_output=True, text=True)
    assert failed.returncode == 1 and "clients/windows-app/src-tauri/Cargo.lock" in failed.stderr


def test_the_mac_app_carries_it():
    plist = ROOT / "app" / "Resources" / "StarDive-Info.plist"
    if not plist.exists():
        pytest.skip("no Mac app in this tree")
    assert plistlib.loads(plist.read_bytes())["CFBundleShortVersionString"] == VERSION


def test_the_mac_app_shows_it_in_settings():
    swift = ROOT / "app" / "Sources" / "FreefallCore" / "Protocol.swift"
    if not swift.exists():
        pytest.skip("no Mac app in this tree")
    text = swift.read_text(encoding="utf-8")
    assert re.findall(r'public static let version = "([^"]+)"', text) == [VERSION]
    # The hello's client name carries MAJOR.MINOR only.
    major_minor = ".".join(VERSION.split(".")[:2])
    assert re.findall(r'public static let clientName = "StarDive\.app/([^"]+)"', text) == [major_minor]


def test_the_msi_build_defaults_to_it():
    script = (ROOT / "clients" / "windows" / "packaging" / "build-msi.ps1").read_text(encoding="utf-8")
    m = re.search(r'\[string\] \$Version = "([^"]+)"', script)
    assert m and m.group(1) == VERSION


def test_the_msi_check_example_names_it():
    script = (ROOT / "clients" / "windows" / "packaging" / "check-msi.ps1").read_text(encoding="utf-8")
    assert re.findall(r"out/StarDive-(\d+\.\d+\.\d+)-x64\.msi", script) == [VERSION]


def test_the_release_workflow_refuses_a_tag_for_another_version():
    text = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    job = re.search(r"(?ms)^  version:\n(.*?)(?=^  [\w-]+:\n)", text)
    assert job, "no version job in release.yml"
    assert "pyproject.toml" in job.group(1) and "GITHUB_REF_NAME" in job.group(1)
    for build in ("dmg", "appimage", "msi"):
        m = re.search(rf"(?ms)^  {build}:\n(.*?)(?=^  [\w-]+:\n)", text)
        assert m and re.search(r"^    needs: \[?version\]?$", m.group(1), re.M), f"{build} must need version"


@pytest.mark.parametrize(
    ("version", "tag", "mode"),
    [("1.2.3", "v1.2.3", "macos"), ("1.2.4", "v1.2.4", "full"), ("1.2.3", "v1.2.3.1", "hotfix")],
)
def test_macos_release_scope_is_limited_to_the_selected_installer_tag(tmp_path, monkeypatch, version, tag, mode):
    workflow = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    classify = workflow.split("python3 - <<'PY'\n", 1)[1].split("\n          PY", 1)[0]
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nversion = "{version}"\n[tool.stardive.release]\nmacos-only = ["1.2.3"]\n'
    )
    output = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_REF_NAME", tag)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    subprocess.run([sys.executable, "-I", "-c", textwrap.dedent(classify)], cwd=tmp_path, check=True)
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert values["mode"] == mode and values["tag"] == tag
    for job in ("msi", "windows-desktop", "appimage"):
        assert (
            f"  {job}:\n    name: {job}\n    needs: version\n    if: needs.version.outputs.mode == 'full'\n" in workflow
        )
