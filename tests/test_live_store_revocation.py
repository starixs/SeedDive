"""Check real SQLite callbacks on both sides of user revocation. Only synthetic workspaces."""

import asyncio
import sqlite3
import threading

import pytest

from freefall.config import Config
from freefall.server.session import Session
from freefall.skydive.context import ColdMemoryStore
from freefall.skydive.vision import scale_frame
from test_lane_c_readonly_and_memory import _frame, _new_hosted_agent, _RecordingWS
from test_live_write_latency import _agent


async def _seed(agent):
    await agent.start()
    ctx = agent.context
    ctx.queue_goal("before clear", "active")
    frame = scale_frame(_frame().jpeg, frame_ts=1, seq=1, tier="cruise")
    record = ctx.start_turn(user_text="expired data", frame=frame)
    ctx.queue_turn(record, "click 10 10", "ok")
    ctx.queue_note("discard this note")
    await ctx.writes.join()
    assert not agent.stats["write_failures"]
    assert ctx.store.table_counts()["history_items"] == 1


def test_windows_clear_lock_refusal_preserves_the_store_and_retry_marker(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    from freefall.skydive import memory_policy

    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-write-probe")
    store = ColdMemoryStore(tmp_path / memory_policy.MANAGED_DB_FILENAME, encrypt=True)
    attempts = []

    def lock(fd, mode, length):
        attempts.append((mode, length))
        if len(attempts) == 1:
            raise PermissionError("busy")

    try:
        store.upsert_task("live", "fixture")
        marker = store._managed_clear_marker = memory_policy._clear_marker(store)
        with monkeypatch.context() as m:
            m.setattr(memory_policy, "sys", SimpleNamespace(platform="win32"))
            m.setitem(sys.modules, "msvcrt", SimpleNamespace(locking=lock, LK_NBLCK=2))
            with pytest.raises(PermissionError, match="busy"):
                memory_policy.clear_managed_workspace(store, vacuum=False)
            assert marker.is_file() and store.table_counts()["tasks"] == 1
            memory_policy.clear_managed_workspace(store, vacuum=False, resume=True)
        assert attempts == [(2, 1), (2, 1)]
        assert not marker.exists() and store.table_counts()["tasks"] == 0
    finally:
        store.close()


@pytest.mark.parametrize("by_archive_id", [True, False])
def test_revoke_discards_already_read_frames_before_their_worker_returns(tmp_path, monkeypatch, by_archive_id):
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        agent = _agent(tmp_path)
        await _seed(agent)
        ctx = agent.context
        ctx._window_turns.clear()
        if not by_archive_id:
            ctx._archive_ids.clear()
        method = "load_committed_frame" if by_archive_id else "load_scope_frame"
        original = getattr(ctx.store, method)
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()

        def late_result(*args):
            frame = original(*args)
            assert frame is not None
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return frame

        monkeypatch.setattr(ctx.store, method, late_result)
        task = asyncio.create_task(ctx.recall(1))
        try:
            async with asyncio.timeout(4):
                await entered.wait()
                agent.s.set_memory("")
                await ctx.writes.join()
                agent.s.set_memory("new scope")
                release.set()
                assert await task is None
                assert not any(ctx.store.table_counts().values())
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("start_in_ram", [False, True])
def test_failed_clear_keeps_old_workspace_out_of_a_new_session(tmp_path, monkeypatch, start_in_ram):
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        first = _agent(tmp_path)
        await _seed(first)
        await first.close()
        ws = _RecordingWS()
        session = ws.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws)
        session.owner, session.platform = True, "macos"
        session._pending_fastbrain_purge = True
        if not start_in_ram:
            session.memory = "new scope"

        def locked(*args, **kwargs):
            raise sqlite3.OperationalError("synthetic locked database")

        with monkeypatch.context() as m:
            m.setattr(ColdMemoryStore, "purge_scope", locked)
            agent = session.live = _new_hosted_agent(session)
            await agent.start()
            try:
                if start_in_ram:
                    session.set_memory("new scope")
                assert session._pending_fastbrain_purge
                assert not agent.context.hydrated and not agent.context.active_primary_goal_text
                assert not agent.context._live_notes and await agent.context.recall(1) is None
                assert agent.context.store.path == ":memory:"
            finally:
                await agent.close()
        # A subsequent successful cleanup can mount an empty, encrypted database again.
        fresh = session.live = _new_hosted_agent(session)
        try:
            assert not session._pending_fastbrain_purge
            assert fresh.context.store.path != ":memory:"
            assert not any(fresh.context.store.table_counts().values())
        finally:
            await fresh.close()

    asyncio.run(run())


def test_reenable_during_outstanding_clear_cannot_read_the_old_disk(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        agent = _agent(tmp_path)
        await _seed(agent)
        ctx = agent.context
        loop = asyncio.get_running_loop()
        started, release = asyncio.Event(), threading.Event()
        original = ctx.store.purge_scope

        def slow_clear(*args, **kwargs):
            loop.call_soon_threadsafe(started.set)
            assert release.wait(5)
            return original(*args, **kwargs)

        monkeypatch.setattr(ctx.store, "purge_scope", slow_clear)
        try:
            async with asyncio.timeout(4):
                agent.s.set_memory("")
                await started.wait()
                agent.s.set_memory("new memory")
                try:
                    assert await ctx.recall(1) is None
                    ctx.queue_goal("after clear", "active")
                finally:
                    release.set()
                await ctx.writes.join()
                assert not agent.stats["write_failures"]
                assert not agent.s._pending_fastbrain_purge
                assert ctx.store.table_counts()["history_items"] == 0
                assert ctx.store.table_counts()["tasks"] == 1
        finally:
            release.set()
            await agent.close()

    asyncio.run(run())


def test_failed_retry_cannot_mix_new_data_into_uncleared_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        agent = _agent(tmp_path)
        await _seed(agent)
        ctx = agent.context
        try:
            original_counts = ctx.store.table_counts()

            def locked(*args, **kwargs):
                raise sqlite3.OperationalError("synthetic locked database")

            with monkeypatch.context() as m:
                m.setattr(ctx.store, "purge_scope", locked)
                agent.s.set_memory("")
                await ctx.writes.join()
                assert agent.s._pending_fastbrain_purge
                agent.s.set_memory("second")
                ctx.queue_goal("only in RAM", "active")
                ctx.queue_note("must not touch disk")
                await ctx.writes.join()
                assert await ctx.recall(1) is None
                assert ctx.store.table_counts() == original_counts
                assert "only in RAM" not in str(ctx.store.list_tasks())
                assert "must not touch disk" not in ctx.store.read_file(ctx._prefix + "vfs/notes.md")
            agent.s.set_memory("third")
            ctx.queue_goal("safe after clearing", "active")
            await ctx.writes.join()
            assert not agent.s._pending_fastbrain_purge
            assert ctx.store.table_counts()["history_items"] == 0
            assert "safe after clearing" in str(ctx.store.list_tasks())
        finally:
            await agent.close()

    asyncio.run(run())


def test_superseded_clear_completion_does_not_release_newer_clear(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        agent = _agent(tmp_path)
        await _seed(agent)
        ctx = agent.context
        loop = asyncio.get_running_loop()
        entered = [asyncio.Event(), asyncio.Event()]
        release = [threading.Event(), threading.Event()]
        calls = []
        original = ctx.store.purge_scope

        def pause(*args, **kwargs):
            index = len(calls)
            calls.append(index)
            loop.call_soon_threadsafe(entered[index].set)
            assert release[index].wait(5)
            return original(*args, **kwargs)

        monkeypatch.setattr(ctx.store, "purge_scope", pause)
        try:
            async with asyncio.timeout(4):
                agent.s.set_memory("")
                await entered[0].wait()
                agent.s.set_memory("second")
                ctx.queue_note("obsolete")
                agent.s.set_memory("")
                release[0].set()
                await entered[1].wait()
                assert ctx._purge_on_exit_prefix == ""
                agent.s.set_memory("third")
                agent.s.set_memory("third, updated")
                ctx.queue_goal("latest", "active")
                release[1].set()
                await ctx.writes.join()
                assert ctx._purge_on_exit_prefix is None
                assert calls == [0, 1] and not agent.stats["write_failures"]
                assert ctx.store.table_counts()["tasks"] == 1
                assert not ctx.store.read_file(ctx._prefix + "vfs/notes.md")
        finally:
            for event in release:
                event.set()
            await agent.close()

    asyncio.run(run())


def test_new_agent_cannot_hydrate_while_retiring_agent_still_clears(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        first = _agent(tmp_path)
        await _seed(first)
        s = first.s
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()
        original = first.context.store.purge_scope

        def pause(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return original(*args, **kwargs)

        monkeypatch.setattr(first.context.store, "purge_scope", pause)
        replacement = None
        try:
            async with asyncio.timeout(4):
                s.set_memory("")
                await entered.wait()
                s.live = None
                s._track_retiring_live(first)
                await first.stop_stream(s._live_writes)
                s.set_memory("new scope")
                replacement = s.live = _new_hosted_agent(s)
                assert not replacement.context.hydrated
                assert replacement.context.store.path == ":memory:"
                assert await replacement.context.recall(1) is None
                release.set()
                await first.close()
                replacement.refresh_user_context()
                assert replacement.context.store.path != ":memory:"
                assert not any(replacement.context.store.table_counts().values())
        finally:
            release.set()
            await first.close()
            if replacement is not None:
                await replacement.close()

    asyncio.run(run())


def test_revoke_during_shutdown_cleanup_does_not_strand_writes(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        agent = _agent(tmp_path)
        await _seed(agent)
        ctx = agent.context
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()
        original = ctx.store.purge_scope
        calls = []

        def interrupted(*args, **kwargs):
            calls.append(True)
            if len(calls) == 1:
                raise sqlite3.OperationalError("synthetic write busy")
            if len(calls) == 2:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(5)
            return original(*args, **kwargs)

        monkeypatch.setattr(ctx.store, "purge_scope", interrupted)
        agent.s.set_memory("")
        await ctx.writes.join()
        assert agent.s._pending_fastbrain_purge
        closing = asyncio.create_task(agent.close())
        try:
            async with asyncio.timeout(4):
                await entered.wait()
                agent.s.set_memory("")
                release.set()
                await closing
                assert ctx.writes.empty()
                await ctx.writes.join()
                assert not agent.s._pending_fastbrain_purge
                assert len(calls) == 3
        finally:
            release.set()
            await closing

    asyncio.run(run())


def test_failed_synchronous_clear_does_not_restore_a_writable_connection(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        agent = _agent(tmp_path)  # constructed but not started yet
        ctx = agent.context

        def locked(*args, **kwargs):
            raise sqlite3.OperationalError("synthetic write busy")

        try:
            with monkeypatch.context() as m:
                m.setattr(ctx.store, "purge_scope", locked)
                agent.s.set_memory("")
                ctx.queue_goal("not authorized", "active")
                assert ctx.writes.empty() and agent.s._pending_fastbrain_purge
            agent.s.set_memory("enabled")
            await agent.start()
            ctx.queue_goal("authorized", "active")
            await ctx.writes.join()
            assert "not authorized" not in str(ctx.store.list_tasks())
            assert ctx.store.table_counts()["tasks"] == 1
            assert not agent.s._pending_fastbrain_purge
        finally:
            await agent.close()

    asyncio.run(run())


def test_failed_clear_survives_a_completely_new_owner_session(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        first = _agent(tmp_path)
        await _seed(first)

        def locked(*args, **kwargs):
            raise sqlite3.OperationalError("synthetic write busy")

        with monkeypatch.context() as m:
            m.setattr(ColdMemoryStore, "purge_scope", locked)
            first.s.set_memory("")
            await first.close()
            assert first.s._pending_fastbrain_purge
            # No session object, flag or work queue is reused on reconnection.
            second = _agent(tmp_path)
            try:
                assert not second.context.hydrated
                assert second.context.store.path == ":memory:"
                assert not second.context.active_primary_goal_text
                assert await second.context.recall(1) is None
            finally:
                await second.close()
        third = _agent(tmp_path)
        try:
            assert not third.context.hydrated
            assert not any(third.context.store.table_counts().values())
            assert await third.context.recall(1) is None
            await _seed(third)
        finally:
            await third.close()
        fourth = _agent(tmp_path)
        try:
            assert fourth.context.store.table_counts()["history_items"] == 1
            assert fourth.context.hydrated
        finally:
            await fourth.close()

    asyncio.run(run())


def test_delayed_vacuum_failure_cannot_clear_newly_authorized_data(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        first = _agent(tmp_path)
        await _seed(first)
        session = first.s
        session.live = None
        await first.close()
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()

        def failed_maintenance(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            raise sqlite3.OperationalError("synthetic checkpoint unavailable")

        with monkeypatch.context() as m:
            m.setattr(ColdMemoryStore, "_checkpoint_and_vacuum", failed_maintenance)
            try:
                session.set_memory("")
                async with asyncio.timeout(4):
                    await entered.wait()
                session.set_memory("new scope")
                fresh = session.live = _new_hosted_agent(session)
                try:
                    await _seed(fresh)
                finally:
                    await fresh.close()
            finally:
                release.set()
                await asyncio.gather(*session._live_writes)
        restarted = session.live = _new_hosted_agent(session)
        try:
            assert restarted.context.hydrated
            assert restarted.context.store.table_counts()["history_items"] == 1
        finally:
            await restarted.close()

    asyncio.run(run())


def test_clear_intent_does_not_follow_a_replacement_file(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        first = _agent(tmp_path)
        await _seed(first)
        owner = first.s

        def locked(*args, **kwargs):
            raise sqlite3.OperationalError("synthetic write busy")

        with monkeypatch.context() as m:
            m.setattr(first.context.store, "purge_scope", locked)
            owner.set_memory("")
            await first.close()
        owner.live = None
        assert owner._pending_fastbrain_purge
        (marker,) = tmp_path.glob(".*.clear-*")
        assert marker.read_bytes() == b""
        path = tmp_path / "fastbrain-memory.sqlite"
        path.rename(tmp_path / "retired.sqlite")
        # A separate owner connection starts a clean store in the same directory.
        fresh = _agent(tmp_path)
        await _seed(fresh)
        await fresh.close()
        owner.set_memory("new owner state")
        reopened = owner.live = _new_hosted_agent(owner)
        try:
            assert reopened.context.hydrated
            assert reopened.context.store.table_counts()["history_items"] == 1
            assert not owner._pending_fastbrain_purge
        finally:
            await reopened.close()
        assert marker.exists()  # still belongs to the retired database, never the new one

    asyncio.run(run())


@pytest.mark.parametrize("invalid", ["nonempty", "symlink"])
def test_untrusted_clear_marker_never_reads_or_deletes_any_workspace(tmp_path, monkeypatch, invalid):
    import os

    from freefall.skydive.memory_policy import _clear_marker

    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        agent = _agent(tmp_path)
        await _seed(agent)
        marker = _clear_marker(agent.context.store)
        await agent.close()
        unrelated = tmp_path / "unrelated"
        unrelated.write_bytes(b"user data")
        if invalid == "nonempty":
            marker.write_bytes(b"not a clear")
        elif os.name == "nt":
            # Use a second link on Windows where creating symlinks needs privileges.
            os.link(unrelated, marker)
        else:
            marker.symlink_to(unrelated)
        second = _agent(tmp_path)
        try:
            assert second.context.store.path == ":memory:"
            assert not second.context.hydrated
        finally:
            await second.close()
        assert unrelated.read_bytes() == b"user data"
        assert marker.exists()
        marker.unlink()
        third = _agent(tmp_path)
        try:
            assert third.context.hydrated
            assert third.context.store.table_counts()["history_items"] == 1
        finally:
            await third.close()

    asyncio.run(run())


def test_reconnect_cannot_take_over_an_inflight_durable_clear(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        first = _agent(tmp_path)
        await _seed(first)
        entered, release = asyncio.Event(), threading.Event()
        original = first.context.store.purge_scope
        loop = asyncio.get_running_loop()

        def pause(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            return original(*args, **kwargs)

        monkeypatch.setattr(first.context.store, "purge_scope", pause)
        second = None
        try:
            async with asyncio.timeout(4):
                first.s.set_memory("")
                await entered.wait()
                second = _agent(tmp_path)
                assert second.context.store.path == ":memory:" and not second.context.hydrated
                release.set()
                await first.context.writes.join()
                assert not first.stats["write_failures"]
                assert not list(tmp_path.glob(".*.clear-*"))
                second.refresh_user_context()
                assert second.context.store.path != ":memory:"
                await _seed(second)
        finally:
            release.set()
            await first.close()
            if second is not None:
                await second.close()

    asyncio.run(run())


def test_recovered_store_cannot_be_cleared_twice_by_a_stale_session(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        first = _agent(tmp_path)
        await _seed(first)
        owner = first.s

        def blocked(*args, **kwargs):
            raise sqlite3.OperationalError("synthetic write busy")

        with monkeypatch.context() as m:
            m.setattr(first.context.store, "purge_scope", blocked)
            owner.set_memory("")
            await first.close()
        owner.live = None
        assert owner._pending_fastbrain_purge
        # A different session recovers the same file and starts a new workspace.
        second = _agent(tmp_path)
        assert not second.context.hydrated
        await _seed(second)
        await second.close()
        assert not list(tmp_path.glob(".*.clear-*"))
        owner.set_memory("reauthorized")
        resumed = owner.live = _new_hosted_agent(owner)
        try:
            assert resumed.context.hydrated
            assert resumed.context.store.table_counts()["history_items"] == 1
            assert not owner._pending_fastbrain_purge
        finally:
            await resumed.close()

    asyncio.run(run())


@pytest.mark.parametrize("retire", [False, True])
def test_existing_writer_respects_a_clear_completed_by_another_session(tmp_path, monkeypatch, retire):
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        first = _agent(tmp_path)
        await _seed(first)

        def blocked(*args, **kwargs):
            raise sqlite3.OperationalError("synthetic write busy")

        try:
            with monkeypatch.context() as m:
                m.setattr(first.context.store, "purge_scope", blocked)
                first.s.set_memory("")
                await first.context.writes.join()
            assert first.s._pending_fastbrain_purge
            recovered = _agent(tmp_path)
            assert not recovered.context.hydrated
            await _seed(recovered)
            await recovered.close()
            assert not list(tmp_path.glob(".*.clear-*"))
            if not retire:
                first.s.set_memory("reauthorized")
                await first.context.writes.join()
        finally:
            await first.close()
        after = _agent(tmp_path)
        try:
            assert after.context.hydrated
            assert after.context.store.table_counts()["history_items"] == 1
        finally:
            await after.close()

    asyncio.run(run())


def test_ram_upgrade_does_not_repeat_a_clear_recovered_on_another_connection(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        original = _agent(tmp_path)
        await _seed(original)
        await original.close()
        ws = _RecordingWS()
        session = ws.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws)
        session.owner, session.platform = True, "macos"
        ram = session.live = _new_hosted_agent(session)
        session._pending_fastbrain_purge = True

        def blocked(*args, **kwargs):
            raise sqlite3.OperationalError("synthetic write busy")

        try:
            with monkeypatch.context() as m:
                m.setattr(ColdMemoryStore, "purge_scope", blocked)
                session.set_memory("try to resume")
                assert ram.context.store.path == ":memory:"
            recovered = _agent(tmp_path)
            assert not recovered.context.hydrated
            await _seed(recovered)
            await recovered.close()
            ram.refresh_user_context()
            assert ram.context.hydrated
            assert ram.context.store.table_counts()["history_items"] == 1
        finally:
            await ram.close()

    asyncio.run(run())
