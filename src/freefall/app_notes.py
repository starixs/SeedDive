"""Per-app notes: short instructions the user wants followed in one app only.

"In Mail, sign emails with 'Best, Sam'" reaches the model only while Mail is
the session's target app or the frontmost app the client reports, and never
in any other app. Notes are the user's own words, kept in one owner-only JSON
file in the data folder (~/.stardive/app-notes.json). They are capped so they
cannot crowd the prompt, and they never change the safety rules: the prompt
says so, and the gate, confirmations and modes do not read them at all.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows: msvcrt.locking below instead
    fcntl = None
try:
    import msvcrt
except ImportError:  # macOS and Linux: fcntl.flock above
    msvcrt = None

LOCK_WAIT_S = 10.0  # how long a writer waits for another one on Windows
# Windows: another program can hold the notes file open for a moment (a
# reader, a virus scan); renaming over it or deleting it is retried then.
SHARING_RETRY_S = (0.001, 0.004, 0.016, 0.032, 0.064)

FILE_NAME = "app-notes.json"
MAX_APPS = 10
MAX_LINES = 5  # per app
MAX_CHARS = 200  # per line
MAX_APP_NAME = 256


def _lock_windows(fd: int) -> None:
    """The Windows equivalent of flock here: lock the first byte of the lock
    file. LK_NBLCK fails at once while another writer (a process, or another
    handle in this one) holds it, so wait with short sleeps, up to
    LOCK_WAIT_S."""
    deadline = time.monotonic() + LOCK_WAIT_S
    while True:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise AppNotesError("another program kept the per-app notes locked; try again") from None
            time.sleep(0.01)


def _while_shared(op):
    """Run `op`, retrying when Windows says another program has the file open
    (winerror 5 or 32); any other error is raised at once."""
    for delay in SHARING_RETRY_S:
        try:
            return op()
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (5, 32):
                raise
            time.sleep(delay)
    return op()


def _open_lock(path: Path) -> int:
    """Open (creating if needed) the writer lock file. On Windows several
    writers creating the lock file at the same moment can see EACCES from the
    C runtime (errno only, no winerror), so retry briefly; a real permission
    problem is raised by the last try."""
    if os.name != "nt":
        return os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    for delay in SHARING_RETRY_S:
        try:
            return os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        except PermissionError:
            time.sleep(delay)
    return os.open(path, os.O_CREAT | os.O_RDWR, 0o600)


class AppNotesError(ValueError):
    """A note or app name the store refuses, or a file it will not overwrite."""


class AppNotesConflict(AppNotesError):
    """The displayed notes no longer identify the current list for this app."""


def app_key(name: str) -> str:
    """How app names are compared: case, spaces and a trailing .app or .exe
    do not matter ("Mail", "mail.app"). Matching is exact otherwise, so notes
    for "Mail" never reach "Mailspring"."""
    key = name.strip().lower()
    for suffix in (".app", ".exe"):
        key = key.removesuffix(suffix)
    return key.strip()


def shown_name_hint(app: str, running) -> str | None:
    """The name macOS shows for a running app that `app` names only by its
    bundle ("Mail" typed, "Mail.app" running, shown as "Courrier" on a
    French Mac), or None. Notes match the name the client reports, which is
    the shown one, so notes under the bundle name would never be used.
    `running`: (bundle file name, shown name) pairs."""
    key = app_key(app)
    for bundle, shown in running:
        if key and app_key(bundle) == key and app_key(shown) != key:
            return shown
    return None


def _check_app(name: str) -> str:
    if not isinstance(name, str) or not app_key(name):
        raise AppNotesError("app name is empty")
    name = name.strip()
    if len(name) > MAX_APP_NAME or not name.isprintable():
        raise AppNotesError(f"app name must be printable and at most {MAX_APP_NAME} characters")
    return name


_SENSITIVE = re.compile(
    r"password|passwd|passcode|api[\s_-]*key|secret|token|private[\s_-]*key|credential|"
    r"密码|口令|验证码|密钥|令牌|私钥|助记词|银行卡号|身份证号",
    re.I,
)
_SECRET_PREFIX = re.compile(r"(?:sk-|gh[pousr]_|github_pat_|akia|eyj)[a-z0-9_./+=-]{6,}", re.I)


def looks_sensitive(line: str) -> bool:
    """True when a note contains a password/key keyword or secret-like token."""
    if _SENSITIVE.search(line) or _SECRET_PREFIX.search(line):
        return True
    for word in line.split():
        core = word.strip(".,:;()[]{}'\"<>，。；：！“”")
        if (
            len(core) >= 20
            and re.fullmatch(r"[\w./+=-]+", core)
            and any(c.isalpha() for c in core)
            and any(c.isdigit() for c in core)
        ):
            return True
    return False


def _check_line(line: str) -> str:
    if not isinstance(line, str) or not line.strip():
        raise AppNotesError("note is empty")
    line = line.strip()
    if not line.isprintable():
        raise AppNotesError("a note is one line of plain text")
    if len(line) > MAX_CHARS:
        raise AppNotesError(f"a note is at most {MAX_CHARS} characters")
    if looks_sensitive(line):
        raise AppNotesError("note looks like a password, key, or secret; not saved")
    return line


def _check_index(index: int) -> int:
    if type(index) is not int or index < 0:
        raise AppNotesError("note index must be a non-negative integer")
    return index


def notes_version(lines: list[str]) -> str:
    """Fingerprint one app's displayed lines in order. Notes cannot contain line breaks."""
    return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


def _visible_rows(lines: list) -> list[tuple[int, str]]:
    """Keep the physical offsets of the same rows the client sees."""
    rows = []
    for index, line in enumerate(lines):
        try:
            rows.append((index, _check_line(line)))
        except AppNotesError:
            continue
        if len(rows) == MAX_LINES:
            break
    return rows


def read_app_table(path: Path) -> dict:
    """Read the unfiltered table for the store and doctor. Use AppNotes.all() for notes."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except RecursionError as exc:
        raise AppNotesError("app-notes JSON is nested too deeply") from exc
    apps = raw.get("apps") if isinstance(raw, dict) else None
    if not isinstance(apps, dict):
        raise AppNotesError("no apps table")
    version = raw.get("version", 1)
    if type(version) is not int or version != 1:
        raise AppNotesError("unsupported app-notes version")
    return apps


class AppNotes:
    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()

    @classmethod
    def in_data_dir(cls, data_dir: str | Path) -> AppNotes:
        return cls(Path(data_dir).expanduser() / FILE_NAME)

    # ------------------------------------------------------------------ read
    def _table(self) -> dict:
        try:
            return read_app_table(self.path)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise AppNotesError(f"cannot read {self.path}: {exc}") from exc

    def _read(self, apps: dict | None = None) -> dict[str, list[str]]:
        # A read never exposes a filtered row. A write preserves the original arrays.
        if apps is None:
            apps = self._table()
        out: dict[str, list[str]] = {}
        for name, lines in apps.items():
            if len(out) >= MAX_APPS or not isinstance(lines, list):
                continue
            try:
                name = _check_app(name)
            except AppNotesError:
                continue
            if kept := _visible_rows(lines):
                out[name] = [line for _, line in kept]
        return out

    def all(self) -> dict[str, list[str]]:
        return self._read()

    def for_app(self, name: str | None) -> tuple[str, list[str]] | None:
        """(stored app name, its notes) for `name`, or None. Never raises: a
        broken file means no notes, not a failed task."""
        if not name or not app_key(name):
            return None
        try:
            notes = self._read()
        except AppNotesError:
            return None
        key = app_key(name)
        for app, lines in notes.items():
            if app_key(app) == key:
                return app, lines
        return None

    # ----------------------------------------------------------------- write
    @contextmanager
    def _locked(self):
        """One writer at a time (the app and a terminal can both change notes):
        an exclusive lock on a lock file next to the notes for the whole
        read-modify-write, flock on macOS and Linux and msvcrt.locking on
        Windows. Writes go through a unique temp file and an atomic replace,
        so a reader never sees half a file."""
        # Private like the rest of the data folder (tasks, control endpoint).
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = _open_lock(self.path.with_name(self.path.name + ".lock"))
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            elif msvcrt is not None:
                _lock_windows(fd)
                try:
                    yield
                finally:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:  # no lock call on this system: the atomic replace still keeps the file whole
                yield
        finally:
            os.close(fd)  # closing releases a flock

    def _edit(self, app: str, if_version: str | None = None) -> tuple[dict, dict[str, list[str]], str]:
        """Resolve both the stored key and the visible version under the writer lock."""
        apps = self._table()
        notes = self._read(apps)
        key = app_key(app)
        matches = [name for name in apps if app_key(name) == key]
        if len(matches) > 1:
            raise AppNotesConflict("multiple stored names match this app")
        raw = matches[0] if matches else app
        if raw in apps and not isinstance(apps[raw], list):
            raise AppNotesError("invalid stored notes for this app")
        if if_version is not None:
            if not isinstance(if_version, str) or not re.fullmatch(r"[0-9a-f]{64}", if_version):
                raise AppNotesError("invalid notes version")
            if raw.strip() not in notes or notes_version(notes[raw.strip()]) != if_version:
                raise AppNotesConflict("notes changed since the last refresh")
        return apps, notes, raw

    def _write(self, apps: dict, notes: dict[str, list[str]]) -> None:
        """Replace the file atomically. Call with the lock held."""
        # Removing a visible line must not silently promote a previously capped row.
        if self._read(apps) != notes:
            raise AppNotesConflict("the requested change would reveal additional notes")
        if not apps:
            self._unlink()
            return
        # A unique temp name in the same folder: two writers never share one.
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=self.path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:  # mkstemp makes it 0600
                json.dump({"version": 1, "apps": apps}, fh, ensure_ascii=False, indent=2)
            _while_shared(lambda: os.replace(tmp, self.path))
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def _unlink(self) -> None:
        try:
            _while_shared(self.path.unlink)
        except FileNotFoundError:
            pass

    def add(self, app: str, line: str) -> tuple[str, list[str]]:
        """Append one note for `app`; returns the app's stored name (as first
        added, so "mail.app" adds to "Mail") and its notes."""
        app, line = _check_app(app), _check_line(line)
        with self._locked():
            apps, notes, raw = self._edit(app)
            stored = raw.strip()
            if stored not in notes:
                if len(notes) >= MAX_APPS:
                    raise AppNotesError(f"notes are kept for at most {MAX_APPS} apps; remove one first")
                notes[stored] = []
            if line in notes[stored]:
                # Exact text only (case counts). Two equal notes add nothing,
                # and a list that names one note twice confuses the screen.
                raise AppNotesError(f"{stored} already has that note")
            if len(notes[stored]) >= MAX_LINES:
                raise AppNotesError(f"{stored} already has {MAX_LINES} notes; remove some first")
            notes[stored].append(line)
            apps.setdefault(raw, []).append(line)
            self._write(apps, notes)
        return stored, notes[stored]

    def update_line(self, app: str, index: int, line: str, *, if_version: str | None = None) -> tuple[str, list[str]]:
        """Replace one note line for `app` at 0-based `index`."""
        app, index, line = _check_app(app), _check_index(index), _check_line(line)
        with self._locked():
            apps, notes, raw = self._edit(app, if_version)
            stored = raw.strip()
            if stored not in notes:
                raise AppNotesError(f"no notes for {app}")
            if index >= len(notes[stored]):
                raise AppNotesError("note index out of range")
            if any(i != index and existing == line for i, existing in enumerate(notes[stored])):
                raise AppNotesError(f"{stored} already has that note")
            notes[stored][index] = line
            physical, _ = _visible_rows(apps[raw])[index]
            apps[raw][physical] = line
            self._write(apps, notes)
        return stored, notes[stored]

    def remove_line(self, app: str, index: int, *, if_version: str | None = None) -> tuple[str, list[str]]:
        """Remove one note line for `app` at 0-based `index`; removes the app when empty."""
        app, index = _check_app(app), _check_index(index)
        with self._locked():
            apps, notes, raw = self._edit(app, if_version)
            stored = raw.strip()
            if stored not in notes:
                raise AppNotesError(f"no notes for {app}")
            if index >= len(notes[stored]):
                raise AppNotesError("note index out of range")
            notes[stored].pop(index)
            remaining = list(notes[stored])
            if not remaining:
                del notes[stored]
            physical, _ = _visible_rows(apps[raw])[index]
            apps[raw].pop(physical)
            if not apps[raw]:
                del apps[raw]
            self._write(apps, notes)
        return stored, remaining

    def remove(self, app: str, *, if_version: str | None = None) -> str | None:
        """Forget every note for `app`; returns its stored name, or None when
        it had none."""
        if not app_key(app):
            return None
        with self._locked():
            apps, notes, raw = self._edit(app, if_version)
            if raw not in apps:
                return None
            stored = raw.strip()
            del apps[raw]
            notes.pop(stored, None)
            self._write(apps, notes)
        return stored

    def clear(self) -> None:
        """Delete the notes file (all apps)."""
        with self._locked():
            self._unlink()
