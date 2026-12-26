#!/usr/bin/env python3
"""Small checks of the CI gate (make ci) that no off-the-shelf tool does. Stdlib only.

    python3 scripts/ci/gate.py pins [--out FILE]   every Python dependency is pinned exactly;
                                                   writes them (markers dropped) for pip-audit
    python3 scripts/ci/gate.py audit-pins FILE CMD run CMD on every pin without duplicate project names in a batch
    python3 scripts/ci/gate.py leaks               no machine paths or personal emails in tracked text files
    python3 scripts/ci/gate.py conflicts           no merge conflict markers in any tracked text file
    python3 scripts/ci/gate.py workflows           workflow policy: no pull_request_target, actions
                                                   pinned by commit, read-only token by default,
                                                   a timeout on every job, no continue-on-error

Exit code 0 when the check passes, 1 with one line per problem otherwise.
"""

from __future__ import annotations

import argparse
import fnmatch
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent


# ---------------------------------------------------------------- pins
PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]*\])?==([A-Za-z0-9.+!-]+)$")


def pins(out: Path | None) -> list[str]:
    """Every requirement in pyproject.toml (runtime, build and every extra) must be `name==version`."""
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    reqs = list(data["project"].get("dependencies", []))
    for extra in data["project"].get("optional-dependencies", {}).values():
        reqs += extra
    reqs += data.get("build-system", {}).get("requires", [])
    problems, lines = [], []
    for req in reqs:
        spec = req.split(";", 1)[0].strip()
        m = PIN.match(spec.replace(" ", ""))
        if not m:
            problems.append(f"pyproject.toml: not pinned to an exact version: {req}")
            continue
        line = f"{m.group(1)}=={m.group(3)}"
        if line not in lines:
            lines.append(line)
    if out and not problems:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text("".join(line + "\n" for line in sorted(lines, key=str.lower)), encoding="utf-8")
    return problems


def audit_pins(path: Path, auditor: list[str]) -> list[str]:
    """Check all versions, with one pin per normalized project in each pip-audit call."""
    batches: list[dict[str, str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        pin = PIN.fullmatch(line)
        if not pin:
            return ["not an exact dependency pin"]
        name = re.sub(r"[-_.]+", "-", pin[1]).lower()
        for batch in batches:
            if name not in batch:
                batch[name] = line
                break
        else:
            batches.append({name: line})
    if not batches or not auditor:
        return ["expected at least one pin and an audit command"]

    problems = []
    with tempfile.TemporaryDirectory(prefix="stardive-pins-") as folder:
        for i, batch in enumerate(batches, 1):
            file = Path(folder) / f"pins-{i}.txt"
            file.write_text("".join(pin + "\n" for pin in batch.values()), encoding="utf-8")
            print(f"Auditing batch {i}/{len(batches)} ({len(batch)} pins)", flush=True)
            result = subprocess.run([*auditor, "-r", str(file)], check=False)
            if result.returncode:
                problems.append(f"audit failed for batch {i} (exit {result.returncode})")
    return problems


# ---------------------------------------------------------------- leaks
# A home folder of a real machine, and an email that is not a placeholder or
# a GitHub noreply address. The same rules the public tree is exported under.
MACHINE_PATH = re.compile(
    r"/Users/(?!Shared\b)[A-Za-z0-9._-]+|/home/[a-z][a-z0-9._-]+|[A-Z]:\\{1,2}Users\\{1,2}(?!runneradmin\b)\w+"
)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[A-Za-z][\w.-]*")
EMAIL_OK = re.compile(r"@(example\.(com|org|net)|users\.noreply\.github\.com)$")
_EMAIL_LOCAL_CHAR = re.compile(r"[\w.+-]")
_EMAIL_DOMAIN = re.compile(r"[\w-]+\.[A-Za-z][\w.-]*")
SKIP_DIRS = ("docs/",)  # the website: generated from a template the export already scanned


def _iter_emails(line: str):
    """Yield the same Match objects as EMAIL.finditer(line) in linear time.

    EMAIL's unanchored local-part (`[\\w.+-]+`) backtracks quadratically on long
    word runs without `@` (public #1090). Scanning `@` positions, checking the
    adjacent local character and domain first, and walking back at most to the
    end of the previous match preserves exact non-overlapping semantics in O(N).
    """
    if "@" not in line:
        return
    pos = 0
    n = len(line)
    while pos < n:
        at = line.find("@", pos)
        if at < 0:
            return
        if at > pos and _EMAIL_LOCAL_CHAR.fullmatch(line[at - 1]) and _EMAIL_DOMAIN.match(line, at + 1):
            start = at - 1
            while start > pos and _EMAIL_LOCAL_CHAR.fullmatch(line[start - 1]):
                start -= 1
            m = EMAIL.match(line, start)
            if m is not None:
                yield m
                pos = m.end()
                continue
        pos = at + 1


def tracked_text_files(skip: tuple[str, ...] = SKIP_DIRS) -> list[Path]:
    res = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True)
    files = []
    for rel in res.stdout.decode().split("\0"):
        if not rel or (skip and rel.startswith(skip)):
            continue
        p = ROOT / rel
        if p.is_file() and not p.is_symlink():
            files.append(p)
    return files


def leaks() -> list[str]:
    problems = []
    for p in tracked_text_files():
        try:
            text = p.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            continue  # binary
        rel = p.relative_to(ROOT)
        for i, line in enumerate(text.splitlines(), start=1):
            if MACHINE_PATH.search(line):
                problems.append(f"{rel}:{i}: machine path: {line.strip()[:160]}")
            for m in _iter_emails(line):
                if not EMAIL_OK.search(m.group(0)):
                    problems.append(f"{rel}:{i}: email: {line.strip()[:160]}")
    return problems


# ---------------------------------------------------------------- conflicts
# The lines git writes around a conflict: `<<<<<<< ours`, `||||||| base`
# (diff3) and `>>>>>>> theirs`, at the start of a line. A bare `=======` is
# not flagged on its own: Markdown and reStructuredText underline headings
# with it, and it never appears without the other two.
CONFLICT_MARKER = re.compile(r"^(<{7}|\|{7}|>{7})(?: |$)")


def conflict_problems(text: str, rel: str) -> list[str]:
    return [
        f"{rel}:{i}: merge conflict marker: {line.strip()[:80]}"
        for i, line in enumerate(text.splitlines(), start=1)
        if CONFLICT_MARKER.match(line)
    ]


def conflicts() -> list[str]:
    """Every tracked text file, the website under docs/ included."""
    problems = []
    for p in tracked_text_files(skip=()):
        try:
            text = p.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            continue  # binary
        problems += conflict_problems(text, str(p.relative_to(ROOT)))
    return problems


# ---------------------------------------------------------------- workflows
USES = re.compile(r"^\s*(?:-\s+)?uses:\s*['\"]?([^'\"\s#]+)")
PINNED = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
TOP_KEY = re.compile(r"^([A-Za-z_][\w-]*):")
JOB_KEY = re.compile(r"^  ([A-Za-z_][\w-]*)\s*:(?:\s*(?:#.*)?)$")
READ_ONLY = re.compile(r"^permissions:\s*(\{\s*\}|read-all)?\s*$")


def workflow_problems(path: Path) -> list[str]:
    rel = path.relative_to(ROOT)
    lines = path.read_text(encoding="utf-8").splitlines()
    problems = []
    top_perms: list[str] | None = None
    jobs: dict[str, list[str]] = {}
    section, job = None, None
    for i, line in enumerate(lines, start=1):
        if line.strip().startswith("#") or not line.strip():
            continue
        if "pull_request_target" in line:
            problems.append(f"{rel}:{i}: pull_request_target is not allowed")
        if re.match(r"^\s*continue-on-error:", line):
            problems.append(f"{rel}:{i}: continue-on-error is not allowed (skip the one test instead)")
        m = USES.match(line)
        if m and not m.group(1).startswith("./") and not PINNED.match(m.group(1)):
            problems.append(f"{rel}:{i}: action not pinned by full commit SHA: {m.group(1)}")
        top = TOP_KEY.match(line)
        if top:
            section, job = top.group(1), None
            if section == "permissions":
                top_perms = [line]
            continue
        if section == "permissions" and top_perms is not None:
            top_perms.append(line)
        if section == "jobs":
            jm = JOB_KEY.match(line)
            if jm:
                job = jm.group(1)
                jobs[job] = []
            elif job:
                jobs[job].append(line)
    if top_perms is None:
        problems.append(f"{rel}: no top-level permissions (want contents: read or {{}})")
    else:
        head = top_perms[0]
        body = [l.strip() for l in top_perms[1:]]
        if not (READ_ONLY.match(head) and (body == [] or all(re.fullmatch(r"[\w-]+:\s*(read|none)", b) for b in body))):
            problems.append(f"{rel}: top-level permissions must be read-only: {' '.join([head.strip(), *body])}")
    for name, body in jobs.items():
        if not any(re.match(r"^    timeout-minutes:\s*\d+", l) for l in body):
            problems.append(f"{rel}: job {name} has no timeout-minutes")
    return problems


def workflows() -> list[str]:
    files = sorted((ROOT / ".github" / "workflows").glob("*.y*ml"))
    if not files:
        return ["no workflows found in .github/workflows"]
    problems = []
    for f in files:
        problems += workflow_problems(f)
    return problems


# ---------------------------------------------------------------- package-data
def package_data() -> list[str]:
    """Every tracked non-Python file under src/freefall/ must be declared in
    pyproject.toml [tool.setuptools.package-data] so wheels and hotfixes ship
    the exact same data files as editable dev installs.
    """
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    declared = data.get("tool", {}).get("setuptools", {}).get("package-data", {}).get("freefall", [])
    patterns = [str(p) for p in declared if isinstance(p, str)]
    pkg_dir = ROOT / "src" / "freefall"
    problems: list[str] = []
    for p in tracked_text_files(skip=()):
        if pkg_dir not in p.parents:
            continue
        rel = p.relative_to(pkg_dir)
        if "__pycache__" in rel.parts or p.suffix in (".py", ".pyc", ".pyo"):
            continue
        rel_posix = rel.as_posix()
        if not any(fnmatch.fnmatch(rel_posix, pat) for pat in patterns):
            problems.append(
                f"src/freefall/{rel_posix}: non-Python file is missing from pyproject.toml [tool.setuptools.package-data]"
            )
    return problems


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pins")
    p.add_argument("--out", type=Path)
    audit = sub.add_parser("audit-pins")
    audit.add_argument("path", type=Path)
    audit.add_argument("auditor", nargs=argparse.REMAINDER)
    sub.add_parser("leaks")
    sub.add_parser("conflicts")
    sub.add_parser("workflows")
    sub.add_parser("package-data")
    args = ap.parse_args(argv)
    if args.cmd == "pins":
        problems = pins(args.out)
    elif args.cmd == "audit-pins":
        problems = audit_pins(args.path, args.auditor)
    elif args.cmd == "leaks":
        problems = leaks()
    elif args.cmd == "conflicts":
        problems = conflicts()
    elif args.cmd == "package-data":
        problems = package_data()
    else:
        problems = workflows()
    for line in problems:
        print(line)
    print(f"{args.cmd}: " + ("ok" if not problems else f"{len(problems)} problem(s)"))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
