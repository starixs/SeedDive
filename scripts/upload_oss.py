"""Upload verified StarDive release artifacts to Starixs's Aliyun OSS mirror.

Zero third-party dependencies (Python stdlib only) so CI runners do not need
unpinned external CLIs. Credentials are read strictly from environment
variables (`OSS_ACCESS_KEY_ID` and `OSS_ACCESS_KEY_SECRET`) and never logged.

Upload order is intentional:
  1. Re-verify `stardive-update.json`, `.sig`, and every listed asset's SHA-256.
  2. Upload immutable versioned installers (`<prefix>/<tag>/<asset>`) first,
     then flat latest installers (`<prefix>/<asset>`) and `SHA256SUMS`.
  3. Upload `.sig` and `stardive-update.json` LAST so auto-update clients never
     observe a manifest ahead of its binary.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.client
import importlib.util
import json
import os
import re
import ssl
import sys
import time
from email.utils import formatdate
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BUCKET = "starixs-downloads"
DEFAULT_ENDPOINT = "oss-cn-hangzhou.aliyuncs.com"
DEFAULT_PREFIX = "stardive"
CHUNK_BYTES = 1 << 20
TIMEOUT_S = 120.0
VERIFY_TIMEOUT_S = 30.0
MAX_RETRIES = 3
CONTENT_RANGE_RE = re.compile(r"^bytes (\d+)-(\d+)/(\d+)$")

CONTENT_TYPES = {
    ".dmg": "application/x-apple-diskimage",
    ".msi": "application/x-msi",
    ".exe": "application/vnd.microsoft.portable-executable",
    ".appimage": "application/octet-stream",
    ".gz": "application/gzip",
    ".json": "application/json; charset=utf-8",
    ".sig": "text/plain; charset=utf-8",
}


def _load_signer():
    spec = importlib.util.spec_from_file_location("sign_update_manifest", ROOT / "scripts" / "sign_update_manifest.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def content_type_for(name: str) -> str:
    if name == "SHA256SUMS":
        return "text/plain; charset=utf-8"
    return CONTENT_TYPES.get(Path(name).suffix.lower(), "application/octet-stream")


def file_md5_b64(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(CHUNK_BYTES), b""):
            h.update(chunk)
    return base64.b64encode(h.digest()).decode("ascii")


def sign_v1(
    *,
    method: str,
    content_md5: str,
    content_type: str,
    date_gmt: str,
    bucket: str,
    key: str,
    access_key_id: str,
    access_key_secret: str,
    public_read: bool = False,
) -> str:
    """Include the exact object ACL header in the OSS V1 canonical request."""
    canonical_resource = f"/{bucket}/{key.lstrip('/')}"
    acl = "x-oss-object-acl:public-read\n" if public_read else ""
    string_to_sign = f"{method}\n{content_md5}\n{content_type}\n{date_gmt}\n{acl}{canonical_resource}"
    sig = hmac.new(access_key_secret.encode("utf-8"), string_to_sign.encode("utf-8"), hashlib.sha1).digest()
    return f"OSS {access_key_id}:{base64.b64encode(sig).decode('ascii')}"


def upload_plan(dist_dir: Path, prefix: str = DEFAULT_PREFIX) -> tuple[str, list[tuple[Path, str, str, str]]]:
    """Return `(tag, [(local_path, object_key, content_type, cache_control), ...])`."""
    manifest_path = dist_dir / "stardive-update.json"
    sig_path = dist_dir / "stardive-update.json.sig"
    sums_path = dist_dir / "SHA256SUMS"
    for req in (manifest_path, sig_path, sums_path):
        if not req.is_file():
            raise SystemExit(f"error: missing required release file: {req}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    tag = manifest["tag"]
    clean_prefix = prefix.strip("/")
    asset_names = [asset["name"] for _, asset in sorted(manifest["assets"].items())]

    plan: list[tuple[Path, str, str, str]] = []
    # 1. Versioned immutable installers, then flat latest installers.
    for name in asset_names:
        art = dist_dir / name
        ct = content_type_for(name)
        plan.append((art, f"{clean_prefix}/{tag}/{name}", ct, "public, max-age=31536000, immutable"))
        plan.append((art, f"{clean_prefix}/{name}", ct, "no-cache"))

    # 2. Checksums.
    plan.append((sums_path, f"{clean_prefix}/SHA256SUMS", content_type_for("SHA256SUMS"), "no-cache"))

    # 3. Manifest signature and manifest LAST (versioned then latest).
    sig_ct = content_type_for(sig_path.name)
    man_ct = content_type_for(manifest_path.name)
    no_stale = "no-cache, must-revalidate"
    plan.append((sig_path, f"{clean_prefix}/{tag}/{sig_path.name}", sig_ct, no_stale))
    plan.append((manifest_path, f"{clean_prefix}/{tag}/{manifest_path.name}", man_ct, no_stale))
    plan.append((sig_path, f"{clean_prefix}/{sig_path.name}", sig_ct, no_stale))
    plan.append((manifest_path, f"{clean_prefix}/{manifest_path.name}", man_ct, no_stale))
    return tag, plan


def put_object(
    *,
    host: str,
    bucket: str,
    key: str,
    path: Path,
    content_type: str,
    cache_control: str,
    access_key_id: str,
    access_key_secret: str,
    scheme: str = "https",
    port: int | None = None,
    timeout: float = TIMEOUT_S,
    public_read: bool = False,
) -> None:
    size = path.stat().st_size
    md5_b64 = file_md5_b64(path)
    last_err: Exception | None = None

    for attempt in range(1, MAX_RETRIES + 1):
        date_gmt = formatdate(usegmt=True)
        auth = sign_v1(
            method="PUT",
            content_md5=md5_b64,
            content_type=content_type,
            date_gmt=date_gmt,
            bucket=bucket,
            key=key,
            access_key_id=access_key_id,
            access_key_secret=access_key_secret,
            public_read=public_read,
        )
        conn: http.client.HTTPConnection
        if scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ssl.create_default_context())
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        try:
            conn.putrequest("PUT", "/" + key.lstrip("/"), skip_accept_encoding=True)
            conn.putheader("Host", host if port is None else f"{host}:{port}")
            conn.putheader("Date", date_gmt)
            conn.putheader("Content-Type", content_type)
            conn.putheader("Content-MD5", md5_b64)
            conn.putheader("Content-Length", str(size))
            conn.putheader("Cache-Control", cache_control)
            if public_read:
                conn.putheader("x-oss-object-acl", "public-read")
            conn.putheader("Authorization", auth)
            conn.endheaders()
            with path.open("rb") as fh:
                for chunk in iter(lambda: fh.read(CHUNK_BYTES), b""):
                    conn.send(chunk)
            resp = conn.getresponse()
            body = resp.read(4096)
            if 200 <= resp.status < 300:
                return
            snippet = body.decode("utf-8", errors="replace").strip().replace("\n", " ")[:240]
            err = RuntimeError(f"OSS PUT /{key} failed with HTTP {resp.status}: {snippet}")
            if resp.status < 500:
                raise err
            last_err = err
        except (OSError, http.client.HTTPException) as exc:
            last_err = exc
        finally:
            conn.close()
        if attempt < MAX_RETRIES:
            time.sleep(min(2 * attempt, 5))

    raise SystemExit(f"error: failed to upload {key} after {MAX_RETRIES} attempts: {last_err}")


def _http_get(
    *,
    host: str,
    path: str,
    scheme: str = "https",
    port: int | None = None,
    timeout: float = VERIFY_TIMEOUT_S,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn: http.client.HTTPConnection
    if scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=ssl.create_default_context())
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.putrequest("GET", "/" + path.lstrip("/"), skip_accept_encoding=True)
        conn.putheader("Host", host if port is None else f"{host}:{port}")
        conn.putheader("User-Agent", "StarDive-release-verify")
        for k, v in (headers or {}).items():
            conn.putheader(k, v)
        conn.endheaders()
        resp = conn.getresponse()
        body = resp.read(1 << 20)
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return resp.status, resp_headers, body
    finally:
        conn.close()


def verify_public_mirror(
    dist_dir: Path,
    *,
    bucket: str = DEFAULT_BUCKET,
    endpoint: str = DEFAULT_ENDPOINT,
    prefix: str = DEFAULT_PREFIX,
    keys_file: Path | None = None,
    host_override: str | None = None,
    scheme: str = "https",
    port: int | None = None,
    timeout: float = VERIFY_TIMEOUT_S,
) -> dict:
    """Verify anonymous public downloads, Ed25519 signature, and HTTP Range support."""
    signer = _load_signer()
    verified = signer.verify_dir(dist_dir, keys_file=keys_file)
    host = host_override or f"{bucket}.{endpoint}"
    clean_prefix = prefix.strip("/")

    local_manifest = json.loads((dist_dir / "stardive-update.json").read_text(encoding="utf-8"))
    tag = local_manifest["tag"]
    checked_urls: list[str] = []

    for base_key in (f"{clean_prefix}/{tag}", clean_prefix):
        m_key = f"{base_key}/stardive-update.json"
        s_key = f"{base_key}/stardive-update.json.sig"
        m_status, _, m_raw = _http_get(host=host, path=m_key, scheme=scheme, port=port, timeout=timeout)
        if m_status != 200:
            raise SystemExit(f"error: public verification failed for /{m_key}: HTTP {m_status}")
        s_status, _, s_raw = _http_get(host=host, path=s_key, scheme=scheme, port=port, timeout=timeout)
        if s_status != 200:
            raise SystemExit(f"error: public verification failed for /{s_key}: HTTP {s_status}")
        signer.update.verify_signature(m_raw, s_raw, signer.update.load_keys(keys_file))
        remote_manifest = signer.update.parse_manifest(m_raw)
        if remote_manifest.version != verified["version"] or remote_manifest.tag != tag:
            raise SystemExit(f"error: public manifest at /{m_key} reports {remote_manifest.tag}, expected {tag}")
        checked_urls.append(f"{scheme}://{host}/{m_key}")

    for asset in local_manifest["assets"].values():
        name = asset["name"]
        size = int(asset["size"])
        for key in (f"{clean_prefix}/{tag}/{name}", f"{clean_prefix}/{name}"):
            status, headers, body = _http_get(
                host=host,
                path=key,
                scheme=scheme,
                port=port,
                timeout=timeout,
                headers={"Range": "bytes=0-0"},
            )
            if status == 206:
                cr = headers.get("content-range", "")
                m = CONTENT_RANGE_RE.fullmatch(cr.strip())
                if not m or int(m.group(1)) != 0 or int(m.group(2)) != 0 or int(m.group(3)) != size or len(body) != 1:
                    raise SystemExit(
                        f"error: public Range check failed for /{key}: "
                        f"Content-Range={cr!r}, got {len(body)} B, expected total {size}"
                    )
            elif status == 200:
                cl = headers.get("content-length")
                if cl is not None and int(cl) != size:
                    raise SystemExit(f"error: public size mismatch for /{key}: Content-Length={cl}, expected {size}")
            else:
                raise SystemExit(f"error: public verification failed for /{key}: HTTP {status}")
            checked_urls.append(f"{scheme}://{host}/{key}")

    return {"ok": True, "version": verified["version"], "tag": tag, "verified_urls": checked_urls}


def hotfix_upload_plan(dist_dir: Path, prefix: str = DEFAULT_PREFIX) -> tuple[str, list[tuple[Path, str, str, str]]]:
    """Return `(tag, [(local_path, object_key, content_type, cache_control), ...])` for a brain hotfix."""
    manifest_path = dist_dir / "stardive-hotfix.json"
    sig_path = dist_dir / "stardive-hotfix.json.sig"
    for req in (manifest_path, sig_path):
        if not req.is_file():
            raise SystemExit(f"error: missing required hotfix release file: {req}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    tag = manifest["tag"]
    clean_prefix = prefix.strip("/")
    name = manifest["asset"]["name"]
    art = dist_dir / name
    ct = content_type_for(name)
    sig_ct = content_type_for(sig_path.name)
    man_ct = content_type_for(manifest_path.name)
    no_stale = "no-cache, must-revalidate"
    plan = [
        (art, f"{clean_prefix}/{tag}/{name}", ct, "public, max-age=31536000, immutable"),
        (art, f"{clean_prefix}/{name}", ct, "no-cache"),
        (sig_path, f"{clean_prefix}/{tag}/{sig_path.name}", sig_ct, no_stale),
        (manifest_path, f"{clean_prefix}/{tag}/{manifest_path.name}", man_ct, no_stale),
        (sig_path, f"{clean_prefix}/{sig_path.name}", sig_ct, no_stale),
        (manifest_path, f"{clean_prefix}/{manifest_path.name}", man_ct, no_stale),
    ]
    return tag, plan


def verify_public_hotfix(
    dist_dir: Path,
    *,
    bucket: str = DEFAULT_BUCKET,
    endpoint: str = DEFAULT_ENDPOINT,
    prefix: str = DEFAULT_PREFIX,
    keys_file: Path | None = None,
    host_override: str | None = None,
    scheme: str = "https",
    port: int | None = None,
    timeout: float = VERIFY_TIMEOUT_S,
) -> dict:
    signer = _load_signer()
    verified = signer.verify_hotfix_dir(dist_dir, keys_file=keys_file)
    host = host_override or f"{bucket}.{endpoint}"
    clean_prefix = prefix.strip("/")
    local_manifest = json.loads((dist_dir / "stardive-hotfix.json").read_text(encoding="utf-8"))
    tag = local_manifest["tag"]
    checked_urls: list[str] = []
    for base_key in (f"{clean_prefix}/{tag}", clean_prefix):
        m_key = f"{base_key}/stardive-hotfix.json"
        s_key = f"{base_key}/stardive-hotfix.json.sig"
        m_status, _, m_raw = _http_get(host=host, path=m_key, scheme=scheme, port=port, timeout=timeout)
        if m_status != 200:
            raise SystemExit(f"error: public verification failed for /{m_key}: HTTP {m_status}")
        s_status, _, s_raw = _http_get(host=host, path=s_key, scheme=scheme, port=port, timeout=timeout)
        if s_status != 200:
            raise SystemExit(f"error: public verification failed for /{s_key}: HTTP {s_status}")
        signer.update.verify_signature(m_raw, s_raw, signer.update.load_keys(keys_file))
        remote_manifest = signer.hotfix.parse_hotfix_manifest(m_raw)
        if remote_manifest.version != verified["version"] or remote_manifest.tag != tag:
            raise SystemExit(f"error: public hotfix manifest at /{m_key} reports {remote_manifest.tag}, expected {tag}")
        checked_urls.append(f"{scheme}://{host}/{m_key}")
    name = local_manifest["asset"]["name"]
    size = int(local_manifest["asset"]["size"])
    for key in (f"{clean_prefix}/{tag}/{name}", f"{clean_prefix}/{name}"):
        status, headers, body = _http_get(
            host=host, path=key, scheme=scheme, port=port, timeout=timeout, headers={"Range": "bytes=0-0"}
        )
        if status == 206:
            cr = headers.get("content-range", "")
            m = CONTENT_RANGE_RE.fullmatch(cr.strip())
            if not m or int(m.group(1)) != 0 or int(m.group(2)) != 0 or int(m.group(3)) != size or len(body) != 1:
                raise SystemExit(f"error: public Range check failed for /{key}: Content-Range={cr!r}")
        elif status == 200:
            cl = headers.get("content-length")
            if cl is not None and int(cl) != size:
                raise SystemExit(f"error: public size mismatch for /{key}: Content-Length={cl}, expected {size}")
        else:
            raise SystemExit(f"error: public verification failed for /{key}: HTTP {status}")
        checked_urls.append(f"{scheme}://{host}/{key}")
    return {"ok": True, "version": verified["version"], "tag": tag, "verified_urls": checked_urls}


def publish_hotfix_dir(
    dist_dir: Path,
    *,
    bucket: str = DEFAULT_BUCKET,
    endpoint: str = DEFAULT_ENDPOINT,
    prefix: str = DEFAULT_PREFIX,
    access_key_id: str,
    access_key_secret: str,
    keys_file: Path | None = None,
    host_override: str | None = None,
    scheme: str = "https",
    port: int | None = None,
    dry_run: bool = False,
    public_read: bool = False,
    verify_public: bool = False,
) -> dict:
    signer = _load_signer()
    verified = signer.verify_hotfix_dir(dist_dir, keys_file=keys_file)
    tag, plan = hotfix_upload_plan(dist_dir, prefix=prefix)
    host = host_override or f"{bucket}.{endpoint}"
    uploaded: list[str] = []
    for local_path, key, ct, cc in plan:
        if dry_run:
            acl_note = ", public-read" if public_read else ""
            print(f"[dry-run] PUT {scheme}://{host}/{key} ({local_path.stat().st_size} B, {ct}, {cc}{acl_note})")
        else:
            print(f"==> Uploading {key} ({local_path.stat().st_size} B)")
            put_object(
                host=host,
                bucket=bucket,
                key=key,
                path=local_path,
                content_type=ct,
                cache_control=cc,
                access_key_id=access_key_id,
                access_key_secret=access_key_secret,
                scheme=scheme,
                port=port,
                public_read=public_read,
            )
        uploaded.append(key)
    result: dict = {"ok": True, "version": verified["version"], "tag": tag, "uploaded": uploaded}
    if verify_public and not dry_run:
        print(f"==> Verifying public hotfix mirror ({scheme}://{host}/{prefix.strip('/')}/)")
        checked = verify_public_hotfix(
            dist_dir,
            bucket=bucket,
            endpoint=endpoint,
            prefix=prefix,
            keys_file=keys_file,
            host_override=host_override,
            scheme=scheme,
            port=port,
        )
        result["verified_urls"] = checked["verified_urls"]
    return result


def publish_dir(
    dist_dir: Path,
    *,
    bucket: str = DEFAULT_BUCKET,
    endpoint: str = DEFAULT_ENDPOINT,
    prefix: str = DEFAULT_PREFIX,
    access_key_id: str,
    access_key_secret: str,
    keys_file: Path | None = None,
    host_override: str | None = None,
    scheme: str = "https",
    port: int | None = None,
    dry_run: bool = False,
    public_windows: bool = False,
    public_read: bool = False,
    verify_public: bool = False,
) -> dict:
    signer = _load_signer()
    verified = signer.verify_dir(dist_dir, keys_file=keys_file)
    tag, plan = upload_plan(dist_dir, prefix=prefix)
    host = host_override or f"{bucket}.{endpoint}"
    if public_windows:
        if (bucket, endpoint, prefix) != (DEFAULT_BUCKET, DEFAULT_ENDPOINT, "stardive/windows"):
            raise SystemExit("public Windows downloads require the official Windows prefix")
        if verified["assets"] != ["StarDive-windows-x64.exe"]:
            raise SystemExit("public Windows downloads require a Windows-only EXE manifest")
        expected = hashlib.sha256((dist_dir / verified["assets"][0]).read_bytes()).hexdigest()
        if (dist_dir / "SHA256SUMS").read_text(encoding="ascii").split() != [expected, verified["assets"][0]]:
            raise SystemExit("public Windows checksum file does not match the EXE")

    grant_public_read = public_windows or public_read
    uploaded: list[str] = []
    for local_path, key, ct, cc in plan:
        if dry_run:
            acl_note = ", public-read" if grant_public_read else ""
            print(f"[dry-run] PUT {scheme}://{host}/{key} ({local_path.stat().st_size} B, {ct}, {cc}{acl_note})")
        else:
            print(f"==> Uploading {key} ({local_path.stat().st_size} B)")
            put_object(
                host=host,
                bucket=bucket,
                key=key,
                path=local_path,
                content_type=ct,
                cache_control=cc,
                access_key_id=access_key_id,
                access_key_secret=access_key_secret,
                scheme=scheme,
                port=port,
                public_read=grant_public_read,
            )
        uploaded.append(key)

    result: dict = {"ok": True, "version": verified["version"], "tag": tag, "uploaded": uploaded}
    if verify_public and not dry_run:
        print(f"==> Verifying public download mirror ({scheme}://{host}/{prefix.strip('/')}/)")
        checked = verify_public_mirror(
            dist_dir,
            bucket=bucket,
            endpoint=endpoint,
            prefix=prefix,
            keys_file=keys_file,
            host_override=host_override,
            scheme=scheme,
            port=port,
        )
        result["verified_urls"] = checked["verified_urls"]
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dir", type=Path, default=ROOT / "dist")
    ap.add_argument(
        "--bucket",
        default=os.environ.get("STARDIVE_OSS_BUCKET") or os.environ.get("SEEDDIVE_OSS_BUCKET") or DEFAULT_BUCKET,
    )
    ap.add_argument(
        "--endpoint",
        default=os.environ.get("STARDIVE_OSS_ENDPOINT") or os.environ.get("SEEDDIVE_OSS_ENDPOINT") or DEFAULT_ENDPOINT,
    )
    ap.add_argument(
        "--prefix",
        default=os.environ.get("STARDIVE_OSS_PREFIX") or os.environ.get("SEEDDIVE_OSS_PREFIX") or DEFAULT_PREFIX,
    )
    ap.add_argument("--keys-file", type=Path, default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument(
        "--public-windows", action="store_true", help="Set public-read only on this Windows release's files"
    )
    ap.add_argument(
        "--public-read", action="store_true", help="Set x-oss-object-acl: public-read on uploaded release files"
    )
    ap.add_argument(
        "--verify-public", action="store_true", help="Verify public anonymous download & Range 206 after upload"
    )
    ap.add_argument(
        "--verify-only", action="store_true", help="Skip uploading; only verify the live public OSS mirror matches dist"
    )
    ap.add_argument(
        "--hotfix",
        action="store_true",
        help="Publish or verify a signed brain hotfix manifest + archive instead of full installers",
    )
    args = ap.parse_args(argv)

    if args.verify_only:
        fn = verify_public_hotfix if args.hotfix else verify_public_mirror
        res = fn(
            args.dir,
            bucket=args.bucket,
            endpoint=args.endpoint,
            prefix=args.prefix,
            keys_file=args.keys_file,
        )
        print(json.dumps(res, ensure_ascii=False))
        return 0

    ak_id = os.environ.get("OSS_ACCESS_KEY_ID", "").strip()
    ak_secret = os.environ.get("OSS_ACCESS_KEY_SECRET", "").strip()
    if not args.dry_run and (not ak_id or not ak_secret):
        raise SystemExit("error: OSS_ACCESS_KEY_ID and OSS_ACCESS_KEY_SECRET must be set in the environment")

    if args.hotfix:
        res = publish_hotfix_dir(
            args.dir,
            bucket=args.bucket,
            endpoint=args.endpoint,
            prefix=args.prefix,
            access_key_id=ak_id,
            access_key_secret=ak_secret,
            keys_file=args.keys_file,
            dry_run=args.dry_run,
            public_read=args.public_read,
            verify_public=args.verify_public,
        )
    else:
        res = publish_dir(
            args.dir,
            bucket=args.bucket,
            endpoint=args.endpoint,
            prefix=args.prefix,
            access_key_id=ak_id,
            access_key_secret=ak_secret,
            keys_file=args.keys_file,
            dry_run=args.dry_run,
            public_windows=args.public_windows,
            public_read=args.public_read,
            verify_public=args.verify_public,
        )
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
