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
