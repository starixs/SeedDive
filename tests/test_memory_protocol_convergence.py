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
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "test-only-managed-storage")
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
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "test-only-managed-storage")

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


@pytest.mark.parametrize("upgrade", [False, True])
def test_pending_clear_cannot_restore_old_memory_until_purge_succeeds(tmp_path, monkeypatch, upgrade):
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "test-only-managed-storage")
    session = Session(Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), _FakeWS())
    session.owner = True
    db_path = tmp_path / MANAGED_DB_FILENAME
    with closing(ColdMemoryStore(db_path, encrypt=True)) as store:
        store.upsert_task("scope/voice_goal", "old goal", "active")

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    def create():
        return QwenDirectLiveAgent(session, adapter=qwen_realtime.QwenRealtimeAdapter("offline"), scope_key="scope/")

    agent = create() if upgrade else None
    with monkeypatch.context() as mp:
        mp.setattr(ColdMemoryStore, "purge_scope", locked)
        session.set_memory("", enabled=True, clear=True)
        assert session._pending_fastbrain_purge
        if upgrade:
            agent.refresh_user_context()
        else:
            agent = create()
        assert session._pending_fastbrain_purge
        assert agent.context.store.path == ":memory:"
        assert not agent.context.hydrated
        assert agent.context.primary_goal is None
    agent.refresh_user_context()
    assert not session._pending_fastbrain_purge
    assert agent.context.store.path == str(db_path)
    assert not agent.context.store.list_tasks(prefix="scope/")
    agent.context.store.close()


@pytest.mark.parametrize("writer_running", [False, True])
def test_live_clear_prevents_recall_until_disk_retry_finishes(tmp_path, monkeypatch, writer_running):
    from freefall.skydive.context import TurnRecord
    from test_qwen_direct_session import _StubAdapter
    from test_skydive_memory import _frame

    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "test-only-managed-storage")

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    async def run():
        s = Session(Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), _FakeWS())
        s.owner = True
        s.set_memory("enabled", enabled=True)
        with closing(ColdMemoryStore(tmp_path / MANAGED_DB_FILENAME, encrypt=True)) as store:
            store._archive_turn(TurnRecord(step_id=1, ts=1.0, user_text="sample", frame=_frame(1)), "scope/")
        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter(["done ok\n"]), scope_key="scope/")
        if writer_running:
            await agent.start()
        try:
            assert await agent.context.recall(1) is not None
            with monkeypatch.context() as mp:
                mp.setattr(ColdMemoryStore, "purge_scope", locked)
                s.set_memory("", enabled=False)
                if writer_running:
                    await agent.context.writes.join()
                assert s._pending_fastbrain_purge and await agent.context.recall(1) is None
                s.set_memory("new preference", enabled=True)
                if writer_running:
                    await agent.context.writes.join()
                assert s._pending_fastbrain_purge and await agent.context.recall(1) is None
            agent.refresh_user_context()
            if writer_running:
                await agent.context.writes.join()
            assert not s._pending_fastbrain_purge
            assert agent.context._persistence_enabled and await agent.context.recall(1) is None
            if writer_running:
                # Immediate re-enable can queue a new goal before the purge worker gets a turn.
                s.set_memory("", enabled=False)
                s.set_memory("fresh", enabled=True)
                agent.context.queue_goal("after", "active")
                await agent.context.writes.join()
                assert [row["title"] for row in agent.context.store.list_tasks(prefix="scope/")] == ["after"]
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize(("retiring", "fail_upgrade"), [(False, False), (True, False), (False, True)])
def test_new_agent_waits_for_same_session_clear_before_hydrating(tmp_path, monkeypatch, retiring, fail_upgrade):
    import threading

    from test_qwen_direct_session import _StubAdapter

    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "test-only-managed-storage")

    async def run():
        s = Session(Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), _FakeWS())
        s.owner = True
        s.set_memory("enabled", enabled=True)

        def make_agent():
            return QwenDirectLiveAgent(s, adapter=_StubAdapter(["done ok\n"]), scope_key="scope/")

        old = s._qwen_text_agent = make_agent()
        await old.start()
        entered, release = threading.Event(), threading.Event()
        original = old.context.store.purge_scope

        def purge_scope(*args, **kwargs):
            entered.set()
            assert release.wait(10)
            return original(*args, **kwargs)

        monkeypatch.setattr(old.context.store, "purge_scope", purge_scope)
        replacement = None
        try:
            old.context.queue_goal("old goal", "active")
            await old.context.writes.join()
            assert old.context.store.list_tasks(prefix="scope/")[0]["title"] == "old goal"
            s.set_memory("", enabled=True, clear=True)
            assert await asyncio.to_thread(entered.wait, 5)
            if retiring:
                await s._close_qwen_text_agent()
                await s._drain_retiring_writes()
                assert old in s._retiring_live_agents
            replacement = s.live = make_agent()
            await replacement.start()
            assert not replacement.context.hydrated
            assert replacement.context.primary_goal is None
            assert replacement.context.store.path == ":memory:"
            replacement.context.queue_goal("new goal", "active")
            await replacement.context.writes.join()
            with monkeypatch.context() as mp:
                if fail_upgrade:

                    def unavailable():
                        raise RuntimeError("synthetic upgrade failure")

                    mp.setattr(replacement, "_maybe_upgrade_to_managed_disk", unavailable)
                release.set()
                await old.context.writes.join()
            assert not s._pending_fastbrain_purge
            assert old.stats["write_failures"] == 0
            if fail_upgrade:
                assert replacement.context.store.path == ":memory:"
                replacement.refresh_user_context()
            await replacement.context.writes.join()
            assert replacement._managed_disk_db
            assert replacement.context.active_primary_goal_text == "new goal"
        finally:
            release.set()
            if replacement is not None:
                await replacement.close()
            await old.close()
        with closing(ColdMemoryStore(tmp_path / MANAGED_DB_FILENAME, encrypt=True)) as reopened:
            assert [t["title"] for t in reopened.list_tasks(prefix="scope/")] == ["new goal"]

    asyncio.run(run())


@pytest.mark.parametrize("retry_succeeds", [False, True])
def test_repeat_off_and_immediate_enable_schedule_one_clear_per_generation(tmp_path, monkeypatch, retry_succeeds):
    from test_qwen_direct_session import _StubAdapter

    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "test-only-managed-storage")

    async def run():
        s = Session(Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), _FakeWS())
        s.owner = True
        s.set_memory("enabled", enabled=True)
        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter(["done ok\n"]), scope_key="scope/")
        await agent.start()
        ctx = agent.context
        calls = []
        original = ctx.store.purge_scope

        def purge_scope(*args, **kwargs):
            calls.append(ctx.generation)
            if len(calls) != 2 or not retry_succeeds:
                raise sqlite3.OperationalError("locked")
            return original(*args, **kwargs)

        try:
            ctx.queue_goal("before", "active")
            await ctx.writes.join()
            with monkeypatch.context() as mp:
                mp.setattr(ctx.store, "purge_scope", purge_scope)
                s.set_memory("", enabled=False)
                await ctx.writes.join()
                assert s._pending_fastbrain_purge
                s.set_memory("", enabled=False)
                s.set_memory("new", enabled=True)
                ctx.queue_goal("after", "active")
                await ctx.writes.join()
                assert len(calls) == 2 and calls[0] != calls[1]
                assert s._pending_fastbrain_purge is not retry_succeeds
                assert ctx._persistence_enabled is retry_succeeds
                expected = "after" if retry_succeeds else "before"
                assert [t["title"] for t in ctx.store.list_tasks(prefix="scope/")] == [expected]
        finally:
            await agent.close()
        with closing(ColdMemoryStore(tmp_path / MANAGED_DB_FILENAME, encrypt=True)) as reopened:
            assert [t["title"] for t in reopened.list_tasks(prefix="scope/")] == (["after"] if retry_succeeds else [])

    asyncio.run(run())


@pytest.mark.parametrize("code", [sqlite3.SQLITE_CORRUPT_INDEX, sqlite3.SQLITE_CORRUPT_VTAB, sqlite3.SQLITE_LOCKED])
def test_extended_or_locked_error_does_not_discard_store_or_wal(tmp_path, monkeypatch, code):
    from freefall.skydive.memory_policy import open_managed_cold_store

    path = tmp_path / MANAGED_DB_FILENAME
    wal = tmp_path / (MANAGED_DB_FILENAME + "-wal")
    s = Session(Config(stt="none", data_dir=str(tmp_path)), _FakeWS())
    s.owner = True

    def unavailable(*args, **kwargs):
        error = sqlite3.DatabaseError("synthetic SQLite error")
        error.sqlite_errorcode = code
        raise error

    with closing(ColdMemoryStore(path)) as original:
        original.write_file("notes", "keep me")
        before = path.read_bytes(), wal.read_bytes()
        with monkeypatch.context() as mp:
            mp.setattr(ColdMemoryStore, "_init_schema", unavailable)
            with pytest.raises(sqlite3.DatabaseError):
                open_managed_cold_store(path, encrypt=False)
            assert (path.read_bytes(), wal.read_bytes()) == before
            s._purge_managed_fastbrain_db()
            assert s._pending_fastbrain_purge
            assert (path.read_bytes(), wal.read_bytes()) == before
        assert original.read_file("notes") == "keep me"


@pytest.mark.parametrize("clear", [False, True])
def test_replacement_after_failed_open_is_not_the_corrupt_store(tmp_path, monkeypatch, clear):
    from freefall.skydive.memory_policy import open_managed_cold_store

    path = tmp_path / MANAGED_DB_FILENAME
    replacement = tmp_path / "replacement.sqlite"
    wal = tmp_path / (MANAGED_DB_FILENAME + "-wal")
    with closing(ColdMemoryStore(replacement)) as store:
        store.write_file("notes", "replacement")
    expected = replacement.read_bytes()
    path.write_bytes(b"synthetic damaged database" * 32)
    initialize = ColdMemoryStore.__init__

    def replace_after_failure(self, *args, **kwargs):
        try:
            initialize(self, *args, **kwargs)
        except sqlite3.DatabaseError:
            # A second owner restored a healthy file before recovery ran.
            replacement.replace(path)
            wal.write_bytes(b"replacement WAL")
            raise

    monkeypatch.setattr(ColdMemoryStore, "__init__", replace_after_failure)
    if clear:
        s = Session(Config(stt="none", data_dir=str(tmp_path)), _FakeWS())
        s.owner = True
        s._purge_managed_fastbrain_db()
        assert s._pending_fastbrain_purge
    else:
        with pytest.raises(sqlite3.DatabaseError):
            open_managed_cold_store(path, encrypt=False)
    assert path.read_bytes() == expected and wal.read_bytes() == b"replacement WAL"


def test_blocked_main_file_removal_preserves_wal_and_shm(tmp_path, monkeypatch):
    path = tmp_path / MANAGED_DB_FILENAME
    wal = tmp_path / (MANAGED_DB_FILENAME + "-wal")
    shm = tmp_path / (MANAGED_DB_FILENAME + "-shm")
    path.write_bytes(b"synthetic invalid database" * 32)
    s = Session(Config(stt="none", data_dir=str(tmp_path)), _FakeWS())
    s.owner = True
    unlink = type(path).unlink

    def held(candidate, *args, **kwargs):
        if candidate == path:
            raise PermissionError("synthetic sharing violation")
        return unlink(candidate, *args, **kwargs)

    def reject(*args, **kwargs):
        error = sqlite3.DatabaseError("synthetic bad database")
        error.sqlite_errorcode = sqlite3.SQLITE_NOTADB
        raise error

    wal.write_bytes(b"pending WAL")
    shm.write_bytes(b"pending SHM")
    monkeypatch.setattr(sqlite3, "connect", reject)
    monkeypatch.setattr(type(path), "unlink", held)
    s._purge_managed_fastbrain_db()
    assert s._pending_fastbrain_purge and path.is_file()
    assert wal.read_bytes() == b"pending WAL" and shm.read_bytes() == b"pending SHM"


def test_clear_commit_lock_rolls_back_and_retries_without_unlinking(tmp_path, monkeypatch):
    path = tmp_path / MANAGED_DB_FILENAME
    wal = tmp_path / (MANAGED_DB_FILENAME + "-wal")
    s = Session(Config(stt="none", data_dir=str(tmp_path)), _FakeWS())
    s.owner = True
    connect = sqlite3.connect
    rolled_back = []

    class LockedCommit(sqlite3.Connection):
        def __exit__(self, kind, exc, tb):
            if kind is None and self.in_transaction:
                rolled_back.append(self.execute("SELECT COUNT(*) FROM files").fetchone()[0])
                self.rollback()
                error = sqlite3.OperationalError("locked on commit")
                error.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise error
            return super().__exit__(kind, exc, tb)

    with closing(ColdMemoryStore(path)) as original:
        original.write_file("notes", "keep me")
        before = path.read_bytes(), wal.read_bytes()
        with monkeypatch.context() as mp:
            mp.setattr(sqlite3, "connect", lambda *a, **kw: connect(*a, factory=LockedCommit, **kw))
            s._purge_managed_fastbrain_db()
        assert rolled_back == [0] and s._pending_fastbrain_purge
        assert (path.read_bytes(), wal.read_bytes()) == before
        assert original.read_file("notes") == "keep me"
    s._purge_managed_fastbrain_db()
    assert not s._pending_fastbrain_purge
    with closing(ColdMemoryStore(path)) as reopened:
        assert reopened.read_file("notes") is None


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
