"""Packaging tests for open-source vs official StarDive edition stamping."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
BUNDLE = ROOT / "app" / "scripts" / "bundle.sh"
BUILD_DMG = ROOT / "scripts" / "build_dmg.sh"
BUILD_SIGNED_DMG = ROOT / "scripts" / "build_signed_dmg.sh"
CHECK_DMG = ROOT / "scripts" / "check_dmg.sh"
RELEASE_WF = ROOT / ".github" / "workflows" / "release.yml"


def test_bundle_rejects_invalid_edition_before_building(tmp_path):
    if not shutil.which("sh"):
        pytest.skip("needs sh")
    done = subprocess.run(
        ["sh", str(BUNDLE)],
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "STARDIVE_EDITION": "bogus"},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 2
    assert "STARDIVE_EDITION must be opensource or official" in done.stderr


def test_source_bundle_defaults_to_opensource_and_release_dmg_defaults_to_official():
    bundle = BUNDLE.read_text(encoding="utf-8")
    assert 'EDITION="${STARDIVE_EDITION:-opensource}"' in bundle
    assert "plutil -replace StarDiveEdition -string official" in bundle

    dmg = BUILD_DMG.read_text(encoding="utf-8")
    assert 'EDITION="${STARDIVE_EDITION:-official}"' in dmg
    assert (
        'STARDIVE_EDITION="$EDITION" FREEFALL_CONFIG=release FREEFALL_SIGNING=adhoc FREEFALL_LOCAL_SIGN=0 "$ROOT/app/scripts/bundle.sh"'
        in dmg
    )

    signed_dmg = BUILD_SIGNED_DMG.read_text(encoding="utf-8")
    assert 'export STARDIVE_EDITION="${STARDIVE_EDITION:-official}"' in signed_dmg
    assert '--expected-edition "$STARDIVE_EDITION"' in signed_dmg

    check_dmg = CHECK_DMG.read_text(encoding="utf-8")
    assert "--expected-edition" in check_dmg
    assert "plutil -extract StarDiveEdition raw" in check_dmg

    wf = RELEASE_WF.read_text(encoding="utf-8")
    assert "STARDIVE_EDITION: official" in wf
    assert "--expected-edition official" in wf


def test_make_targets_keep_source_opensource_and_stamp_signed_official():
    if not shutil.which("make"):
        pytest.skip("needs make")
    app_dry = subprocess.run(["make", "-n", "app"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    assert "STARDIVE_EDITION" not in app_dry
    signed_dry = subprocess.run(
        ["make", "-n", "app-signed"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    assert "STARDIVE_EDITION=${STARDIVE_EDITION:-official}" in signed_dry
