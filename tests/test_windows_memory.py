"""Windows memory contract, without a real desktop, credentials or model."""

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

from freefall.config import ARK_SEED
from freefall.providers.fake import FakeProvider
from freefall.server import windows_memory as wm
from freefall.server import windows_ui as ui
from freefall.server.session import HISTORY_TTL_S, MEMORY_START

from brain_host import as_brain_host
from test_server import ack, client, send, until


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    if sys.platform != "win32":
        monkeypatch.setattr(wm, "_windows_session_bytes", lambda data, **kw: data[::-1])
    return wm.Memory("ark")


def test_default_on_and_explicit_off_survives_empty_store(store):
    assert store.enabled and wm.Memory("raixis").enabled
    assert not store.path.exists()
    store.record("first task")
    assert wm.Memory("ark").tasks == ["first task"]
    store.update(dict(action="clear"))
    assert wm.Memory("ark").enabled and not wm.Memory("ark").tasks
    store.update(dict(action="toggle", enabled=False))
    reopened = wm.Memory("ark")
    assert not reopened.enabled and wm.Memory("raixis").enabled
    reopened.record("ignored")
    assert not wm.Memory("ark").tasks
    reopened.update(dict(action="toggle", enabled=True))
    assert wm.Memory("ark").enabled


def test_local_memory_policy(store):
    for title in ("记住我的密码是测试", "API key here", "请记住：sk-synthetic-only", "口令"):
        store.record(title)
    assert not store.tasks and not store.preferences
    store.record("请帮我记住： 默认用中文回复")
    store.record("Remember that I use Arc")
    store.record("remember that i use arc")
    assert store.preferences == ["i use arc", "默认用中文回复"]
    assert len(store.tasks) == 2
    assert "默认用中文回复".encode() not in store.path.read_bytes()
    assert wm.Memory("ark").context() == store.context()
    assert not wm.Memory("raixis").context()
    store.update(dict(action="toggle", enabled=False))
    assert not wm.Memory("ark").context()
    store.record("ignored")
    assert "ignored" not in store.tasks
    store.update(dict(action="remove", kind="preferences", text="i use arc"))
    assert wm.Memory("ark").preferences == ["默认用中文回复"]
    store.update(dict(action="clear"))
    reopened = wm.Memory("ark")
    assert not reopened.enabled and not reopened.tasks and not reopened.preferences


def test_limits_and_isolation(store):
    store.update(dict(action="toggle", enabled=True))
    for i in range(16):
        store.record("我喜欢 " + str(i) + " " + "示例" * 200)
    assert len(store.tasks) == len(store.preferences) == 12
    assert len(store.tasks[0]) == 200
    assert len(store.context()) == 1500
    assert store.context().startswith("Stated preferences: 我喜欢 15")
    other = wm.Memory("raixis")
    other.path.write_bytes(store.path.read_bytes())
    with pytest.raises(ValueError):
        wm.Memory("raixis")


def test_two_windows_jobs_keep_results_private_and_expire(store, monkeypatch):
    as_brain_host(monkeypatch, "windows")
    events = []
    store.update(dict(action="toggle", enabled=True))
    store.update(dict(action="add", text="请记住，默认用中文回复"))
    monkeypatch.setattr(ui, "_enabled", True)
    monkeypatch.setattr(ui, "_loop", None)
    monkeypatch.setattr(ui, "_session", None)
    monkeypatch.setattr(ui, "_previous", None)
    monkeypatch.setattr(ui, "send", lambda event, **kw: events.append((event, kw)))
    monkeypatch.setenv("STARDIVE_MEMORY_PROVIDER", "ark")
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: FakeProvider(script='done "result-42"\n'))

    async def run():
        async with client(platform="windows") as (ws, s):
            s.cfg.provider = ARK_SEED
            assert ui.attach(s)
            s.cfg.provider = "fake"
            assert "默认用中文回复" in s.live_context()
            await send(ws, "input.text.append", text="计算二十三加十九")
            await ack(ws, (await until(ws, "computer.commands"))["cmds"][0])
            await until(ws, "task.updated", state="done")
            if s.job:
                await s.job
            s.tasks.add("Always leak this", activate=False)
            assert wm.Memory("ark").tasks == ["计算二十三加十九"]
            assert "result-42" not in wm.Memory("ark").context()
        carried = next(data["value"] for event, data in events if event == "private_context")
        assert "result-42" in str(carried)
        monkeypatch.setattr(ui, "_previous", json.loads(json.dumps(carried)))
        async with client(platform="windows") as (_, s):
            s.cfg.provider = ARK_SEED
            assert ui.attach(s)
            s.cfg.provider = "fake"
            b = s.brain(planning=True)
            assert any(MEMORY_START in hint for hint in b.private_hints)
            assert any("result-42" in hint for hint in b.private_hints)
            s.mode = "background"
            assert not s.history
            s.mode = "drive"
            assert not s.history
            carried["tasks"][0][0] = time.monotonic() - HISTORY_TTL_S - 1
            ui.restore_context(s, carried)
            assert not s.history
            s._history.append((s.clock.now(), s.mode, "密码", "hidden", True))
            ui.save_context(s)
            assert not events[-1][1]["value"]["tasks"]

    asyncio.run(run())


def test_resident_ws_session_keeps_multiturn_context_and_cascades_memory_clear(tmp_path, monkeypatch):
    """Persistent Windows WS session retains multi-turn history + VoiceContext + Skydive 4-table
    cold/hot store naturally inside the resident Brain and cascade-clears all layers on memory.set('')."""
    import sqlite3

    from freefall.config import ARK_SEED, Config
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from freefall.server.session import Session
    from freefall.skydive.context import TurnRecord
    from test_qwen_direct_session import _StubAdapter

    as_brain_host(monkeypatch, "windows")
    # Exercise the encrypted disk store even on a non-interactive macOS host.
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-windows-resident-fixture")
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: FakeProvider(script='done "reply-108"\n'))

    class _SinkWS:
        def __init__(self):
            self.events = []

        async def send(self, raw):
            self.events.append(json.loads(raw))

    async def run():
        ws = _SinkWS()
        cfg = Config(provider=ARK_SEED, decider="local", stt="none")
        cfg.data_dir = str(tmp_path)
        s = Session(cfg, ws)
        s.owner = True
        s.owner_proof = "b" * 64
        s.platform = "windows"
        s.modes = {"drive", "background"}
        s.mode = "drive"
        s.capabilities.update({"ax.query", "live", "voice.out"})

        # Enable memory via WS memory.set (no STARDIVE_CONTEXT_PIPE or windows_ui needed).
        await s.receive(
            json.dumps(
                {
                    "type": "memory.set",
                    "data": {"text": "Stated preferences: 默认使用中文", "enabled": True},
                }
            )
        )
        assert s.memory_on is True
        assert "默认使用中文" in s.memory

        # Turn 1 remembered directly inside resident Session._history + VoiceContext.
        t1 = s.tasks.add("打开记事本写周报", activate=True)
        s.user_tasks.add(t1.id)
        s.remember(t1, "done reply-108")
        s.voice_context.owner = "owner-turn"
        s.voice_context.remember("task", "打开记事本写周报 — done")

        # Start a fast-brain agent on managed disk SQLite and populate all 4 tables.
        agent = s.live = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=_StubAdapter(["done ok\n"]),
        )
        await agent.start()
        try:
            agent.context.queue_goal("完成周报", "active")
            agent.context.queue_note("用户偏好简洁格式")
            agent.context.queue_turn(
                TurnRecord(step_id=1, ts=1.0, user_text="写周报", assistant_text="done ok", receipt="ok"),
                "done ok",
                "ok",
            )
            await agent.context.writes.join()

            # Turn 2 planner sees BOTH memory_hint and multi-turn history_hint natively!
            b = s.brain(planning=True, provider="fake:scripted")
            assert any(MEMORY_START in hint and "默认使用中文" in hint for hint in b.private_hints)
            assert any("reply-108" in hint for hint in b.private_hints)
            assert s.voice_context.turns

            db_path = tmp_path / "fastbrain-memory.sqlite"
            assert db_path.exists()
            with sqlite3.connect(db_path) as conn:
                before_total = sum(
                    conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
                    for tbl in ("tasks", "files", "history_items", "history_blobs")
                )
            assert before_total > 0

            # Sending memory.set("") cascade-clears short-term history, VoiceContext,
            # and all 4 Skydive cold/hot tables in the resident Brain.
            await s.receive(json.dumps({"type": "memory.set", "data": {"text": ""}}))
            await agent.context.writes.join()

            assert s.memory_on is False
            assert s.memory == ""
            assert not s.history
            assert not s.voice_context.turns
            assert agent.context._primary_goal is None
            assert not agent.context._window_turns

            with sqlite3.connect(db_path) as conn:
                for tbl in ("tasks", "files", "history_items", "history_blobs"):
                    assert conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0] == 0, tbl
        finally:
            await s.close()

    asyncio.run(run())


def test_windows_memory_edit_preference_and_reject_secrets(store):
    store.update(dict(action="add", text="默认用中文回复"))
    store.update(dict(action="add", text="回复尽量简短"))
    assert store.preferences == ["回复尽量简短", "默认用中文回复"]

    snap = store.update(dict(action="edit", old_text="默认用中文回复", text="记住：默认用飞书沟通"))
    assert snap["preferences"] == ["回复尽量简短", "默认用飞书沟通"]

    # Editing into an existing preference deduplicates cleanly.
    snap = store.update(dict(action="edit", old_text="默认用飞书沟通", text="回复尽量简短"))
    assert snap["preferences"] == ["回复尽量简短"]

    # Rejects secrets and missing target.
    with pytest.raises(ValueError):
        store.update(dict(action="edit", old_text="回复尽量简短", text="密码 123456"))
    with pytest.raises(ValueError):
        store.update(dict(action="edit", old_text="不存在的条目", text="新的偏好"))
    assert wm.Memory("ark").preferences == ["回复尽量简短"]


def test_failed_stopped_and_asked_tasks_never_pollute_windows_memory(store, monkeypatch):
    from freefall.config import ARK_SEED, Config
    from freefall.server.session import Session

    as_brain_host(monkeypatch, "windows")
    store.update(dict(action="toggle", enabled=True))

    class _SinkWS:
        def __init__(self):
            self.events = []

        async def send(self, raw):
            self.events.append(json.loads(raw))

    async def run():
        # 1. Fast-brain task: stopped and asked must NOT write to desktop_memory; done MUST write.
        ws = _SinkWS()
        cfg = Config(provider=ARK_SEED, decider="local", stt="none")
        s = Session(cfg, ws)
        s.desktop_memory = store
        try:
            await s.record_fastbrain_task("请记住：失败的偏好", outcome="stopped")
            await s.record_fastbrain_task("请记住：追问中的偏好", outcome="asked")
            assert store.tasks == [] and store.preferences == []

            await s.record_fastbrain_task("请记住：完成后的偏好", outcome="done")
            assert store.tasks == ["请记住：完成后的偏好"]
            assert store.preferences == ["完成后的偏好"]
        finally:
            await s.close()

        # 2. Regular planner task: max_turns / asked must NOT pollute desktop_memory.
        store.update(dict(action="clear"))
        monkeypatch.setattr(ui, "_enabled", True)
        monkeypatch.setattr(ui, "_loop", None)
        monkeypatch.setattr(ui, "_session", None)
        monkeypatch.setattr(ui, "_previous", None)
        monkeypatch.setattr(ui, "send", lambda *a, **kw: None)
        monkeypatch.setenv("STARDIVE_MEMORY_PROVIDER", "ark")
        monkeypatch.setattr(
            "freefall.server.session.get_provider", lambda *_: FakeProvider(script='say "要发给谁？"\n')
        )
        async with client(platform="windows") as (cws, cs):
            cs.cfg.provider = ARK_SEED
            assert ui.attach(cs)
            cs.cfg.provider = "fake"
            await send(cws, "input.text.append", text="记住：别存这条未完成任务")
            await ack(cws, (await until(cws, "computer.commands"))["cmds"][0])
            await until(cws, "task.updated", state="done")
            if cs.job:
                await cs.job
            assert wm.Memory("ark").tasks == []
            assert wm.Memory("ark").preferences == []

    asyncio.run(run())
