"""Packaging tests verifying unified StarDive builds (no official vs open-source split)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
BUNDLE = ROOT / "app" / "scripts" / "bundle.sh"
BUILD_DMG = ROOT / "scripts" / "build_dmg.sh"
BUILD_SIGNED_DMG = ROOT / "scripts" / "build_signed_dmg.sh"
RELEASE_WF = ROOT / ".github" / "workflows" / "release.yml"


def test_packaging_scripts_build_unified_app_without_edition_or_raixis_only_locks():
    bundle = BUNDLE.read_text(encoding="utf-8")
    assert "STARDIVE_OFFICIAL_RAIXIS_ONLY" not in bundle
    assert "SEEDDIVE_OFFICIAL_RAIXIS_ONLY" not in bundle
    assert "plutil -replace StarDiveEdition -string official" not in bundle

    dmg = BUILD_DMG.read_text(encoding="utf-8")
    assert "STARDIVE_EDITION" not in dmg
    assert "--expected-edition" not in dmg
    assert 'FREEFALL_CONFIG=release FREEFALL_SIGNING=adhoc FREEFALL_LOCAL_SIGN=0 "$ROOT/app/scripts/bundle.sh"' in dmg

    signed_dmg = BUILD_SIGNED_DMG.read_text(encoding="utf-8")
    assert "STARDIVE_OFFICIAL_RAIXIS_ONLY" not in signed_dmg
    assert "SEEDDIVE_OFFICIAL_RAIXIS_ONLY" not in signed_dmg
    assert "STARDIVE_EDITION" not in signed_dmg
    assert "--expected-edition" not in signed_dmg

    wf = RELEASE_WF.read_text(encoding="utf-8")
    assert "STARDIVE_EDITION: official" not in wf
    assert "--expected-edition official" not in wf


def test_make_targets_build_unified_app_for_both_local_and_signed():
    if not shutil.which("make"):
        pytest.skip("needs make")
    app_dry = subprocess.run(["make", "-n", "app"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    assert "STARDIVE_EDITION" not in app_dry
    assert "STARDIVE_OFFICIAL_RAIXIS_ONLY" not in app_dry

    signed_dry = subprocess.run(
        ["make", "-n", "app-signed"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    assert "STARDIVE_EDITION" not in signed_dry
    assert "STARDIVE_OFFICIAL_RAIXIS_ONLY" not in signed_dry
    assert "FREEFALL_SIGN_ID=" in signed_dry
