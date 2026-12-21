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
    assert len(feeds) == 3
    assert (
        feeds[0].is_direct
        and feeds[0].direct_base == update.OFFICIAL_OSS_BASE
        and feeds[0].source_id == "starixs-oss"
    )
    assert (
        feeds[1].is_direct
        and feeds[1].direct_base == update.OFFICIAL_MIRROR_BASE
        and feeds[1].source_id == "starixs"
    )
    assert not feeds[2].is_direct and feeds[2].source_id == "github"
    assert update.default_feeds({update.MIRROR_ENV: "off"}) == [Feed()]
    custom = update.default_feeds({update.MIRROR_ENV: update.OFFICIAL_MIRROR_BASE})
    assert len(custom) == 2 and custom[0].direct_base == update.OFFICIAL_MIRROR_BASE and not custom[1].is_direct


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


class _FlakyRangeServer:
    """Loopback static mirror supporting HTTP Range 206 and scripted mid-stream drops."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.requests: list[tuple[str, str | None]] = []
        # Scripted sequence of ("drop", n_bytes) | ("status", code) | ("ignore_range", 0)
        self.plan: list[tuple[str, int]] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                rng = self.headers.get("Range")
                outer.requests.append((self.path, rng))
                rel = self.path.lstrip("/")
                target = outer.directory / rel
                if not target.is_file():
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                data = target.read_bytes()
                if rel.endswith(".dmg") and outer.plan:
                    action, arg = outer.plan.pop(0)
                    if action == "status":
                        self.send_response(arg)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    if action == "ignore_range":
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        self.wfile.write(data)
                        return
                    if action == "drop":
                        start = 0
                        if rng and rng.startswith("bytes="):
                            start = int(rng.split("=", 1)[1].split("-", 1)[0])
                        tail = data[start:]
                        send_len = min(arg, len(tail))
                        if start > 0:
                            self.send_response(206)
                            self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
                            self.send_header("Content-Length", str(len(tail)))
                        else:
                            self.send_response(200)
                            self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        self.wfile.write(tail[:send_len])
                        self.wfile.flush()
                        self.close_connection = True
                        return

                if rng and rng.startswith("bytes="):
                    start = int(rng.split("=", 1)[1].split("-", 1)[0])
                    if start >= len(data):
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{len(data)}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    body = data[start:]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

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


def _prepare_direct_site(tmp_path: Path, version: str = "0.8.0", payload: bytes | None = None):
    signer = _load_signer()
    priv_path, keys_file = _make_keypair(tmp_path)
    site_dir = tmp_path / "site"
    ver_dir = site_dir / f"v{version}"
    ver_dir.mkdir(parents=True)
    data = payload if payload is not None else (bytes(range(256)) * 200)  # 51,200 bytes
    dmg = ver_dir / "StarDive-macOS.dmg"
    dmg.write_bytes(data)
    manifest = signer.build_manifest(version=version, macos_dmg=dmg, team_id="2AR7MGAGB6")
    signer.sign_manifest(manifest, priv_path, site_dir, keys_file=keys_file)
    return site_dir, keys_file, data


def test_resumable_download_recovers_after_mid_stream_drops(tmp_path):
    site_dir, keys_file, data = _prepare_direct_site(tmp_path)
    with _FlakyRangeServer(site_dir) as srv:
        # Drop after 10,000 bytes, then drop after another 15,000 bytes, then send the rest.
        srv.plan = [("drop", 10_000), ("drop", 15_000)]
        direct_feed = Feed.loopback_direct(srv.base, keys_file=keys_file)
        dl_dir = tmp_path / "dl"
        seen: list[int] = []
        res = update.download("0.7.0", dl_dir, "macos-arm64", feed=direct_feed, progress=lambda g, _t: seen.append(g))
        assert res["status"] == "downloaded"
        assert Path(res["path"]).read_bytes() == data
        assert seen[-1] == len(data)
        dmg_reqs = [(p, r) for p, r in srv.requests if p.endswith(".dmg")]
        assert dmg_reqs == [
            ("/v0.8.0/StarDive-macOS.dmg", None),
            ("/v0.8.0/StarDive-macOS.dmg", "bytes=10000-"),
            ("/v0.8.0/StarDive-macOS.dmg", "bytes=25000-"),
        ]
        # Partial file is atomically replaced by final installer.
        assert sorted(p.name for p in dl_dir.iterdir()) == ["StarDive-macOS.dmg"]


def test_resumable_download_keeps_part_across_failed_call_and_resumes_later(tmp_path):
    site_dir, keys_file, data = _prepare_direct_site(tmp_path)
    with _FlakyRangeServer(site_dir) as srv:
        # Attempt 1 drops after 12,345 bytes, then returns 503 until retries exhaust.
        srv.plan = [("drop", 12_345)] + [("status", 503)] * (update.MAX_DOWNLOAD_RETRIES * 2)
        direct_feed = Feed.loopback_direct(srv.base, keys_file=keys_file)
        dl_dir = tmp_path / "dl"
        with pytest.raises(UpdateError, match="503"):
            update.download("0.7.0", dl_dir, "macos-arm64", feed=direct_feed)

        parts = list(dl_dir.glob(".*.part"))
        assert len(parts) == 1
        assert parts[0].stat().st_size == 12_345

        # Next user retry resumes from byte 12,345 without re-downloading prefix.
        srv.requests.clear()
        srv.plan = []
        res = update.download("0.7.0", dl_dir, "macos-arm64", feed=direct_feed)
        assert res["status"] == "downloaded"
        assert Path(res["path"]).read_bytes() == data
        dmg_reqs = [(p, r) for p, r in srv.requests if p.endswith(".dmg")]
        assert dmg_reqs == [("/v0.8.0/StarDive-macOS.dmg", "bytes=12345-")]


def test_resume_handles_server_ignoring_range_416_and_corrupted_part(tmp_path):
    site_dir, keys_file, data = _prepare_direct_site(tmp_path)
    sha = hashlib.sha256(data).hexdigest()
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    part = dl_dir / f".StarDive-macOS.dmg.{sha[:16]}.part"

    with _FlakyRangeServer(site_dir) as srv:
        direct_feed = Feed.loopback_direct(srv.base, keys_file=keys_file)

        # 1. Server ignores Range and replies 200 OK with full payload -> clean overwrite.
        part.write_bytes(data[:5000])
        srv.plan = [("ignore_range", 0)]
        res = update.download("0.7.0", dl_dir, "macos-arm64", feed=direct_feed)
        assert Path(res["path"]).read_bytes() == data
        Path(res["path"]).unlink()

        # 2. Server returns 416 -> part discarded and retried cleanly from 0.
        part.write_bytes(data[:5000])
        srv.plan = [("status", 416)]
        res = update.download("0.7.0", dl_dir, "macos-arm64", feed=direct_feed)
        assert Path(res["path"]).read_bytes() == data
        Path(res["path"]).unlink()

        # 3. Corrupted local part -> full SHA-256 verification fails closed and deletes part.
        part.write_bytes(b"\xff" * 5000)
        srv.plan = []
        with pytest.raises(UpdateError, match="SHA-256"):
            update.download("0.7.0", dl_dir, "macos-arm64", feed=direct_feed)
        assert not part.exists()


def test_multi_feed_error_reports_every_source_clearly(tmp_path, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    _, keys_file = _make_keypair(tmp_path)
    with _StaticServer(empty) as s1, _StaticServer(empty) as s2:
        f1 = Feed.loopback_direct(f"{s1.base}/oss", keys_file=keys_file)
        f2 = Feed.loopback_direct(f"{s2.base}/site", keys_file=keys_file)
        monkeypatch.setattr(update, "default_feeds", lambda environ=None: [f1, f2])
        with pytest.raises(UpdateError, match="HTTP 404"):
            update.check("0.7.0", "macos-arm64")
