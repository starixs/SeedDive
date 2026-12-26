"""Built-in updates: find, fetch and prove a newer StarDive release.

Nothing here runs on its own. The app (or `stardive update ...`) calls it only
after the user asked: "Check for Updates..." or the opt-in daily check.

What a check sends: GET requests to the official Starixs China mirrors (Aliyun
OSS first, then www.starixs.com) and falls back to the GitHub releases API when
needed, with two headers: `Accept` and `User-Agent: StarDive-update-check` (plus
`Range` only when resuming an interrupted installer download). No cookies, no
auth, no body, no machine or user id.

What makes an update trusted:
1. The release's `stardive-update.json` is signed with Ed25519 by a key
   that is NOT stored on GitHub, and verifies against a public key shipped
   in this build (`update_keys.json`). A hijacked release account alone
   cannot ship an update. No key in this build: no verified updates.
2. The manifest's version is strictly newer than the running one (never a
   downgrade) and its tag matches the release.
3. The installer's size is a hard cap while streaming, and its SHA-256 must
   match the manifest before the file is kept.
4. Every request and every redirect goes over HTTPS to an allowed official
   mirror or GitHub host only.

Shared by the Mac app and later the Windows and Linux clients.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import http.client
import ipaddress
import json
import os
import re
import ssl
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import urljoin, urlsplit

from freefall.edition import is_official_build

# The public repo the releases come from. scripts/export_public.py rewrites
# it to the repo named by --repo-url.
FEED_REPO = "starixs/StarDive"
USER_AGENT = "StarDive-update-check"
TIMEOUT = 15.0  # seconds per connect and per read for metadata/API checks
DOWNLOAD_TIMEOUT = 45.0  # seconds per connect and per read while streaming installers
MAX_DOWNLOAD_RETRIES = 3  # retries without forward progress before failing over
MAX_RESUME_SEGMENTS = 16  # max HTTP range segments per URL to bound pathological streams
RETRY_BACKOFF = (1.0, 2.0, 4.0)
MANIFEST_NAME = "stardive-update.json"
SIGNATURE_NAME = MANIFEST_NAME + ".sig"
MAX_API_BYTES = 4 * 1024 * 1024
MAX_MANIFEST_BYTES = 64 * 1024
MAX_SIGNATURE_BYTES = 4 * 1024
MAX_ASSET_BYTES = 2 * 1024 * 1024 * 1024  # a manifest asking for more is refused
MAX_REDIRECTS = 5
GITHUB_HOSTS = frozenset(
    {"github.com", "api.github.com", "objects.githubusercontent.com", "release-assets.githubusercontent.com"}
)
OFFICIAL_OSS_BASE = "https://starixs-downloads.oss-cn-hangzhou.aliyuncs.com/stardive"
OFFICIAL_MIRROR_BASE = "https://www.starixs.com/downloads/stardive"
OFFICIAL_MIRROR_NOTES = "https://www.starixs.com/news/stardive"
OFFICIAL_MIRROR_HOSTS = frozenset(
    {
        "www.starixs.com",
        "starixs.com",
        "downloads.starixs.com",
        "starixs-downloads.oss-cn-hangzhou.aliyuncs.com",
    }
)
NOTES_ALLOWED_HOSTS = GITHUB_HOSTS | OFFICIAL_MIRROR_HOSTS
MIRROR_ENV = "FREEFALL_UPDATE_MIRROR"
PLATFORMS = ("macos-arm64", "windows-x64", "linux-x86_64")
KEYS_FILE = Path(__file__).with_name("update_keys.json")

# End to end tests only (app/scripts/e2e_update.sh): a fake GitHub on this
# machine. Honoured only for a loopback address, and only then is a test key
# file read; the real feed always uses the keys shipped in this build.
TEST_FEED_ENV = "FREEFALL_UPDATE_TEST_FEED"
TEST_KEYS_ENV = "FREEFALL_UPDATE_TEST_KEYS"

SEMVER = re.compile(r"(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})")
TAG = re.compile(r"v" + SEMVER.pattern)
ASSET_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
SHA256_HEX = re.compile(r"[0-9a-f]{64}")
CONTENT_RANGE = re.compile(r"^bytes (\d+)-(\d+)/(\d+|\*)$")
TOP_KEYS = {"schema", "version", "tag", "published", "notes_url", "assets"}
ASSET_KEYS = {
    "macos-arm64": {"name", "sha256", "size", "team_id"},
    "windows-x64": {"name", "sha256", "size", "publisher"},
    "linux-x86_64": {"name", "sha256", "size"},
}


class UpdateError(Exception):
    """A refusal or failure, in plain words for the user."""

    def __init__(self, message: str, *, recoverable: bool = False, status: int | None = None) -> None:
        super().__init__(message)
        self.recoverable = recoverable
        self.status = status


# ------------------------------------------------------------------ the feed
@dataclass(frozen=True)
class Feed:
    """Where releases are listed and downloaded, and which hosts may answer."""

    repo: str = FEED_REPO
    api_base: str = "https://api.github.com"
    download_base: str = "https://github.com"
    allowed: frozenset = GITHUB_HOSTS
    scheme: str = "https"
    keys_file: Path | None = None  # None = the keys shipped in this build
    direct_base: str | None = None  # Static mirror root serving manifest + sig + assets

    @property
    def is_direct(self) -> bool:
        return self.direct_base is not None

    @property
    def source_id(self) -> str:
        if self.allowed == OFFICIAL_MIRROR_HOSTS:
            host = (urlsplit(self.direct_base or "").hostname or "").lower()
            if host.endswith(".aliyuncs.com"):
                return "starixs-oss"
            return "starixs"
        if self.is_direct:
            return "mirror"
        return "github"

    @property
    def source_label(self) -> str:
        sid = self.source_id
        if sid == "starixs-oss":
            return "Starixs OSS mirror"
        if sid == "starixs":
            return "Starixs mirror"
        if sid == "mirror":
            return "update mirror"
        return "GitHub"

    @property
    def releases_api(self) -> str:
        return f"{self.api_base}/repos/{self.repo}/releases?per_page=20"

    @property
    def releases_page(self) -> str:
        if self.direct_base and self.allowed == OFFICIAL_MIRROR_HOSTS:
            return OFFICIAL_MIRROR_NOTES
        return f"{self.download_base}/{self.repo}/releases"

    def asset_url(self, tag: str, name: str) -> str:
        if self.direct_base is not None:
            return f"{self.direct_base}/{name}"
        return f"{self.download_base}/{self.repo}/releases/download/{tag}/{name}"

    def download_urls(self, tag: str, name: str) -> tuple[str, ...]:
        """URLs to try for an installer asset. Direct mirrors try the immutable
        versioned path first (immune to stale CDN cache), then the flat path."""
        if self.direct_base is not None:
            return (f"{self.direct_base}/{tag}/{name}", f"{self.direct_base}/{name}")
        return (self.asset_url(tag, name),)

    def check_url(self, url: str) -> None:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        netloc = host if parts.port is None else f"{host}:{parts.port}"
        if parts.scheme != self.scheme or netloc not in self.allowed or parts.username or parts.password:
            source = "Starixs" if self.allowed == OFFICIAL_MIRROR_HOSTS else "GitHub"
            raise UpdateError(
                f"Refused a download from {parts.scheme}://{netloc or '?'}: updates come only from {source} over HTTPS."
            )

    @classmethod
    def starixs_mirror(cls, base: str = OFFICIAL_OSS_BASE, keys_file: Path | None = None) -> "Feed":
        """Starixs's official China-accessible static download mirror (HTTPS only)."""
        clean = base.rstrip("/")
        parts = urlsplit(clean)
        host = (parts.hostname or "").lower()
        if parts.scheme != "https" or host not in OFFICIAL_MIRROR_HOSTS or parts.username or parts.password:
            raise UpdateError(
                f"Refused unofficial update mirror {base!r}: only official Starixs HTTPS mirrors are allowed."
            )
        return cls(
            repo=FEED_REPO,
            api_base=clean,
            download_base=clean,
            allowed=OFFICIAL_MIRROR_HOSTS,
            scheme="https",
            keys_file=keys_file,
            direct_base=clean,
        )

    @classmethod
    def loopback(cls, base: str, keys_file: Path | None = None, repo: str = FEED_REPO) -> "Feed":
        """A fake GitHub on this machine (tests). Refuses any other address."""
        parts = urlsplit(base.rstrip("/"))
        host = (parts.hostname or "").lower()
        try:
            loop = host == "localhost" or ipaddress.ip_address(host).is_loopback
        except ValueError:
            loop = False
        if parts.scheme != "http" or not loop or parts.port is None:
            raise UpdateError(f"{TEST_FEED_ENV} must be http://127.0.0.1:PORT, got {base!r}")
        netloc = f"{host}:{parts.port}"
        root = f"http://{netloc}"
        return cls(
            repo=repo,
            api_base=root + "/api",
            download_base=root,
            allowed=frozenset({netloc}),
            scheme="http",
            keys_file=keys_file,
        )

    @classmethod
    def loopback_direct(cls, base: str, keys_file: Path | None = None) -> "Feed":
        """A fake static mirror on this machine (tests). Refuses any other address."""
        clean = base.rstrip("/")
        parts = urlsplit(clean)
        host = (parts.hostname or "").lower()
        try:
            loop = host == "localhost" or ipaddress.ip_address(host).is_loopback
        except ValueError:
            loop = False
        if parts.scheme != "http" or not loop or parts.port is None:
            raise UpdateError(f"Loopback mirror must be http://127.0.0.1:PORT[/path], got {base!r}")
        netloc = f"{host}:{parts.port}"
        return cls(
            repo=FEED_REPO,
            api_base=clean,
            download_base=clean,
            allowed=frozenset({netloc}),
            scheme="http",
            keys_file=keys_file,
            direct_base=clean,
        )


def _is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _allow_test_feed(env) -> bool:
    if is_official_build():
        return False
    if (env.get("STARDIVE_EDITION") or "").strip().lower() == "official":
        return False
    if env.get("FREEFALL_EXIT_WITH_APP") == "1" or os.environ.get("FREEFALL_EXIT_WITH_APP") == "1":
        return False
    return True


def default_feed(environ: dict | None = None) -> Feed:
    env = os.environ if environ is None else environ
    if not _allow_test_feed(env):
        return Feed()
    test = env.get(TEST_FEED_ENV)
    if not test:
        return Feed()
    keys = env.get(TEST_KEYS_ENV)
    print(f"note: update feed is the local test feed {test}", file=sys.stderr)
    return Feed.loopback(test, keys_file=Path(keys) if keys else None)


def default_feeds(environ: dict | None = None) -> list[Feed]:
    """Ordered feeds for production updates: Aliyun OSS China direct mirror first,
    Starixs website mirror second, GitHub Releases last.
    Test runs with FREEFALL_UPDATE_TEST_FEED use only the local test feed."""
    env = os.environ if environ is None else environ
    if _allow_test_feed(env) and env.get(TEST_FEED_ENV):
        return [default_feed(env)]
    mirror = (env.get(MIRROR_ENV) or "").strip()
    if mirror.lower() in ("off", "0", "false", "none"):
        return [Feed()]
    if mirror:
        return [Feed.starixs_mirror(mirror), Feed()]
    return [
        Feed.starixs_mirror(OFFICIAL_OSS_BASE),
        Feed.starixs_mirror(OFFICIAL_MIRROR_BASE),
        Feed(),
    ]


# --------------------------------------------------------------------- HTTP
def _tls_context() -> ssl.SSLContext:
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:  # pragma: no cover - certifi is a pinned dependency
        return ssl.create_default_context()


def _close_response(conn: http.client.HTTPConnection, resp: http.client.HTTPResponse) -> None:
    # HTTPConnection keeps persistent responses, but getresponse() hands
    # ownership to the caller for HTTP/1.0 and Connection: close.
    try:
        conn.close()
    finally:
        if not resp.closed:
            resp.close()


def _open(
    feed: Feed,
    url: str,
    accept: str,
    timeout: float,
    *,
    range_start: int = 0,
    accept_statuses: tuple[int, ...] = (200,),
):
    """GET `url`, following redirects only to allowed hosts. Returns (conn, response)."""
    source = feed.source_label
    for _ in range(MAX_REDIRECTS + 1):
        feed.check_url(url)
        parts = urlsplit(url)
        if parts.scheme == "https":
            conn = http.client.HTTPSConnection(parts.hostname, parts.port, timeout=timeout, context=_tls_context())
        else:
            conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=timeout)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        try:
            # Minimal headers only: no cookies, no auth, no body.
            # Send Range only when actually resuming from a non-zero offset.
            conn.putrequest("GET", path, skip_accept_encoding=True)
            conn.putheader("Accept", accept)
            conn.putheader("User-Agent", USER_AGENT)
            if range_start > 0:
                conn.putheader("Range", f"bytes={range_start}-")
            conn.endheaders()
            resp = conn.getresponse()
        except (OSError, http.client.HTTPException) as exc:
            conn.close()
            raise UpdateError(_network_words(exc, source=source, timeout=timeout), recoverable=True) from None
        if resp.status in (301, 302, 303, 307, 308):
            location = resp.getheader("Location")
            _close_response(conn, resp)
            if not location:
                raise UpdateError(f"{source} sent a redirect without a destination.", recoverable=True)
            url = urljoin(url, location)
            continue
        if resp.status not in accept_statuses:
            status = resp.status
            _close_response(conn, resp)
            if status == 404:
                raise UpdateError(
                    f"The release or one of its files was not found on {source} (HTTP 404).",
                    recoverable=True,
                    status=404,
                )
            if status in (403, 429):
                raise UpdateError(
                    f"{source} refused or limited the request (HTTP {status}). Try again later.",
                    recoverable=True,
                    status=status,
                )
            raise UpdateError(f"{source} answered HTTP {status}. Try again later.", recoverable=True, status=status)
        return conn, resp
    raise UpdateError(f"Too many redirects from {source}.", recoverable=True)


def _network_words(
    exc: BaseException,
    *,
    source: str = "GitHub",
    timeout: float = TIMEOUT,
    got: int = 0,
    total: int = 0,
) -> str:
    if isinstance(exc, TimeoutError) or "timed out" in str(exc).lower():
        secs = f"{timeout:g}"
        base = f"{source} did not answer within {secs} seconds."
    elif isinstance(exc, ssl.SSLError):
        reason = getattr(exc, "reason", None) or str(exc) or type(exc).__name__
        return f"The secure connection to {source} failed ({reason}), so nothing was downloaded."
    else:
        detail = getattr(exc, "strerror", None) or str(exc) or type(exc).__name__
        detail = " ".join(str(detail).split())[:120]
        base = f"Could not reach {source} ({detail})."
    if got > 0 and total > 0:
        return f"{base} Saved {got / (1 << 20):.1f} / {total / (1 << 20):.1f} MB; retry will resume."
    return f"{base} Check your connection and try again."


def _parse_content_range(header: str | None) -> tuple[int, int, int | None] | None:
    if not header:
        return None
    m = CONTENT_RANGE.fullmatch(header.strip())
    if not m:
        return None
    start, end = int(m.group(1)), int(m.group(2))
    total = None if m.group(3) == "*" else int(m.group(3))
    if start > end or (total is not None and end >= total):
        return None
    return start, end, total


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _part_path(out_dir: Path, asset: Asset) -> Path:
    return out_dir / f".{asset.name}.{asset.sha256[:16]}.part"


def _cleanup_stale_parts(out_dir: Path, keep_name: str) -> None:
    for entry in out_dir.iterdir():
        if entry.name != keep_name and entry.name.startswith(".") and entry.name.endswith(".part"):
            try:
                entry.unlink()
            except OSError:
                pass


def fetch(feed: Feed, url: str, cap: int, accept: str = "application/octet-stream", timeout: float = TIMEOUT) -> bytes:
    source = feed.source_label
    conn, resp = _open(feed, url, accept, timeout)
    try:
        out = bytearray()
        while True:
            try:
                chunk = resp.read(65536)
            except (OSError, http.client.HTTPException) as exc:
                raise UpdateError(_network_words(exc, source=source, timeout=timeout), recoverable=True) from None
            if not chunk:
                return bytes(out)
            out += chunk
            if len(out) > cap:
                raise UpdateError(f"A file from {source} was larger than allowed, so it was refused.")
    finally:
        _close_response(conn, resp)


# ---------------------------------------------------------------- versions
def parse_version(text: str) -> tuple[int, int, int]:
    m = SEMVER.fullmatch(text.strip())
    if not m:
        raise UpdateError(f"{text!r} is not a version like 1.2.3.")
    return tuple(int(g) for g in m.groups())  # type: ignore[return-value]


def tag_version(tag: str) -> tuple[int, int, int] | None:
    m = TAG.fullmatch(tag or "")
    return tuple(int(g) for g in m.groups()) if m else None  # type: ignore[return-value]


def platform_id(system: str | None = None, machine: str | None = None) -> str:
    import platform

    system = (system or platform.system()).lower()
    machine = (machine or platform.machine()).lower()
    if system == "darwin" and machine in ("arm64", "aarch64"):
        return "macos-arm64"
    if system == "windows" and machine in ("amd64", "x86_64"):
        return "windows-x64"
    if system == "linux" and machine in ("x86_64", "amd64"):
        return "linux-x86_64"
    return f"{system}-{machine}"


# -------------------------------------------------------------------- keys
def load_keys(path: Path | None = None) -> list[bytes]:
    """Raw 32-byte Ed25519 public keys. Missing file or empty list: none.

    Format: {"schema": 1, "keys": [{"id": "2026-12", "ed25519": "<base64>"}]}"""
    path = path or KEYS_FILE
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        raise UpdateError("This build's update key file is damaged, so no update can be verified.") from None
    entries = data.get("keys") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise UpdateError("This build's update key file is damaged, so no update can be verified.")
    keys = []
    for e in entries:
        raw = e.get("ed25519") if isinstance(e, dict) else None
        try:
            key = base64.b64decode(raw or "", validate=True)
        except (binascii.Error, ValueError):
            key = b""
        if len(key) != 32:
            raise UpdateError("This build's update key file has a key that is not an Ed25519 public key.")
        keys.append(key)
    return keys


def verify_signature(manifest: bytes, signature_b64: bytes, keys: list[bytes]) -> None:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    if not keys:
        raise UpdateError("This build has no update key, so no update can be verified.")
    try:
        sig = base64.b64decode(b"".join(signature_b64.split()), validate=True)
    except (binascii.Error, ValueError):
        raise UpdateError("The update's signature is not readable, so the update was refused.") from None
    if len(sig) != 64:
        raise UpdateError("The update's signature is not readable, so the update was refused.")
    for key in keys:
        try:
            Ed25519PublicKey.from_public_bytes(key).verify(sig, manifest)
            return
        except InvalidSignature:
            continue
    raise UpdateError("The update is not signed by StarDive's update key, so it was refused.")


# ---------------------------------------------------------------- manifest
@dataclass
class Asset:
    platform: str
    name: str
    sha256: str
    size: int
    team_id: str | None = None
    publisher: str | None = None


@dataclass
class Manifest:
    version: str
    tag: str
    published: str
    notes_url: str
    assets: dict[str, Asset] = field(default_factory=dict)


def _validate_notes_url(url: str, bad: str) -> None:
    if not url:
        return
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError:
        raise UpdateError(f"{bad} (notes_url).") from None
    if not host or parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise UpdateError(f"{bad} (notes_url).")
    if parts.scheme == "https" and host in NOTES_ALLOWED_HOSTS and parts.port in (None, 443):
        return
    if parts.scheme == "http" and port is not None and _is_loopback_host(host):
        return
    raise UpdateError(f"{bad} (notes_url).")


def parse_manifest(raw: bytes) -> Manifest:
    """Schema 1 exactly (shared with the release workflow). Anything else is refused."""
    bad = "The update's manifest is not valid, so the update was refused"
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise UpdateError(f"{bad} (not JSON).") from None
    if not isinstance(data, dict) or set(data) != TOP_KEYS:
        raise UpdateError(f"{bad} (unexpected fields).")
    if data["schema"] != 1 or isinstance(data["schema"], bool):
        raise UpdateError(f"{bad} (schema {data['schema']!r}, this build reads 1).")
    version, tag = data["version"], data["tag"]
    if not isinstance(version, str) or not SEMVER.fullmatch(version) or tag != f"v{version}":
        raise UpdateError(f"{bad} (version {version!r}, tag {tag!r}).")
    for k in ("published", "notes_url"):
        if not isinstance(data[k], str):
            raise UpdateError(f"{bad} ({k}).")
    _validate_notes_url(data["notes_url"], bad)
    if not isinstance(data["assets"], dict):
        raise UpdateError(f"{bad} (assets).")
    assets = {}
    for plat, a in data["assets"].items():
        if plat not in ASSET_KEYS or not isinstance(a, dict) or set(a) != ASSET_KEYS[plat]:
            raise UpdateError(f"{bad} (asset {plat!r}).")
        name, digest, size = a["name"], a["sha256"], a["size"]
        if not isinstance(name, str) or not ASSET_NAME.fullmatch(name) or ".." in name:
            raise UpdateError(f"{bad} (asset name {name!r}).")
        if not isinstance(digest, str) or not SHA256_HEX.fullmatch(digest):
            raise UpdateError(f"{bad} (sha256 of {name}).")
        if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= MAX_ASSET_BYTES:
            raise UpdateError(f"{bad} (size of {name}).")
        extra = {k: a[k] for k in ("team_id", "publisher") if k in a}
        for k, v in extra.items():
            if v is not None and not (isinstance(v, str) and 0 < len(v) <= 200):
                raise UpdateError(f"{bad} ({k} of {name}).")
        if extra.get("team_id") is not None and not re.fullmatch(r"[A-Z0-9]{10}", extra["team_id"]):
            raise UpdateError(f"{bad} (team_id of {name}).")
        assets[plat] = Asset(plat, name, digest, size, **extra)
    return Manifest(version, tag, data["published"], data["notes_url"], assets)


# ------------------------------------------------------------------- check
@dataclass
class Found:
    """A verified, newer release for this platform."""

    manifest: Manifest
    asset: Asset
    release_url: str

    def as_json(self, current: str, feed: Feed) -> dict:
        m, a = self.manifest, self.asset
        return {
            "status": "available",
            "current": current,
            "version": m.version,
            "tag": m.tag,
            "published": m.published,
            "notes_url": self.release_url,
            "releases_url": feed.releases_page,
            "source": feed.source_id,
            "platform": a.platform,
            "asset": {
                "name": a.name,
                "size": a.size,
                "sha256": a.sha256,
                "team_id": a.team_id,
                "publisher": a.publisher,
            },
        }


def pick_release(releases: list, current: tuple[int, int, int]) -> dict | None:
    """The newest published (not draft, not prerelease) release whose tag is
    vX.Y.Z strictly newer than `current` and that carries the manifest and its
    signature. Never an older or equal one."""
    best, best_v = None, current
    for r in releases if isinstance(releases, list) else []:
        if not isinstance(r, dict) or r.get("draft") is not False or r.get("prerelease") is not False:
            continue
        v = tag_version(r.get("tag_name") if isinstance(r.get("tag_name"), str) else "")
        if v is None or v <= best_v:
            continue
        names = {a.get("name") for a in r.get("assets") or [] if isinstance(a, dict)}
        if MANIFEST_NAME in names and SIGNATURE_NAME in names:
            best, best_v = r, v
    return best


def check(
    current_version: str, platform: str | None = None, feed: Feed | None = None, timeout: float = TIMEOUT
) -> dict:
    """Check for a verified newer release (Aliyun OSS mirror, website mirror, GitHub fallback).

    Returns a JSON-able dict with `status`: available | up_to_date | no_key |
    no_build. Raises UpdateError for anything refused or failed."""
    feeds = [feed] if feed is not None else default_feeds()
    current = parse_version(current_version)
    platform = platform or platform_id()
    primary = feeds[0]
    base = {"current": current_version, "platform": platform, "releases_url": primary.releases_page}
    keys = load_keys(primary.keys_file)
    if not keys:
        # Nothing could be verified, so nothing is asked.
        return {
            **base,
            "status": "no_key",
            "message": "This build has no update key, so it cannot verify updates. Download new versions "
            "from the releases page.",
        }
    failures: list[str] = []
    last_err: UpdateError | None = None
    for idx, candidate in enumerate(feeds):
        try:
            found = _find(candidate, current, platform, keys, timeout)
            cand_base = {"current": current_version, "platform": platform, "releases_url": candidate.releases_page}
            if isinstance(found, dict):
                return {**cand_base, **found}
            return found.as_json(current_version, candidate)
        except UpdateError as exc:
            if not exc.recoverable:
                raise
            last_err = exc
            failures.append(f"{candidate.source_label}: {exc}")
            if idx == len(feeds) - 1:
                if len(feeds) == 1:
                    raise
                raise UpdateError(f"Could not check for updates ({'; '.join(failures)}).", recoverable=True) from None
    raise last_err or UpdateError("Could not reach update servers.")


def _find(feed: Feed, current: tuple[int, int, int], platform: str, keys: list[bytes], timeout: float):
    if feed.is_direct:
        return _find_direct(feed, current, platform, keys, timeout)
    raw = fetch(feed, feed.releases_api, MAX_API_BYTES, accept="application/vnd.github+json", timeout=timeout)
    try:
        releases = json.loads(raw)
    except ValueError:
        raise UpdateError(
            f"{feed.source_label}'s answer was not readable. Try again later.", recoverable=True
        ) from None
    rel = pick_release(releases, current)
    if rel is None:
        return {"status": "up_to_date", "message": "StarDive is up to date."}
    tag = rel["tag_name"]
    manifest_raw = fetch(feed, feed.asset_url(tag, MANIFEST_NAME), MAX_MANIFEST_BYTES, timeout=timeout)
    sig = fetch(feed, feed.asset_url(tag, SIGNATURE_NAME), MAX_SIGNATURE_BYTES, timeout=timeout)
    verify_signature(manifest_raw, sig, keys)  # before anything in it is trusted
    m = parse_manifest(manifest_raw)
    if feed.scheme == "https" and m.notes_url and urlsplit(m.notes_url).scheme != "https":
        raise UpdateError("The update's manifest is not valid, so the update was refused (notes_url).")
    if m.tag != tag:
        raise UpdateError(f"The signed manifest is for {m.tag}, not {tag}, so the update was refused.")
    if parse_version(m.version) <= current:
        raise UpdateError("The update would go back to an older version, so it was refused.")
    asset = m.assets.get(platform)
    if asset is None:
        return {
            "status": "no_build",
            "version": m.version,
            "message": f"StarDive {m.version} has no build for this computer ({platform}).",
        }
    return Found(m, asset, feed.download_base + f"/{feed.repo}/releases/tag/{tag}")


def _find_direct(feed: Feed, current: tuple[int, int, int], platform: str, keys: list[bytes], timeout: float):
    """Fetch and verify stardive-update.json + .sig from a direct static mirror."""
    manifest_raw = fetch(feed, feed.asset_url("", MANIFEST_NAME), MAX_MANIFEST_BYTES, timeout=timeout)
    sig = fetch(feed, feed.asset_url("", SIGNATURE_NAME), MAX_SIGNATURE_BYTES, timeout=timeout)
    verify_signature(manifest_raw, sig, keys)  # before anything in it is trusted
    m = parse_manifest(manifest_raw)
    if parse_version(m.version) <= current:
        return {"status": "up_to_date", "message": "StarDive is up to date."}
    asset = m.assets.get(platform)
    if asset is None:
        return {
            "status": "no_build",
            "version": m.version,
            "message": f"StarDive {m.version} has no build for this computer ({platform}).",
        }
    if feed.scheme == "https" and m.notes_url and urlsplit(m.notes_url).scheme != "https":
        raise UpdateError("The update's manifest is not valid, so the update was refused (notes_url).")
    return Found(m, asset, m.notes_url or feed.releases_page)


# ---------------------------------------------------------------- download
def _retry_sleep(feed: Feed, failure_index: int) -> None:
    if feed.scheme == "http":
        return
    delay = RETRY_BACKOFF[min(max(failure_index, 0), len(RETRY_BACKOFF) - 1)]
    time.sleep(delay)


def _open_part_file(part: Path, *, resume_offset: int):
    flags = (os.O_RDWR if resume_offset > 0 else os.O_WRONLY | os.O_TRUNC) | os.O_CREAT
    flags |= getattr(os, "O_BINARY", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(part, flags, 0o600)
    fh = os.fdopen(fd, "r+b" if resume_offset > 0 else "wb")
    if resume_offset > 0:
        fh.seek(resume_offset)
        fh.truncate(resume_offset)
    return fh


def _download_from_feed(
    feed: Feed,
    found: Found,
    current_version: str,
    out_dir: Path,
    timeout: float,
    progress: Callable[[int, int], None] | None,
) -> dict:
    a = found.asset
    out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    final = out_dir / a.name
    part = _part_path(out_dir, a)
    _cleanup_stale_parts(out_dir, part.name)
    if part.is_symlink():
        part.unlink()
    if part.exists():
        existing = part.stat().st_size
        if existing > a.size:
            part.unlink(missing_ok=True)
        elif existing == a.size:
            if _sha256_file(part) == a.sha256:
                os.replace(part, final)
                if progress:
                    progress(a.size, a.size)
                return {**found.as_json(current_version, feed), "status": "downloaded", "path": str(final)}
            part.unlink(missing_ok=True)

    urls = feed.download_urls(found.manifest.tag, a.name)
    last_err: UpdateError | None = None
    source = feed.source_label
    for url in urls:
        stalled_failures = 0
        segments = 0
        while segments < MAX_RESUME_SEGMENTS:
            segments += 1
            if part.is_symlink():
                part.unlink()
            offset = part.stat().st_size if part.exists() else 0
            if offset >= a.size:
                part.unlink(missing_ok=True)
                offset = 0
            accept_codes = (200, 206, 416) if offset > 0 else (200,)
            try:
                conn, resp = _open(
                    feed,
                    url,
                    "application/octet-stream",
                    timeout,
                    range_start=offset,
                    accept_statuses=accept_codes,
                )
            except UpdateError as exc:
                if not exc.recoverable:
                    part.unlink(missing_ok=True)
                    raise
                if not (exc.status == 404 and last_err is not None and last_err.status != 404):
                    last_err = exc
                # Permanent per-URL misses (404/403/410) fail over immediately to the next URL/feed.
                if exc.status in (403, 404, 410):
                    break
                stalled_failures += 1
                if stalled_failures >= MAX_DOWNLOAD_RETRIES:
                    break
                _retry_sleep(feed, stalled_failures - 1)
                continue

            if resp.status == 416:
                _close_response(conn, resp)
                part.unlink(missing_ok=True)
                stalled_failures += 1
                if stalled_failures >= MAX_DOWNLOAD_RETRIES:
                    last_err = UpdateError(
                        f"{source} rejected the resume range (HTTP 416). Try again.",
                        recoverable=True,
                        status=416,
                    )
                    break
                continue

            resumed = False
            start_offset = 0
            if offset > 0 and resp.status == 206:
                cr = _parse_content_range(resp.getheader("Content-Range"))
                if cr is None or cr[0] != offset or (cr[2] is not None and cr[2] != a.size):
                    _close_response(conn, resp)
                    part.unlink(missing_ok=True)
                    stalled_failures += 1
                    if stalled_failures >= MAX_DOWNLOAD_RETRIES:
                        last_err = UpdateError(
                            f"{source} returned an invalid Content-Range header while resuming.",
                            recoverable=True,
                        )
                        break
                    continue
                resumed = True
                start_offset = offset
            else:
                decl = resp.getheader("Content-Length")
                if decl and decl.isdigit() and int(decl) > a.size:
                    _close_response(conn, resp)
                    part.unlink(missing_ok=True)
                    raise UpdateError(
                        "The download was larger than the signed manifest says, so it was refused and deleted."
                    )

            got = start_offset
            digest = None if resumed else hashlib.sha256()
            decl_cl = resp.getheader("Content-Length")
            expected_segment = int(decl_cl) if (decl_cl and decl_cl.isdigit()) else None
            stream_exc: UpdateError | None = None
            try:
                with _open_part_file(part, resume_offset=start_offset) as fh:
                    if resumed and progress:
                        progress(got, a.size)
                    while True:
                        try:
                            chunk = resp.read(1 << 20)
                        except (OSError, http.client.HTTPException) as exc:
                            fh.flush()
                            stream_exc = UpdateError(
                                _network_words(exc, source=source, timeout=timeout, got=got, total=a.size),
                                recoverable=True,
                            )
                            break
                        if not chunk:
                            break
                        got += len(chunk)
                        if got > a.size:
                            raise UpdateError(
                                "The download was larger than the signed manifest says, so it was refused and deleted."
                            )
                        if digest is not None:
                            digest.update(chunk)
                        fh.write(chunk)
                        if progress:
                            progress(got, a.size)
                    fh.flush()
            except UpdateError:
                part.unlink(missing_ok=True)
                raise
            finally:
                _close_response(conn, resp)

            if got == 0:
                part.unlink(missing_ok=True)

            if stream_exc is not None:
                last_err = stream_exc
                if got > start_offset:
                    stalled_failures = 0
                else:
                    stalled_failures += 1
                if stalled_failures >= MAX_DOWNLOAD_RETRIES:
                    break
                _retry_sleep(feed, stalled_failures - 1)
                continue

            if got < a.size:
                # A 200 OK response whose declared Content-Length finished below a.size means the file
                # hosted at this URL is genuinely truncated; discard it and fail over immediately.
                if resp.status == 200 and expected_segment is not None and got == expected_segment:
                    part.unlink(missing_ok=True)
                    last_err = UpdateError(
                        f"The download from {source} stopped early ({got} of {a.size} bytes). Try again.",
                        recoverable=True,
                    )
                    break
                last_err = UpdateError(
                    f"The download from {source} stopped early ({got / (1 << 20):.1f} / {a.size / (1 << 20):.1f} MB "
                    "saved; retry will resume).",
                    recoverable=True,
                )
                if got > start_offset:
                    stalled_failures = 0
                else:
                    stalled_failures += 1
                if stalled_failures >= MAX_DOWNLOAD_RETRIES:
                    break
                _retry_sleep(feed, stalled_failures - 1)
                continue

            actual_sha = _sha256_file(part) if digest is None else digest.hexdigest()
            if actual_sha != a.sha256:
                part.unlink(missing_ok=True)
                raise UpdateError(
                    "The download does not match the signed manifest (SHA-256), so it was refused and deleted."
                )
            os.replace(part, final)
            return {**found.as_json(current_version, feed), "status": "downloaded", "path": str(final)}
    raise last_err or UpdateError("Download failed.", recoverable=True)


def download(
    current_version: str,
    to_dir: str | Path,
    platform: str | None = None,
    feed: Feed | None = None,
    timeout: float | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> dict:
    """Check again, then stream the installer into `to_dir` with HTTP Range
    resume, automatic retries, the manifest's size as a hard cap, and keep it
    only when its SHA-256 matches. Writes nothing outside `to_dir`."""
    feeds = [feed] if feed is not None else default_feeds()
    current = parse_version(current_version)
    platform = platform or platform_id()
    keys = load_keys(feeds[0].keys_file)
    if not keys:
        raise UpdateError("This build has no update key, so it cannot verify updates.")
    check_timeout = TIMEOUT if timeout is None else timeout
    dl_timeout = DOWNLOAD_TIMEOUT if timeout is None else timeout
    out_dir = Path(to_dir)
    failures: list[str] = []
    last_err: UpdateError | None = None
    for idx, candidate in enumerate(feeds):
        try:
            found = _find(candidate, current, platform, keys, check_timeout)
            if isinstance(found, dict):
                raise UpdateError(found["message"])
            return _download_from_feed(candidate, found, current_version, out_dir, dl_timeout, progress)
        except UpdateError as exc:
            if not exc.recoverable:
                raise
            last_err = exc
            failures.append(f"{candidate.source_label}: {exc}")
            if idx == len(feeds) - 1:
                if len(feeds) == 1:
                    raise
                raise UpdateError(f"Could not download update ({'; '.join(failures)}).", recoverable=True) from None
    raise last_err or UpdateError("Could not download update.")


# --------------------------------------------------------------------- CLI
def _default_releases_page() -> str:
    try:
        return default_feeds()[0].releases_page
    except UpdateError:
        return OFFICIAL_MIRROR_NOTES


def _pick_combined_update(
    current: str,
    platform: str | None,
    *,
    shell_version: str,
    deps_sha256: str,
    patch_root: Path | None,
    feed: Feed | None = None,
    windows_desktop: bool = False,
) -> dict:
    """Check full installers and signed brain hotfixes, routing to a ~1 MB hotfix whenever eligible."""
    from freefall import hotfix

    status = hotfix.runtime_status(patch_root=patch_root)
    eff_shell = shell_version or status["bundled_version"] or current
    eff_deps = deps_sha256 or status["deps_sha256"]
    eff_current = current
    if status["patch_version"] and hotfix.parse_version4(status["patch_version"]) > hotfix.parse_version4(eff_current):
        eff_current = status["patch_version"]

    # Always check full installer feed (compare using the base 3-part tuple when current is a 4-part hotfix).
    cur4 = hotfix.parse_version4(eff_current)
    base_current_3 = f"{cur4[0]}.{cur4[1]}.{cur4[2]}"
    installer_err: UpdateError | None = None
    installer_out: dict | None = None
    try:
        if windows_desktop:
            # The root manifest serves the CLI MSI and brain hotfixes. Only
            # full Windows GUI installers have their own signed EXE channel.
            if platform != "windows-x64" or feed is not None:
                raise UpdateError("Unexpected Windows desktop update channel")
            desktop = Feed.starixs_mirror(OFFICIAL_OSS_BASE + "/windows")
            try:
                installer_out = check(base_current_3, platform, feed=desktop)
            except UpdateError as exc:
                if not exc.recoverable:
                    raise
                mirror = Feed.starixs_mirror(OFFICIAL_MIRROR_BASE + "/windows")
                installer_out = check(base_current_3, platform, feed=mirror)
            if installer_out.get("status") == "available":
                asset = installer_out.get("asset") or {}
                if (
                    asset.get("name") != "StarDive-windows-x64.exe"
                    or asset.get("publisher") != "Beijing Starixs Technology Co., Ltd"
                ):
                    raise UpdateError("Unexpected Windows installer or publisher")
        else:
            installer_out = check(base_current_3, platform, feed=feed)
    except UpdateError as exc:
        if not exc.recoverable:
            raise
        installer_err = exc

    hotfix_out = hotfix.check_hotfix(
        eff_current,
        shell_version=eff_shell,
        deps_sha256=eff_deps,
        platform=platform,
        feed=feed,
    )

    hotfix_available = hotfix_out.get("status") == "available"
    installer_available = (
        installer_out is not None
        and installer_out.get("status") == "available"
        and hotfix.parse_version4(installer_out["version"]) > cur4
    )

    if hotfix_available:
        # Prefer fast hotfix whenever it is at least as new as the full installer (or no full installer is newer).
        if not installer_available or hotfix.parse_version4(hotfix_out["version"]) >= hotfix.parse_version4(
            installer_out["version"]
        ):
            return hotfix_out

    if installer_out is not None:
        if installer_out.get("status") == "available":
            installer_out = {**installer_out, "kind": "installer", "current": eff_current}
        elif installer_out.get("status") == "up_to_date":
            installer_out = {**installer_out, "current": eff_current}
        return installer_out

    if installer_err is not None:
        raise installer_err
    return {"status": "up_to_date", "current": eff_current, "message": "StarDive is up to date."}


def cmd_update(args) -> int:
    """`stardive update check|download|apply-hotfix|hotfix-status|hotfix-health --json`: one JSON object on stdout."""
    as_json = getattr(args, "json", False)
    current = args.current or _own_version()
    patch_root_arg = getattr(args, "patch_root", None)
    patch_root = Path(patch_root_arg).expanduser() if patch_root_arg else None
    shell_version = getattr(args, "shell_version", None) or ""
    deps_sha256 = getattr(args, "deps_sha256", None) or ""
    try:
        if args.update_cmd == "check":
            if getattr(args, "include_hotfix", False):
                out = _pick_combined_update(
                    current,
                    args.platform,
                    shell_version=shell_version,
                    deps_sha256=deps_sha256,
                    patch_root=patch_root,
                )
            else:
                out = check(current, args.platform)
        elif args.update_cmd == "download":
            report = None
            if getattr(args, "progress", False):
                step = {"last": -1}

                def report(got: int, total: int) -> None:
                    pct = got * 100 // max(total, 1)
                    if pct != step["last"]:
                        step["last"] = pct
                        print(json.dumps({"progress": got, "total": total}), file=sys.stderr, flush=True)

            out = download(current, args.to, args.platform, progress=report)
        elif args.update_cmd == "apply-hotfix":
            from freefall import hotfix

            status = hotfix.runtime_status(patch_root=patch_root)
            eff_shell = shell_version or status["bundled_version"] or current
            eff_deps = deps_sha256 or status["deps_sha256"]
            eff_current = current
            if status["patch_version"] and hotfix.parse_version4(status["patch_version"]) > hotfix.parse_version4(
                eff_current
            ):
                eff_current = status["patch_version"]
            report = None
            if getattr(args, "progress", False):
                step = {"last": -1}

                def report(got: int, total: int) -> None:
                    pct = got * 100 // max(total, 1)
                    if pct != step["last"]:
                        step["last"] = pct
                        print(json.dumps({"progress": got, "total": total}), file=sys.stderr, flush=True)

            out = hotfix.download_and_apply(
                eff_current,
                shell_version=eff_shell,
                deps_sha256=eff_deps,
                patch_root=patch_root,
                platform=args.platform,
                progress=report,
            )
        elif args.update_cmd == "hotfix-status":
            from freefall import hotfix

            out = {"status": "ok", **hotfix.runtime_status(patch_root=patch_root)}
        elif args.update_cmd == "hotfix-health":
            from freefall import hotfix

            if getattr(args, "clear", False):
                out = hotfix.clear_patch(patch_root=patch_root)
            else:
                out = hotfix.record_health(patch_root=patch_root, ok=bool(getattr(args, "ok", False)))
        else:
            raise UpdateError(f"Unknown update subcommand: {args.update_cmd}")
    except UpdateError as exc:
        # The releases page, so the app can offer "View releases".
        out = {
            "status": "error",
            "current": current,
            "error": str(exc),
            "releases_url": _default_releases_page(),
        }
    if as_json:
        print(json.dumps(out, sort_keys=True))
    else:
        message = out.get("error") or out.get("message") or _sentence(out)
        try:
            print(message)
        except UnicodeEncodeError:
            # A Windows pipe may not represent every character in the download path.
            encoding = sys.stdout.encoding
            print(message.encode(encoding, errors="backslashreplace").decode(encoding))
    return 1 if out["status"] == "error" else 0


def _sentence(out: dict) -> str:
    if out["status"] == "downloaded":
        return f"StarDive {out['version']} downloaded and verified: {out['path']}"
    if out["status"] == "applied":
        return f"StarDive hotfix {out['version']} applied and verified: {out['patch_dir']}"
    if out.get("version"):
        return f"StarDive {out['version']} is available (you have {out['current']}). Notes: {out.get('notes_url', '')}"
    return json.dumps(out, ensure_ascii=False)


def _own_version() -> str:
    from . import __version__

    return __version__


def add_parser(sub) -> None:
    u = sub.add_parser("update", help="check official mirrors or GitHub for a signed newer release, or download it")
    usub = u.add_subparsers(dest="update_cmd", required=True)
    for name, text in (
        ("check", "say whether a verified newer release exists"),
        ("download", "download the installer with resume and verify it; prints its path"),
        ("apply-hotfix", "download, verify, and activate a signed pure-Python brain hotfix"),
        ("hotfix-status", "report bundled version, active hotfix version, and dependency lock hash"),
        ("hotfix-health", "record startup health for the active hotfix or roll it back"),
    ):
        sp = usub.add_parser(name, help=text)
        sp.add_argument("--json", action="store_true", help="print one JSON object")
        sp.add_argument("--current", help="the installed version (default: this brain's)")
        sp.add_argument("--platform", choices=PLATFORMS, help="default: this computer")
        sp.add_argument("--patch-root", help="directory storing verified brain hotfixes")
        if name in ("check", "apply-hotfix"):
            sp.add_argument("--shell-version", help="native app shell version (default: bundled manifest)")
            sp.add_argument("--deps-sha256", help="bundled dependency lock SHA-256")
        if name == "check":
            sp.add_argument(
                "--include-hotfix",
                action="store_true",
                help="also check signed brain hotfix manifest and prefer eligible hotfix updates",
            )
        if name == "download":
            sp.add_argument("--to", required=True, metavar="DIR", help="folder for the verified file (created 0700)")
            sp.add_argument("--progress", action="store_true", help="JSON progress lines on stderr")
        if name == "apply-hotfix":
            sp.add_argument("--progress", action="store_true", help="JSON progress lines on stderr")
        if name == "hotfix-health":
            grp = sp.add_mutually_exclusive_group(required=True)
            grp.add_argument("--ok", action="store_true", help="mark active hotfix as healthy")
            grp.add_argument("--failed", action="store_true", help="record a startup failure (rolls back after 2)")
            grp.add_argument("--clear", action="store_true", help="deactivate active hotfix immediately")
        sp.set_defaults(func=cmd_update)
