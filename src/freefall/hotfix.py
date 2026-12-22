"""Ed25519-signed dynamic brain hot-updates (pure Python overlay, zero bundle mutation).

A full StarDive installer (~280 MB on macOS, ~240 MB on Windows) is mostly
immutable runtime assets (CPython, locked wheels, SenseVoice speech model).
Most day-to-day fixes touch only pure-Python modules under ``src/freefall/``
(~1 MB compressed).

This module implements a sidecar signed manifest (``stardive-hotfix.json`` +
``stardive-hotfix.json.sig``) verified against the exact same offline Ed25519
public keys in ``update_keys.json`` as full installer updates:

- Existing clients (<= 0.0.12) ignore the sidecar and continue reading schema-1
  ``stardive-update.json`` with zero breakage.
- New clients check both manifests. When a verified hotfix matches the running
  native shell (``shell_version >= min_shell_version``) and exact locked
  dependency hash (``deps_sha256[platform] == bundled_deps_sha256``), they
  download and extract the ~1 MB pure-Python overlay into the user's private
  patch directory without touching the signed ``.app`` bundle or installation
  folder.
- Native binaries (``.so``, ``.dylib``, ``.pyd``, ``.dll``, ``.exe``), symlinks,
  and path traversal entries are refused during extraction.
- Repeated startup failures automatically roll back to the bundled brain.
"""

from __future__ import annotations

import gzip
import io
import json
import os
import re
import shutil
import tarfile
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from freefall import update
from freefall.update import ASSET_NAME, SHA256_HEX, Feed, UpdateError

HOTFIX_MANIFEST_NAME = "stardive-hotfix.json"
HOTFIX_SIGNATURE_NAME = HOTFIX_MANIFEST_NAME + ".sig"
HOTFIX_TOP_KEYS = {
    "schema",
    "version",
    "tag",
    "published",
    "notes_url",
    "min_shell_version",
    "deps_sha256",
    "asset",
}
HOTFIX_ASSET_KEYS = {"name", "sha256", "size"}
MAX_HOTFIX_BYTES = 32 * 1024 * 1024  # pure-Python brain bundle is ~1-2 MB
MAX_ACTIVE_BYTES = 64 * 1024
MAX_PATCH_FAILURES = 2
FORBIDDEN_SUFFIXES = frozenset({".so", ".dylib", ".pyd", ".dll", ".exe", ".com", ".bat", ".cmd", ".ps1"})

# 3-part (X.Y.Z) or 4-part (X.Y.Z.P) numeric release/hotfix versions.
HOTFIX_VERSION_RE = re.compile(r"(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})(?:\.(0|[1-9]\d{0,5}))?")


def parse_version4(text: str) -> tuple[int, int, int, int]:
    """Parse ``X.Y.Z`` or ``X.Y.Z.P`` into a 4-tuple for strict ordering."""
    m = HOTFIX_VERSION_RE.fullmatch((text or "").strip())
    if not m:
        raise UpdateError(f"{text!r} is not a valid version (expected X.Y.Z or X.Y.Z.P).")
    a, b, c = int(m.group(1)), int(m.group(2)), int(m.group(3))
    d = int(m.group(4)) if m.group(4) is not None else 0
    return (a, b, c, d)


def default_patch_root() -> Path:
    env = (os.environ.get("STARDIVE_PATCH_ROOT") or "").strip()
    if env:
        return Path(env).expanduser()
    import sys

    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "StarDive" / "brain-patches"
    if sys.platform == "win32":
        return Path.home() / ".stardive" / "brain-patches"
    return Path.home() / ".local" / "share" / "stardive" / "brain-patches"


def bundled_manifest_path(brain_dir: Path | None = None) -> Path | None:
    if brain_dir is not None:
        p = brain_dir / "manifest.json"
        return p if p.is_file() else None
    import sys

    candidate = Path(sys.prefix).parent / "manifest.json"
    return candidate if candidate.is_file() else None


def read_bundled_runtime(brain_dir: Path | None = None) -> dict[str, str]:
    """Return bundled ``version`` and ``deps_sha256`` from ``brain/manifest.json``."""
    mpath = bundled_manifest_path(brain_dir)
    if mpath is None or mpath.is_symlink():
        return {
            "version": (os.environ.get("STARDIVE_BUNDLED_VERSION") or "").strip(),
            "deps_sha256": (os.environ.get("STARDIVE_BUNDLED_DEPS_SHA256") or "").strip(),
        }
    try:
        data = json.loads(mpath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": "", "deps_sha256": ""}
    if not isinstance(data, dict):
        return {"version": "", "deps_sha256": ""}
    ff = data.get("freefall")
    version = ff.get("version", "") if isinstance(ff, dict) else ""
    deps_sha = data.get("deps_sha256", "")
    return {
        "version": version if isinstance(version, str) else "",
        "deps_sha256": deps_sha if isinstance(deps_sha, str) else "",
    }


def _load_active(patch_root: Path) -> dict | None:
    active_path = patch_root / "active.json"
    if not active_path.is_file() or active_path.is_symlink():
        return None
    try:
        if active_path.stat().st_size > MAX_ACTIVE_BYTES:
            return None
        data = json.loads(active_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _save_active(patch_root: Path, data: dict) -> None:
    patch_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    active_path = patch_root / "active.json"
    raw = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
    with tempfile.NamedTemporaryFile(dir=patch_root, prefix=".active-", suffix=".tmp", delete=False) as fh:
        fh.write(raw)
        tmp_name = fh.name
    try:
        if os.name != "nt":
            os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, active_path)
    finally:
        Path(tmp_name).unlink(missing_ok=True)


def runtime_status(patch_root: Path | None = None, brain_dir: Path | None = None) -> dict:
    """Inspect bundled runtime + active hotfix overlay state."""
    root = patch_root or default_patch_root()
    bundled = read_bundled_runtime(brain_dir)
    base_version = bundled["version"]
    deps_sha = bundled["deps_sha256"]
    active = _load_active(root)
    active_version: str | None = None
    active_healthy = False
    active_failures = 0
    if (
        active is not None
        and active.get("schema") == 1
        and base_version
        and deps_sha
        and active.get("base_version") == base_version
        and active.get("deps_sha256") == deps_sha
    ):
        failures = active.get("failures", 0)
        if isinstance(failures, int) and not isinstance(failures, bool) and failures < MAX_PATCH_FAILURES:
            pv = active.get("patch_version")
            rel = active.get("path")
            if isinstance(pv, str) and isinstance(rel, str) and (root / rel / "freefall" / "__init__.py").is_file():
                try:
                    if parse_version4(pv) > parse_version4(base_version):
                        active_version = pv
                        active_healthy = bool(active.get("healthy"))
                        active_failures = failures
                except UpdateError:
                    pass
    effective = active_version or base_version or update._own_version()
    return {
        "bundled_version": base_version,
        "deps_sha256": deps_sha,
        "patch_version": active_version,
        "effective_version": effective,
        "patch_healthy": active_healthy,
        "patch_failures": active_failures,
        "patch_root": str(root),
    }


# ------------------------------------------------------------------ manifest


@dataclass(frozen=True)
class HotfixAsset:
    name: str
    sha256: str
    size: int


@dataclass(frozen=True)
class HotfixManifest:
    version: str
    tag: str
    published: str
    notes_url: str
    min_shell_version: str
    deps_sha256: dict[str, str]
    asset: HotfixAsset


def parse_hotfix_manifest(raw: bytes) -> HotfixManifest:
    """Validate schema-1 ``stardive-hotfix.json`` strictly."""
    bad = "The hotfix manifest is not valid, so the update was refused"
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise UpdateError(f"{bad} (not JSON).") from None
    if not isinstance(data, dict) or set(data) != HOTFIX_TOP_KEYS:
        raise UpdateError(f"{bad} (unexpected fields).")
    if data["schema"] != 1 or isinstance(data["schema"], bool):
        raise UpdateError(f"{bad} (schema {data['schema']!r}, this build reads 1).")
    version, tag = data["version"], data["tag"]
    if not isinstance(version, str) or not HOTFIX_VERSION_RE.fullmatch(version) or tag != f"v{version}":
        raise UpdateError(f"{bad} (version {version!r}, tag {tag!r}).")
    min_shell = data["min_shell_version"]
    if not isinstance(min_shell, str) or not update.SEMVER.fullmatch(min_shell):
        raise UpdateError(f"{bad} (min_shell_version {min_shell!r}).")
    for k in ("published", "notes_url"):
        if not isinstance(data[k], str):
            raise UpdateError(f"{bad} ({k}).")
    deps = data["deps_sha256"]
    if not isinstance(deps, dict) or not deps:
        raise UpdateError(f"{bad} (deps_sha256).")
    clean_deps: dict[str, str] = {}
    for plat, digest in deps.items():
        if plat not in update.PLATFORMS or not isinstance(digest, str) or not SHA256_HEX.fullmatch(digest):
            raise UpdateError(f"{bad} (deps_sha256[{plat!r}]).")
        clean_deps[plat] = digest
    a = data["asset"]
    if not isinstance(a, dict) or set(a) != HOTFIX_ASSET_KEYS:
        raise UpdateError(f"{bad} (asset).")
    name, digest, size = a["name"], a["sha256"], a["size"]
    if not isinstance(name, str) or not ASSET_NAME.fullmatch(name) or ".." in name or not name.endswith(".tar.gz"):
        raise UpdateError(f"{bad} (asset name {name!r}).")
    if not isinstance(digest, str) or not SHA256_HEX.fullmatch(digest):
        raise UpdateError(f"{bad} (asset sha256).")
    if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= MAX_HOTFIX_BYTES:
        raise UpdateError(f"{bad} (asset size).")
    return HotfixManifest(
        version=version,
        tag=tag,
        published=data["published"],
        notes_url=data["notes_url"],
        min_shell_version=min_shell,
        deps_sha256=clean_deps,
        asset=HotfixAsset(name=name, sha256=digest, size=size),
    )


def is_eligible(
    manifest: HotfixManifest,
    *,
    shell_version: str,
    current_version: str,
    platform: str,
    deps_sha256: str,
) -> tuple[bool, str]:
    """Return ``(eligible, reason)`` for applying ``manifest`` on this installation."""
    if parse_version4(manifest.version) <= parse_version4(current_version):
        return False, "up_to_date"
    if not shell_version:
        return False, "missing_shell_version"
    if parse_version4(shell_version) < parse_version4(manifest.min_shell_version):
        return False, f"requires shell >= {manifest.min_shell_version}"
    expected_deps = manifest.deps_sha256.get(platform)
    if not expected_deps or not deps_sha256 or deps_sha256.lower() != expected_deps.lower():
        return False, "dependency_lock_changed"
    return True, "ok"


# --------------------------------------------------------------- pack / extract


def _declared_package_data(repo_root: Path) -> set[str]:
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        return {"tested_models.json", "update_keys.json", "model_picks.json"}
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    patterns = data.get("tool", {}).get("setuptools", {}).get("package-data", {}).get("freefall", [])
    return {str(p) for p in patterns if isinstance(p, str)}


def build_brain_archive(repo_root: Path, out_path: Path, version: str) -> dict:
    """Create a deterministic, pure-Python ``stardive-brain-<version>.tar.gz`` archive."""
    parse_version4(version)
    pkg_root = repo_root / "src" / "freefall"
    if not (pkg_root / "__init__.py").is_file():
        raise ValueError(f"missing src/freefall/__init__.py under {repo_root}")
    allowed_data = _declared_package_data(repo_root)
    files: list[tuple[Path, str]] = []
    for path in sorted(pkg_root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        rel_parts = path.relative_to(pkg_root).parts
        if "__pycache__" in rel_parts or any(part.startswith(".") for part in rel_parts):
            continue
        if path.suffix.lower() in FORBIDDEN_SUFFIXES or path.suffix.lower() in (".pyc", ".pyo"):
            continue
        rel_posix = "/".join(rel_parts)
        if path.suffix == ".py" or rel_posix in allowed_data:
            files.append((path, f"freefall/{rel_posix}"))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    try:
        with tmp_path.open("wb") as raw_fh:
            with gzip.GzipFile(filename="", mode="wb", fileobj=raw_fh, compresslevel=9, mtime=0) as gz_fh:
                with tarfile.open(fileobj=gz_fh, mode="w", format=tarfile.PAX_FORMAT) as tf:
                    for src_file, arcname in files:
                        raw = src_file.read_bytes()
                        if arcname == "freefall/__init__.py":
                            text = raw.decode("utf-8")
                            patched, n = re.subn(
                                r'^__version__\s*=\s*["\'][^"\']+["\']',
                                f'__version__ = "{version}"',
                                text,
                                count=1,
                                flags=re.M,
                            )
                            if n != 1:
                                raise ValueError("could not locate __version__ in src/freefall/__init__.py")
                            raw = patched.encode("utf-8")
                        info = tarfile.TarInfo(name=arcname)
                        info.size = len(raw)
                        info.mode = 0o644
                        info.mtime = 0
                        info.uid = 0
                        info.gid = 0
                        info.uname = ""
                        info.gname = ""
                        tf.addfile(info, io.BytesIO(raw))
        os.replace(tmp_path, out_path)
    finally:
        tmp_path.unlink(missing_ok=True)

    size = out_path.stat().st_size
    if size > MAX_HOTFIX_BYTES:
        out_path.unlink(missing_ok=True)
        raise ValueError(f"brain archive {out_path.name} ({size} bytes) exceeds limit {MAX_HOTFIX_BYTES}")
    return {
        "name": out_path.name,
        "size": size,
        "sha256": update._sha256_file(out_path),
        "files": len(files),
    }


def extract_brain_archive(archive_path: Path, dest_dir: Path) -> int:
    """Safely extract a verified pure-Python brain tarball into ``dest_dir``."""
    dest_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    resolved_dest = dest_dir.resolve()
    count = 0
    with tarfile.open(archive_path, "r:gz") as tf:
        for member in tf.getmembers():
            if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                raise UpdateError(f"Hotfix archive contains forbidden link/special file: {member.name}")
            if member.isdir():
                continue
            if not member.isfile():
                raise UpdateError(f"Hotfix archive contains unsupported entry: {member.name}")
            rel = Path(member.name)
            if rel.is_absolute() or ".." in rel.parts or not rel.parts or rel.parts[0] != "freefall":
                raise UpdateError(f"Hotfix archive contains unexpected path: {member.name}")
            if rel.suffix.lower() in FORBIDDEN_SUFFIXES:
                raise UpdateError(f"Hotfix archive contains forbidden binary file: {member.name}")
            target = (resolved_dest / rel).resolve()
            if resolved_dest not in target.parents:
                raise UpdateError(f"Hotfix archive escapes target folder: {member.name}")
            target.parent.mkdir(parents=True, exist_ok=True)
            src_fh = tf.extractfile(member)
            if src_fh is None:
                raise UpdateError(f"Hotfix archive entry could not be read: {member.name}")
            with src_fh:
                data = src_fh.read()
            target.write_bytes(data)
            count += 1
    if not (resolved_dest / "freefall" / "__init__.py").is_file():
        raise UpdateError("Hotfix archive is missing freefall/__init__.py.")
    return count


# --------------------------------------------------------------- check & apply


@dataclass
class FoundHotfix:
    manifest: HotfixManifest
    release_url: str

    def as_json(self, current: str, platform: str, feed: Feed) -> dict:
        m = self.manifest
        a = m.asset
        return {
            "status": "available",
            "kind": "brain_patch",
            "current": current,
            "version": m.version,
            "tag": m.tag,
            "published": m.published,
            "notes_url": self.release_url,
            "releases_url": feed.releases_page,
            "source": feed.source_id,
            "platform": platform,
            "min_shell_version": m.min_shell_version,
            "asset": {
                "name": a.name,
                "size": a.size,
                "sha256": a.sha256,
                "team_id": None,
                "publisher": None,
            },
        }


def _fetch_hotfix_manifest(feed: Feed, keys: list[bytes], timeout: float) -> tuple[HotfixManifest, str] | None:
    """Fetch & Ed25519-verify ``stardive-hotfix.json`` from ``feed``.

    Returns ``None`` on HTTP 404 (no hotfix published on this mirror yet).
    Tampered signatures always raise a non-recoverable ``UpdateError`` (fail closed).
    """
    if feed.is_direct:
        try:
            raw = update.fetch(
                feed, feed.asset_url("", HOTFIX_MANIFEST_NAME), update.MAX_MANIFEST_BYTES, timeout=timeout
            )
            sig = update.fetch(
                feed, feed.asset_url("", HOTFIX_SIGNATURE_NAME), update.MAX_SIGNATURE_BYTES, timeout=timeout
            )
        except UpdateError as exc:
            if exc.status == 404:
                return None
            raise
        update.verify_signature(raw, sig, keys)
        m = parse_hotfix_manifest(raw)
        return m, m.notes_url or feed.releases_page

    # GitHub Releases fallback: find newest published release carrying hotfix manifest + sig.
    raw_list = update.fetch(
        feed, feed.releases_api, update.MAX_API_BYTES, accept="application/vnd.github+json", timeout=timeout
    )
    try:
        releases = json.loads(raw_list)
    except ValueError:
        raise UpdateError(
            f"{feed.source_label}'s answer was not readable. Try again later.", recoverable=True
        ) from None
    best, best_v = None, (0, 0, 0, 0)
    for r in releases if isinstance(releases, list) else []:
        if not isinstance(r, dict) or r.get("draft") is not False or r.get("prerelease") is not False:
            continue
        tag = r.get("tag_name")
        if not isinstance(tag, str) or not tag.startswith("v"):
            continue
        try:
            v = parse_version4(tag[1:])
        except UpdateError:
            continue
        names = {a.get("name") for a in r.get("assets") or [] if isinstance(a, dict)}
        if HOTFIX_MANIFEST_NAME in names and HOTFIX_SIGNATURE_NAME in names and v > best_v:
            best, best_v = r, v
    if best is None:
        return None
    tag = best["tag_name"]
    raw = update.fetch(feed, feed.asset_url(tag, HOTFIX_MANIFEST_NAME), update.MAX_MANIFEST_BYTES, timeout=timeout)
    sig = update.fetch(feed, feed.asset_url(tag, HOTFIX_SIGNATURE_NAME), update.MAX_SIGNATURE_BYTES, timeout=timeout)
    update.verify_signature(raw, sig, keys)
    m = parse_hotfix_manifest(raw)
    if m.tag != tag:
        raise UpdateError(f"The signed hotfix manifest is for {m.tag}, not {tag}, so the update was refused.")
    return m, feed.download_base + f"/{feed.repo}/releases/tag/{tag}"


def check_hotfix(
    current_version: str,
    *,
    shell_version: str,
    deps_sha256: str,
    platform: str | None = None,
    feed: Feed | None = None,
    timeout: float = update.TIMEOUT,
) -> dict:
    """Check official mirrors for an eligible, Ed25519-signed brain hotfix."""
    feeds = [feed] if feed is not None else update.default_feeds()
    parse_version4(current_version)
    plat = platform or update.platform_id()
    keys = update.load_keys(feeds[0].keys_file)
    if not keys:
        return {"status": "no_key", "current": current_version, "platform": plat}

    for candidate in feeds:
        try:
            got = _fetch_hotfix_manifest(candidate, keys, timeout)
        except UpdateError as exc:
            if not exc.recoverable:
                raise
            continue
        if got is None:
            continue
        manifest, rel_url = got
        ok, reason = is_eligible(
            manifest,
            shell_version=shell_version,
            current_version=current_version,
            platform=plat,
            deps_sha256=deps_sha256,
        )
        if not ok:
            return {
                "status": "up_to_date" if reason == "up_to_date" else "ineligible",
                "reason": reason,
                "version": manifest.version,
                "current": current_version,
                "platform": plat,
                "source": candidate.source_id,
            }
        return FoundHotfix(manifest, rel_url).as_json(current_version, plat, candidate)
    return {"status": "none", "current": current_version, "platform": plat}


def download_and_apply(
    current_version: str,
    *,
    shell_version: str,
    deps_sha256: str,
    patch_root: Path | None = None,
    platform: str | None = None,
    feed: Feed | None = None,
    timeout: float | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> dict:
    """Download, verify, safely extract, and activate a signed brain hotfix."""
    feeds = [feed] if feed is not None else update.default_feeds()
    parse_version4(current_version)
    plat = platform or update.platform_id()
    keys = update.load_keys(feeds[0].keys_file)
    if not keys:
        raise UpdateError("This build has no update key, so it cannot verify hotfix updates.")
    root = patch_root or default_patch_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    dl_dir = root / "downloads"
    check_timeout = update.TIMEOUT if timeout is None else timeout
    dl_timeout = update.DOWNLOAD_TIMEOUT if timeout is None else timeout

    failures: list[str] = []
    for idx, candidate in enumerate(feeds):
        try:
            got = _fetch_hotfix_manifest(candidate, keys, check_timeout)
            if got is None:
                failures.append(f"{candidate.source_label}: no hotfix manifest")
                continue
            manifest, rel_url = got
            ok, reason = is_eligible(
                manifest,
                shell_version=shell_version,
                current_version=current_version,
                platform=plat,
                deps_sha256=deps_sha256,
            )
            if not ok:
                raise UpdateError(f"Hotfix {manifest.version} is not eligible for this installation ({reason}).")
            asset_obj = update.Asset(
                platform=plat,
                name=manifest.asset.name,
                sha256=manifest.asset.sha256,
                size=manifest.asset.size,
            )
            manifest_shim = update.Manifest(
                version=manifest.version,
                tag=manifest.tag,
                published=manifest.published,
                notes_url=manifest.notes_url,
                assets={plat: asset_obj},
            )
            found_shim = update.Found(manifest_shim, asset_obj, rel_url)
            downloaded = update._download_from_feed(
                candidate, found_shim, current_version, dl_dir, dl_timeout, progress
            )
            archive_path = Path(downloaded["path"])
            versions_dir = root / "versions"
            versions_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            staging_dir = Path(tempfile.mkdtemp(prefix=f".staging-{manifest.version}-", dir=versions_dir))
            final_dir = versions_dir / manifest.version
            try:
                file_count = extract_brain_archive(archive_path, staging_dir)
                if final_dir.exists():
                    shutil.rmtree(final_dir)
                os.replace(staging_dir, final_dir)
            except Exception:
                shutil.rmtree(staging_dir, ignore_errors=True)
                raise
            finally:
                archive_path.unlink(missing_ok=True)

            active_payload = {
                "schema": 1,
                "patch_version": manifest.version,
                "base_version": shell_version,
                "deps_sha256": deps_sha256,
                "path": f"versions/{manifest.version}",
                "sha256": manifest.asset.sha256,
                "failures": 0,
                "healthy": False,
            }
            _save_active(root, active_payload)
            _prune_old_versions(versions_dir, keep=manifest.version)
            return {
                **FoundHotfix(manifest, rel_url).as_json(current_version, plat, candidate),
                "status": "applied",
                "patch_dir": str(final_dir),
                "files": file_count,
            }
        except UpdateError as exc:
            if not exc.recoverable:
                raise
            failures.append(f"{candidate.source_label}: {exc}")
            if idx == len(feeds) - 1:
                if len(feeds) == 1:
                    raise
                raise UpdateError(f"Could not apply hotfix ({'; '.join(failures)}).", recoverable=True) from None
    raise UpdateError("No eligible hotfix found on update mirrors.")


def _prune_old_versions(versions_dir: Path, *, keep: str) -> None:
    if not versions_dir.is_dir():
        return
    for entry in versions_dir.iterdir():
        if entry.name == keep:
            continue
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)


def record_health(patch_root: Path | None = None, *, ok: bool) -> dict:
    """Record brain startup health for the active hotfix; auto-roll back after repeated failures."""
    root = patch_root or default_patch_root()
    active = _load_active(root)
    if active is None or active.get("schema") != 1:
        return {"status": "none"}
    if ok:
        if not active.get("healthy") or active.get("failures", 0) != 0:
            active["healthy"] = True
            active["failures"] = 0
            _save_active(root, active)
        return {"status": "confirmed", "version": active.get("patch_version")}
    if active.get("healthy"):
        return {"status": "confirmed", "version": active.get("patch_version")}
    failures = int(active.get("failures", 0)) + 1
    active["failures"] = failures
    active["healthy"] = False
    if failures >= MAX_PATCH_FAILURES:
        rolled_from = active.get("patch_version")
        _save_active(root, active)
        return {"status": "rolled_back", "from_version": rolled_from, "to_version": active.get("base_version")}
    _save_active(root, active)
    return {"status": "watching", "failures": failures, "version": active.get("patch_version")}


def clear_patch(patch_root: Path | None = None) -> dict:
    """Deactivate any active hotfix and revert to the bundled brain."""
    root = patch_root or default_patch_root()
    active_path = root / "active.json"
    existed = active_path.exists()
    active_path.unlink(missing_ok=True)
    return {"status": "cleared" if existed else "none"}
