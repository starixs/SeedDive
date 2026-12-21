"""Local Seed traces. Callers supply only allowlisted, redacted event fields."""

import asyncio
import json
import os
import re
import stat
import sys
import uuid
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

_QUEUE_LIMIT = 1024
_MAX_BYTES = 8 * 1024 * 1024
_MAX_FILES = 20
_NAME = re.compile(r"seed-[0-9a-f]{32}\.jsonl")


def _private_directory(path: Path) -> int:
    # Pin each component so replacing a checked path cannot redirect writes or pruning.
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(path.anchor, flags)
    try:
        for part in path.parts[1:]:
            try:
                child = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError
        return fd
    except BaseException:
        os.close(fd)
        raise


def _open_trace(directory: Path, trace_id: str) -> int:
    import fcntl

    parent = _private_directory(directory)
    try:
        # Serialize creation and retention across sessions. Never evict an active writer.
        fcntl.flock(parent, fcntl.LOCK_EX)
        files = []
        for name in os.listdir(parent):
            if not _NAME.fullmatch(name):
                continue
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if (
                stat.S_ISREG(info.st_mode)
                and info.st_uid == os.getuid()
                and stat.S_IMODE(info.st_mode) == 0o600
                and info.st_nlink == 1
            ):
                files.append((info.st_mtime_ns, name))
        remaining = len(files)
        for _, name in sorted(files):
            if remaining < _MAX_FILES:
                break
            old = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            try:
                try:
                    fcntl.flock(old, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                os.unlink(name, dir_fd=parent)
                remaining -= 1
            finally:
                os.close(old)
        if remaining >= _MAX_FILES:
            raise OSError
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(f"seed-{trace_id}.jsonl", flags, 0o600, dir_fd=parent)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return fd
        except BaseException:
            os.close(fd)
            raise
    finally:
        os.close(parent)


class TraceStore:
    """One event-loop producer and a single ordered, off-loop disk writer."""

    def __init__(self, directory: Path):
        self.trace_id = uuid.uuid4().hex
        self._queue: asyncio.Queue[dict | None] = asyncio.Queue(_QUEUE_LIMIT + 1)
        self._closed = False
        self._dropped = 0
        self._error: str | None = None
        self._seq = 0
        self._writer = asyncio.create_task(self._run(directory))

    def status(self) -> dict:
        return {"trace_id": self.trace_id, "dropped": self._dropped, "error": self._error}

    def record(self, row: dict) -> None:
        if self._closed or self._writer.done():
            self._dropped += 1
            return
        self._seq += 1
        if self._queue.qsize() >= _QUEUE_LIMIT:
            self._dropped += 1
            self._error = "overflow"
            return
        self._queue.put_nowait(
            dict(row, schema=1, trace_id=self.trace_id, seq=self._seq, ts=datetime.now(UTC).isoformat())
        )

    async def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._queue.put_nowait(None)  # reserved slot even during overflow
        await asyncio.shield(self._writer)

    async def _run(self, directory: Path) -> None:
        fd = None
        size = 0
        try:
            while (row := await self._queue.get()) is not None:
                try:
                    line = (json.dumps(row, allow_nan=False, separators=(",", ":")) + "\n").encode()
                except (TypeError, ValueError, RecursionError):
                    self._error = "invalid_row"
                    self._dropped += 1
                    continue
                if size + len(line) > _MAX_BYTES:
                    self._error = "size_limit"
                    self._dropped += 1
                    break
                if fd is None:
                    fd = await asyncio.to_thread(_open_trace, directory, self.trace_id)
                if await asyncio.to_thread(os.write, fd, line) != len(line):
                    await asyncio.to_thread(os.ftruncate, fd, size)
                    raise OSError
                size += len(line)
        except Exception:
            self._error = "open" if fd is None else "write"
            self._dropped += 1
        finally:
            if fd is not None:
                try:
                    await asyncio.to_thread(os.close, fd)
                except Exception:
                    self._error = "close"
            if self._error:
                with suppress(OSError, ValueError):
                    print(f"Seed trace incomplete ({self._error})", file=sys.stderr)
            while not self._queue.empty():
                if self._queue.get_nowait() is not None:
                    self._dropped += 1
