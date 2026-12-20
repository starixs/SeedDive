"""Offline tests for the Starixs official update mirror and manifest signing tool."""

from __future__ import annotations

import base64
import hashlib
import http.server
import importlib.util
import json
import os
import socketserver
import threading
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from freefall import update
from freefall.update import Feed, UpdateError

ROOT = Path(__file__).resolve().parents[1]


def _load_signer():
    spec = importlib.util.spec_from_file_location("sign_update_manifest", ROOT / "scripts" / "sign_update_manifest.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _make_keypair(tmp_path: Path) -> tuple[Path, Path]:
    priv = Ed25519PrivateKey.generate()
    priv_path = tmp_path / "release-ed25519.pk8.pem"
    priv_path.write_bytes(
        priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    os.chmod(priv_path, 0o600)
    raw_pub = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    keys_file = tmp_path / "update_keys.json"
    keys_file.write_text(
        json.dumps({"schema": 1, "keys": [{"id": "test-2026", "ed25519": base64.b64encode(raw_pub).decode("ascii")}]}),
        encoding="utf-8",
    )
    return priv_path, keys_file


class _StaticServer:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.requests: list[str] = []

        outer = self

        class Handler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=str(outer.directory), **kwargs)

            def do_GET(self):
                outer.requests.append(self.path)
                super().do_GET()

            def log_message(self, format, *args):  # noqa: A002
                pass

        self._httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._httpd.shutdown()
        self._httpd.server_close()


def test_shipped_update_keys_file_contains_valid_starixs_key():
    keys = update.load_keys()
    assert len(keys) >= 1
    assert all(len(k) == 32 for k in keys)


def test_starixs_mirror_host_allowlist_and_default_feeds():
    mirror = Feed.starixs_mirror()
    assert mirror.is_direct
    assert mirror.releases_page == update.OFFICIAL_MIRROR_NOTES
    mirror.check_url("https://www.starixs.com/downloads/stardive/stardive-update.json")
    mirror.check_url("https://starixs.com/downloads/stardive/StarDive-macOS.dmg")
    mirror.check_url("https://downloads.starixs.com/stardive/StarDive-macOS.dmg")
    mirror.check_url("https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive/v0.0.1/StarDive-macOS.dmg")
    for bad in (
        "http://www.starixs.com/downloads/stardive/stardive-update.json",
        "https://evil.example.com/StarDive-macOS.dmg",
        "https://www.starixs.com.evil.com/StarDive-macOS.dmg",
        "https://other-bucket.oss-cn-hangzhou.aliyuncs.com/stardive/StarDive-macOS.dmg",
    ):
        with pytest.raises(UpdateError, match="Refused"):
            mirror.check_url(bad)

    with pytest.raises(UpdateError, match="Refused"):
        Feed.starixs_mirror("https://evil.example.com/downloads")

    feeds = update.default_feeds({})
    assert len(feeds) == 2 and feeds[0].is_direct and not feeds[1].is_direct
    assert update.default_feeds({update.MIRROR_ENV: "off"}) == [Feed()]


def test_windows_desktop_channel(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("DesktopUpdate", ROOT / "windows-ui" / "DesktopUpdate.py")
    desktop = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(desktop)
    signer = _load_signer()
    private, keys = _make_keypair(tmp_path)
    site = tmp_path / "windows"
    site.mkdir()
    exe = site / desktop.NAME
    exe.write_bytes(b"installer fixture")
    manifest = signer.build_manifest(version="0.0.5", windows_msi=exe, windows_publisher=desktop.PUBLISHER)
    _, signature = signer.sign_manifest(manifest, private, site, keys_file=keys)
    with _StaticServer(site) as srv:
        monkeypatch.setattr(desktop, "FEED", Feed.loopback_direct(srv.base, keys_file=keys))
        assert desktop.run("0.0.4") == {"status": "available", "version": "0.0.5"}
        assert desktop.run("0.0.5") == {"status": "current"}
        assert desktop.run("0.0.6") == {"status": "current"}
        with pytest.raises(UpdateError, match="Release changed"):
            desktop.run("0.0.4", "0.0.6", tmp_path / "wrong")
        output = tmp_path / "download"
        result = desktop.run("0.0.4", "0.0.5", output)
        assert result["sha256"] == hashlib.sha256((output / desktop.NAME).read_bytes()).hexdigest()
        exe.write_bytes(b"x" * exe.stat().st_size)
        with pytest.raises(UpdateError, match="SHA-256"):
            desktop.run("0.0.4", "0.0.5", tmp_path / "corrupt")
        manifest["assets"]["windows-x64"]["publisher"] = "Unexpected"
        signer.sign_manifest(manifest, private, site, keys_file=keys)
        with pytest.raises(UpdateError, match="publisher"):
            desktop.run("0.0.4")
        signature.write_bytes(b"invalid")
        with pytest.raises(UpdateError, match="signature"):
            desktop.run("0.0.4")


def test_sign_and_verify_manifest_and_direct_mirror_download(tmp_path):
    signer = _load_signer()
    priv_path, keys_file = _make_keypair(tmp_path)

    site_dir = tmp_path / "site" / "downloads" / "stardive"
    site_dir.mkdir(parents=True)
    dmg_bytes = b"notarized stardive dmg payload " * 500
    dmg = site_dir / "StarDive-macOS.dmg"
    dmg.write_bytes(dmg_bytes)

    manifest = signer.build_manifest(version="0.7.1", macos_dmg=dmg, team_id="2AR7MGAGB6")
    m_path, s_path = signer.sign_manifest(manifest, priv_path, site_dir, keys_file=keys_file)
    assert m_path.is_file() and s_path.is_file()

    verified = signer.verify_dir(site_dir, keys_file=keys_file)
    assert verified == {"ok": True, "version": "0.7.1", "tag": "v0.7.1", "assets": ["StarDive-macOS.dmg"]}

    # Serve over local loopback static HTTP mirror (flat file, no v0.7.1 subfolder -> tests fallback from versioned to flat!)
    with _StaticServer(tmp_path / "site") as srv:
        direct_feed = Feed.loopback_direct(f"{srv.base}/downloads/stardive", keys_file=keys_file)
        info = update.check("0.7.0", "macos-arm64", feed=direct_feed)
        assert info["status"] == "available"
        assert info["version"] == "0.7.1"
        assert info["asset"]["team_id"] == "2AR7MGAGB6"
        assert info["asset"]["sha256"] == hashlib.sha256(dmg_bytes).hexdigest()

        # Current version already >= manifest -> up_to_date
        up = update.check("0.7.1", "macos-arm64", feed=direct_feed)
        assert up["status"] == "up_to_date"

        dl_dir = tmp_path / "dl"
        dl = update.download("0.7.0", dl_dir, "macos-arm64", feed=direct_feed)
        assert dl["status"] == "downloaded"
        assert Path(dl["path"]).read_bytes() == dmg_bytes
        # Tried versioned path first, then fell back to flat path
        assert "/downloads/stardive/v0.7.1/StarDive-macOS.dmg" in srv.requests
        assert "/downloads/stardive/StarDive-macOS.dmg" in srv.requests


def test_mirror_404_falls_back_to_github_and_tampered_mirror_fails_closed(tmp_path, monkeypatch):
    import sys

    sys.path.insert(0, str(ROOT / "tests"))
    from fake_github import FakeGitHub, write_release

    signer = _load_signer()
    priv_path, keys_file = _make_keypair(tmp_path)
    priv = serialization.load_pem_private_key(priv_path.read_bytes(), password=None)
    priv_raw = priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )

    gh_dir = tmp_path / "gh"
    gh_dir.mkdir()
    dmg_bytes = b"github fallback dmg " * 400
    write_release(gh_dir, "0.7.2", {"macos-arm64": dmg_bytes}, priv_raw, team_id="2AR7MGAGB6")

    empty_site = tmp_path / "empty_site"
    empty_site.mkdir()

    with _StaticServer(empty_site) as mirror_srv, FakeGitHub(gh_dir) as gh:
        mirror_feed = Feed.loopback_direct(f"{mirror_srv.base}/downloads/stardive", keys_file=keys_file)
        gh_feed = Feed.loopback(gh.base, keys_file=keys_file)
        monkeypatch.setattr(update, "default_feeds", lambda environ=None: [mirror_feed, gh_feed])

        # 1. Mirror returns 404 -> falls back transparently to GitHub
        out = update.check("0.7.0", "macos-arm64")
        assert out["status"] == "available" and out["version"] == "0.7.2"
        dl = update.download("0.7.0", tmp_path / "dl_fb", "macos-arm64")
        assert dl["status"] == "downloaded" and Path(dl["path"]).read_bytes() == dmg_bytes

        # 2. Tampered signature on mirror -> MUST fail closed (never silently fall back)
        bad_dir = empty_site / "downloads" / "stardive"
        bad_dir.mkdir(parents=True)
        bad_dmg = bad_dir / "StarDive-macOS.dmg"
        bad_dmg.write_bytes(b"evil")
        m = signer.build_manifest(version="0.9.9", macos_dmg=bad_dmg, team_id="2AR7MGAGB6")
        (bad_dir / update.MANIFEST_NAME).write_text(json.dumps(m) + "\n", encoding="utf-8")
        (bad_dir / update.SIGNATURE_NAME).write_text(
            base64.b64encode(b"0" * 64).decode("ascii") + "\n", encoding="utf-8"
        )

        with pytest.raises(UpdateError, match="not signed by StarDive"):
            update.check("0.7.0", "macos-arm64")


@pytest.mark.skipif(os.name == "nt", reason="POSIX mode bits are not enforced on Windows")
def test_signer_rejects_world_readable_private_key(tmp_path):
    signer = _load_signer()
    priv_path, keys_file = _make_keypair(tmp_path)
    os.chmod(priv_path, 0o644)
    with pytest.raises(SystemExit, match="overly permissive mode"):
        signer.load_private_key(priv_path, keys_file=keys_file)


def test_signer_resolves_new_key_path_and_falls_back_to_legacy_seeddive_key(tmp_path):
    signer = _load_signer()
    home = tmp_path / "home"
    legacy = home / ".seeddive-release-keys" / "release-ed25519.pk8.pem"
    primary = home / ".stardive-release-keys" / "release-ed25519.pk8.pem"

    assert signer.resolve_default_key_path({}, home=home) == primary

    legacy.parent.mkdir(parents=True)
    legacy.write_text("legacy", encoding="utf-8")
    assert signer.resolve_default_key_path({}, home=home) == legacy

    primary.parent.mkdir(parents=True)
    primary.write_text("primary", encoding="utf-8")
    assert signer.resolve_default_key_path({}, home=home) == primary

    assert signer.resolve_default_key_path({"SEEDDIVE_RELEASE_KEY": "/tmp/old.pem"}, home=home) == Path("/tmp/old.pem")
    assert signer.resolve_default_key_path(
        {"SEEDDIVE_RELEASE_KEY": "/tmp/old.pem", "STARDIVE_RELEASE_KEY": "/tmp/new.pem"}, home=home
    ) == Path("/tmp/new.pem")
