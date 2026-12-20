"""Regression tests for the 12 P0 audit hardening items (Python side)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from freefall.config import ARK_SEED, Config, is_ark_live_spec
from freefall.decide import local
from freefall.live import ark
from freefall.mcp import Bridge
from freefall.providers.fake import FakeProvider
from freefall.server.session import HEADER, Session

from test_server import frame


# --- #1: Chinese risky word coverage ---


@pytest.mark.parametrize(
    "text",
    [
        "立即结算",
        "去结账",
        "确认充值 500 元",
        "提现到银行卡",
        "向对方汇款",
        "确认扣款并续费",
        "请输入银行卡卡号和安全码",
        "清空聊天记录",
        "清除全部数据",
        "卸载应用",
        "注销账号",
        "格式化磁盘",
        "恢复出厂重置",
        "抹掉所有内容",
        "解散群聊",
        "回复这条消息",
        "转发给所有人",
        "群发通知",
        "发表评论",
        "请输入短信验证码",
        "粘贴私钥或助记词",
        "輸入驗證碼並確認結帳",
        "確定註銷帳號",
        "回覆並轉發",
    ],
)
def test_chinese_risky_actions_require_confirmation(text):
    assert local.risky(text) is True, text
    assert local.risk_level(text) == 4.0


@pytest.mark.parametrize(
    "text",
    [
        "打开设置",
        "搜索季度报表",
        "新建文件夹",
        "查看详情",
        "切换到深色模式",
        "向下滚动一页",
    ],
)
def test_ordinary_chinese_actions_stay_safe(text):
    assert local.risky(text) is False, text


# --- #3: MCP active port discovery and refusal to bypass app sharing scope ---


class _FakeReader:
    def __init__(self, line: bytes):
        self._line = line

    async def readline(self) -> bytes:
        return self._line


class _FakeWriter:
    def __init__(self):
        self.closed = False

    def write(self, _data: bytes) -> None:
        pass

    async def drain(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


def test_mcp_bridge_discovers_shifted_app_brain_port(monkeypatch):
    opened: list[int] = []

    async def fake_open_port(self, port: int):
        opened.append(port)
        if port == 8766:
            return _FakeReader(b'{"value": {"mode": "background"}, "session": "s1"}\n'), _FakeWriter(), None
        return None

    monkeypatch.delenv("FREEFALL_PORT", raising=False)
    monkeypatch.setattr("freefall.mcp.discover_active_control", lambda: (8766, True))
    monkeypatch.setattr(Bridge, "_open_port", fake_open_port)

    bridge = Bridge()
    result = asyncio.run(bridge.call("status"))
    assert opened == [8765, 8766]
    assert result == {"mode": "background"}


def test_mcp_bridge_refuses_silent_local_fallback_when_app_brain_active(monkeypatch):
    async def fake_open_port(self, port: int):
        if port == 8766:
            return _FakeReader(b'{"offline": true}\n'), _FakeWriter(), None
        return None

    monkeypatch.delenv("FREEFALL_PORT", raising=False)
    monkeypatch.setattr("freefall.mcp.discover_active_control", lambda: (8766, True))
    monkeypatch.setattr(Bridge, "_open_port", fake_open_port)

    bridge = Bridge()
    with pytest.raises(ValueError, match="refusing to fall back"):
        asyncio.run(bridge.call("observe"))
    assert bridge.local is None


# --- #7: Concurrent Session.stop() serialization ---


def test_concurrent_stop_keeps_stopping_flag_until_all_waiters_finish():
    release = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_job():
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
            raise

    async def run():
        s = Session(Config(provider="fake:demo", decider="fake"))
        s.job = asyncio.create_task(slow_job())
        await asyncio.sleep(0)
        t1 = asyncio.create_task(s.stop(notify=False))
        await asyncio.wait_for(cancelled.wait(), 1)
        assert s.stopping is True
        t2 = asyncio.create_task(s.stop(notify=False))
        await asyncio.sleep(0.02)
        # Second concurrent stop must not clear `stopping` while first stop still drains.
        assert s.stopping is True
        assert not t2.done()
        release.set()
        await asyncio.wait_for(asyncio.gather(t1, t2), 2)
        assert s.stopping is False
        await s.close()

    asyncio.run(run())


# --- #11: Doubao Ark endpoint (`ep-*`) support and voice interruption during own acting job ---


def test_is_ark_live_spec_accepts_seed_and_endpoints():
    assert is_ark_live_spec(ARK_SEED) is True
    assert is_ark_live_spec("ark:coze-2-3-turbo-261230") is True
    assert is_ark_live_spec("ark:doubao-seed-2-3-turbo-261230") is True
    assert is_ark_live_spec("ark:ep-20261220123456-abcde") is True
    assert is_ark_live_spec("ark:doubao-pro-32k") is False
    assert is_ark_live_spec("openai:gpt-6-luna") is False


def test_ark_live_accepts_matching_endpoint_id(monkeypatch):
    monkeypatch.setenv("ARK_API_KEY", "test-key")
    monkeypatch.delenv("FREEFALL_ARK_BASE_URL", raising=False)

    async def send(_raw):
        pass

    ep = "ark:ep-202612200001-seed22"
    cfg = Config(provider=ep, live_provider=ep, decider="fake", max_turns=1)
    s = Session(cfg, ws=SimpleNamespace(send=send))
    s.media(frame())

    async def run():
        await s.live_start(ep)
        assert isinstance(s.live, ark.ArkConversation)
        assert s.live.backend.name == ep
        await s.close()

    asyncio.run(run())


def test_ark_live_allows_voice_interruption_of_own_acting_job(monkeypatch):
    monkeypatch.setenv("ARK_API_KEY", "test-key")
    monkeypatch.delenv("FREEFALL_ARK_BASE_URL", raising=False)
    word = b"\x00\x20" * 960 * 6
    silence = bytes(960 * 2 * 20)
    sentence = word + silence

    async def send(_raw):
        pass

    cfg = Config(provider=ARK_SEED, live_provider=ARK_SEED, decider="fake", max_turns=1)
    s = Session(cfg, ws=SimpleNamespace(send=send))
    s.media(frame())
    in_acting = asyncio.Event()

    async def recognize(*_):
        return "帮我查一下"

    class HangingPlanner(FakeProvider):
        async def stream(self, *a, **kw):
            s.acting = True
            s.acting_owner = asyncio.current_task()
            in_acting.set()
            try:
                await asyncio.Future()
            finally:
                s.acting = False
                s.acting_owner = None
            yield "done\n"

    async def run():
        monkeypatch.setattr(ark, "recognize", recognize)
        monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: HangingPlanner())
        await s.live_start(ARK_SEED)
        s.media(HEADER.pack(2, 0.6, 1) + sentence)
        await asyncio.wait_for(in_acting.wait(), 2)
        assert s.acting is True and s.job is s.live.job
        # User speaks while Ark's own job is acting: must interrupt instead of silently discarding.
        s.media(HEADER.pack(2, 1.5, 2) + word)
        await asyncio.wait_for(s.live.ready, 2)
        assert s.live.job.done()
        assert s.acting is False
        await s.close()

    asyncio.run(run())
