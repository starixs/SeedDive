"""Behavior tests for unified fast-brain memory: 4-table SQLite, redaction, Keychain, governance, and goals."""

from __future__ import annotations

import io
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing

from PIL import Image

from freefall.skydive.context import (
    CHECKPOINT_VFS_PATH,
    ColdMemoryStore,
    CompactionPolicy,
    ContextManager,
    TurnRecord,
    classify_utterance,
    load_or_create_local_key,
    redact_memory_text,
    sanitize_action_for_memory,
    workspace_scope_key,
)
from freefall.skydive.vision import ScaledFrame, scale_frame


def _frame(seq: int, color: tuple[int, int, int] | None = None, size: tuple[int, int] = (320, 200)) -> ScaledFrame:
    rgb = color if color is not None else ((seq * 41) % 255, (seq * 73) % 255, (seq * 109) % 255)
    buf = io.BytesIO()
    Image.new("RGB", size, rgb).save(buf, format="JPEG", quality=80)
    return scale_frame(buf.getvalue(), frame_ts=float(seq), seq=seq)


def test_legacy_sqlite_schema_migrates_idempotently(tmp_path):
    """Opening an existing pre-migration 4-table SQLite upgrades columns without losing legacy rows."""
    db_path = tmp_path / "legacy.sqlite"
    with closing(sqlite3.connect(db_path)) as raw:
        raw.executescript(
            """
            CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 1, updated_at REAL NOT NULL, meta_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE files (
                path TEXT PRIMARY KEY, content TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1, updated_at REAL NOT NULL
            );
            CREATE TABLE history_items (
                step_id INTEGER PRIMARY KEY, ts REAL NOT NULL, role TEXT NOT NULL,
                summary TEXT NOT NULL, frame_blob_id TEXT, audio_blob_id TEXT, receipt TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE history_blobs (
                blob_id TEXT PRIMARY KEY, kind TEXT NOT NULL, mime TEXT NOT NULL,
                width INTEGER DEFAULT 0, height INTEGER DEFAULT 0, src_width INTEGER DEFAULT 0,
                src_height INTEGER DEFAULT 0, data BLOB NOT NULL, created_at REAL NOT NULL
            );
            INSERT INTO history_items (step_id, ts, role, summary, receipt)
            VALUES (1, 1.0, 'turn', 'legacy summary', 'ok');
            """
        )
        raw.commit()

    for _ in range(2):
        with closing(ColdMemoryStore(db_path)) as store:
            cols = {r[1] for r in store.db.execute("PRAGMA table_info(history_items)").fetchall()}
            assert {"scope_key", "logical_step", "archived_at"} <= cols
            row = store.db.execute("SELECT summary, receipt FROM history_items WHERE step_id = 1").fetchone()
            assert row == ("legacy summary", "ok")


def test_workspace_scope_persists_and_hydrates_all_four_tables_across_restart(tmp_path):
    """Stable workspace scope writes and reads back goal, steering, failures, notes, summary, and frames after restart."""
    db_path = tmp_path / "fastbrain.sqlite"
    key = b"M" * 32
    scope = workspace_scope_key("user-1|profile-demo")
    other_scope = workspace_scope_key("user-2|profile-other")

    f1 = _frame(1, (20, 40, 200))
    f2 = _frame(2, (200, 40, 20))
    f3 = _frame(3, (40, 200, 20))

    with closing(ColdMemoryStore(db_path, encrypt=True, encryption_key=key, reuse_frames=True)) as store1:
        ctx1 = ContextManager(
            policy=CompactionPolicy(max_hot_images=1, max_turns_before_compact=2),
            store=store1,
            scope_key=scope,
        )
        assert ctx1.record_user_intent("帮我整理飞书里的 Q4_UNIQUE_SENTINEL 报价表并导出 PDF", step_id=1) == "new_goal"
        ctx1.set_task("t1", "导出 Q4_UNIQUE_SENTINEL 报价表")
        ctx1.add_note("页签=华东")
        r1 = ctx1.start_turn(user_text="", frame=f1)
        ctx1.remember_action("click 500 300", "dispatched_check_new_frame")
        ctx1.finish_turn(r1, "click 500 300", "dispatched_check_new_frame")

        assert ctx1.record_user_intent("点上面那个", step_id=2) == "steering"
        r2 = ctx1.start_turn(user_text="", frame=f2, receipt="dispatched_check_new_frame")
        ctx1.remember_failure("click", "click 500 300", "effect_unknown", x_norm=500, y_norm=300, x_px=160, y_px=60)
        ctx1.finish_turn(r2, "click 500 300", "click->effect_unknown")

        r3 = ctx1.start_turn(user_text="", frame=f3, receipt="click->effect_unknown")
        ctx1.finish_turn(r3, "inspect", "scheduled_inspect")
        assert ctx1.compactions == 1

        # Isolated second workspace on the same SQLite DB must not bleed across scopes.
        other_ctx = ContextManager(store=store1, scope_key=other_scope)
        assert other_ctx.primary_goal is None
        other_ctx.set_task("o1", "其他空间任务")

    # Raw DB on disk must encrypt task titles, notes, checkpoints, and frame blobs (zero plaintext leak).
    raw_before_purge = db_path.read_bytes()
    assert b"Q4_UNIQUE_SENTINEL" not in raw_before_purge and b"SDENC1" in raw_before_purge

    # Simulate fresh process restart opening the same encrypted WAL DB.
    with closing(ColdMemoryStore(db_path, encrypt=True, encryption_key=key, reuse_frames=True)) as store2:
        ctx2 = ContextManager(store=store2, scope_key=scope)
        assert ctx2.hydrated is True
        assert ctx2.step_count == 3
        assert ctx2.primary_goal is not None
        assert ctx2.primary_goal.text == "帮我整理飞书里的 Q4_UNIQUE_SENTINEL 报价表并导出 PDF"
        assert [n.text for n in ctx2.steering_notes] == ["点上面那个"]
        assert len(ctx2.failures) == 1 and ctx2.failures[0].reason == "effect_unknown"
        assert "页签=华东" in ctx2.live_snapshot()
        assert "其他空间任务" not in ctx2.build_recovery_packet()

        packet = ctx2.build_recovery_packet()
        assert "Primary goal" in packet and "Q4_UNIQUE_SENTINEL" in packet
        assert "Steering notes" in packet and "点上面那个" in packet
        assert "Compacted summary" in packet
        assert "Failed actions & avoid zones" in packet and "avoid=(500,300)" in packet
        assert "16px" not in packet  # ADR 0002: keep physical pixel thresholds local, never in model prompts
        assert "History frames (load_history STEP_ID):" in packet and "1" in packet

        recalled = ctx2.recall_frame(1)
        assert recalled is not None and recalled.seq == 1 and recalled.jpeg == f1.jpeg

        # Purge only this scope: all 4 tables for `scope` drop to 0, other_scope remains intact.
        ctx2.clear_all(purge_store=True, vacuum=True)
        assert store2.table_counts(scope) == {"tasks": 0, "files": 0, "history_items": 0, "history_blobs": 0}
        assert store2.table_counts(other_scope)["tasks"] == 1
        assert ctx2.build_recovery_packet() == ""

    raw_after_purge = db_path.read_bytes()
    assert b"Q4_UNIQUE_SENTINEL" not in raw_after_purge


def test_primary_goal_survives_ten_steps_with_three_steering_notes():
    """10-step interaction with 3 steering voice micro-adjustments preserves the step-1 PrimaryGoal."""
    ctx = ContextManager(policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=4))
    assert ctx.record_user_intent("帮我把 Q4 销售明细导出为 PDF 并保存到桌面", step_id=1) == "new_goal"

    steering_at = {3: "点上面那个", 6: "换左边", 9: "再往下滑一点"}
    for step in range(1, 11):
        if step in steering_at:
            kind = ctx.record_user_intent(steering_at[step], step_id=step)
            assert kind == "steering"
        turn = ctx.start_turn(user_text="", frame=_frame(step))
        ctx.finish_turn(turn, f"click {100 + step * 10} 200", "dispatched_check_new_frame")

    assert ctx.primary_goal is not None
    assert ctx.primary_goal.text == "帮我把 Q4 销售明细导出为 PDF 并保存到桌面"
    assert [n.text for n in ctx.steering_notes] == ["点上面那个", "换左边", "再往下滑一点"]
    assert "帮我把 Q4 销售明细导出为 PDF 并保存到桌面" in ctx.build_recovery_packet()

    # Explicit task correction replaces PrimaryGoal and clears stale steering notes.
    assert classify_utterance("不对，改成导出年度汇总表", has_active_goal=True) == "correction"
    assert ctx.record_user_intent("不对，改成导出年度汇总表", step_id=11) == "correction"
    assert ctx.primary_goal.text == "不对，改成导出年度汇总表"
    assert ctx.steering_notes == []
    ctx.store.close()


def test_sensitive_secrets_are_redacted_before_memory_or_sqlite(tmp_path):
    """Passwords, OTPs, Bearer tokens, and API keys never land in RAM snapshots or SQLite."""
    sample_key = "sk-proj-" + "secret1234567890"
    db_path = tmp_path / "plain.sqlite"
    with closing(ColdMemoryStore(db_path, encrypt=False)) as store:
        ctx = ContextManager(store=store, scope_key=workspace_scope_key("redaction-test"))
        ctx.record_user_intent("帮我登录，密码是 SuperSecret9988")
        ctx.add_note("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abcdefg123456.sig987654")
        ctx.remember_action("type Bearer sk-live-secret9876543210", "dispatched_check_new_frame")
        ctx.remember_action("type password=MyHiddenPass123", "dispatched_check_new_frame")
        turn = ctx.start_turn(user_text="验证码 482910", frame=None)
        ctx.finish_turn(turn, f"type {sample_key}", "ok")

        snap = ctx.build_recovery_packet()
        for leak in (
            "SuperSecret9988",
            "eyJhbGciOiJIUzI1NiJ9",
            "sk-live-secret9876543210",
            "MyHiddenPass123",
            "482910",
            sample_key,
        ):
            assert leak not in snap
        assert sanitize_action_for_memory("type Bearer tok_secret_1234567890") == "type [redacted]"
        redacted_pw = redact_memory_text("我的密码是 123456")
        assert "[redacted]" in redacted_pw and "123456" not in redacted_pw
        assert store.read_file(ctx._prefix + CHECKPOINT_VFS_PATH) is not None

    raw = db_path.read_bytes()
    for leak in (
        b"SuperSecret9988",
        b"eyJhbGciOiJIUzI1NiJ9",
        b"sk-live-secret9876543210",
        b"MyHiddenPass123",
        b"482910",
    ):
        assert leak not in raw


def test_keychain_key_load_create_race_and_fallback(tmp_path, monkeypatch):
    """macOS Keychain reads existing key, creates via stdin on exit 44, never passes secrets on argv, falls back when locked."""
    monkeypatch.delenv("SKYDIVE_MEMORY_KEY", raising=False)
    # Use the simulated macOS branch, never the host's real home or DPAPI.
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    monkeypatch.setattr(sys, "platform", "darwin")
    calls: list[tuple[list[str], str | None]] = []
    stored_b64: dict[str, str] = {}

    def runner(argv, *, input=None, **kwargs):
        calls.append((list(argv), input))
        if "find-generic-password" in argv:
            if "val" in stored_b64:
                return subprocess.CompletedProcess(argv, 0, stdout=stored_b64["val"] + "\n", stderr="")
            return subprocess.CompletedProcess(argv, 44, stdout="", stderr="not found")
        assert argv[-1] == "-i" and input is not None
        # Secret passed on stdin only, never in CLI argv.
        assert all("-w" not in a for a in argv)
        val = input.split('-w "')[1].split('"')[0]
        stored_b64["val"] = val
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    k1 = load_or_create_local_key(use_keychain=True, keychain_service="com.starixs.Test", security_runner=runner)
    k2 = load_or_create_local_key(use_keychain=True, keychain_service="com.starixs.Test", security_runner=runner)
    assert len(k1) == 32 and k1 == k2
    assert any(a[-1] == "-i" for a, _ in calls)

    # Locked/denied Keychain (non-44) must NOT overwrite Keychain and must NOT fall through to a plaintext file.
    import pytest
    from freefall.skydive.context import KeychainUnavailableError

    def locked_runner(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 36, stdout="", stderr="user canceled")

    with pytest.raises(KeychainUnavailableError) as exc_info:
        load_or_create_local_key(use_keychain=True, keychain_service="com.starixs.Test", security_runner=locked_runner)
    assert exc_info.value.returncode == 36
    key_file = tmp_path / ".local" / "share" / "stardive" / ".skydive_mem.key"
    assert not key_file.exists()


def test_memory_ring_cap_200_turns_and_disk_quota_ttl_gc(tmp_path):
    """`:memory:` caps retained frames at 32 over 200 turns; disk DB enforces TTL, shared-blob GC, quota, and VACUUM."""
    # 1. `:memory:` 200-turn soak stays strictly bounded.
    mem_store = ColdMemoryStore(":memory:", reuse_frames=True, max_memory_frames=32, max_memory_items=64)
    ctx = ContextManager(store=mem_store, policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=10))
    for i in range(1, 201):
        rec = ctx.start_turn(user_text="", frame=_frame(i, size=(160, 120)))
        ctx.finish_turn(rec, f"click {100 + (i % 500)} 300", "dispatched_check_new_frame")
    counts = mem_store.table_counts()
    assert counts["history_items"] <= 64
    assert counts["history_blobs"] <= 32
    assert len(ctx._archive_ids) <= 128
    # Newest steps remain recallable; earliest evicted steps return None cleanly.
    assert ctx.recall_frame(200) is not None
    assert ctx.recall_frame(1) is None
    mem_store.close()

    # 2. Disk DB TTL + shared-blob-safe orphan GC + quota enforcement + VACUUM.
    db_path = tmp_path / "quota.sqlite"
    shared_frame = _frame(1, (10, 200, 10), size=(640, 400))
    with closing(ColdMemoryStore(db_path, reuse_frames=True, max_db_bytes=120 * 1024, ttl_seconds=60.0)) as disk:
        # Archive two turns sharing the exact same JPEG blob; expire only turn 1.
        t1 = TurnRecord(1, 1.0, "old", frame=shared_frame, assistant_text="wait 0", receipt="ok")
        t2 = TurnRecord(2, 2.0, "fresh", frame=shared_frame, assistant_text="wait 0", receipt="ok")
        disk._archive_turn(t1, "ws/a/")
        disk._archive_turn(t2, "ws/a/")
        assert disk.table_counts()["history_blobs"] == 1
        disk.db.execute("UPDATE history_items SET archived_at = ? WHERE logical_step = 1", (time.time() - 120.0,))
        disk.db.commit()
        stats = disk.gc(vacuum=False)
        assert stats["expired_items"] == 1
        # Shared blob MUST survive because turn 2 still references it!
        assert disk.table_counts()["history_blobs"] == 1
        assert disk.load_scope_frame("ws/a/", 2) is not None

        # Flood unique frames beyond the 120 KiB quota and verify GC + VACUUM brings DB back under quota.
        for i in range(3, 45):
            unique = _frame(i, size=(640, 400))
            disk._archive_turn(TurnRecord(i, float(i), f"u{i}", frame=unique, receipt="ok"), "ws/a/")
        gc_res = disk.gc(vacuum=True)
        assert gc_res["quota_items"] > 0 or disk.db_size_bytes() <= disk.max_db_bytes
        assert gc_res["vacuumed"] == 1
        assert disk.db_size_bytes() <= disk.max_db_bytes
        assert (
            disk.table_counts()["history_blobs"]
            == disk.db.execute(
                "SELECT COUNT(DISTINCT frame_blob_id) FROM history_items WHERE frame_blob_id IS NOT NULL"
            ).fetchone()[0]
        )


def test_observe_usage_triggers_compaction_on_real_cloud_tokens():
    """Provider-reported `input_tokens` overrides underestimate and drives compaction cleanly."""
    ctx = ContextManager(policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=20, max_est_tokens=1000))
    r1 = ctx.start_turn(user_text="step 1", frame=_frame(1))
    ctx.prepare_messages()
    ctx.observe_usage(980)
    ctx.finish_turn(r1, "click 100 100", "ok")
    ctx.start_turn(user_text="step 2", frame=_frame(2))
    ctx.prepare_messages()
    assert ctx.compactions == 1
    ctx.store.close()


def test_cross_module_live_context_task_writeback_and_memory_revocation(tmp_path, monkeypatch):
    """Fast-brain reads Session.live_context() + AppNotes, writes back task.updated, and purges all 4 tables on clear."""
    import asyncio
    import json
    from unittest.mock import AsyncMock

    from freefall.app_notes import AppNotes
    from freefall.config import Config
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from freefall.server.session import HEADER, MEMORY_START, Session
    from freefall.skydive.adapters import qwen_realtime
    from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter
    from test_skydive_ws_window import _Peer, _Turn

    monkeypatch.setattr("freefall.skydive.context.load_or_create_local_key", lambda: b"Z" * 32)

    class RecordingWS:
        def __init__(self) -> None:
            self.messages: list[dict] = []

        async def send(self, raw) -> None:
            if isinstance(raw, str):
                self.messages.append(json.loads(raw))

    peer1 = _Peer([_Turn(reply="done ok"), _Turn(reply="done 邮件已发送", transcript="帮我回复老板邮件")])
    peer2 = _Peer([_Turn(reply="done ok")])
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[peer1, peer2]))

    async def run():
        ws = RecordingWS()
        cfg = Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path))
        s = Session(cfg, ws)
        s.owner = True
        s.mode = "drive"
        s.modes.add("drive")
        AppNotes.in_data_dir(tmp_path).add("Mail", "签名统一写 Best, Xinlei")
        s.set_memory("Stated preferences: 默认用中文简洁回复")
        s.state["frontmost_app"] = "Mail"

        # With owner=True, memory_on=True and data_dir set, QwenDirectLiveAgent defaults to encrypted WAL!
        adapter = QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.1, idle_disconnect_s=None)
        await agent.start()
        s.media(HEADER.pack(1, 0.1, 1) + _frame(1).jpeg)
        try:
            assert agent.context.store.path == str(tmp_path / "fastbrain-memory.sqlite")
            # Preferences and AppNotes belong to the current user turn.
            assert not peer1.sent
            await agent._run_utterance(None, "检查当前画面", text_input=True)
            session_upd = next(ev for ev in peer1.sent if ev.get("type") == "session.update")
            instructions = session_upd["session"]["instructions"]
            assert MEMORY_START not in instructions and "签名统一写 Best, Xinlei" not in instructions
            first_text = next(
                ev["item"]["content"][0]["text"] for ev in peer1.sent if ev["type"] == "conversation.item.create"
            )
            assert MEMORY_START in first_text
            assert "默认用中文简洁回复" in first_text
            assert "签名统一写 Best, Xinlei" in first_text

            # 1b. Updating preference on a warm WS delivers the new preference on the next turn.
            s.set_memory("Stated preferences: 偏好乙-仅要点列表")
            # 2. Completing a typed user task emits task.updated (origin="user", active -> done) for client Memory write-back,
            #    while pure native voice turns never emit user transcripts.
            await agent._run_utterance(None, "帮我回复老板邮件", text_input=True)
            await agent._write_queue.join()
            sent_texts = "\n".join(
                p["text"]
                for ev in peer1.sent
                if ev.get("type") == "conversation.item.create"
                for p in (ev.get("item") or {}).get("content", [])
                if isinstance(p, dict) and isinstance(p.get("text"), str)
            )
            assert "偏好乙-仅要点列表" in sent_texts
            task_msgs = [m["data"] for m in ws.messages if m.get("type") == "task.updated"]
            assert any(
                t["origin"] == "user" and t["state"] == "active" and t["title"] == "帮我回复老板邮件" for t in task_msgs
            )
            assert any(
                t["origin"] == "user" and t["state"] == "done" and t["title"] == "帮我回复老板邮件" for t in task_msgs
            )
            assert sum(agent.context.store.table_counts().values()) > 0

            # 3. memory.set("") MUST clear RAM state, retire warm WS, purge all 4 SQLite tables to 0,
            #    and keep subsequent turns from writing back to the managed disk DB while memory is off.
            s.set_memory("")
            await agent._write_queue.join()
            if agent._revoke_close_task is not None:
                await agent._revoke_close_task
            assert agent.context.build_recovery_packet() == ""
            assert agent.context.store.table_counts() == {
                "tasks": 0,
                "files": 0,
                "history_items": 0,
                "history_blobs": 0,
            }
            assert adapter._ws is None
            assert MEMORY_START not in agent.context.system_prompt
            assert "偏好乙-仅要点列表" not in agent.context.system_prompt

            # Subsequent turn with memory OFF must NOT write rows back into the managed SQLite DB.
            await agent._run_utterance(None, "内存关闭后的测试", text_input=True)
            await agent._write_queue.join()
            assert agent.context.store.table_counts() == {
                "tasks": 0,
                "files": 0,
                "history_items": 0,
                "history_blobs": 0,
            }
        finally:
            await agent.close()

    asyncio.run(run())


def test_shared_scope_isolation_owner_boundary_overlapping_blobs_and_keychain_mismatch(tmp_path, monkeypatch):
    """Cross-app sharing cannot recall old frames; non-owner cannot read/purge; overlapping blobs don't clobber; wrong key degrades safely."""
    import asyncio
    from freefall.config import Config
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from freefall.server.session import HEADER, Session
    from test_qwen_direct_session import _FakeWS, _StubAdapter

    monkeypatch.setattr("freefall.skydive.context.load_or_create_local_key", lambda: b"A" * 32)
    db_path = tmp_path / "shared.sqlite"

    async def run():
        # 1. App A archives frame 1; App B on same DB must NEVER recall App A's frame.
        h1: list[Session | None] = [None]
        s_a = h1[0] = Session(
            Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), _FakeWS(h1)
        )
        s_a.owner = True
        s_a.capture_mode = "app"
        s_a.target_app = "AppA"
        s_a.set_memory("Stated preferences: 中文")
        a = QwenDirectLiveAgent(s_a, adapter=_StubAdapter(["done ok\n"]), db_path=db_path, idle_disconnect_s=None)
        await a.start()
        s_a.media(HEADER.pack(1, 1.0, 1) + _frame(1, (220, 10, 10)).jpeg)
        await a._run_utterance(None, "检查 AppA", text_input=True)
        await a.close()

        h2: list[Session | None] = [None]
        s_b = h2[0] = Session(
            Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), _FakeWS(h2)
        )
        s_b.owner = True
        s_b.capture_mode = "app"
        s_b.target_app = "AppB"
        s_b.set_memory("Stated preferences: 中文")
        b = QwenDirectLiveAgent(s_b, adapter=_StubAdapter(["done ok\n"]), db_path=db_path, idle_disconnect_s=None)
        await b.start()
        try:
            assert b.context.primary_goal is None
            assert await b.context.recall(1) is None
        finally:
            await b.close()

        # 2. Non-owner session cannot use or purge managed disk DB.
        s_guest = Session(
            Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), _FakeWS([None])
        )
        s_guest.owner = False
        s_guest.set_memory("Stated preferences: guest")
        g = QwenDirectLiveAgent(s_guest, adapter=_StubAdapter([]), idle_disconnect_s=None)
        assert g.context.store.path == ":memory:"
        g.context.store.close()
        managed_path = tmp_path / "fastbrain-memory.sqlite"
        with closing(ColdMemoryStore(managed_path, encrypt=True, encryption_key=b"A" * 32)) as st:
            st.upsert_task("ws/x/voice_goal", "owner-secret-task", "active")
        s_guest.set_memory("")  # guest clear must NOT wipe owner's managed DB!
        with closing(ColdMemoryStore(managed_path, encrypt=True, encryption_key=b"A" * 32)) as st:
            assert st.table_counts()["tasks"] == 1

    asyncio.run(run())

    # 3. Overlapping writers at logical_step=1 never clobber each other's JPEG blob.
    ov_db = tmp_path / "overlap.sqlite"
    with closing(ColdMemoryStore(ov_db)) as s1, closing(ColdMemoryStore(ov_db)) as s2:
        f_first = _frame(1, (10, 20, 230))
        f_second = _frame(1, (230, 20, 10))
        id1 = s1._archive_turn(TurnRecord(1, 1.0, "a", frame=f_first), "ws/same/")
        id2 = s2._archive_turn(TurnRecord(1, 2.0, "b", frame=f_second), "ws/same/")
        assert s1.load_step_frame(id1).jpeg == f_first.jpeg
        assert s2.load_step_frame(id2).jpeg == f_second.jpeg

    # 4. Wrong/locked Keychain key degrades gracefully on hydration without crashing or overwriting DB.
    kc_db = tmp_path / "keychain_mismatch.sqlite"
    sc = workspace_scope_key("kc-test")
    with closing(ColdMemoryStore(kc_db, encrypt=True, encryption_key=b"1" * 32)) as st_w:
        ctx_w = ContextManager(store=st_w, scope_key=sc)
        ctx_w.record_user_intent("加密任务")
        ctx_w.set_task("t1", "子任务")
    with closing(ColdMemoryStore(kc_db, encrypt=True, encryption_key=b"2" * 32)) as st_r:
        ctx_r = ContextManager(store=st_r, scope_key=sc)
        assert ctx_r.primary_goal is None
        assert ctx_r._hydration_error == "ValueError"
        assert ctx_r._persistence_enabled is False
        # Subsequent RAM-only work while locked must NOT overwrite encrypted rows on disk.
        ctx_r.record_user_intent("降级临时任务")
    with closing(ColdMemoryStore(kc_db, encrypt=True, encryption_key=b"1" * 32)) as st_unlock:
        ctx_u = ContextManager(store=st_unlock, scope_key=sc)
        assert ctx_u._hydration_error == ""
        assert ctx_u.primary_goal is not None and ctx_u.primary_goal.text == "加密任务"

    # 5. TTL hides expired notes/frames BEFORE gc() runs AND gc() purges all 4 tables.
    ttl_db = tmp_path / "ttl_full.sqlite"
    with closing(ColdMemoryStore(ttl_db, ttl_seconds=60.0)) as st_ttl:
        ctx_t = ContextManager(store=st_ttl, scope_key=sc)
        ctx_t.record_user_intent("过期任务")
        ctx_t.set_task("t1", "旧子任务")
        ctx_t.add_note("旧笔记")
        ctx_t.finish_turn(ctx_t.start_turn(user_text="旧", frame=_frame(1)), "ok", "ok")
        old_ts = time.time() - 120.0
        st_ttl.db.execute("UPDATE tasks SET updated_at = ?", (old_ts,))
        st_ttl.db.execute("UPDATE files SET updated_at = ?", (old_ts,))
        st_ttl.db.execute("UPDATE history_items SET archived_at = ?", (old_ts,))
        st_ttl.db.commit()
    with closing(ColdMemoryStore(ttl_db, ttl_seconds=60.0)) as st_ttl2:
        ctx_t2 = ContextManager(store=st_ttl2, scope_key=sc)
        assert ctx_t2.primary_goal is None
        assert "旧笔记" not in ctx_t2.build_recovery_packet()
        assert ctx_t2.recall_frame(1) is None
        assert st_ttl2.gc(vacuum=False)["expired_items"] >= 3
        assert st_ttl2.table_counts()["tasks"] == 0 and st_ttl2.table_counts()["files"] == 0


def test_revocation_races_detached_writer_queued_turn_failed_purge_and_mid_session_enable(tmp_path, monkeypatch):
    """Covers R2 concurrency races: stopped-writer drain, queued-turn drop, failed purge recall block, and mid-session enable."""
    import asyncio
    import threading
    from unittest.mock import AsyncMock

    from freefall.config import Config
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from freefall.server.session import HEADER, Session
    from freefall.skydive.adapters import qwen_realtime
    from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter
    from test_qwen_direct_session import _FakeWS, _StubAdapter
    from test_skydive_ws_window import _Peer, _Turn

    monkeypatch.setattr("freefall.skydive.context.load_or_create_local_key", lambda: b"Q" * 32)

    async def run():
        # 1. Stopped agent with in-flight archive thread: set_memory("") purges after thread commits.
        d1 = tmp_path / "stopped"
        d1.mkdir()
        h1: list[Session | None] = [None]
        s1 = h1[0] = Session(
            Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(d1)), _FakeWS(h1)
        )
        s1.owner = True
        s1.mode = "drive"
        s1.modes.add("drive")
        s1.consent = True
        s1.set_memory("偏好")
        a1 = s1.live = QwenDirectLiveAgent(s1, adapter=_StubAdapter(["done ok\n"]), idle_disconnect_s=None)
        await a1.start()
        s1.media(HEADER.pack(1, 1.0, 1) + _frame(1).jpeg)
        entered, release = threading.Event(), threading.Event()
        orig_archive = a1.context.store._archive_turn

        def blocked_archive(*args):
            entered.set()
            assert release.wait(5)
            return orig_archive(*args)

        a1.context.store._archive_turn = blocked_archive
        await a1._run_utterance(None, "旧任务", text_input=True)
        assert await asyncio.to_thread(entered.wait, 2)
        try:
            await s1.live_stop()
            s1.set_memory("")
        finally:
            release.set()
        await a1._write_worker
        with closing(ColdMemoryStore(d1 / "fastbrain-memory.sqlite", encrypt=True, encryption_key=b"Q" * 32)) as chk:
            assert chk.table_counts() == {"tasks": 0, "files": 0, "history_items": 0, "history_blobs": 0}

        # 2. Mid-session enable upgrades `:memory:` to encrypted managed WAL DB.
        d2 = tmp_path / "enable"
        d2.mkdir()
        h2: list[Session | None] = [None]
        s2 = h2[0] = Session(
            Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(d2)), _FakeWS(h2)
        )
        s2.owner = True
        s2.mode = "drive"
        s2.modes.add("drive")
        s2.consent = True
        a2 = s2.live = QwenDirectLiveAgent(s2, adapter=_StubAdapter(["done ok\n"]), idle_disconnect_s=None)
        await a2.start()
        assert a2.context.store.path == ":memory:"
        s2.set_memory("开启记忆")
        assert a2.context.store.path == str(d2 / "fastbrain-memory.sqlite")
        s2.media(HEADER.pack(1, 1.0, 1) + _frame(1).jpeg)
        await a2._run_utterance(None, "落盘任务", text_input=True)
        await a2.close()
        assert (d2 / "fastbrain-memory.sqlite").exists()

        # 3. Queued turn submitted BEFORE set_memory("") is discarded and never runs after re-enable.
        d3 = tmp_path / "queued"
        d3.mkdir()
        h3: list[Session | None] = [None]
        s3 = h3[0] = Session(
            Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(d3)), _FakeWS(h3)
        )
        s3.owner = True
        s3.mode = "drive"
        s3.modes.add("drive")
        s3.consent = True
        s3.set_memory("旧偏好")
        a3 = s3.live = QwenDirectLiveAgent(s3, adapter=_StubAdapter(["done ok\n"]), idle_disconnect_s=None)
        await a3.start()
        s3.media(HEADER.pack(1, 1.0, 1) + _frame(1).jpeg)
        a3.submit_text("旧轮任务")
        s3.set_memory("")
        s3.set_memory("新偏好")
        await asyncio.sleep(0.05)
        await a3.close()
        assert a3.stats["turns"] == 0
        assert a3.context.primary_goal is None

        # 4. Failed purge sets pending flag and blocks recall of old disk frames while memory is off.
        d4 = tmp_path / "failed_purge"
        d4.mkdir()
        h4: list[Session | None] = [None]
        s4 = h4[0] = Session(
            Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(d4)), _FakeWS(h4)
        )
        s4.owner = True
        s4.mode = "drive"
        s4.modes.add("drive")
        s4.consent = True
        s4.set_memory("偏好")
        monkeypatch.setattr(
            qwen_realtime,
            "ws_connect",
            AsyncMock(side_effect=[_Peer([_Turn(reply="ask ok")]), _Peer([_Turn(reply="done ok")])]),
        )
        a4 = s4.live = QwenDirectLiveAgent(
            s4, adapter=QwenRealtimeAdapter("offline", max_hot_ws_turns=4), idle_disconnect_s=None
        )
        await a4.start()
        s4.media(HEADER.pack(1, 1.0, 1) + _frame(1).jpeg)
        await a4._run_utterance(None, "旧任务", text_input=True)
        await a4._write_queue.join()
        with monkeypatch.context() as mp:
            mp.setattr(
                ColdMemoryStore,
                "purge_scope",
                lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")),
            )
            s4.set_memory("")
            await a4._write_queue.join()
        assert s4._pending_fastbrain_purge is True
        assert await a4.context.recall(1) is None
        await a4.close()

    asyncio.run(run())


def test_200_turn_agent_soak_bounded_ttfts_and_rss_under_30mib():
    """200 consecutive turns keep stats['ttfts_ms'] bounded, frames <= 32, and RSS delta < 30 MiB."""
    import asyncio
    import gc
    import os
    import subprocess
    import sys

    from freefall.config import Config
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from freefall.server.session import HEADER, Session
    from test_qwen_direct_session import _FakeWS, _StubAdapter

    def rss_bytes() -> int:
        if sys.platform == "win32":
            return 0
        try:
            out = subprocess.check_output(["ps", "-o", "rss=", "-p", str(os.getpid())], text=True).strip()
            return int(out) * 1024
        except Exception:
            import resource

            val = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            return val if sys.platform == "darwin" else val * 1024

    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        s = holder[0] = Session(Config(stt="none", provider="fake:scripted", decider="local"), ws)
        s.mode = "drive"
        adapter = _StubAdapter(["done ok\n"] * 220)
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=adapter, max_steps=1, heartbeat_s=0.05, idle_disconnect_s=None, db_path=":memory:"
        )
        await agent.start()
        try:
            # Warm one turn to separate allocator initialization from steady-state leak growth.
            s.media(HEADER.pack(1, 0.5, 0) + _frame(0, size=(320, 200)).jpeg)
            await agent._run_utterance(None, "预热", text_input=True)
            await agent._write_queue.join()
            gc.collect()
            rss_before = rss_bytes()
            for i in range(1, 201):
                s.media(HEADER.pack(1, float(i), i) + _frame(i, size=(320, 200)).jpeg)
                await agent._run_utterance(None, f"检查第 {i} 步", text_input=True)
            await agent._write_queue.join()
            gc.collect()
            rss_delta = rss_bytes() - rss_before
            assert len(agent.stats["ttfts_ms"]) <= 200
            counts = agent.context.store.table_counts()
            assert counts["history_blobs"] <= 32
            assert counts["history_items"] <= 128
            if sys.platform != "win32":
                assert rss_delta < 30 * 1024 * 1024
        finally:
            await agent.close()

    asyncio.run(run())
