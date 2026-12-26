"""Minimal stdlib-only bootstrapper for bundled StarDive brains (macOS / Windows / Linux).

Runs inside the signed/bundled interpreter with ``-I -B`` so external ``PYTHON*``
variables, user site-packages and the working directory never enter ``sys.path``.
When a verified, healthy brain hot-update overlay exists for this exact bundled
version and locked dependency set, prepends that overlay directory to ``sys.path``
before invoking the requested module or script.

Never mutates the signed app bundle. Any invalid metadata, symlink, native
binary inside the overlay, version/dependency mismatch, or repeated startup
failure falls back automatically to the bundled ``site-packages/freefall``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import runpy
import sys
import tempfile
from pathlib import Path

MAX_ACTIVE_BYTES = 64 * 1024
MAX_FAILURES = 2
FORBIDDEN_SUFFIXES = frozenset({".so", ".dylib", ".pyd", ".dll", ".exe", ".com", ".bat", ".cmd", ".ps1"})
PATCH_VERSION_RE = re.compile(r"^(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})(?:\.(0|[1-9]\d{0,5}))?$")


def parse_patch_version(text: object) -> tuple[int, int, int, int] | None:
    if not isinstance(text, str):
        return None
    m = PATCH_VERSION_RE.fullmatch(text.strip())
    if not m:
        return None
    a, b, c = int(m.group(1)), int(m.group(2)), int(m.group(3))
    d = int(m.group(4)) if m.group(4) is not None else 0
    return (a, b, c, d)


def default_patch_root() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "StarDive" / "brain-patches"
    if sys.platform == "win32":
        return Path.home() / ".stardive" / "brain-patches"
    return Path.home() / ".local" / "share" / "stardive" / "brain-patches"


def read_bundled_manifest(brain_dir: Path) -> tuple[str, str]:
    manifest_path = brain_dir / "manifest.json"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        return "", ""
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", ""
    if not isinstance(data, dict):
        return "", ""
    ff = data.get("freefall")
    version = ff.get("version", "") if isinstance(ff, dict) else ""
    deps_sha = data.get("deps_sha256", "")
    return (version if isinstance(version, str) else ""), (deps_sha if isinstance(deps_sha, str) else "")


def _safe_overlay_dir(patch_root: Path, rel_path: str) -> Path | None:
    if not isinstance(rel_path, str) or not rel_path.strip():
        return None
    rel = Path(rel_path)
    if rel.is_absolute() or ".." in rel.parts or len(rel.parts) < 2 or rel.parts[0] != "versions":
        return None
    versions_root = patch_root / "versions"
    if not versions_root.is_dir() or versions_root.is_symlink():
        return None
    candidate = patch_root / rel
    try:
        resolved_root = versions_root.resolve(strict=True)
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    if resolved_root not in resolved.parents:
        return None
    if not (resolved / "freefall" / "__init__.py").is_file():
        return None
    # Reject symlinks and compiled/executable files inside the pure-Python overlay.
    cur = candidate
    while cur != patch_root and cur != cur.parent:
        if cur.is_symlink():
            return None
        cur = cur.parent
    for entry in resolved.rglob("*"):
        if entry.is_symlink():
            return None
        if entry.is_file() and entry.suffix.lower() in FORBIDDEN_SUFFIXES:
            return None
    return resolved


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
    active_path = patch_root / "active.json"
    try:
        patch_root.mkdir(parents=True, exist_ok=True)
        raw = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode("utf-8")
        with tempfile.NamedTemporaryFile(dir=patch_root, prefix=".active-", suffix=".tmp", delete=False) as fh:
            fh.write(raw)
            tmp_name = fh.name
        try:
            os.replace(tmp_name, active_path)
        finally:
            Path(tmp_name).unlink(missing_ok=True)
    except OSError:
        pass


def select_overlay(patch_root: Path, bundled_version: str, deps_sha256: str) -> tuple[Path | None, dict | None]:
    active = _load_active(patch_root)
    if active is None or active.get("schema") != 1:
        return None, None
    if not bundled_version or not deps_sha256:
        return None, None
    if active.get("base_version") != bundled_version:
        return None, None
    if active.get("deps_sha256") != deps_sha256:
        return None, None
    failures = active.get("failures", 0)
    if not isinstance(failures, int) or isinstance(failures, bool) or failures >= MAX_FAILURES:
        return None, None
    base_v = parse_patch_version(bundled_version)
    patch_v = parse_patch_version(active.get("patch_version"))
    if base_v is None or patch_v is None or patch_v <= base_v:
        return None, None
    overlay = _safe_overlay_dir(patch_root, str(active.get("path") or ""))
    if overlay is None:
        return None, None
    return overlay, active


def _record_patch_failure(patch_root: Path, active: dict) -> None:
    updated = dict(active)
    updated["failures"] = int(active.get("failures", 0)) + 1
    updated["healthy"] = False
    _save_active(patch_root, updated)


def _clear_freefall_modules() -> None:
    for name in [k for k in sys.modules if k == "freefall" or k.startswith("freefall.")]:
        sys.modules.pop(name, None)


def _load_console_entry(name: str):
    import importlib.metadata

    eps = importlib.metadata.entry_points(group="console_scripts", name=name)
    for ep in eps:
        return ep.load()
    if name in ("stardive", "seeddive", "freefall"):
        from freefall.cli import main as cli_main

        return cli_main
    raise ImportError(f"console script entry point {name!r} not found")


def _dispatch(mode: str, target: str, rest: list[str]) -> int:
    if mode == "-m":
        sys.argv = [target, *rest]
        runpy.run_module(target, run_name="__main__", alter_sys=True)
        return 0
    if mode == "entry":
        fn = _load_console_entry(target)
        sys.argv = [target, *rest]
        code = fn()
        return int(code or 0)
    script_path = str(Path(target).resolve())
    script_dir = str(Path(script_path).parent)
    if script_dir not in sys.path:
        sys.path.append(script_dir)
    sys.argv = [script_path, *rest]
    runpy.run_path(script_path, run_name="__main__")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    patch_root: Path | None = None
    no_patch = False
    idx = 0
    while idx < len(args):
        if args[idx] == "--patch-root" and idx + 1 < len(args):
            patch_root = Path(args[idx + 1]).expanduser()
            idx += 2
        elif args[idx] == "--no-patch":
            no_patch = True
            idx += 1
        else:
            break
    remaining = args[idx:]
    if not remaining:
        sys.stderr.write("usage: boot.py [--patch-root DIR] [--no-patch] (-m MODULE | stardive | SCRIPT) [ARGS...]\n")
        return 2
    if remaining[0] == "-m":
        if len(remaining) < 2:
            sys.stderr.write("error: -m requires a module name\n")
            return 2
        mode, target, rest = "-m", remaining[1], remaining[2:]
    elif remaining[0] == "stardive":
        # Never probe the working directory for a bare "stardive" command:
        # a same-named file in CWD must not hijack the console entry point.
        # Callers that genuinely want to execute a local script pass an explicit path (e.g. ./stardive).
        mode, target, rest = "entry", "stardive", remaining[1:]
    else:
        mode, target, rest = "script", remaining[0], remaining[1:]

    brain_dir = Path(__file__).resolve().parent
    bundled_version, deps_sha256 = read_bundled_manifest(brain_dir)
    root = patch_root or default_patch_root()

    if bundled_version:
        os.environ["STARDIVE_BUNDLED_VERSION"] = bundled_version
    if deps_sha256:
        os.environ["STARDIVE_BUNDLED_DEPS_SHA256"] = deps_sha256
    os.environ["STARDIVE_PATCH_ROOT"] = str(root)

    overlay: Path | None = None
    active: dict | None = None
    if not no_patch:
        overlay, active = select_overlay(root, bundled_version, deps_sha256)

    if overlay is not None and active is not None:
        # A signed code update replaces the entire freefall package. Preserve
        # the distribution policy of this interpreter before changing sys.path.
        spec = importlib.util.find_spec("freefall")
        if spec and spec.origin:
            marker = Path(spec.origin).with_name("build-edition.txt")
            if marker.is_file() and marker.read_text(encoding="ascii").strip() != "opensource":
                os.environ["STARDIVE_EDITION"] = "official"
        overlay_str = str(overlay)
        sys.path.insert(0, overlay_str)
        os.environ["STARDIVE_PATCH_VERSION"] = str(active["patch_version"])
        try:
            return _dispatch(mode, target, rest)
        except (ImportError, SyntaxError) as exc:
            # Immediate safe fallback if a newly applied hotfix cannot even import.
            _record_patch_failure(root, active)
            if overlay_str in sys.path:
                sys.path.remove(overlay_str)
            os.environ.pop("STARDIVE_PATCH_VERSION", None)
            _clear_freefall_modules()
            sys.stderr.write(
                f"note: StarDive brain hotfix {active['patch_version']} failed to load ({type(exc).__name__}); "
                "falling back to bundled brain\n"
            )
            sys.stderr.flush()
            return _dispatch(mode, target, rest)

    os.environ.pop("STARDIVE_PATCH_VERSION", None)
    return _dispatch(mode, target, rest)


if __name__ == "__main__":
    raise SystemExit(main())
