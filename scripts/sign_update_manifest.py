"""Generate, sign, and verify StarDive update manifests (`stardive-update.json` + `.sig`).

Private key convention (aligned with raixis-desktop, never committed to git):
  ~/.stardive-release-keys/release-ed25519.pk8.pem  (dir 0700, file 0600)
  (falls back automatically to legacy ~/.seeddive-release-keys/release-ed25519.pk8.pem)

The corresponding Ed25519 public key lives in `src/freefall/update_keys.json`.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import stat
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from freefall import update

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_KEY_PATH = Path.home() / ".stardive-release-keys" / "release-ed25519.pk8.pem"
LEGACY_KEY_PATH = Path.home() / ".seeddive-release-keys" / "release-ed25519.pk8.pem"
STARIXS_TEAM_ID = "2AR7MGAGB6"
DEFAULT_NOTES_URL = update.OFFICIAL_MIRROR_NOTES


def resolve_default_key_path(environ: dict[str, str] | None = None, home: Path | None = None) -> Path:
    """Resolve the offline update signing key, keeping compatibility with legacy SeedDive paths."""
    env = os.environ if environ is None else environ
    override = env.get("STARDIVE_RELEASE_KEY") or env.get("SEEDDIVE_RELEASE_KEY")
    if override:
        return Path(override)
    base = Path.home() if home is None else home
    primary = base / ".stardive-release-keys" / "release-ed25519.pk8.pem"
    legacy = base / ".seeddive-release-keys" / "release-ed25519.pk8.pem"
    if primary.exists():
        return primary
    if legacy.exists():
        return legacy
    return primary


def _project_version(root: Path = ROOT) -> str:
    return tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_private_key(key_path: Path, keys_file: Path | None = None) -> Ed25519PrivateKey:
    """Load an offline PKCS#8 Ed25519 private key with strict permission checks,
    and verify its public key is present in `update_keys.json`."""
    if not key_path.exists():
        raise SystemExit(
            f"error: update signing private key not found at {key_path}\n"
            "Set STARDIVE_RELEASE_KEY (or legacy SEEDDIVE_RELEASE_KEY) or pass --key /path/to/release-ed25519.pk8.pem."
        )
    st = os.lstat(key_path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise SystemExit(f"error: update signing key must be a regular file (not symlink): {key_path}")
    if os.name != "nt" and (stat.S_IMODE(st.st_mode) & 0o077) != 0:
        raise SystemExit(
            f"error: private key {key_path} has overly permissive mode {oct(stat.S_IMODE(st.st_mode))}; "
            "run `chmod 600` first."
        )
    key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise SystemExit(f"error: {key_path} is not an Ed25519 private key")

    raw_pub = key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    trusted = update.load_keys(keys_file)
    if raw_pub not in trusted:
        raise SystemExit(
            "error: private key does not match any public key in src/freefall/update_keys.json; "
            "refusing to sign an unverifiable manifest."
        )
    return key


def build_manifest(
    *,
    version: str,
    macos_dmg: Path | None = None,
    windows_msi: Path | None = None,
    linux_appimage: Path | None = None,
    team_id: str | None = STARIXS_TEAM_ID,
    windows_publisher: str | None = None,
    notes_url: str = DEFAULT_NOTES_URL,
    published: str | None = None,
) -> dict:
    update.parse_version(version)
    assets: dict[str, dict] = {}
    if macos_dmg is not None:
        if not macos_dmg.is_file():
            raise SystemExit(f"error: macOS DMG not found: {macos_dmg}")
        assets["macos-arm64"] = {
            "name": macos_dmg.name,
            "sha256": _sha256(macos_dmg),
            "size": macos_dmg.stat().st_size,
            "team_id": team_id,
        }
    if windows_msi is not None:
        if not windows_msi.is_file():
            raise SystemExit(f"error: Windows MSI not found: {windows_msi}")
        assets["windows-x64"] = {
            "name": windows_msi.name,
            "sha256": _sha256(windows_msi),
            "size": windows_msi.stat().st_size,
            "publisher": windows_publisher,
        }
    if linux_appimage is not None:
        if not linux_appimage.is_file():
            raise SystemExit(f"error: Linux AppImage not found: {linux_appimage}")
        assets["linux-x86_64"] = {
            "name": linux_appimage.name,
            "sha256": _sha256(linux_appimage),
            "size": linux_appimage.stat().st_size,
        }
    if not assets:
        raise SystemExit(
            "error: at least one release artifact (--macos-dmg / --windows-msi / --linux-appimage) is required"
        )
    return {
        "schema": 1,
        "version": version,
        "tag": f"v{version}",
        "published": published or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "notes_url": notes_url,
        "assets": assets,
    }


def sign_manifest(
    manifest: dict,
    key_path: Path,
    out_dir: Path,
    *,
    keys_file: Path | None = None,
) -> tuple[Path, Path]:
    priv = load_private_key(key_path, keys_file=keys_file)
    raw = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    # Strict schema check before signing
    update.parse_manifest(raw)
    sig_b64 = (base64.b64encode(priv.sign(raw)).decode("ascii") + "\n").encode("ascii")
    # Self-verify against shipped public keys
    update.verify_signature(raw, sig_b64, update.load_keys(keys_file))

    out_dir.mkdir(parents=True, exist_ok=True)
    m_path = out_dir / update.MANIFEST_NAME
    s_path = out_dir / update.SIGNATURE_NAME
    m_path.write_bytes(raw)
    s_path.write_bytes(sig_b64)
    return m_path, s_path


def verify_dir(dist_dir: Path, *, keys_file: Path | None = None) -> dict:
    m_path = dist_dir / update.MANIFEST_NAME
    s_path = dist_dir / update.SIGNATURE_NAME
    if not m_path.is_file() or not s_path.is_file():
        raise SystemExit(f"error: missing {update.MANIFEST_NAME} or {update.SIGNATURE_NAME} in {dist_dir}")
    raw = m_path.read_bytes()
    sig = s_path.read_bytes()
    update.verify_signature(raw, sig, update.load_keys(keys_file))
    parsed = update.parse_manifest(raw)
    checked: list[str] = []
    for asset in parsed.assets.values():
        art = dist_dir / asset.name
        if not art.is_file():
            raise SystemExit(f"error: asset listed in manifest is missing: {art}")
        if art.stat().st_size != asset.size:
            raise SystemExit(f"error: size mismatch for {asset.name}: got {art.stat().st_size}, expected {asset.size}")
        got = _sha256(art)
        if got != asset.sha256:
            raise SystemExit(f"error: SHA-256 mismatch for {asset.name}: got {got}, expected {asset.sha256}")
        checked.append(asset.name)
    return {"ok": True, "version": parsed.version, "tag": parsed.tag, "assets": checked}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("sign", help="build, sign, and self-verify stardive-update.json + .sig")
    s.add_argument("--version", default="", help="semver X.Y.Z (default: pyproject.toml)")
    s.add_argument("--macos-dmg", type=Path, default=None)
    s.add_argument("--windows-msi", "--windows-exe", type=Path, default=None)
    s.add_argument("--linux-appimage", type=Path, default=None)
    s.add_argument("--team-id", default=STARIXS_TEAM_ID, help="macOS Developer ID Team ID (pass '' for ad-hoc)")
    s.add_argument("--windows-publisher", default=None)
    s.add_argument("--notes-url", default=DEFAULT_NOTES_URL)
    s.add_argument("--key", type=Path, default=None)
    s.add_argument("--keys-file", type=Path, default=None)
    s.add_argument("--out-dir", type=Path, default=ROOT / "dist")

    v = sub.add_parser("verify", help="verify stardive-update.json, .sig and local asset SHA-256")
    v.add_argument("--dir", type=Path, default=ROOT / "dist")
    v.add_argument("--keys-file", type=Path, default=None)

    args = ap.parse_args(argv)
    if args.cmd == "sign":
        version = args.version or _project_version()
        team = args.team_id.strip() or None
        manifest = build_manifest(
            version=version,
            macos_dmg=args.macos_dmg,
            windows_msi=args.windows_msi,
            linux_appimage=args.linux_appimage,
            team_id=team,
            windows_publisher=args.windows_publisher,
            notes_url=args.notes_url,
        )
        key_path = args.key or resolve_default_key_path()
        m_path, s_path = sign_manifest(manifest, key_path, args.out_dir, keys_file=args.keys_file)
        print(f"Wrote verified manifest: {m_path}")
        print(f"Wrote Ed25519 signature: {s_path}")
        return 0
    res = verify_dir(args.dir, keys_file=args.keys_file)
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
