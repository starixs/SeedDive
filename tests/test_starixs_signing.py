"""Offline verification for Starixs Apple Developer ID signing and notarization."""

from __future__ import annotations

import importlib.util
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_dmg_brain():
    spec = importlib.util.spec_from_file_location("dmg_brain_starixs", ROOT / "scripts" / "dmg_brain.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def test_plan_accepts_raixis_and_freefall_env_aliases():
    dmg_brain = _load_dmg_brain()

    # raixis-desktop style env vars (APPLE_KEYCHAIN_PROFILE + MACOS_SIGN_ID)
    pl = dmg_brain.plan(
        {
            "MACOS_SIGN_ID": dmg_brain.STARIXS_SIGN_ID,
            "APPLE_KEYCHAIN_PROFILE": "raixis-notary",
        }
    )
    assert pl["mode"] == "notarize"
    assert pl["identity"] == dmg_brain.STARIXS_SIGN_ID
    assert pl["notary"] == ["--keychain-profile", "raixis-notary"]

    # raixis-desktop API key aliases
    pl_api = dmg_brain.plan(
        {
            "FREEFALL_SIGN_ID": dmg_brain.STARIXS_SIGN_ID,
            "APPLE_API_KEY": "/tmp/AuthKey_TEST.p8",
            "APPLE_API_KEY_ID": "KEYID12345",
            "APPLE_API_ISSUER": "00000000-0000-0000-0000-000000000000",
        }
    )
    assert pl_api["mode"] == "notarize"
    assert pl_api["notary"] == [
        "--key",
        "/tmp/AuthKey_TEST.p8",
        "--key-id",
        "KEYID12345",
        "--issuer",
        "00000000-0000-0000-0000-000000000000",
    ]

    # Partial API key refuses rather than silently skipping notarization
    pl_partial = dmg_brain.plan(
        {
            "FREEFALL_SIGN_ID": dmg_brain.STARIXS_SIGN_ID,
            "APPLE_API_KEY": "/tmp/AuthKey_TEST.p8",
        }
    )
    assert pl_partial["mode"] == "error"


def test_preflight_checks_team_identity_and_notary(monkeypatch, tmp_path):
    dmg_brain = _load_dmg_brain()
    p8 = tmp_path / "AuthKey_TEST.p8"
    p8.write_text("-----BEGIN PRIVATE KEY-----\nTEST\n-----END PRIVATE KEY-----\n", encoding="utf-8")

    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:2] == ["security", "find-identity"]:
            return SimpleNamespace(
                returncode=0,
                stdout=f'  1) ABCDEF0123456789ABCDEF0123456789ABCDEF01 "{dmg_brain.STARIXS_SIGN_ID}"\n',
                stderr="",
            )
        if cmd[:3] == ["xcrun", "notarytool", "history"]:
            return SimpleNamespace(returncode=0, stdout="Successfully received submission history.\n", stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    res = dmg_brain.preflight(
        {
            "FREEFALL_SIGN_ID": dmg_brain.STARIXS_SIGN_ID,
            "FREEFALL_NOTARY_KEY": str(p8),
            "FREEFALL_NOTARY_KEY_ID": "KEYID12345",
            "FREEFALL_NOTARY_ISSUER": "issuer-uuid",
        },
        expected_team="2AR7MGAGB6",
        require_notary=True,
    )
    assert res["ok"] is True
    assert res["notary_checked"] is True
    assert any(c[:3] == ["xcrun", "notarytool", "history"] for c in calls)

    # Wrong team ID is refused before invoking security
    with pytest.raises(SystemExit, match="does not match expected team"):
        dmg_brain.preflight(
            {
                "FREEFALL_SIGN_ID": "Developer ID Application: Other Corp (ZZZZZ99999)",
                "FREEFALL_NOTARY_PROFILE": "raixis-notary",
            },
            expected_team="2AR7MGAGB6",
        )


def test_make_targets_and_signed_scripts_pin_starixs_team():
    if not shutil.which("make"):
        pytest.skip("needs make")
    app_signed = subprocess.run(
        ["make", "-n", "app-signed"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    assert "Developer ID Application: beijing starixs technology co ltd (2AR7MGAGB6)" in app_signed
    assert "scripts/install.sh" in app_signed

    dmg_signed = subprocess.run(
        ["make", "-n", "dmg-signed"], cwd=ROOT, capture_output=True, text=True, check=True
    ).stdout
    assert "scripts/build_signed_dmg.sh" in dmg_signed

    signed_script = (ROOT / "scripts" / "build_signed_dmg.sh").read_text(encoding="utf-8")
    assert "2AR7MGAGB6" in signed_script
    assert "raixis-notary" in signed_script
    assert "preflight --expected-team" in signed_script
    assert "--require-signed --expected-team" in signed_script

    check_dmg = (ROOT / "scripts" / "check_dmg.sh").read_text(encoding="utf-8")
    assert "--require-signed" in check_dmg
    assert "TeamIdentifier=" in check_dmg
    assert "xcrun stapler validate" in check_dmg


def test_release_workflow_supports_raixis_secret_aliases_and_pem_or_base64():
    wf = (ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    for token in (
        "secrets.MACOS_CERT_P12 || secrets.CSC_LINK",
        "secrets.MACOS_CERT_PASSWORD || secrets.CSC_KEY_PASSWORD",
        "secrets.NOTARY_KEY || secrets.APPLE_API_KEY",
        "secrets.NOTARY_KEY_ID || secrets.APPLE_API_KEY_ID",
        "secrets.NOTARY_ISSUER || secrets.APPLE_API_ISSUER",
        'grep -q "BEGIN PRIVATE KEY"',
        "scripts/check_dmg.sh --require-signed",
    ):
        assert token in wf, token


def test_dmg_brain_cn_mirrors_and_make_targets():
    dmg_brain = _load_dmg_brain()
    assert dmg_brain.runtime_urls({}) == [dmg_brain.RUNTIME_URL]
    assert dmg_brain.runtime_urls({"FREEFALL_CN_MIRROR": "1"}) == [dmg_brain.CN_RUNTIME_URL, dmg_brain.RUNTIME_URL]
    assert dmg_brain.runtime_urls({"FREEFALL_RUNTIME_URL": "https://mirror.example.com/py.tar.gz"}) == [
        "https://mirror.example.com/py.tar.gz",
        dmg_brain.RUNTIME_URL,
    ]
    assert dmg_brain.pypi_index_urls({}) == [dmg_brain.INDEX_URL]
    assert dmg_brain.pypi_index_urls({"FREEFALL_CN_MIRROR": "1"}) == [dmg_brain.CN_INDEX_URL, dmg_brain.INDEX_URL]
    assert dmg_brain.pypi_index_urls({"FREEFALL_PYPI_INDEX": "https://pypi.tuna.tsinghua.edu.cn/simple"}) == [
        "https://pypi.tuna.tsinghua.edu.cn/simple",
        dmg_brain.INDEX_URL,
    ]
    assert dmg_brain.speech_model_hosts({}) is None
    assert dmg_brain.speech_model_hosts({"FREEFALL_CN_MIRROR": "1"}) == dmg_brain.CN_HF_HOSTS

    if not shutil.which("make"):
        pytest.skip("needs make")
    for target, expected in (
        ("dmg-cn", "FREEFALL_CN_MIRROR=1 scripts/build_dmg.sh"),
        ("dmg-signed-cn", "FREEFALL_CN_MIRROR=1 scripts/build_signed_dmg.sh"),
        ("publish-oss", "scripts/publish_oss.sh"),
        ("app-cn", "FREEFALL_CN_MIRROR=1 FREEFALL_SIGNING=stable scripts/install.sh"),
    ):
        out = subprocess.run(["make", "-n", target], cwd=ROOT, capture_output=True, text=True, check=True).stdout
        assert expected in out, (target, out)
