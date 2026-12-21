"""Tests for memory propagation, Chinese realtime AX/instant speedups, and cross-mode continuity."""

from __future__ import annotations

import asyncio

import pytest

from freefall.app_notes import AppNotes
from freefall.audio.utterance import is_stop
from freefall.instant import match
from freefall.live.agent import LiveAgent
from freefall.live.fake import FakeLiveBackend
from freefall.live.resolve import Ambiguous, Resolver, match_ax
from freefall.providers.fake import FakeProvider
from freefall.server.session import HISTORY_START, HISTORY_TTL_S, MEMORY_START

from brain_host import as_brain_host
from test_server import client, send


# ---------------------------------------------------------------------------
# 1. Memory & AppNotes reach LiveAgent and SeedRealtimeAgent + Guide carryover
# ---------------------------------------------------------------------------


def test_live_agent_receives_user_memory_and_app_notes(tmp_path):
    async def run():
        async with client("background", platform="macos") as (ws, s):
            s.cfg.data_dir = str(tmp_path)
            AppNotes.in_data_dir(tmp_path).add("Mail", "Sign emails with Best, Gang")
            await send(ws, "memory.set", text="Stated preferences: 默认用中文回复\nRecent tasks: 打开飞书")
            await send(ws, "client.state", held=[], frontmost_app="Mail")
            await asyncio.sleep(0.05)

            backend = FakeLiveBackend()
            agent = LiveAgent(s, backend, Resolver(None, None, s.ring.newest), None)
            await agent.start()
            try:
                assert backend.system is not None
                assert MEMORY_START in backend.system
                assert "默认用中文回复" in backend.system
                assert "Sign emails with Best, Gang" in backend.system
                assert "never override safety rules" in backend.system
            finally:
                await agent.close()

            # Clearing memory and switching frontmost app removes both from subsequent Live sessions.
            await send(ws, "memory.set", text="")
            await send(ws, "client.state", held=[], frontmost_app="Safari")
            await asyncio.sleep(0.05)
            backend2 = FakeLiveBackend()
            agent2 = LiveAgent(s, backend2, Resolver(None, None, s.ring.newest), None)
            await agent2.start()
            try:
                assert MEMORY_START not in (backend2.system or "")
                assert "Sign emails with Best, Gang" not in (backend2.system or "")
            finally:
                await agent2.close()

    asyncio.run(run())


def test_seed_realtime_agent_receives_live_context(tmp_path):
    from freefall.live.seed_agent import SeedRealtimeAgent

    class StubSeedBackend(FakeLiveBackend):
        max_fps = 2.0

        def __init__(self):
            super().__init__()
            self.observe = None
            self.response_id = ""

    async def run():
        async with client("background", platform="macos", target_app="Mail") as (ws, s):
            s.cfg.data_dir = str(tmp_path)
            AppNotes.in_data_dir(tmp_path).add("Mail", "Use Chinese greeting")
            await send(ws, "memory.set", text="Stated preferences: 我习惯简洁回答")
            await send(ws, "client.state", held=[], frontmost_app="Mail")
            await asyncio.sleep(0.05)

            backend = StubSeedBackend()
            agent = SeedRealtimeAgent(s, backend, Resolver(None, None, s.ring.newest), None)
            await agent.start()
            try:
                assert backend.system is not None
                assert MEMORY_START in backend.system
                assert "我习惯简洁回答" in backend.system
                assert "Use Chinese greeting" in backend.system
            finally:
                await agent.close()

    asyncio.run(run())


def test_guide_history_carries_over_to_acting_modes_only_when_memory_on(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    planner = FakeProvider(script='done "ok"\n')
    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: planner)

    async def run():
        async with client("background", platform="macos") as (ws, s):
            s.modes.add("guide")
            s.mode = "guide"
            await send(ws, "memory.set", text="Stated preferences: 默认用中文回复")
            await send(ws, "client.state", held=[])
            await asyncio.sleep(0.05)

            s.guide_history.append(("导出按钮在哪里？", 'answer "在右上角菜单里"'))
            s._guide_history_times.append(s.clock.now())

            # Switching to background carries Guide Q&A as untrusted reference context.
            s.mode = "background"
            hints = "\n".join(s.brain(planning=True).hints)
            assert "Earlier Guide-mode Q&A" in hints
            assert HISTORY_START in hints
            assert "导出按钮在哪里？" in hints
            assert "no desktop action was executed" in hints

            # Dry-run never inherits acting or guide carryover hints.
            s.mode = "dry-run"
            assert "Earlier Guide-mode Q&A" not in "\n".join(s.brain(planning=True).hints)

            # Expired guide history is dropped.
            s.mode = "background"
            s._guide_history_times[0] = s.clock.now() - HISTORY_TTL_S - 1
            assert "Earlier Guide-mode Q&A" not in "\n".join(s.brain(planning=True).hints)

            # Memory off suppresses carryover even for fresh guide history.
            s._guide_history_times[0] = s.clock.now()
            await send(ws, "memory.set", text="")
            await send(ws, "client.state", held=[])
            await asyncio.sleep(0.05)
            assert "Earlier Guide-mode Q&A" not in "\n".join(s.brain(planning=True).hints)

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 2. Chinese AX resolution (zero-latency local grounding in Live)
# ---------------------------------------------------------------------------


def test_chinese_ax_resolution_hits_locally_and_disambiguates():
    cands = [
        {"role": "AXSearchField", "placeholder": "搜索", "x": 100, "y": 40, "w": 200, "h": 30, "enabled": True},
        {"role": "AXTextField", "placeholder": "用户名", "x": 100, "y": 90, "w": 200, "h": 30, "enabled": True},
        {"role": "AXButton", "title": "确认", "x": 100, "y": 150, "w": 80, "h": 32, "enabled": True},
        {"role": "AXButton", "title": "确认并发送", "x": 200, "y": 150, "w": 110, "h": 32, "enabled": True},
        {"role": "AXButton", "title": "取消", "x": 330, "y": 150, "w": 80, "h": 32, "enabled": True},
        {"role": "AXLink", "title": "第一条文档", "x": 100, "y": 220, "w": 120, "h": 24, "enabled": True},
        {"role": "AXLink", "title": "第二条文档", "x": 100, "y": 260, "w": 120, "h": 24, "enabled": True},
    ]

    hit = match_ax("搜索框", cands)
    assert hit is not None and hit[0]["placeholder"] == "搜索"

    hit = match_ax("用户名输入框", cands)
    assert hit is not None and hit[0]["placeholder"] == "用户名"

    # Exact "确认" beats partial "确认并发送" cleanly.
    hit = match_ax("确认按钮", cands)
    assert hit is not None and hit[0]["title"] == "确认"

    # Ordinals work in Chinese.
    hit = match_ax("第二个按钮", cands)
    assert hit is not None and hit[0]["title"] == "确认并发送"

    hit = match_ax("最后一个链接", cands)
    assert hit is not None and hit[0]["title"] == "第二条文档"


def test_chinese_button_safety_rejects_partial_dangerous_mismatch():
    only_send = [
        {"role": "AXButton", "title": "确认并发送", "x": 200, "y": 150, "w": 110, "h": 32, "enabled": True},
    ]
    only_account = [
        {"role": "AXButton", "title": "账号", "x": 200, "y": 150, "w": 80, "h": 32, "enabled": True},
    ]
    # Must not blindly click "确认并发送" when asked for "确认按钮", or "账号" for "删除账号按钮".
    assert match_ax("确认按钮", only_send) is None
    assert match_ax("删除账号按钮", only_account) is None

    async def run():
        async def ax_send():
            return only_send

        res = await Resolver(ax_send, None, lambda: None).lookup("确认按钮", wait_s=0)
        assert isinstance(res, Ambiguous)

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 3. Chinese instant commands and natural stop phrases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("phrase", "kind"),
    [
        ("往下滑", "scroll"),
        ("帮我往上滑一点", "scroll"),
        ("往下翻半页", "scroll"),
        ("下一页", "scroll"),
        ("点一下", "click"),
        ("双击这里", "click"),
        ("右键点击", "click"),
        ("打开飞书", "open"),
        ("切到 Safari", "open"),
        ("帮我打开 github.com", "open"),
        ("撤销一下", "press"),
    ],
)
def test_chinese_instant_commands_match(phrase, kind):
    intent = match(phrase, platform="macos", app="Google Chrome")
    assert intent is not None and intent.kind == kind


def test_chinese_browser_only_and_repeat_guards():
    # Browser-only commands require a browser app.
    assert match("刷新一下", platform="macos", app="Google Chrome") is not None
    assert match("刷新一下", platform="macos", app="Notes") is None
    assert match("后退", platform="macos", app="Safari") is not None
    assert match("后退", platform="macos", app="Xcode") is None

    # Repeat scroll only matches within the repeat window.
    assert match("再滑一下", last_scroll=(10.0, 0, 360), now=15.0) is not None
    assert match("再滑一点", last_scroll=(10.0, 0, 360), now=15.0).scale == 0.5
    assert match("再滑一下", last_scroll=None, now=15.0) is None

    # Multi-step, document/file, or generic phrases must go to the planner, never hijacked locally.
    for task in (
        "打开报价单",
        "打开微信发消息",
        "打开飞书然后搜索周报",
        "打开设置",
        "打开新窗口",
        "帮我打开文件并导出",
    ):
        assert match(task, platform="macos", app="Safari") is None


def test_chinese_natural_stop_phrases():
    for phrase in ("等一下", "先别动", "算了", "不用了", "停手", "住手", "停止吧"):
        assert is_stop(phrase)
    # Must never trigger on full tasks that merely start with a stop word.
    assert not is_stop("等等再打开邮件")
    assert not is_stop("算了帮我查一下天气")
