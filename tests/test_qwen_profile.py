"""Qianwen AI menu-bar settings, cancellation and consent checks. No external calls."""

import asyncio
import json

import pytest

from freefall.cli import _config_from_args, app_selection, build_parser
from freefall.commands import parse_line
from freefall.config import Config
from freefall.decide.fake import FakeDecider
from freefall.safety.gate import SafetyGate
from freefall.server.session import Session


def test_app_keeps_all_qwen_roles_on_selected_platform(tmp_path, monkeypatch):
    import freefall.config as config

    monkeypatch.chdir(tmp_path)
    # Isolate from this machine's ~/.config/stardive/config.toml.
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / ".config" / "stardive" / "config.toml", config.CWD_CONFIG])
    monkeypatch.setenv("FREEFALL_EXIT_WITH_APP", "1")
    monkeypatch.setenv("FREEFALL_BAILIAN_PLATFORM", "qianwen")
    cfg = _config_from_args(build_parser().parse_args(["serve", "--provider", "bailian:qwen3-vl-plus"]))
    assert cfg.qwen_host() == "maas.qianwenaiapi.com"
    assert cfg.decider == "structured:bailian:qwen3-vl-plus" and cfg.grounder == cfg.provider
    assert cfg.stt == "bailian:qwen3-asr-flash"
    assert cfg.live_provider == "qwen:qwen3.8-omni-flash-realtime"
    assert cfg.confirmations and not cfg.pointer
    assert cfg.key_envs["bailian"] == cfg.key_envs["dashscope"] == ["DASHSCOPE_API_KEY"]


def test_app_key_check_reads_metadata_only():
    import subprocess

    calls = []

    def run(argv):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="Qwen (China)")

    assert app_selection(run) == ("Qwen (China)", True)
    assert calls[-1][-2:] == ["-a", "DASHSCOPE_API_KEY"]


@pytest.mark.parametrize(
    "label,expect", [("发送", "confirm"), ("Send", "confirm"), ("付款", "confirm"), ("搜索", "allow")]
)
def test_qwen_uses_control_name_even_when_model_returns_zero(label, expect):
    from test_elements import table, SEARCH

    d = FakeDecider()
    d.name = "structured:bailian:qwen3-vl-plus"
    cmd = parse_line("press #2", elements=table(dict(SEARCH, title=label)))
    assert asyncio.run(SafetyGate(d).check(cmd)).action == expect


def test_unavailable_qwen_checker_requests_confirmation():
    class Offline:
        name = "structured:bailian:qwen3-vl-plus"

        async def decide(self, *args, **kwargs):
            raise TimeoutError

    assert asyncio.run(SafetyGate(Offline()).check(parse_line("click 1 1"))).action == "confirm"


def test_no_qwen_key_reports_live_off_and_clears_audio(monkeypatch):
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)

    async def run():
        class WS:
            async def send(self, msg):
                self.response = json.loads(msg)

        ws = WS()
        s = Session(Config(provider="bailian:qwen3-vl-plus", bailian_platform="qianwen"), ws)
        s.audio.extend(b"sample")
        await s.receive(json.dumps({"type": "live.start", "data": {"provider": "qwen:qwen3.8-omni-flash-realtime"}}))
        assert ws.response["type"] == "live.state" and ws.response["data"]["on"] is False
        assert not s.audio and s.live is None
        await s.close()

    asyncio.run(run())


def test_repeated_click_on_new_ref_is_not_posted_twice():
    from unittest.mock import AsyncMock, Mock
    from freefall.live.agent import LiveAgent
    from freefall.live.base import LiveEvent
    from freefall.live.resolve import Found, Resolver

    async def run():
        s = Session(Config())
        s.live_act = AsyncMock(return_value=["click 30 40 (ok)"])
        agent = LiveAgent(s, Mock(guard_retries=True), Resolver(None, None, s.ring.newest), None)
        target = Found(30, 40, "Search", "ax", 1)
        agent._ref("Search", target)
        agent._ref("Search", target)
        assert (await agent.tool_act(["click @t1"]))["ok"]
        assert (await agent.tool_act(["click @t2"]))["not_repeated"]
        assert s.live_act.await_count == 1
        await agent._on_event(LiveEvent("activity", active=True))
        assert (await agent.tool_act(["click @t2"]))["ok"]
        assert s.live_act.await_count == 2
        await s.close()

    asyncio.run(run())


def test_qwen_profile_times_with_normal_and_custom_settings(monkeypatch):
    spec = build_parser().parse_args(["serve", "--provider", "bailian:qwen3-vl-plus"])
    default = _config_from_args(spec)
    assert default.risk_timeout_s == 8.0 and default.live_silence_ms == 700
    monkeypatch.setenv("FREEFALL_RISK_TIMEOUT_S", "10")
    monkeypatch.setenv("FREEFALL_LIVE_SILENCE_MS", "900")
    explicit = _config_from_args(spec)
    assert explicit.risk_timeout_s == 10 and explicit.live_silence_ms == 900
