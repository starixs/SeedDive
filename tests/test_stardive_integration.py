"""Offline checks at the boundaries between StarDive, the desktop client and MCP."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from mcp.shared.memory import create_connected_server_and_client_session

from freefall import mcp
from freefall.cli import _config_from_args, build_parser, serve_notes
from freefall.config import ARK_SEED, Config
from freefall.server.session import Session
from freefall.update import Feed


def test_desktop_seed_roles_and_destinations(tmp_path, monkeypatch):
    config = tmp_path / "config.toml"
    config.write_text(
        'provider = "ark:ep-old"\ndecider = "gemini:other"\nallowed_providers = ["*"]\n'
        'live_provider = "gemini-live:other"\nconfirmations = false\n'
        '[base_urls]\nark = "https://other.invalid/api"\n'
    )
    monkeypatch.setenv("FREEFALL_EXIT_WITH_APP", "1")
    monkeypatch.setenv("ARK_API_KEY", "synthetic")
    monkeypatch.setenv("OPENAI_API_KEY", "unused")
    monkeypatch.setenv("FREEFALL_ARK_BASE_URL", "https://other.invalid/env")
    args = ["serve", "--app-provider", ARK_SEED, "--config", str(config)]
    cfg = _config_from_args(build_parser().parse_args(args))
    serve_notes(cfg)
    assert cfg.provider == cfg.grounder == cfg.stt == cfg.live_provider == ARK_SEED
    assert cfg.decider == f"structured:{ARK_SEED}"
    assert cfg.base_url("ark") == "https://ark.cn-beijing.volces.com/api/v3"
    assert cfg.allowed_providers == [] and cfg.confirmations
    local = _config_from_args(build_parser().parse_args(args + ["--stt", "sensevoice:small"]))
    assert local.stt == "sensevoice:small"


def test_manual_seed_keeps_explicit_choices_and_supports_endpoint_audio(tmp_path, monkeypatch):
    monkeypatch.delenv("FREEFALL_EXIT_WITH_APP", raising=False)
    config = tmp_path / "config.toml"
    config.write_text('decider = "local"\n')
    args = ["serve", "--provider", "ark:ep-custom", "--config", str(config)]
    cfg = _config_from_args(build_parser().parse_args(args))
    assert cfg.stt == "ark:ep-custom" and cfg.decider == "local"
    other_args = ["serve", "--provider", "ark:doubao-pro-32k", "--config", str(config)]
    other_cfg = _config_from_args(build_parser().parse_args(other_args))
    assert other_cfg.stt == "off" and other_cfg.decider == "local"
    cfg = _config_from_args(build_parser().parse_args(args + ["--stt", "whisper-local"]))
    assert cfg.stt == "whisper-local"


def test_update_channel_and_installers_belong_to_stardive():
    assert Feed().repo == "starixs/StarDive"
    root = Path(__file__).resolve().parents[1]
    assert "REPO='starixs/StarDive'" in (root / "docs/install.sh").read_text(encoding="utf-8")
    assert (root / "LICENSES/Freefall-MIT.txt").read_text().startswith("MIT License")


def test_idle_close_prevents_capture_retry_and_late_frames():
    async def run():
        session = Session(Config(provider="fake:demo", decider="local"))
        session.capture = Mock()
        session._local_capture_lost()
        retry = session._local_retry
        assert retry is not None and session.frames_held
        session._on_capture_idle()
        assert retry.cancelled() and session._local_retry is None
        assert session.frames_held
        await session.close()

    asyncio.run(run())


def test_mcp_wait_pins_the_concrete_remote_session(monkeypatch):
    async def run():
        monkeypatch.setattr(mcp, "WAIT_POLL_S", 0)
        bridge = mcp.Bridge()
        running = {"task_id": 4, "state": "active", "outcome": None}
        done = {"task_id": 4, "state": "done", "outcome": "completed"}
        bridge.call_from = AsyncMock(
            side_effect=[(("app", "a"), running), (("app", "a"), running), (("app", "b"), done)]
        )
        async with create_connected_server_and_client_session(mcp.build(bridge)) as client:
            result = await client.call_tool("freefall_wait_task", {"id": 4})
            assert result.isError and "unknown task" in result.content[0].text
            assert bridge.call_from.await_count == 3

    asyncio.run(run())
