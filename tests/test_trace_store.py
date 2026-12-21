import asyncio
import json
import os
import re
import stat
from datetime import datetime, timedelta

import pytest

from freefall.live import trace_store
from freefall.live.trace_store import TraceStore


pytestmark = pytest.mark.skipif(os.name != "posix", reason="Private POSIX trace files")


def test_visible_before_close_and_drained_once(tmp_path):
    directory = tmp_path.resolve() / "local" / "traces"

    async def run():
        store = TraceStore(directory)
        assert re.fullmatch("[0-9a-f]{32}", store.trace_id)
        path = directory / f"seed-{store.trace_id}.jsonl"
        row = dict(ms=0, event="start", seq=99, trace_id="ignored")
        store.record(row)
        row["event"] = "changed"
        async with asyncio.timeout(3):
            while not path.exists() or not path.read_bytes().endswith(b"\n"):
                await asyncio.sleep(0.005)
        assert json.loads(path.read_bytes())["event"] == "start"
        for i in range(1, 11):
            store.record(dict(ms=i, event="step", action=i))
        await asyncio.gather(store.close(), store.close())
        await store.close()
        assert store.status() == dict(trace_id=store.trace_id, dropped=0, error=None)
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        assert len(rows) == 11
        for i, item in enumerate(rows):
            assert datetime.fromisoformat(item.pop("ts")).utcoffset() == timedelta(0)
            fields = dict(event="step", action=i) if i else dict(event="start")
            assert item == dict(schema=1, trace_id=store.trace_id, seq=i + 1, ms=i, **fields)

    asyncio.run(run())


def write_session(directory, count=1):
    async def run():
        store = TraceStore(directory)
        for i in range(count):
            store.record(dict(ms=i, event="step"))
        await store.close()
        return store.status()

    return asyncio.run(run())


@pytest.mark.parametrize("kind", ["directory_link", "parent_link", "public", "file", "traversal"])
def test_unsafe_directory(tmp_path, kind):
    root = tmp_path.resolve()
    target = root / "target"
    target.mkdir(mode=0o700)
    path = root / "unsafe"
    if kind.endswith("link"):
        path.symlink_to(target)
        if kind == "parent_link":
            path /= "child"
    elif kind == "public":
        path.mkdir()
        path.chmod(0o755)
    elif kind == "file":
        path.touch()
    else:
        path = target / ".." / "target"
    status = write_session(path, 3)
    assert status["error"] == "open"
    assert status["dropped"] == 3
    assert not list(target.iterdir())
    assert not list(root.rglob("*.jsonl"))


def test_retention_only_removes_private_sessions(tmp_path, monkeypatch):
    monkeypatch.setattr(trace_store, "_MAX_FILES", 2)
    root = tmp_path.resolve()
    first = write_session(root)
    os.utime(root / f"seed-{first['trace_id']}.jsonl", (1, 1))
    other = root / "seed-unrelated.jsonl"
    other.write_text("keep")
    link = root / f"seed-{'a' * 32}.jsonl"
    link.symlink_to(other)
    second = write_session(root)
    third = write_session(root)
    assert len({s["trace_id"] for s in (first, second, third)}) == 3
    assert set(root.iterdir()) == {other, link, *(root / f"seed-{s['trace_id']}.jsonl" for s in (second, third))}
    assert link.is_symlink() and other.read_text() == "keep"


@pytest.mark.parametrize(
    "limit,value,error,kept",
    [
        ("_QUEUE_LIMIT", 2, "overflow", 2),
        ("_MAX_BYTES", 200, "size_limit", 1),
    ],
)
def test_limits(tmp_path, monkeypatch, limit, value, error, kept):
    monkeypatch.setattr(trace_store, limit, value)
    root = tmp_path.resolve()
    status = write_session(root, 5)
    assert status["error"] == error
    assert status["dropped"] == 5 - kept
    data = next(root.glob("seed-*.jsonl")).read_bytes()
    assert len(data) <= trace_store._MAX_BYTES
    assert [json.loads(line)["ms"] for line in data.splitlines()] == list(range(kept))


def test_disk_error_is_redacted(tmp_path, monkeypatch):
    def fail(fd, data):
        raise OSError("synthetic detail")

    monkeypatch.setattr(trace_store.os, "write", fail)
    status = write_session(tmp_path.resolve(), 4)
    assert status == dict(trace_id=status["trace_id"], dropped=4, error="write")


def test_rotation_skips_active_session(tmp_path, monkeypatch):
    monkeypatch.setattr(trace_store, "_MAX_FILES", 2)
    root = tmp_path.resolve()

    async def run():
        active = TraceStore(root)
        active.record(dict(ms=0, event="start"))
        path = root / f"seed-{active.trace_id}.jsonl"
        async with asyncio.timeout(3):
            while not path.exists() or not path.stat().st_size:
                await asyncio.sleep(0.005)
        os.utime(path, (1, 1))
        for _ in range(2):
            other = TraceStore(root)
            other.record(dict(ms=0, event="start"))
            await other.close()
            assert other.status()["error"] is None
        active.record(dict(ms=1, event="end"))
        await active.close()
        assert len(list(root.iterdir())) == 2
        assert [json.loads(line)["event"] for line in path.read_text().splitlines()] == ["start", "end"]

    asyncio.run(run())
