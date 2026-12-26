"""Regression tests for cross-client memory.set protocol, corrupt DB recovery, and revocation races."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing

import pytest

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import Session
from freefall.skydive.adapters import qwen_realtime
from freefall.skydive.context import ColdMemoryStore
from freefall.skydive.memory_policy import MANAGED_DB_FILENAME, upgrade_context_to_managed_disk


class _FakeWS:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, raw) -> None:
        if isinstance(raw, str):
            self.sent.append(raw)


def test_failed_schema_initialization_closes_the_handle_even_with_a_live_traceback(tmp_path, monkeypatch):
    """Windows cannot discard a corrupt DB while the failed constructor still owns it."""
    path = tmp_path / MANAGED_DB_FILENAME
    path.write_bytes(b"offline non-database" * 32)
    connect = sqlite3.connect
    connections = []

    def tracked(*args, **kwargs):
        conn = connect(*args, **kwargs)
        connections.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", tracked)
    with pytest.raises(sqlite3.DatabaseError) as failure:
        ColdMemoryStore(path)
    assert failure.value.sqlite_errorcode == sqlite3.SQLITE_NOTADB
    assert len(connections) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        connections[0].execute("SELECT 1")


def test_busy_managed_db_survives_open_and_purge_failures(tmp_path, monkeypatch):
    from freefall.skydive.memory_policy import open_managed_cold_store

    path = tmp_path / MANAGED_DB_FILENAME
    store = ColdMemoryStore(path)
    store.write_file("notes", "keep the original")
    store.close()
    original = path.read_bytes()
    session = Session(Config(data_dir=str(tmp_path), stt="none"), _FakeWS())
    session.owner = True

    def unavailable(*args, **kwargs):
        exc = sqlite3.OperationalError("database is locked")
        exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise exc

    with monkeypatch.context() as m:
        m.setattr(sqlite3, "connect", unavailable)
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            open_managed_cold_store(path, encrypt=False)
        assert path.read_bytes() == original
        session._purge_managed_fastbrain_db()
        assert session._pending_fastbrain_purge
        assert path.read_bytes() == original

    session._purge_managed_fastbrain_db()
    assert not session._pending_fastbrain_purge
    reopened = ColdMemoryStore(path)
    try:
        assert reopened.read_file("notes") is None
    finally:
        reopened.close()


@pytest.mark.parametrize("changed", [None, "", "-wal", "-shm"])
def test_pending_owner_clear_never_follows_a_replacement_store(tmp_path, monkeypatch, changed):
    from pathlib import Path

    from freefall.skydive.memory_policy import resolve_managed_memory_policy

    path = tmp_path / MANAGED_DB_FILENAME
    ColdMemoryStore(path, encrypt=False).close()
    session = Session(Config(data_dir=str(tmp_path), stt="none"), _FakeWS())
    session.owner = True
    session._client_memory_enabled = True

    def busy(*args, **kwargs):
        error = sqlite3.OperationalError("database is locked")
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise error

    with monkeypatch.context() as m:
        m.setattr(sqlite3, "connect", busy)
        session._purge_managed_fastbrain_db()
    if changed is not None:
        replacement = tmp_path / "replacement"
        ColdMemoryStore(replacement, encrypt=False).close()
        replacement.replace(Path(f"{path}{changed}"))
    policy = resolve_managed_memory_policy(session)
    assert session._pending_fastbrain_purge
    assert policy.managed_disk is (changed is None)
    assert policy.db_path == (path if changed is None else ":memory:")


@pytest.mark.parametrize("upgrade", [False, True])
def test_enable_after_failed_owner_clear_keeps_a_new_database(tmp_path, monkeypatch, upgrade):
    from unittest.mock import Mock

    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-replacement-fixture")
    path = tmp_path / MANAGED_DB_FILENAME
    with closing(ColdMemoryStore(path, encrypt=True)) as store:
        store.write_file("saved", "original")

    async def run():
        session = Session(Config(stt="none", data_dir=str(tmp_path)), _FakeWS())
        session.owner = True
        session.set_memory("enabled", enabled=True)
        with monkeypatch.context() as m:
            m.setattr(sqlite3, "connect", Mock(side_effect=sqlite3.OperationalError("busy")))
            session.set_memory("", enabled=False)
        assert session._pending_fastbrain_purge
        fresh = tmp_path / "new.sqlite"
        with closing(ColdMemoryStore(fresh, encrypt=True)) as replacement:
            replacement.write_file("saved", "new")
        fresh.replace(path)

        def connect():
            return QwenDirectLiveAgent(session, adapter=qwen_realtime.QwenRealtimeAdapter("offline"))

        agent = connect() if upgrade else None
        session.set_memory("enabled", enabled=True)
        if agent is None:
            agent = connect()
        else:
            agent.refresh_user_context()
        try:
            assert agent.context.store.path == ":memory:"
            assert session._pending_fastbrain_purge
            assert agent.context.store.read_file("saved") is None
        finally:
            await agent.close()

        with closing(ColdMemoryStore(path, encrypt=True)) as check:
            assert check.read_file("saved") == "new"
        # An explicit new clear targets the current file. Logical deletion is
        # committed before vacuum gets a chance to run.
        session.set_memory("", enabled=False, clear=True)
        assert not session._pending_fastbrain_purge
        with closing(ColdMemoryStore(path, encrypt=True)) as check:
            assert check.read_file("saved") is None
        await session.close()

    asyncio.run(run())


def test_failed_corrupt_purge_is_not_reported_as_complete(tmp_path, monkeypatch):
    path = tmp_path / MANAGED_DB_FILENAME
    path.write_bytes(b"not a database" * 64)
    session = Session(Config(data_dir=str(tmp_path), stt="none"), _FakeWS())
    session.owner = True
    unlink = type(path).unlink

    def held(candidate, *args, **kwargs):
        if candidate == path:
            raise PermissionError("file in use")
        return unlink(candidate, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(type(path), "unlink", held)
        session._purge_managed_fastbrain_db()
        assert session._pending_fastbrain_purge and path.exists()

    session._purge_managed_fastbrain_db()
    assert not session._pending_fastbrain_purge and not path.exists()


@pytest.mark.parametrize("case", ["missing", "empty", "one-byte", "damaged", "root-pages", "unrelated"])
def test_open_keeps_committed_wal_for_the_matching_checkpoint(tmp_path, case):
    from freefall.skydive.memory_policy import open_managed_cold_store

    seed = tmp_path / "seed.sqlite"
    with closing(ColdMemoryStore(seed)) as store:
        store.db.execute("PRAGMA wal_autocheckpoint=0")
        store.db.execute("INSERT INTO files(path, content, updated_at) VALUES ('note', 'retained', 1)")
        store.db.commit()
        assert store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        page = store.db.execute("PRAGMA page_size").fetchone()[0]
        original = seed.read_bytes()
        store.db.execute("INSERT INTO tasks(task_id, title, status, updated_at) VALUES ('t', 'test', 'active', 2)")
        store.db.commit()
        assert seed.read_bytes() == original
        journal = (tmp_path / "seed.sqlite-wal").read_bytes()
        assert journal

    path = tmp_path / MANAGED_DB_FILENAME
    wal = tmp_path / (MANAGED_DB_FILENAME + "-wal")
    if case == "unrelated":
        with closing(sqlite3.connect(path)) as other:
            other.execute("PRAGMA journal_mode=WAL")
    elif case != "missing":
        size = {"empty": 0, "one-byte": 1, "damaged": 64, "root-pages": page}[case]
        path.write_bytes(original[:size])
    before = path.read_bytes() if path.exists() else None
    wal.write_bytes(journal)
    with pytest.raises((OSError, sqlite3.DatabaseError)):
        with closing(open_managed_cold_store(path, encrypt=False)):
            pass
    assert (path.read_bytes() if path.exists() else None) == before
    assert wal.read_bytes() == journal

    path.write_bytes(original)
    with closing(open_managed_cold_store(path, encrypt=False)) as recovered:
        assert recovered.db.execute("SELECT content FROM files").fetchall() == [("retained",)]
        assert recovered.db.execute("SELECT task_id FROM tasks").fetchall() == [("t",)]


@pytest.mark.parametrize("winerror", [5, 32])
@pytest.mark.parametrize("change", [None, "", "-wal", "-shm"])
def test_shared_cleanup_rechecks_the_remaining_store_before_every_retry(tmp_path, monkeypatch, winerror, change):
    from freefall.skydive.memory_policy import _remove_store_files, _store_identity

    paths = {suffix: tmp_path / (MANAGED_DB_FILENAME + suffix) for suffix in ("", "-wal", "-shm")}
    for candidate in paths.values():
        candidate.write_bytes(b"original")
    expected = _store_identity(paths[""])
    attempts = []
    unlink = type(tmp_path).unlink

    def held(candidate, *args, **kwargs):
        attempts.append(candidate)
        if len(attempts) == 1:
            if change is not None:
                replacement = tmp_path / "replacement"
                replacement.write_bytes(b"replaced")
                replacement.replace(paths[change])
            error = PermissionError("file in use")
            error.winerror = winerror
            raise error
        return unlink(candidate, *args, **kwargs)

    monkeypatch.setattr(type(tmp_path), "unlink", held)
    if change is None:
        _remove_store_files(paths[""], expected)
        assert attempts == [paths[""], paths[""], paths["-wal"], paths["-shm"]]
        assert not any(path.exists() for path in paths.values())
    else:
        with pytest.raises(OSError, match="changed"):
            _remove_store_files(paths[""], expected)
        assert attempts == [paths[""]]
        assert all(path.read_bytes() == (b"replaced" if key == change else b"original") for key, path in paths.items())


@pytest.mark.parametrize("suffix", ["-wal", "-shm"])
def test_sidecar_replaced_during_failed_open_is_not_removed(tmp_path, monkeypatch, suffix):
    from freefall.skydive.memory_policy import open_managed_cold_store

    path = tmp_path / MANAGED_DB_FILENAME
    sidecar = tmp_path / (MANAGED_DB_FILENAME + suffix)
    path.write_bytes(b"previous database")
    sidecar.touch()
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"new sidecar")

    def fail(*args, **kwargs):
        if replacement.exists():
            replacement.replace(sidecar)
        error = sqlite3.DatabaseError("synthetic bad database")
        error.sqlite_errorcode = sqlite3.SQLITE_NOTADB
        raise error

    monkeypatch.setattr(ColdMemoryStore, "__init__", fail)
    with pytest.raises(sqlite3.DatabaseError):
        open_managed_cold_store(path, encrypt=False)
    assert path.exists() and sidecar.exists()
    assert path.read_bytes() == b"previous database" and sidecar.read_bytes() == b"new sidecar"


@pytest.mark.parametrize("suffix", ["-wal", "-shm"])
def test_clear_retries_orphaned_sidecars_without_ordinary_open(tmp_path, monkeypatch, suffix):
    from freefall.skydive.memory_policy import open_managed_cold_store

    path = tmp_path / MANAGED_DB_FILENAME
    sidecar = tmp_path / (MANAGED_DB_FILENAME + suffix)
    sidecar.write_bytes(b"interrupted clear")
    s = Session(Config(stt="none", data_dir=str(tmp_path)), _FakeWS())
    s.owner = True
    unlink = type(path).unlink

    def busy(candidate, *args, **kwargs):
        if candidate == sidecar:
            raise PermissionError("file in use")
        return unlink(candidate, *args, **kwargs)

    try:
        with monkeypatch.context() as m:
            m.setattr(type(path), "unlink", busy)
            s._purge_managed_fastbrain_db()
            assert s._pending_fastbrain_purge and sidecar.exists()
        with pytest.raises(OSError):
            with closing(open_managed_cold_store(path, encrypt=False)):
                pass
        assert not path.exists() and sidecar.read_bytes() == b"interrupted clear"
        s._purge_managed_fastbrain_db()
        assert not s._pending_fastbrain_purge and not path.exists()
        assert not sidecar.exists()
    finally:
        s.tasks.close()


@pytest.mark.parametrize("code", [sqlite3.SQLITE_CORRUPT_INDEX, sqlite3.SQLITE_CORRUPT_VTAB])
def test_limited_corruption_does_not_discard_the_store(tmp_path, monkeypatch, code):
    from freefall.skydive.memory_policy import open_managed_cold_store

    path = tmp_path / MANAGED_DB_FILENAME
    with closing(ColdMemoryStore(path)) as store:
        store.write_file("note", "keep")
    before = path.read_bytes()

    def unavailable(*args, **kwargs):
        error = sqlite3.DatabaseError("synthetic error")
        error.sqlite_errorcode = code
        raise error

    with monkeypatch.context() as m:
        m.setattr(ColdMemoryStore, "_init_schema", unavailable)
        with pytest.raises(sqlite3.DatabaseError):
            open_managed_cold_store(path, encrypt=False)
    assert path.read_bytes() == before
    with closing(ColdMemoryStore(path)) as store:
        assert store.read_file("note") == "keep"


def test_memory_set_enabled_empty_preserves_disk_and_clear_wipes(tmp_path):
    """memory.set(text='', enabled=True) must keep managed SQLite intact; clear=True wipes all 4 tables."""
    ws = _FakeWS()
    s = Session(Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), ws)
    s.owner = True
    db_path = tmp_path / MANAGED_DB_FILENAME

    store = ColdMemoryStore(db_path, encrypt=True, encryption_key=b"K" * 32)
    store.upsert_task("scope/voice_goal", "keep me alive", "active")
    store.close()

    # macOS connects with memoryEnabled=True and empty memory.json -> must NOT wipe SQLite!
    s.set_memory("", enabled=True)
    assert s.memory_on is True
    chk = ColdMemoryStore(db_path, encrypt=True, encryption_key=b"K" * 32)
    assert len(chk.list_tasks(prefix="scope/")) == 1
    chk.close()

    # Explicit clear=True with enabled=True -> wipes all 4 tables while keeping memory_on=True.
    s.set_memory("", enabled=True, clear=True)
    assert s.memory_on is True
    chk2 = ColdMemoryStore(db_path, encrypt=True, encryption_key=b"K" * 32)
    assert len(chk2.list_tasks(prefix="scope/")) == 0
    chk2.close()

    # Turning memory off (enabled=False) disables memory_on.
    s.set_memory("", enabled=False)
    assert s.memory_on is False


def test_corrupt_managed_fastbrain_db_recovers_on_start_and_purge(tmp_path, monkeypatch):
    """Corrupt fastbrain-memory.sqlite must self-heal on startup, upgrade, and clear."""
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-corrupt-store-fixture")
    ws = _FakeWS()
    s = Session(Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), ws)
    s.owner = True
    s.set_memory("偏好：简洁回复", enabled=True)
    db_path = tmp_path / MANAGED_DB_FILENAME
    db_path.write_bytes(b"NOT A VALID SQLITE FILE CORRUPT GARBAGE" * 16)

    # 1. Startup on corrupt managed DB quarantines and recreates cleanly instead of raising DatabaseError.
    adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
    agent = QwenDirectLiveAgent(s, adapter=adapter)
    assert agent._managed_disk_db is True
    assert agent.context.store.path == str(db_path)
    agent.context.store.close()

    # 2. Corrupt DB again -> _purge_managed_fastbrain_db unlinks cleanly without raising.
    db_path.write_bytes(b"CORRUPT AGAIN" * 32)
    s._purge_managed_fastbrain_db()
    assert not db_path.exists()
    assert s._pending_fastbrain_purge is False

    # 3. Corrupt DB during mid-session :memory: -> disk upgrade recovers cleanly and rebases _header_step.
    s.set_memory("", enabled=False)
    agent2 = QwenDirectLiveAgent(s, adapter=qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4))
    agent2.context._header_step = 3
    agent2.context.record_user_intent("打开设置", source="text", persist=False)
    db_path.write_bytes(b"CORRUPT UPGRADE" * 32)
    old_store, _ = upgrade_context_to_managed_disk(agent2.context, disk_path=db_path, scope_key="scope/")
    old_store.close()
    assert agent2.context.store.path == str(db_path)
    agent2.context.store.close()


def test_mid_turn_disk_upgrade_preserves_turn_writes_and_revoke_blocks_duplex_recovery(tmp_path, monkeypatch):
    """Upgrading :memory: -> disk mid-turn must not trigger false revoked_mid_turn; revoke_memory blocks recovery."""
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-upgrade-store-fixture")

    async def run():
        ws = _FakeWS()
        s = Session(Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), ws)
        s.owner = True
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        agent = QwenDirectLiveAgent(s, adapter=adapter)
        assert agent.context.store.path == ":memory:"
        revoke_gen_before = agent.context.revoke_generation
        rev_before = agent.context.generation

        # Simulate mid-turn memory enablement (:memory: -> managed disk).
        s.set_memory("记住我的偏好", enabled=True)
        agent.refresh_user_context()
        assert agent._managed_disk_db is True
        assert agent.context.generation > rev_before
        assert agent.context.revoke_generation == revoke_gen_before

        # Revoke memory: _revoke_rev increments and duplex.reset(preserve_goal=False) keeps recovery disabled.
        adapter._recovery_allowed = True
        agent.revoke_memory()
        assert agent.context.revoke_generation > revoke_gen_before
        assert agent._memory_revoked is True
        assert adapter._recovery_allowed is False
        if agent.duplex:
            await asyncio.gather(*agent.duplex.cleanup, return_exceptions=True)
        assert adapter._recovery_allowed is False
        await agent.close()

    asyncio.run(run())


def test_session_close_awaits_qwen_text_agent_write_worker(tmp_path):
    """Session.close() must await _qwen_text_agent._write_worker even when added during teardown."""

    async def run():
        ws = _FakeWS()
        s = Session(Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), ws)
        s.owner = True
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        agent = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:")
        await agent.start()
        s._qwen_text_agent = agent
        worker = agent._write_worker
        assert worker is not None and not worker.done()
        await s.close()
        assert worker.done()

    asyncio.run(run())


def test_close_drains_failed_and_cancelled_writes_without_spinning(monkeypatch):
    """Callbacks to discard an already-done task may not have run yet."""

    async def run():
        session = Session(Config(stt="none"), _FakeWS())

        async def failed_write():
            raise OSError("offline store unavailable")

        failed = asyncio.create_task(failed_write())
        cancelled = asyncio.create_task(asyncio.sleep(0))
        cancelled.cancel()
        retired = {failed, cancelled}
        await asyncio.wait(retired)
        seen = set()
        shield = asyncio.shield

        def guard(task):
            if task in retired:
                # A timeout cannot interrupt a synchronous busy loop.
                assert task not in seen, "waiting again on an already drained writer"
                seen.add(task)
            return shield(task)

        async def retire():
            for task in retired:
                session._live_writes.add(task)
                task.add_done_callback(session._live_writes.discard)

        monkeypatch.setattr(session, "_close_qwen_text_agent", retire)
        monkeypatch.setattr(asyncio, "shield", guard)
        await session.close()
        assert seen == retired and not session._live_writes
        assert cancelled.cancelled() and isinstance(failed.exception(), OSError)

    asyncio.run(run())
