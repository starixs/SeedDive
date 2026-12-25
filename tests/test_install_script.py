"""The one-line installer (install.sh served by the website).

Runs the real script against a fake release folder (file:// URL) with a good
hash, a bad hash and a missing entry. A bad or missing hash must fail and
install nothing. No network, no sudo, nothing outside tmp_path."""

import hashlib
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
# Dev tree: the website source; exported tree: the website itself.
CANDIDATES = [ROOT / "scripts" / "public" / "site" / "install.sh", ROOT / "docs" / "install.sh"]
SCRIPT = next((p for p in CANDIDATES if p.exists()), None)
if SCRIPT is None:
    pytest.skip("install.sh not present", allow_module_level=True)

IS_MAC = sys.platform == "darwin" and shutil.which("hdiutil") is not None
DMG = "StarDive-macOS.dmg"
APPIMAGE = "StarDive-linux-x86_64.AppImage"


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_sums(release: Path, entries: dict[str, str]) -> None:
    (release / "SHA256SUMS").write_text("".join(f"{h}  {n}\n" for n, h in entries.items()), encoding="utf-8")


def run(tmp_path: Path, release: Path, dest: Path, **extra: str) -> subprocess.CompletedProcess:
    tmpdir = tmp_path / "t"
    tmpdir.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
        "HOME": str(tmp_path / "home"),
        "TMPDIR": str(tmpdir),
        "FREEFALL_RELEASE_URL": release.as_uri(),
        "FREEFALL_INSTALL_DIR": str(dest),
        "FREEFALL_NO_OPEN": "1",
        **extra,
    }
    return subprocess.run(["sh", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=120)


def leftovers(tmp_path: Path) -> list[Path]:
    return list((tmp_path / "t").iterdir())


def mounted(tmp_path: Path) -> bool:
    """Is anything still mounted under the script's temp folder? (Checks mount
    points, not `hdiutil info`: macOS may attach a new DMG on its own to scan it.)"""
    table = subprocess.run(["mount"], capture_output=True, text=True).stdout
    t = tmp_path / "t"
    return str(t) in table or str(t.resolve()) in table


@pytest.fixture
def mac_release(tmp_path):
    """A release folder with a real DMG holding a tiny StarDive.app."""
    if not IS_MAC:
        pytest.skip("needs macOS hdiutil")
    src = tmp_path / "dmgroot"
    app = src / "StarDive.app" / "Contents"
    (app / "MacOS").mkdir(parents=True)
    (app / "Info.plist").write_bytes(
        plistlib.dumps(
            {"CFBundleIdentifier": "com.starixs.StarDive", "CFBundleExecutable": "StarDive", "CFBundleVersion": "9.9"}
        )
    )
    exe = app / "MacOS" / "StarDive"
    exe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    exe.chmod(0o755)
    release = tmp_path / "release"
    release.mkdir()
    subprocess.run(
        [
            "hdiutil",
            "create",
            "-quiet",
            "-srcfolder",
            str(src),
            "-volname",
            "StarDive",
            "-format",
            "UDZO",
            "-ov",
            str(release / DMG),
        ],
        check=True,
        timeout=120,
    )
    yield release
    detach_images_under(tmp_path)


def detach_images_under(root: Path) -> None:
    """macOS sometimes attaches a freshly made DMG by itself (no mount point)
    to scan it. Detach any image of ours so the test leaves nothing behind."""
    out = subprocess.run(["hdiutil", "info", "-plist"], capture_output=True, timeout=30).stdout
    try:
        images = plistlib.loads(out).get("images", [])
    except Exception:
        return
    prefixes = (str(root), str(root.resolve()))
    for image in images:
        if str(image.get("image-path", "")).startswith(prefixes):
            devs = [e["dev-entry"] for e in image.get("system-entities", []) if "dev-entry" in e]
            if devs:
                subprocess.run(
                    ["hdiutil", "detach", "-force", "-quiet", min(devs, key=len)], capture_output=True, timeout=30
                )


@pytest.fixture
def linux_release(tmp_path):
    release = tmp_path / "release"
    release.mkdir()
    (release / APPIMAGE).write_bytes(b"\x7fELF fake appimage\n")
    return release


def test_shellcheck_clean():
    sc = shutil.which("shellcheck")
    if not sc:
        pytest.skip("shellcheck not installed")
    r = subprocess.run([sc, "-s", "sh", str(SCRIPT)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


def test_script_runs_only_from_its_last_line():
    """A download cut short must run nothing: all work happens in main, called last."""
    lines = [ln for ln in SCRIPT.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.startswith("#")]
    assert lines[-1] == 'main "$@"'
    assert not [ln for ln in lines if "sudo" in ln.split("#")[0]]


def test_good_hash_installs_the_app(tmp_path, mac_release):
    write_sums(mac_release, {DMG: sha256(mac_release / DMG)})
    dest = tmp_path / "Apps"
    r = run(tmp_path, mac_release, dest)
    assert r.returncode == 0, r.stdout + r.stderr
    plist = dest / "StarDive.app" / "Contents" / "Info.plist"
    assert plistlib.loads(plist.read_bytes())["CFBundleVersion"] == "9.9"
    assert os.access(dest / "StarDive.app" / "Contents" / "MacOS" / "StarDive", os.X_OK)
    assert "Checksum OK" in r.stdout
    assert not list(dest.glob(".StarDive.install.*"))
    assert not mounted(tmp_path) and not leftovers(tmp_path)


def test_good_hash_replaces_an_older_install(tmp_path, mac_release):
    write_sums(mac_release, {DMG: sha256(mac_release / DMG).upper()})  # case of the hex does not matter
    dest = tmp_path / "Apps"
    (dest / "StarDive.app" / "old").mkdir(parents=True)
    upstream = dest / "Freefall.app" / "existing"
    upstream.mkdir(parents=True)
    r = run(tmp_path, mac_release, dest)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (dest / "StarDive.app" / "old").exists()
    assert upstream.is_dir()
    assert (dest / "StarDive.app" / "Contents" / "Info.plist").exists()


@pytest.mark.parametrize("sums", ["bad", "missing", "malformed"])
def test_bad_or_missing_hash_installs_nothing(tmp_path, mac_release, sums):
    good = sha256(mac_release / DMG)
    if sums == "bad":
        write_sums(mac_release, {DMG: good[:-1] + ("0" if good[-1] != "0" else "1")})
    elif sums == "missing":
        write_sums(mac_release, {"StarDive-other.dmg": good})
    else:
        write_sums(mac_release, {DMG: good[:40]})
    dest = tmp_path / "Apps"
    r = run(tmp_path, mac_release, dest)
    assert r.returncode != 0
    assert "nothing was installed" in r.stderr
    assert not dest.exists() or not any(dest.iterdir())
    assert not mounted(tmp_path) and not leftovers(tmp_path)


def test_bad_hash_keeps_the_existing_install(tmp_path, mac_release):
    write_sums(mac_release, {DMG: "0" * 64})
    dest = tmp_path / "Apps"
    keep = dest / "StarDive.app" / "keep"
    keep.mkdir(parents=True)
    r = run(tmp_path, mac_release, dest)
    assert r.returncode != 0 and "checksum mismatch" in r.stderr
    assert keep.exists() and sorted(p.name for p in dest.iterdir()) == ["StarDive.app"]


def test_missing_release_fails(tmp_path):
    release = tmp_path / "empty"
    release.mkdir()
    dest = tmp_path / "Apps"
    r = run(tmp_path, release, dest, FREEFALL_OS="Linux", FREEFALL_ARCH="x86_64")
    assert r.returncode != 0 and "could not download" in r.stderr
    assert not dest.exists()


def test_linux_good_hash_installs_the_appimage(tmp_path, linux_release):
    write_sums(linux_release, {APPIMAGE: sha256(linux_release / APPIMAGE)})
    dest = tmp_path / "bin"
    r = run(tmp_path, linux_release, dest, FREEFALL_OS="Linux", FREEFALL_ARCH="x86_64")
    assert r.returncode == 0, r.stdout + r.stderr
    installed = dest / "stardive"
    assert installed.read_bytes() == (linux_release / APPIMAGE).read_bytes()
    assert os.access(installed, os.X_OK)
    assert not leftovers(tmp_path)


def test_linux_bad_hash_installs_nothing(tmp_path, linux_release):
    write_sums(linux_release, {APPIMAGE: "f" * 64})
    dest = tmp_path / "bin"
    r = run(tmp_path, linux_release, dest, FREEFALL_OS="Linux", FREEFALL_ARCH="x86_64")
    assert r.returncode != 0 and "checksum mismatch" in r.stderr
    assert not (dest / "stardive").exists() and not leftovers(tmp_path)


def test_linux_other_arch_is_refused(tmp_path, linux_release):
    r = run(tmp_path, linux_release, tmp_path / "bin", FREEFALL_OS="Linux", FREEFALL_ARCH="aarch64")
    assert r.returncode != 0 and "x86_64" in r.stderr


def test_macos_older_than_14_is_refused(tmp_path, linux_release):
    r = run(
        tmp_path,
        linux_release,
        tmp_path / "Apps",
        FREEFALL_OS="Darwin",
        FREEFALL_ARCH="arm64",
        FREEFALL_MACOS_VERSION="10.15.4",
    )
    assert r.returncode != 0
    assert "macOS 14" in r.stderr and "10.15.4" in r.stderr and "January 2027" in r.stderr
    assert not (tmp_path / "Apps").exists()


def test_macos_intel_is_refused_with_adaptation_plan(tmp_path, linux_release):
    r = run(
        tmp_path,
        linux_release,
        tmp_path / "Apps",
        FREEFALL_OS="Darwin",
        FREEFALL_ARCH="x86_64",
        FREEFALL_MACOS_VERSION="14.5",
    )
    assert r.returncode != 0
    assert "Apple silicon" in r.stderr and "x86_64" in r.stderr and "January 2027" in r.stderr
    assert not (tmp_path / "Apps").exists()


def test_windows_distinguishes_the_desktop_download_from_the_msi(tmp_path, linux_release):
    r = run(tmp_path, linux_release, tmp_path / "x", FREEFALL_OS="MINGW64_NT-10.0")
    assert r.returncode == 0
    assert "https://www.starixs.com/downloads/stardive/en" in r.stdout
    assert "EXE" in r.stdout and "command-line" in r.stdout
    assert linux_release.as_uri() + "/StarDive-windows-x64.msi" in r.stdout
    assert not (tmp_path / "x").exists()


def test_unrendered_template_refuses_to_guess_a_repo(tmp_path):
    if "{{REPO_SLUG}}" not in SCRIPT.read_text(encoding="utf-8"):
        pytest.skip("rendered copy")
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "FREEFALL_OS": "Linux"}
    r = subprocess.run(["sh", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode != 0 and "unrendered template" in r.stderr


def test_china_mirror_mode_selection_without_network(tmp_path):
    # Invalid FREEFALL_MIRROR fails before touching the network.
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "FREEFALL_OS": "MINGW64_NT-10.0",
        "FREEFALL_MIRROR": "bogus",
    }
    bad = subprocess.run(["sh", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=30)
    assert bad.returncode != 0 and "FREEFALL_MIRROR must be" in bad.stderr

    # Default auto / cn mode points Windows users to the China OSS direct mirror.
    for mode in ("auto", "cn"):
        ok = subprocess.run(
            ["sh", str(SCRIPT)],
            env={**env, "FREEFALL_MIRROR": mode},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert ok.returncode == 0
        assert "https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/StarDive-windows-x64.msi" in ok.stdout

    # Explicit github mode points to GitHub Releases.
    gh = subprocess.run(
        ["sh", str(SCRIPT)],
        env={**env, "FREEFALL_MIRROR": "github"},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert gh.returncode == 0
    assert "https://github.com/starixs/StarDive/releases/latest/download/StarDive-windows-x64.msi" in gh.stdout
