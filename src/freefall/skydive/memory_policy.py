"""Unified managed 4-table memory policy for hosted and open-source fast-brain sessions (Lane C / G7).

Ensures startup, mid-session toggle-on (`memory_on: False -> True`), process
restart resume, and full revocation behave symmetrically across both official
hosted (`raixis-realtime:*`) and open-source builds while preserving strict
async write thread isolation.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
import sqlite3
from typing import Any

from .context import ColdMemoryStore

MANAGED_DB_FILENAME = "fastbrain-memory.sqlite"


def _store_identity(path: Path) -> tuple[int, int, int, int] | None:
    try:
        info = path.stat(follow_symlinks=False)
    except OSError:
        return None
    if not info.st_ino:
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _unlink_corrupt_sqlite_files(
    disk_path: Path, error: sqlite3.DatabaseError, expected: tuple[int, int, int, int] | None
) -> bool:
    """Only remove the same managed file that failed to open or clear."""
    # An extended error can refer to a single index or virtual table.
    code = getattr(error, "sqlite_errorcode", None)
    if expected is None or not isinstance(code, int) or code not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
        return False
    sidecars = [Path(str(disk_path) + suffix) for suffix in ("-wal", "-shm")]
    try:
        if disk_path.is_symlink() or any(path.is_symlink() for path in sidecars):
            return False
        if _store_identity(disk_path) != expected:
            return False
        # A Windows sharing violation must leave the original journal intact.
        disk_path.unlink()
        for path in sidecars:
            if disk_path.exists():
                return False
            path.unlink(missing_ok=True)
    except OSError:
        return False
    return True


def open_managed_cold_store(
    disk_path: Path,
    *,
    encrypt: bool = True,
    reuse_frames: bool = True,
    pending_purge: bool = False,
) -> ColdMemoryStore:
    """Open a managed store and finish any pending clear before allowing hydration."""
    expected = _store_identity(disk_path)
    try:
        store = ColdMemoryStore(disk_path, encrypt=encrypt, reuse_frames=reuse_frames)
    except sqlite3.DatabaseError as exc:
        if not _unlink_corrupt_sqlite_files(disk_path, exc, expected):
            raise
        store = ColdMemoryStore(disk_path, encrypt=encrypt, reuse_frames=reuse_frames)
    if pending_purge:
        try:
            store.purge_scope("", vacuum=False)
        except BaseException:
            store.close()
            raise
    return store


@dataclass(frozen=True)
class ManagedMemoryPolicy:
    """Single source of truth for whether a fast-brain session persists to disk."""

    use_disk: bool
    managed_disk: bool
    db_path: str | Path
    encrypt: bool


def resolve_managed_memory_policy(
    session: Any,
    *,
    explicit_db: str | Path | None = None,
    encrypt_memory: bool = False,
) -> ManagedMemoryPolicy:
    """Resolve storage target identically at startup and on mid-session toggle-on.

    Both official hosted and open-source sessions authorize the encrypted
    managed disk store whenever `session.owner`, `session.memory_on`, and
    `session.cfg.data_dir` are set (and no explicit override DB is supplied).
    """
    if explicit_db is not None:
        return ManagedMemoryPolicy(
            use_disk=str(explicit_db) != ":memory:",
            managed_disk=False,
            db_path=explicit_db,
            encrypt=encrypt_memory or (str(explicit_db) != ":memory:"),
        )

    data_dir = getattr(getattr(session, "cfg", None), "data_dir", "") or ""
    authorized = (
        bool(getattr(session, "owner", False)) and bool(getattr(session, "memory_on", False)) and bool(data_dir)
    )
    if authorized:
        disk_path = Path(data_dir).expanduser() / MANAGED_DB_FILENAME
        return ManagedMemoryPolicy(
            use_disk=True,
            managed_disk=True,
            db_path=disk_path,
            encrypt=True,
        )

    return ManagedMemoryPolicy(
        use_disk=False,
        managed_disk=False,
        db_path=":memory:",
        encrypt=encrypt_memory,
    )


def upgrade_context_to_managed_disk(
    context: Any,
    *,
    disk_path: Path,
    scope_key: str,
    pending_purge: bool = False,
) -> tuple[ColdMemoryStore, bool]:
    """Safely upgrade a live `:memory:` context onto the encrypted managed SQLite store.

    Drains any queued `:memory:` closures before swapping so `_drain_writes`
    never touches a closed `:memory:` connection, then either hydrates existing
    durable state (if RAM is fresh) or enqueues current RAM goal/notes/turns
    onto the new disk store so restart resume is 100% symmetric with startup-on.

    Returns `(old_store, purged_pending)`.
    """
    old_store: ColdMemoryStore = context.store
    new_store = open_managed_cold_store(disk_path, pending_purge=pending_purge)

    # Drain any pending writes that captured `old_store` (`:memory:` writes run
    # synchronously on the event loop, never in a worker thread, so draining
    # them here eliminates any race before closing `old_store`).
    shutdown_pending = False
    while not context.writes.empty():
        item = context.writes.get_nowait()
        context.writes.task_done()
        if item is None:
            shutdown_pending = True

    # Bump generation so any in-flight closure referencing `old_store` becomes a no-op.
    context._rev += 1
    if hasattr(context, "_pending"):
        context._pending.clear()
    if hasattr(context, "_archive_ids"):
        context._archive_ids.clear()
    context.store = new_store
    context._prefix = scope_key if scope_key.endswith("/") else scope_key + "/"
    context._stable_scope = True
    context._persistence_enabled = True
    context._hydration_error = ""

    has_ram_state = bool(
        context._primary_goal is not None or context._live_notes or context._window_turns or context._compacted_summary
    )
    if not has_ram_state:
        context._hydrate_from_store()
    else:
        # Prevent logical_step collisions with pre-existing disk history by rebasing
        # RAM step counters strictly above the highest persisted logical_step in this scope.
        disk_max_step = 0
        with suppress(Exception):
            disk_max_step = int(new_store.max_logical_step(context._prefix) or 0)
        if disk_max_step > 0:
            context._step_counter += disk_max_step
            if getattr(context, "_header_step", 0) > 0:
                context._header_step += disk_max_step
            if context._primary_goal is not None:
                context._primary_goal = replace(
                    context._primary_goal, step_id=context._primary_goal.step_id + disk_max_step
                )
            if context._goal is not None:
                g_step, g_text, g_wav = context._goal
                context._goal = (g_step + disk_max_step, g_text, g_wav)
            if context._steering_notes:
                rebased_steering = [replace(n, step_id=n.step_id + disk_max_step) for n in context._steering_notes]
                context._steering_notes.clear()
                context._steering_notes.extend(rebased_steering)
            if context._failures:
                rebased_failures = [replace(f, step_id=f.step_id + disk_max_step) for f in context._failures]
                context._failures.clear()
                context._failures.extend(rebased_failures)
            if context._step_index:
                rebased_idx = [replace(s, step_id=s.step_id + disk_max_step) for s in context._step_index]
                context._step_index.clear()
                context._step_index.extend(rebased_idx)
            for turn in context._window_turns:
                turn.step_id += disk_max_step

        gen = context._rev
        if context._primary_goal is not None and context._primary_goal.text:
            context._enqueue_write(
                None,
                partial(
                    new_store.upsert_task,
                    context._prefix + "voice_goal",
                    context._primary_goal.text,
                    context._primary_goal.status,
                ),
                generation=gen,
            )
        notes = context._live_notes.strip()
        if notes:
            context._enqueue_write(
                None,
                partial(new_store.write_file, context._prefix + "vfs/notes.md", notes),
                generation=gen,
            )
        elif context._primary_goal is not None:
            # Avoid Frankenstein context where a new RAM goal inherits stale disk notes.
            context._enqueue_write(
                None,
                partial(new_store.delete_file, context._prefix + "vfs/notes.md"),
                generation=gen,
            )
        compacted = context._compacted_summary.strip()
        if compacted:
            context._enqueue_write(
                None,
                partial(new_store.write_file, context._prefix + "vfs/compacted.md", compacted),
                generation=gen,
            )
        elif context._primary_goal is not None:
            context._enqueue_write(
                None,
                partial(new_store.delete_file, context._prefix + "vfs/compacted.md"),
                generation=gen,
            )
        for turn in list(context._window_turns):
            if turn.frame is not None and hasattr(context, "_pending"):
                context._pending[turn.step_id] = turn.frame
            record = replace(turn, recalled_frame=None)
            context._enqueue_write(
                turn.step_id,
                partial(new_store._archive_turn, record, context._prefix),
                generation=gen,
            )
        context._queue_checkpoint(generation=gen)

    if shutdown_pending:
        context.writes.put_nowait(None)

    return old_store, pending_purge
