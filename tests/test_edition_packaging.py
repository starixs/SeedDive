"""The release pipeline stamps its policy on the staged client and service."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def test_release_paths_always_select_official_even_when_unsigned():
    workflow = read(".github/workflows/release.yml")
    assert "  STARDIVE_EDITION: official" in workflow.split("\njobs:", 1)[0]
    checks = [line for line in workflow.splitlines() if line.strip().startswith("scripts/check_dmg.sh")]
    assert checks and all("--expected-edition official" in line for line in checks)
    signed = read("scripts/build_signed_dmg.sh")
    assert "export STARDIVE_EDITION=official" in signed
    assert "--expected-edition official" in signed
    bundle = read("app/scripts/bundle.sh")
    assert 'EDITION="${STARDIVE_EDITION:-opensource}"' in bundle
    assert bundle.index('StarDiveEdition -string "$EDITION"') < bundle.index("sign --force --options runtime")
    for path in (
        "scripts/dmg_brain.py",
        "clients/linux/packaging/build-appimage.sh",
        "clients/windows/packaging/build-msi.ps1",
        "clients/windows-app/build.ps1",
    ):
        assert "stage_edition.py" in read(path), path


@pytest.mark.skipif(not shutil.which("make"), reason="needs make")
def test_local_and_official_app_targets_are_distinct():
    def dry_run(target):
        return subprocess.run(["make", "-n", target], cwd=ROOT, capture_output=True, text=True, check=True).stdout

    for target in ("app", "app-adhoc", "app-debug", "dmg"):
        assert "STARDIVE_EDITION=official" not in dry_run(target)
    assert "STARDIVE_EDITION=official" in dry_run("app-signed")


def test_invalid_edition_fails_before_building():
    if sys.platform == "win32":
        pytest.skip("macOS shell script")
    result = subprocess.run(
        ["sh", "app/scripts/bundle.sh"],
        cwd=ROOT,
        env={"STARDIVE_EDITION": "offical", "PATH": os.defpath},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2 and "STARDIVE_EDITION" in result.stderr


@pytest.mark.parametrize("official", [False, True])
def test_staged_edition_survives_environment_and_hotfix(tmp_path, official):
    # Exercise the actual staging helper and bootstrapper with isolated package copies.
    site = tmp_path / "site-packages"
    source = ROOT / "src" / "freefall"
    package = site / "freefall"
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
    shutil.copytree(source, package, ignore=ignore)
    boot = tmp_path / "boot.py"
    shutil.copyfile(ROOT / "scripts" / "brain_boot.py", boot)
    env = os.environ.copy()
    env.pop("STARDIVE_EDITION", None)
    if official:
        env["STARDIVE_EDITION"] = "official"

    def run(script: Path, *args: str) -> str:
        launcher = (
            "import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); "
            "sys.argv.pop(0); runpy.run_path(sys.argv[0], run_name='__main__')"
        )
        return subprocess.run(
            [sys.executable, "-I", "-B", "-c", launcher, str(site), str(script), *args],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    run(ROOT / "scripts" / "stage_edition.py", str(package))
    assert (package / "build-edition.txt").read_text(encoding="ascii").strip() == (
        "official" if official else "opensource"
    )
    env["STARDIVE_EDITION"] = "opensource"
    # Verify the service's actual launch policy as well as its version label.
    # No credentials, sockets or model calls are needed for config resolution.
    env = {k: v for k, v in env.items() if not k.startswith("FREEFALL_") and not k.endswith("_API_KEY")}
    env["FREEFALL_EXIT_WITH_APP"] = "1"
    config = tmp_path / "empty.toml"
    config.write_text("", encoding="utf-8")
    probe = tmp_path / "probe.py"
    probe.write_text(
        """import os
from pathlib import Path
from freefall import cli
from freefall.config import ConfigError
from freefall.raixis_auth import is_official_build

for spec in ("ollama:vision", "openai:fixture"):
    args = cli.build_parser().parse_args([
        "serve", "--config", str(Path(__file__).with_name("empty.toml")), "--app-provider", spec
    ])
    try:
        cfg = cli._command_config(args)
    except ConfigError as exc:
        assert is_official_build() and cli.raixis_auth.RAIXIS_ONLY_ERROR in str(exc), exc
    else:
        assert not is_official_build() and cfg.provider == spec
print(is_official_build(), os.getenv("STARDIVE_PATCH_VERSION", "bundled"))
""",
        encoding="utf-8",
    )
    patches = tmp_path / "patches"
    assert run(boot, "--patch-root", str(patches), str(probe)) == f"{official} bundled"

    # Pure-Python updates carry no marker. The installed edition must still win.
    shutil.copytree(source, patches / "versions/1.0.0.1/freefall", ignore=ignore)
    manifest = {"freefall": {"version": "1.0.0"}, "deps_sha256": "1" * 64}
    (tmp_path / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    active = {
        "schema": 1,
        "base_version": "1.0.0",
        "patch_version": "1.0.0.1",
        "deps_sha256": manifest["deps_sha256"],
        "path": "versions/1.0.0.1",
    }
    (patches / "active.json").write_text(json.dumps(active), encoding="utf-8")
    assert run(boot, "--patch-root", str(patches), str(probe)) == f"{official} 1.0.0.1"
