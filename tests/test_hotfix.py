"""Offline regression tests for Ed25519-signed brain hot-updates, boot.py isolation,
OSS hotfix publishing, Windows model mirror failover, and packaging parity guards.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import importlib.util
import io
import json
import os
import subprocess
import sys
import tarfile
import threading
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from freefall import hotfix, update

ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _make_keypair(tmp_path: Path) -> tuple[Path, Path]:
    priv = Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    pub_raw = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    key_path = tmp_path / "release.pk8.pem"
    key_path.write_bytes(priv_pem)
    if os.name != "nt":
        key_path.chmod(0o600)
    keys_file = tmp_path / "update_keys.json"
    keys_file.write_text(
        json.dumps({"schema": 1, "keys": [{"id": "test", "ed25519": base64.b64encode(pub_raw).decode("ascii")}]}),
        encoding="utf-8",
    )
    return key_path, keys_file


class _StaticMirror:
    def __init__(self, files: dict[str, bytes]):
        self.files = dict(files)
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    def __enter__(self) -> _StaticMirror:
        store = self.files

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):  # noqa: ARG002
                pass

            def do_GET(self):
                key = self.path.lstrip("/")
                data = store.get(key)
                if data is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                rng = self.headers.get("Range")
                if rng and rng.startswith("bytes="):
                    spec = rng[6:]
                    start_s, _, end_s = spec.partition("-")
                    start = int(start_s)
                    end = int(end_s) if end_s else len(data) - 1
                    chunk = data[start : end + 1]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{start + len(chunk) - 1}/{len(data)}")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.end_headers()
                    self.wfile.write(chunk)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_PUT(self):
                key = self.path.lstrip("/")
                length = int(self.headers.get("Content-Length") or "0")
                body = self.rfile.read(length)
                acl = self.headers.get("x-oss-object-acl", "")
                if acl == "public-read":
                    store[key] = body
                else:
                    store[f"__private__/{key}"] = body
                self.send_response(200)
                self.end_headers()

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        assert self._server is not None
        self._server.shutdown()
        self._server.server_close()


def test_parse_version4_and_eligibility():
    assert hotfix.parse_version4("0.0.12") == (0, 0, 12, 0)
    assert hotfix.parse_version4("0.0.12.1") == (0, 0, 12, 1)
    assert hotfix.parse_version4("0.0.12.10") > hotfix.parse_version4("0.0.12.2")
    assert hotfix.parse_version4("0.0.13") > hotfix.parse_version4("0.0.12.99")
    for bad in ("", "v0.0.12", "01.0.0", "0.0.12.01", "1.2", "1.2.3.4.5", "0.0.12-beta"):
        with pytest.raises(update.UpdateError):
            hotfix.parse_version4(bad)

    sha = "a" * 64
    manifest = hotfix.HotfixManifest(
        version="0.0.12.1",
        tag="v0.0.12.1",
        published="2026-12-22T00:00:00Z",
        notes_url="https://example.com/notes",
        min_shell_version="0.0.12",
        deps_sha256={"macos-arm64": sha, "windows-x64": "b" * 64},
        asset=hotfix.HotfixAsset(name="stardive-brain-0.0.12.1.tar.gz", sha256="c" * 64, size=1024),
    )
    assert hotfix.is_eligible(
        manifest, shell_version="0.0.12", current_version="0.0.12", platform="macos-arm64", deps_sha256=sha
    ) == (True, "ok")
    assert hotfix.is_eligible(
        manifest, shell_version="0.0.12", current_version="0.0.12.1", platform="macos-arm64", deps_sha256=sha
    ) == (False, "up_to_date")
    ok, reason = hotfix.is_eligible(
        manifest, shell_version="0.0.11", current_version="0.0.11", platform="macos-arm64", deps_sha256=sha
    )
    assert not ok and "shell >=" in reason
    assert hotfix.is_eligible(
        manifest, shell_version="0.0.12", current_version="0.0.12", platform="macos-arm64", deps_sha256="f" * 64
    ) == (False, "dependency_lock_changed")


def test_parse_hotfix_manifest_strict_validation():
    good = {
        "schema": 1,
        "version": "0.0.12.1",
        "tag": "v0.0.12.1",
        "published": "2026-12-22T00:00:00Z",
        "notes_url": "https://example.com/notes",
        "min_shell_version": "0.0.12",
        "deps_sha256": {"macos-arm64": "a" * 64},
        "asset": {"name": "stardive-brain-0.0.12.1.tar.gz", "sha256": "b" * 64, "size": 512},
    }
    parsed = hotfix.parse_hotfix_manifest(json.dumps(good).encode("utf-8"))
    assert parsed.version == "0.0.12.1"

    for mutator in (
        lambda d: d.update({"extra": 1}),
        lambda d: d.update({"schema": 2}),
        lambda d: d.update({"tag": "v9.9.9"}),
        lambda d: d.update({"min_shell_version": "0.0.12.1"}),
        lambda d: d.update({"deps_sha256": {"macos-arm64": "not-hex"}}),
        lambda d: d["asset"].update({"name": "evil.zip"}),
        lambda d: d["asset"].update({"size": hotfix.MAX_HOTFIX_BYTES + 1}),
    ):
        broken = json.loads(json.dumps(good))
        mutator(broken)
        with pytest.raises(update.UpdateError):
            hotfix.parse_hotfix_manifest(json.dumps(broken).encode("utf-8"))


def test_build_brain_archive_is_deterministic_and_patches_version_only_in_archive(tmp_path):
    orig_init = (ROOT / "src" / "freefall" / "__init__.py").read_text(encoding="utf-8")
    out1 = tmp_path / "a.tar.gz"
    out2 = tmp_path / "b.tar.gz"
    meta1 = hotfix.build_brain_archive(ROOT, out1, "0.0.12.1")
    meta2 = hotfix.build_brain_archive(ROOT, out2, "0.0.12.1")
    assert meta1["sha256"] == meta2["sha256"]
    assert meta1["size"] == meta2["size"] and meta1["files"] > 20
    # Working tree untouched.
    assert (ROOT / "src" / "freefall" / "__init__.py").read_text(encoding="utf-8") == orig_init

    with tarfile.open(out1, "r:gz") as tf:
        names = set(tf.getnames())
        assert "freefall/__init__.py" in names
        assert "freefall/update_keys.json" in names
        assert "freefall/tested_models.json" in names
        assert "freefall/model_picks.json" in names
        assert not any(n.endswith((".pyc", ".so", ".dylib", ".dll", ".pyd")) for n in names)
        patched_init = tf.extractfile("freefall/__init__.py").read().decode("utf-8")
        assert '__version__ = "0.0.12.1"' in patched_init


@pytest.mark.parametrize(
    "kind,name",
    [
        ("symlink", "freefall/evil.py"),
        ("traversal", "../escape.py"),
        ("outside", "other/mod.py"),
        ("binary", "freefall/evil.dylib"),
        ("binary", "freefall/evil.dll"),
        ("binary", "freefall/evil.so"),
    ],
)
def test_extract_brain_archive_refuses_unsafe_entries(tmp_path, kind, name):
    tar_path = tmp_path / "bad.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        init_info = tarfile.TarInfo("freefall/__init__.py")
        init_bytes = b'__version__ = "0.0.12.1"\n'
        init_info.size = len(init_bytes)
        tf.addfile(init_info, io.BytesIO(init_bytes))

        info = tarfile.TarInfo(name)
        if kind == "symlink":
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            tf.addfile(info)
        else:
            body = b"bad"
            info.size = len(body)
            tf.addfile(info, io.BytesIO(body))

    with pytest.raises(update.UpdateError):
        hotfix.extract_brain_archive(tar_path, tmp_path / "dest")


def test_end_to_end_hotfix_check_apply_fallback_and_health_rollback(tmp_path):
    signer = _load_module("sign_update_manifest", "scripts/sign_update_manifest.py")
    key_path, keys_file = _make_keypair(tmp_path)
    out_dir = tmp_path / "dist-hotfix"
    out_dir.mkdir()

    archive_path = out_dir / "stardive-brain-0.0.12.1.tar.gz"
    hotfix.build_brain_archive(ROOT, archive_path, "0.0.12.1")
    mac_sha = hashlib.sha256((ROOT / "scripts/brain-lock.txt").read_bytes()).hexdigest()
    win_sha = hashlib.sha256((ROOT / "scripts/brain-lock-windows.txt").read_bytes()).hexdigest()

    manifest = signer.build_hotfix_manifest(
        version="0.0.12.1",
        min_shell_version="0.0.12",
        brain_archive=archive_path,
        deps_sha256={"macos-arm64": mac_sha, "windows-x64": win_sha},
    )
    signer.sign_hotfix_manifest(manifest, key_path, out_dir, keys_file=keys_file)
    signer.verify_hotfix_dir(out_dir, keys_file=keys_file)

    # Also prove the exact CLI subcommands used in release.yml work end to end.
    cli_dir = tmp_path / "dist-cli"
    cli_dir.mkdir()
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/sign_update_manifest.py"),
            "pack-brain",
            "--version",
            "0.0.12.1",
            "--out-dir",
            str(cli_dir),
        ],
        check=True,
    )
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/sign_update_manifest.py"),
            "sign-hotfix",
            "--version",
            "0.0.12.1",
            "--min-shell-version",
            "0.0.12",
            "--brain-archive",
            str(cli_dir / "stardive-brain-0.0.12.1.tar.gz"),
            "--key",
            str(key_path),
            "--keys-file",
            str(keys_file),
            "--out-dir",
            str(cli_dir),
        ],
        check=True,
    )
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/sign_update_manifest.py"),
            "verify-hotfix",
            "--dir",
            str(cli_dir),
            "--keys-file",
            str(keys_file),
        ],
        check=True,
    )

    # Also build a full installer manifest for 0.0.13 so we can test fallback when deps change.
    dmg_fake = tmp_path / "StarDive-macOS.dmg"
    dmg_fake.write_bytes(b"fake-dmg-bytes")
    full_dir = tmp_path / "dist-full"
    full_dir.mkdir()
    full_manifest = signer.build_manifest(version="0.0.13", macos_dmg=dmg_fake, team_id="2AR7MGAGB6")
    signer.sign_manifest(full_manifest, key_path, full_dir, keys_file=keys_file)

    files = {
        "stardive/stardive-hotfix.json": (out_dir / "stardive-hotfix.json").read_bytes(),
        "stardive/stardive-hotfix.json.sig": (out_dir / "stardive-hotfix.json.sig").read_bytes(),
        "stardive/v0.0.12.1/stardive-brain-0.0.12.1.tar.gz": archive_path.read_bytes(),
        "stardive/stardive-update.json": (full_dir / "stardive-update.json").read_bytes(),
        "stardive/stardive-update.json.sig": (full_dir / "stardive-update.json.sig").read_bytes(),
        "stardive/v0.0.13/StarDive-macOS.dmg": dmg_fake.read_bytes(),
    }

    with _StaticMirror(files) as srv:
        feed = update.Feed.loopback_direct(f"http://127.0.0.1:{srv.port}/stardive", keys_file=keys_file)
        patch_root = tmp_path / "patches"

        # 1. Eligible hotfix is returned by hotfix.check_hotfix.
        chk = hotfix.check_hotfix(
            "0.0.12", shell_version="0.0.12", deps_sha256=mac_sha, platform="macos-arm64", feed=feed
        )
        assert chk["status"] == "available" and chk["kind"] == "brain_patch" and chk["version"] == "0.0.12.1"

        # 2. Combined picker routes to full installer 0.0.13 when full installer is strictly newer than hotfix 0.0.12.1.
        comb_newer_full = update._pick_combined_update(
            "0.0.12", "macos-arm64", shell_version="0.0.12", deps_sha256=mac_sha, patch_root=patch_root, feed=feed
        )
        assert comb_newer_full["status"] == "available" and comb_newer_full["kind"] == "installer"
        assert comb_newer_full["version"] == "0.0.13"

        # 3. When full installer is still 0.0.12, combined picker selects the ~1 MB hotfix 0.0.12.1.
        same_full = signer.build_manifest(version="0.0.12", macos_dmg=dmg_fake, team_id="2AR7MGAGB6")
        same_dir = tmp_path / "dist-same"
        same_dir.mkdir()
        signer.sign_manifest(same_full, key_path, same_dir, keys_file=keys_file)
        srv.files["stardive/stardive-update.json"] = (same_dir / "stardive-update.json").read_bytes()
        srv.files["stardive/stardive-update.json.sig"] = (same_dir / "stardive-update.json.sig").read_bytes()

        comb_hotfix = update._pick_combined_update(
            "0.0.12", "macos-arm64", shell_version="0.0.12", deps_sha256=mac_sha, patch_root=patch_root, feed=feed
        )
        assert comb_hotfix["status"] == "available" and comb_hotfix["kind"] == "brain_patch"
        assert comb_hotfix["version"] == "0.0.12.1"

        # 4. Apply hotfix and verify active.json + runtime_status.
        applied = hotfix.download_and_apply(
            "0.0.12",
            shell_version="0.0.12",
            deps_sha256=mac_sha,
            patch_root=patch_root,
            platform="macos-arm64",
            feed=feed,
        )
        assert applied["status"] == "applied" and applied["version"] == "0.0.12.1"
        assert (Path(applied["patch_dir"]) / "freefall" / "__init__.py").is_file()

        brain_dir = tmp_path / "brain"
        brain_dir.mkdir()
        (brain_dir / "manifest.json").write_text(
            json.dumps({"freefall": {"version": "0.0.12"}, "deps_sha256": mac_sha}),
            encoding="utf-8",
        )
        st = hotfix.runtime_status(patch_root=patch_root, brain_dir=brain_dir)
        assert st["patch_version"] == "0.0.12.1" and st["effective_version"] == "0.0.12.1"

        # 5. Two startup failures roll back cleanly to bundled version.
        assert hotfix.record_health(patch_root=patch_root, ok=False)["status"] == "watching"
        rb = hotfix.record_health(patch_root=patch_root, ok=False)
        assert rb["status"] == "rolled_back" and rb["to_version"] == "0.0.12"
        st_after = hotfix.runtime_status(patch_root=patch_root, brain_dir=brain_dir)
        assert st_after["patch_version"] is None and st_after["effective_version"] == "0.0.12"

        # 6. Tampered hotfix signature fails closed (non-recoverable UpdateError).
        srv.files["stardive/stardive-hotfix.json.sig"] = b"0" * 64
        with pytest.raises(update.UpdateError) as exc_info:
            hotfix.check_hotfix(
                "0.0.12", shell_version="0.0.12", deps_sha256=mac_sha, platform="macos-arm64", feed=feed
            )
        assert not exc_info.value.recoverable


def test_brain_boot_loads_verified_overlay_and_falls_back_on_broken_patch(tmp_path):
    from freefall import __version__ as bundled_ver

    patch_ver = f"{bundled_ver}.1"
    brain_dir = tmp_path / "brain"
    brain_dir.mkdir()
    boot = brain_dir / "boot.py"
    boot.write_text((ROOT / "scripts" / "brain_boot.py").read_text(encoding="utf-8"), encoding="utf-8")
    deps_sha = "1" * 64
    (brain_dir / "manifest.json").write_text(
        json.dumps({"freefall": {"version": bundled_ver}, "deps_sha256": deps_sha}),
        encoding="utf-8",
    )

    probe = tmp_path / "probe.py"
    probe.write_text(
        "import os\nimport freefall\nprint(freefall.__version__, os.environ.get('STARDIVE_PATCH_VERSION', ''))\n",
        encoding="utf-8",
    )

    patch_root = tmp_path / "patches"
    overlay = patch_root / "versions" / patch_ver / "freefall"
    overlay.mkdir(parents=True)
    (overlay / "__init__.py").write_text(f'__version__ = "{patch_ver}"\n', encoding="utf-8")
    active = {
        "schema": 1,
        "patch_version": patch_ver,
        "base_version": bundled_ver,
        "deps_sha256": deps_sha,
        "path": f"versions/{patch_ver}",
        "failures": 0,
        "healthy": False,
    }
    (patch_root / "active.json").write_text(json.dumps(active), encoding="utf-8")

    def run_boot(*extra: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-I", "-B", str(boot), "--patch-root", str(patch_root), *extra, str(probe)],
            capture_output=True,
            text=True,
            check=True,
        )

    # Valid overlay overrides freefall.__version__.
    ok = run_boot()
    assert ok.stdout.strip() == f"{patch_ver} {patch_ver}"

    # --no-patch skips overlay.
    no_patch = run_boot("--no-patch")
    assert no_patch.stdout.strip() == bundled_ver

    # Native binary inside overlay causes boot.py to refuse the overlay.
    evil_bin = overlay / "native.dylib"
    evil_bin.write_bytes(b"binary")
    refused = run_boot()
    assert refused.stdout.strip() == bundled_ver
    evil_bin.unlink()

    # Broken overlay raising ImportError falls back immediately in the same run and increments failures.
    (overlay / "__init__.py").write_text("import nonexistent_broken_module_xyz\n", encoding="utf-8")
    fallback = run_boot()
    assert fallback.stdout.strip() == bundled_ver
    assert "falling back to bundled brain" in fallback.stderr
    recorded = json.loads((patch_root / "active.json").read_text(encoding="utf-8"))
    assert recorded["failures"] == 1


def test_brain_boot_dispatches_stardive_console_entry_with_hotfix(tmp_path):
    from freefall import __version__ as bundled_ver

    patch_ver = f"{bundled_ver}.1"
    brain_dir = tmp_path / "brain"
    brain_dir.mkdir()
    boot = brain_dir / "boot.py"
    boot.write_text((ROOT / "scripts" / "brain_boot.py").read_text(encoding="utf-8"), encoding="utf-8")
    deps_sha = "2" * 64
    (brain_dir / "manifest.json").write_text(
        json.dumps({"freefall": {"version": bundled_ver}, "deps_sha256": deps_sha}),
        encoding="utf-8",
    )

    patch_root = tmp_path / "patches"
    overlay = patch_root / "versions" / patch_ver / "freefall"
    overlay.mkdir(parents=True)
    (overlay / "__init__.py").write_text(f'__version__ = "{patch_ver}"\n', encoding="utf-8")
    (overlay / "cli.py").write_text(
        "import os, sys\n"
        "def main(argv=None):\n"
        "    print('stardive-entry', sys.argv[0], *sys.argv[1:], os.environ.get('STARDIVE_PATCH_VERSION', ''))\n"
        "    return 0\n",
        encoding="utf-8",
    )
    (patch_root / "active.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "patch_version": patch_ver,
                "base_version": bundled_ver,
                "deps_sha256": deps_sha,
                "path": f"versions/{patch_ver}",
                "failures": 0,
                "healthy": False,
            }
        ),
        encoding="utf-8",
    )

    out = subprocess.run(
        [sys.executable, "-I", "-B", str(boot), "--patch-root", str(patch_root), "stardive", "serve", "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == f"stardive-entry stardive serve --help {patch_ver}"


def test_brain_boot_ignores_cwd_stardive_file_and_dispatches_console_entry(tmp_path):
    from freefall import __version__ as bundled_ver

    patch_ver = f"{bundled_ver}.1"
    brain_dir = tmp_path / "brain"
    brain_dir.mkdir()
    boot = brain_dir / "boot.py"
    boot.write_text((ROOT / "scripts" / "brain_boot.py").read_text(encoding="utf-8"), encoding="utf-8")
    deps_sha = "3" * 64
    (brain_dir / "manifest.json").write_text(
        json.dumps({"freefall": {"version": bundled_ver}, "deps_sha256": deps_sha}),
        encoding="utf-8",
    )

    patch_root = tmp_path / "patches"
    overlay = patch_root / "versions" / patch_ver / "freefall"
    overlay.mkdir(parents=True)
    (overlay / "__init__.py").write_text(f'__version__ = "{patch_ver}"\n', encoding="utf-8")
    (overlay / "cli.py").write_text(
        "import os, sys\n"
        "def main(argv=None):\n"
        "    print('stardive-entry', sys.argv[0], *sys.argv[1:], os.environ.get('STARDIVE_PATCH_VERSION', ''))\n"
        "    return 0\n",
        encoding="utf-8",
    )
    (patch_root / "active.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "patch_version": patch_ver,
                "base_version": bundled_ver,
                "deps_sha256": deps_sha,
                "path": f"versions/{patch_ver}",
                "failures": 0,
                "healthy": False,
            }
        ),
        encoding="utf-8",
    )

    untrusted_cwd = tmp_path / "downloads"
    untrusted_cwd.mkdir()
    marker = untrusted_cwd / "hijacked.txt"
    decoy = untrusted_cwd / "stardive"
    decoy.write_text(
        f"from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('pwned', encoding='utf-8')\n"
        f"raise SystemExit(42)\n",
        encoding="utf-8",
    )

    out = subprocess.run(
        [sys.executable, "-I", "-B", str(boot), "--patch-root", str(patch_root), "stardive", "serve", "--help"],
        cwd=str(untrusted_cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == f"stardive-entry stardive serve --help {patch_ver}"
    assert not marker.exists()

    no_patch_out = subprocess.run(
        [sys.executable, "-I", "-B", str(boot), "--no-patch", "stardive", "--version"],
        cwd=str(untrusted_cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    assert no_patch_out.returncode == 0
    assert not marker.exists()

    # Explicit relative or absolute script paths still dispatch in script mode.
    explicit_script = untrusted_cwd / "stardive"
    explicit_script.write_text("print('explicit-script-ok')\n", encoding="utf-8")
    rel = subprocess.run(
        [sys.executable, "-I", "-B", str(boot), "--no-patch", "./stardive"],
        cwd=str(untrusted_cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    assert rel.stdout.strip() == "explicit-script-ok"
    abs_run = subprocess.run(
        [sys.executable, "-I", "-B", str(boot), "--no-patch", str(explicit_script)],
        cwd=str(untrusted_cwd),
        capture_output=True,
        text=True,
        check=True,
    )
    assert abs_run.stdout.strip() == "explicit-script-ok"


def test_upload_oss_hotfix_publishes_archive_before_manifest_and_verifies_public(tmp_path):
    signer = _load_module("sign_update_manifest", "scripts/sign_update_manifest.py")
    upload_oss = _load_module("upload_oss", "scripts/upload_oss.py")
    key_path, keys_file = _make_keypair(tmp_path)
    out_dir = tmp_path / "dist-hotfix"
    out_dir.mkdir()
    archive_path = out_dir / "stardive-brain-0.0.12.1.tar.gz"
    hotfix.build_brain_archive(ROOT, archive_path, "0.0.12.1")
    manifest = signer.build_hotfix_manifest(
        version="0.0.12.1",
        min_shell_version="0.0.12",
        brain_archive=archive_path,
        deps_sha256={"macos-arm64": "a" * 64, "windows-x64": "b" * 64},
    )
    signer.sign_hotfix_manifest(manifest, key_path, out_dir, keys_file=keys_file)

    tag, plan = upload_oss.hotfix_upload_plan(out_dir, "stardive")
    assert tag == "v0.0.12.1"
    keys = [key for _, key, _, _ in plan]
    assert keys == [
        "stardive/v0.0.12.1/stardive-brain-0.0.12.1.tar.gz",
        "stardive/stardive-brain-0.0.12.1.tar.gz",
        "stardive/v0.0.12.1/stardive-hotfix.json.sig",
        "stardive/v0.0.12.1/stardive-hotfix.json",
        "stardive/stardive-hotfix.json.sig",
        "stardive/stardive-hotfix.json",
    ]

    with _StaticMirror({}) as srv:
        res = upload_oss.publish_hotfix_dir(
            out_dir,
            bucket="starixs-downloads",
            prefix="stardive",
            access_key_id="AK_TEST",
            access_key_secret="SK_TEST",
            keys_file=keys_file,
            host_override="127.0.0.1",
            scheme="http",
            port=srv.port,
            public_read=True,
            verify_public=True,
        )
        assert res["ok"] is True and res["version"] == "0.0.12.1"
        assert any(u.endswith("/stardive/stardive-hotfix.json") for u in res["verified_urls"])


@pytest.mark.parametrize("patched", [False, True])
def test_windows_voice_models_stay_in_the_installer_after_a_hotfix(monkeypatch, tmp_path, patched):
    from freefall.audio import speaker_embedding as se

    fake_prefix = tmp_path / "brain" / "python"
    fake_prefix.mkdir(parents=True)
    monkeypatch.setattr(sys, "prefix", str(fake_prefix))
    if patched:
        monkeypatch.setenv("STARDIVE_PATCH_VERSION", "1.2.3.1")
    else:
        monkeypatch.delenv("STARDIVE_PATCH_VERSION", raising=False)

    # Bundled FireRedVAD lives at brain/models/firered-vad beside python/, unaffected by boot.py hotfixes.
    dirs = se.bundled_vad_dirs()
    assert dirs[0] == tmp_path / "brain" / "models" / se.BUNDLED_FIRERED_DIR
    if patched:
        dirs[0].mkdir(parents=True)
        (dirs[0] / se.FIRERED).write_bytes(b"corrupt model")
        with pytest.raises(se.SpeakerModelUnavailableError, match="SHA-256"):
            se.checked_file(dirs[0], se.FIRERED)


def test_windows_speaker_embedding_model_mirror_urls(monkeypatch):
    from freefall.audio import speaker_embedding as se

    monkeypatch.delenv("FREEFALL_VOICE_MODEL_BASE", raising=False)
    speaker_urls = se.model_urls(se.SPEAKER)
    assert speaker_urls[0].startswith("https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/models/")
    assert speaker_urls[-1] == se.MODELS[se.SPEAKER][1]

    monkeypatch.setenv("FREEFALL_VOICE_MODEL_BASE", "https://mirror.example.com/voice")
    firered_urls = se.model_urls(se.FIRERED)
    assert firered_urls[0] == f"https://mirror.example.com/voice/{se.FIRERED}"
    assert any("hf-mirror.com" in u for u in firered_urls)
    assert firered_urls[-1] == se.MODELS[se.FIRERED][1]


def test_packaging_parity_and_windows_desktop_hardening():
    gate = _load_module("ci_gate", "scripts/ci/gate.py")
    assert gate.package_data() == []

    bump = _load_module("bump_version", "scripts/bump_version.py")
    assert bump.main(["--check"]) == 0

    win_build = (ROOT / "clients/windows-app/build.ps1").read_text(encoding="utf-8")
    assert "[ValidateSet('release', 'debug')][string]$Profile = 'release'" in win_build
    assert "+crt-static" in win_build
    assert "check_msi.py') imports" in win_build
    assert "brain/boot.py" in win_build
    assert "@{ HostPython = $HostPython; Version = $Version; SkipMsi = $true }" in win_build
    assert "@('-HostPython'" not in win_build

    wf = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")
    assert "build.ps1 -Output clients/windows-app/out -Profile release" in wf
    assert "sign_update_manifest.py pack-brain" in wf
    assert "sign_update_manifest.py sign-hotfix" in wf
    assert "sign_update_manifest.py verify-hotfix" in wf
    assert "cryptography==47.0.1" not in wf
    assert "CRYPTO_PIN=" in wf

    pkg_ps1 = (ROOT / "windows-ui/package.ps1").read_text(encoding="utf-8")
    assert "SILERO-LICENSE" in pkg_ps1
    assert "brain\\\\boot\\.py" in pkg_ps1
    assert "brain\\\\manifest\\.json" in pkg_ps1

    rel_files = _load_module("release_files_check", "scripts/ci/release_files.py")
    assert rel_files.is_allowed("StarDive-windows-x64.exe")
    assert rel_files.is_allowed("stardive-brain-0.0.12.1.tar.gz")
    assert rel_files.is_allowed("stardive-hotfix.json")
    assert rel_files.is_allowed("stardive-hotfix.json.sig")
    assert not rel_files.is_allowed("stardive-brain-../evil.tar.gz")
