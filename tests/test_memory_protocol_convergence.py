"""Regression tests for cross-client memory.set protocol, corrupt DB recovery, and revocation races."""

from __future__ import annotations

import asyncio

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


def test_corrupt_managed_fastbrain_db_recovers_on_start_and_purge(tmp_path):
    """Corrupt fastbrain-memory.sqlite must self-heal on startup, upgrade, and clear."""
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


def test_mid_turn_disk_upgrade_preserves_turn_writes_and_revoke_blocks_duplex_recovery(tmp_path):
    """Upgrading :memory: -> disk mid-turn must not trigger false revoked_mid_turn; revoke_memory blocks recovery."""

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
