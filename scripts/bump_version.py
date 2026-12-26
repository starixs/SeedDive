#!/usr/bin/env python3
"""Update every release version copy in lockstep with pyproject.toml.

Usage:
    python3 scripts/bump_version.py 0.0.13
    python3 scripts/bump_version.py --check
"""

from __future__ import annotations

import argparse
import plistlib
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SEMVER_RE = re.compile(r"^(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})$")


def _replace_once(path: Path, pattern: str, replacement: str, *, flags: int = 0) -> None:
    text = path.read_text(encoding="utf-8")
    updated, count = re.subn(pattern, replacement, text, count=1, flags=flags)
    if count != 1:
        raise SystemExit(f"bump_version: pattern {pattern!r} matched {count} times in {path.relative_to(ROOT)}")
    path.write_text(updated, encoding="utf-8")


def _release_crate(package: dict) -> bool:
    name = package["name"]
    return "source" not in package and (name.startswith("freefall-") or name == "stardive-desktop")


def _update_cargo_lock(path: Path, version: str) -> int:
    text = path.read_text(encoding="utf-8")
    blocks = text.split("\n[[package]]\n")
    changed = 0
    for idx in range(1, len(blocks)):
        block = blocks[idx]
        package = tomllib.loads(block)
        if not _release_crate(package):
            continue
        name = package["name"]
        new_block, count = re.subn(r'^version = "[^"]+"', f'version = "{version}"', block, count=1, flags=re.M)
        if count != 1:
            raise SystemExit(f"bump_version: failed to update {name} in {path.relative_to(ROOT)}")
        blocks[idx] = new_block
        changed += 1
    if changed == 0:
        raise SystemExit(f"bump_version: no matching packages updated in {path.relative_to(ROOT)}")
    path.write_text("\n[[package]]\n".join(blocks), encoding="utf-8")
    return changed


def current_version(root: Path = ROOT) -> str:
    return tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


def bump(version: str, root: Path = ROOT) -> list[str]:
    if not SEMVER_RE.fullmatch(version):
        raise SystemExit(f"bump_version: expected X.Y.Z, got {version!r}")
    major_minor = ".".join(version.split(".")[:2])
    build_num = str(int(version.split(".")[2]))
    touched: list[str] = []

    def track(rel: str) -> Path:
        touched.append(rel)
        return root / rel

    _replace_once(
        track("pyproject.toml"),
        r'(^\[project\]\n(?:[^\[]*\n)?version\s*=\s*)"[^"]+"',
        rf'\g<1>"{version}"',
        flags=re.M,
    )
    _replace_once(
        track("src/freefall/__init__.py"),
        r'^__version__\s*=\s*"[^"]+"',
        f'__version__ = "{version}"',
        flags=re.M,
    )
    _replace_once(
        track("clients/Cargo.toml"),
        r'(^\[workspace\.package\]\n(?:[^\[]*\n)?version\s*=\s*)"[^"]+"',
        rf'\g<1>"{version}"',
        flags=re.M,
    )
    _update_cargo_lock(track("clients/Cargo.lock"), version)

    plist_path = root / "app/Resources/StarDive-Info.plist"
    if plist_path.is_file():
        data = plistlib.loads(plist_path.read_bytes())
        data["CFBundleShortVersionString"] = version
        if "CFBundleVersion" in data and str(data["CFBundleVersion"]).isdigit():
            data["CFBundleVersion"] = build_num
        plist_path.write_bytes(plistlib.dumps(data, sort_keys=False))
        touched.append("app/Resources/StarDive-Info.plist")

    proto_path = root / "app/Sources/FreefallCore/Protocol.swift"
    if proto_path.is_file():
        _replace_once(proto_path, r'public static let version = "[^"]+"', f'public static let version = "{version}"')
        _replace_once(
            proto_path,
            r'public static let clientName = "StarDive\.app/[^"]+"',
            f'public static let clientName = "StarDive.app/{major_minor}"',
        )
        touched.append("app/Sources/FreefallCore/Protocol.swift")

    _replace_once(
        track("clients/windows/packaging/build-msi.ps1"),
        r'(\[string\] \$Version = )"[^"]+"',
        rf'\g<1>"{version}"',
    )
    _replace_once(
        track("clients/windows/packaging/check-msi.ps1"),
        r"out/StarDive-\d+\.\d+\.\d+-x64\.msi",
        f"out/StarDive-{version}-x64.msi",
    )

    tauri_conf = root / "clients/windows-app/src-tauri/tauri.conf.json"
    if tauri_conf.is_file():
        _replace_once(tauri_conf, r'"version"\s*:\s*"[^"]+"', f'"version":"{version}"')
        touched.append("clients/windows-app/src-tauri/tauri.conf.json")

    tauri_cargo = root / "clients/windows-app/src-tauri/Cargo.toml"
    if tauri_cargo.is_file():
        _replace_once(tauri_cargo, r'^version\s*=\s*"[^"]+"', f'version = "{version}"', flags=re.M)
        touched.append("clients/windows-app/src-tauri/Cargo.toml")

    tauri_lock = root / "clients/windows-app/src-tauri/Cargo.lock"
    if tauri_lock.is_file():
        _update_cargo_lock(tauri_lock, version)
        touched.append("clients/windows-app/src-tauri/Cargo.lock")

    nsi = root / "windows-ui/Setup.nsi"
    if nsi.is_file():
        _replace_once(nsi, r'!define CAPTION_VERSION "[^"]+"', f'!define CAPTION_VERSION "{version}.0"')
        touched.append("windows-ui/Setup.nsi")

    # Bilingual docs checked by tests/test_site_facts.py.
    for doc_rel in ("README.md", "README.en.md", "DOUBAO.zh-CN.md", "docs/llms.txt"):
        doc_path = root / doc_rel
        if not doc_path.is_file():
            continue
        text = doc_path.read_text(encoding="utf-8")
        updated = re.sub(r"(StarDive )\d+\.\d+\.\d+", rf"\g<1>{version}", text)
        updated = re.sub(r"(\| 数据 \| )\d+\.\d+\.\d+( 的位置 \|)", rf"\g<1>{version}\g<2>", updated)
        if updated != text:
            doc_path.write_text(updated, encoding="utf-8")
        touched.append(doc_rel)

    return touched


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("version", nargs="?", help="New 3-part version (X.Y.Z)")
    ap.add_argument("--check", action="store_true", help="Verify all version files match pyproject.toml")
    args = ap.parse_args(argv)
    if args.check:
        ver = current_version()
        print(f"pyproject.toml version: {ver}")
        # Check the Windows Tauri files too (test_version.py covers the core files).
        tauri_conf = (ROOT / "clients/windows-app/src-tauri/tauri.conf.json").read_text(encoding="utf-8")
        tauri_cargo = tomllib.loads((ROOT / "clients/windows-app/src-tauri/Cargo.toml").read_text(encoding="utf-8"))
        nsi = (ROOT / "windows-ui/Setup.nsi").read_text(encoding="utf-8")
        problems = []
        if f'"version":"{ver}"' not in tauri_conf and f'"version": "{ver}"' not in tauri_conf:
            problems.append("clients/windows-app/src-tauri/tauri.conf.json")
        if tauri_cargo["package"]["version"] != ver:
            problems.append("clients/windows-app/src-tauri/Cargo.toml")
        for lock_rel in ("clients/Cargo.lock", "clients/windows-app/src-tauri/Cargo.lock"):
            packages = tomllib.loads((ROOT / lock_rel).read_text(encoding="utf-8"))["package"]
            local = [p for p in packages if _release_crate(p)]
            if not local or any(p["version"] != ver for p in local):
                problems.append(lock_rel)
        if f'!define CAPTION_VERSION "{ver}.0"' not in nsi:
            problems.append("windows-ui/Setup.nsi")
        for doc_rel in ("README.md", "README.en.md", "DOUBAO.zh-CN.md", "docs/llms.txt"):
            doc_path = ROOT / doc_rel
            if doc_path.is_file() and ver not in doc_path.read_text(encoding="utf-8"):
                problems.append(doc_rel)
        if problems:
            print("version mismatch:", ", ".join(problems), file=sys.stderr)
            return 1
        print("version check: ok")
        return 0
    if not args.version:
        ap.error("specify a version (e.g. 0.0.13) or --check")
    touched = bump(args.version)
    print(f"bumped to {args.version} across {len(touched)} files:")
    for rel in touched:
        print(f"  {rel}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
