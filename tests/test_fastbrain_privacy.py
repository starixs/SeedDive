"""Offline regression tests for fast-brain privacy revocation, redaction, and Keychain key custody."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import sqlite3
import stat
import subprocess
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock

from PIL import Image

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import Session
from freefall.skydive import context as ctx_mod
from freefall.skydive.adapters import qwen_realtime
from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.skydive.context import (
    ColdMemoryStore,
    CompactionPolicy,
    ContextManager,
    load_or_create_local_key,
    sanitize_memory_text,
)
from freefall.skydive.vision import scale_frame


def _jpeg(w: int = 320, h: int = 200, color=(200, 210, 220)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


class _FakeWS:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def send(self, raw) -> None:
        if isinstance(raw, str):
            self.messages.append(json.loads(raw))


class _StubAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:privacy"

    def __init__(self, replies: list[str]) -> None:
        super().__init__()
        self._replies = list(replies)

    async def stream_turn(self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None):
        txt = self._replies.pop(0) if self._replies else "done ok\n"
        self.last_telemetry = TurnTelemetry(model=self.model, arch=self.arch, audio_mode="pcm_stream", raw_text=txt)
        yield txt


def _table_counts(db: sqlite3.Connection) -> dict[str, int]:
    return {
        table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in ("tasks", "files", "history_items", "history_blobs")
    }


def test_memory_set_empty_revokes_qwen_direct_and_clears_four_sqlite_tables(tmp_path, monkeypatch):
    monkeypatch.setattr("freefall.skydive.context.load_or_create_local_key", lambda: bytes(32))

    async def run():
        db_path = tmp_path / "skydive_memory.sqlite"
        ws = _FakeWS()
        s = Session(Config(stt="none"), ws)
        s.mode = "drive"
        s.set_memory("Stated preferences: use concise replies")

        # Seed a second independent session in the same SQLite file to verify prefix-scoped revocation.
        with closing(ColdMemoryStore(db_path, encryption_key=bytes(32))) as other_store:
            other_ctx = ContextManager(store=other_store)
            other_ctx.set_task("other-t", "keep other session task")
            other_ctx.add_note("keep other session note")
            f_other = scale_frame(_jpeg(color=(10, 20, 30)), frame_ts=1.0, seq=1)
            t_other = other_ctx.start_turn(user_text="other turn", frame=f_other)
            other_ctx.finish_turn(t_other, "done other", receipt="done->ok")

        peer = AsyncMock()
        peer.transport = None
        peer.recv = AsyncMock(
            side_effect=[json.dumps({"type": "session.created"}), json.dumps({"type": "session.updated"})]
        )
        monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))
        adapter = qwen_realtime.QwenRealtimeAdapter("offline-key", max_hot_ws_turns=4)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, db_path=db_path, encrypt_memory=True)
        await agent.start()
        try:
            frame = scale_frame(_jpeg(), frame_ts=2.0, seq=2)
            rec = agent.context.start_turn(user_text="remember alpha preference", frame=frame)
            agent.context.queue_note("alpha private note")
            agent.context.queue_goal("alpha voice goal", "active")
            agent.context.remember_action("click 500 500", "ok")
            agent.context.queue_turn(rec, "done alpha", "done->ok")
            await agent.context.writes.join()

            assert agent.context.live_snapshot()
            assert agent.context.store.list_tasks(prefix=agent.context._prefix)
            assert agent.context.store.list_files(prefix=agent.context._prefix)
            assert agent.context.recall_frame(rec.step_id) is not None

            # Also stage a pending write that has not drained yet before revocation.
            agent.context.queue_note("queued before revoke")
            adapter._active_voice_goal = "alpha voice goal"

            # Trigger memory.set("") through the real Session boundary.
            await s.receive(json.dumps({"type": "memory.set", "data": {"text": ""}}))
            await asyncio.sleep(0.02)
            await agent.context.writes.join()

            assert s.memory == ""
            assert agent.context.live_snapshot() == ""
            assert agent.context.build_messages() == [{"role": "system", "content": agent.context.system_prompt}]
            assert agent.context.store.list_tasks(prefix=agent.context._prefix) == []
            assert agent.context.store.list_files(prefix=agent.context._prefix) == {}
            assert agent.context.recall_frame(rec.step_id) is None
            assert adapter._active_voice_goal == ""
            assert adapter._ws is None

            # Verify Session A has 0 rows across all 4 tables while the concurrent session survives.
            counts = _table_counts(agent.context.store.db)
            assert counts == {"tasks": 1, "files": 1, "history_items": 1, "history_blobs": 1}
        finally:
            await agent.close()

        # Verify :memory: store (including _qwen_text_agent when s.memory was ALREADY empty) clears all 4 tables to 0.
        s2 = Session(Config(stt="none"), _FakeWS())
        text_agent = QwenDirectLiveAgent(s2, adapter=_StubAdapter([]), db_path=":memory:")
        s2._qwen_text_agent = text_agent
        f2 = scale_frame(_jpeg(), frame_ts=3.0, seq=1)
        t2 = text_agent.context.start_turn(user_text="secret task", frame=f2)
        text_agent.context.set_task("t1", "secret title")
        text_agent.context.add_note("secret note")
        text_agent.context.finish_turn(t2, "done secret", receipt="ok")
        assert all(v > 0 for v in _table_counts(text_agent.context.store.db).values())

        s2.set_memory("")
        assert _table_counts(text_agent.context.store.db) == {
            "tasks": 0,
            "files": 0,
            "history_items": 0,
            "history_blobs": 0,
        }
        assert text_agent.context.live_snapshot() == ""
        assert text_agent.context.build_messages() == [{"role": "system", "content": text_agent.context.system_prompt}]
        await text_agent.close()

    asyncio.run(run())


def test_sensitive_credentials_never_persist_in_skydive_memory_or_sqlite():
    samples = [
        ("密码是 MyS3cret!99", "MyS3cret!99"),
        ("密码: Abc!9876", "Abc!9876"),
        ("验证码 482910", "482910"),
        ("OTP=839201", "839201"),
        ("password=hunter2secret", "hunter2secret"),
        ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload123.sig456", "eyJhbGciOiJIUzI1NiJ9"),
        ("type sk-live1234567890abcdef", "sk-live1234567890abcdef"),
        ("私钥：0xdeadbeefcafebabe", "0xdeadbeefcafebabe"),
    ]
    for raw, secret in samples:
        scrubbed = sanitize_memory_text(raw)
        assert secret not in scrubbed, (raw, scrubbed)
        assert "[redacted]" in scrubbed

    # Ordinary UI phrases and non-sensitive actions remain intact.
    assert sanitize_memory_text("点击密码输入框") == "点击密码输入框"
    assert sanitize_memory_text("click 500 500") == "click 500 500"
    assert sanitize_memory_text("type 湖心厅") == "type 湖心厅"

    store = ColdMemoryStore(":memory:")
    ctx = ContextManager(store=store, policy=CompactionPolicy(max_hot_images=1, max_turns_before_compact=2))
    ctx.set_task("auth", "输入密码 MyPass!42 并提交")
    ctx.add_note("Bearer token_abcdef1234567890 验证码 992811")

    # Context-triggered type redaction: user asks to enter password, model emits raw `type Hunter2!99`.
    turn1 = ctx.start_turn(user_text="请把密码填进去", frame=None)
    ctx.remember_action("type Hunter2!99", "dispatched")
    ctx.finish_turn(turn1, "type Hunter2!99\nkey Enter", receipt="type->ok")

    turn2 = ctx.start_turn(user_text="搜索湖心厅", frame=None)
    ctx.remember_action("type 湖心厅", "dispatched")
    ctx.finish_turn(turn2, "type 湖心厅", receipt="type->ok")

    # Trigger compaction so compacted VFS summary is also written.
    ctx.start_turn(user_text="继续", frame=None)

    dumped = json.dumps(
        {
            "snapshot": ctx.live_snapshot(),
            "messages": ctx.build_messages(),
            "tasks": store.list_tasks(),
            "files": store.list_files(),
            "history": store.db.execute("SELECT summary, receipt FROM history_items").fetchall(),
        },
        ensure_ascii=False,
    )
    for forbidden in ("MyPass!42", "token_abcdef1234567890", "992811", "Hunter2!99"):
        assert forbidden not in dumped, f"secret {forbidden!r} leaked into Skydive memory/SQLite"
    assert "湖心厅" in dumped
    store.close()


def test_local_key_uses_macos_keychain_migrates_legacy_file_and_writes_atomic_0600(tmp_path, monkeypatch):
    monkeypatch.delenv("SKYDIVE_MEMORY_KEY", raising=False)
    monkeypatch.setenv("FREEFALL_KEYCHAIN_SERVICE", "com.starixs.StarDive.test")
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(ctx_mod.sys, "platform", "darwin")

    vault: dict[tuple[str, str], str] = {}
    calls: list[tuple[list[str], str | None]] = []

    def fake_security(argv: list[str], *, input_text: str | None = None):
        calls.append((list(argv), input_text))
        if len(argv) >= 2 and argv[1] == "find-generic-password":
            s = argv[argv.index("-s") + 1]
            a = argv[argv.index("-a") + 1]
            if (s, a) in vault:
                return subprocess.CompletedProcess(argv, 0, stdout=vault[(s, a)] + "\n", stderr="")
            return subprocess.CompletedProcess(argv, 44, stdout="", stderr="not found")
        if len(argv) >= 2 and argv[1] == "-i" and input_text:
            # Ensure secret is never passed in argv, only stdin.
            parts = input_text.strip().split()
            s = parts[parts.index("-s") + 1].strip('"')
            a = parts[parts.index("-a") + 1].strip('"')
            w = parts[parts.index("-w") + 1].strip('"')
            vault[(s, a)] = w
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="err")

    monkeypatch.setattr(ctx_mod, "_run_security", fake_security)

    # 1. Fresh macOS setup stores key in Keychain and creates NO plaintext .skydive_mem.key file.
    key1 = load_or_create_local_key()
    assert len(key1) == 32
    legacy = fake_home / ".local" / "share" / "stardive" / ".skydive_mem.key"
    assert not legacy.exists()
    assert load_or_create_local_key() == key1
    b64_key1 = base64.b64encode(key1).decode("ascii")
    assert all(b64_key1 not in " ".join(argv) for argv, _ in calls)

    # 2. Legacy plaintext file migrates seamlessly into Keychain and is removed from disk.
    vault.clear()
    legacy_key = bytes(range(1, 33))
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_bytes(legacy_key)
    migrated = load_or_create_local_key()
    assert migrated == legacy_key
    assert not legacy.exists()
    assert load_or_create_local_key() == legacy_key

    # 3. Explicit key_path uses atomic 0o600 creation without touching Keychain.
    before_calls = len(calls)
    explicit = tmp_path / "explicit" / "mem.key"
    modes = []
    real_open = os.open

    def record_open(path, flags, mode=0o777, **kwargs):
        if Path(path).parent == explicit.parent:
            modes.append((flags, mode))
        return real_open(path, flags, mode, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(os, "open", record_open)
        key_file = load_or_create_local_key(explicit)
    assert len(key_file) == 32
    assert len(calls) == before_calls
    assert modes == [(os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)]
    if os.name == "posix":
        assert stat.S_IMODE(os.stat(explicit).st_mode) == 0o600
    assert load_or_create_local_key(explicit) == key_file
