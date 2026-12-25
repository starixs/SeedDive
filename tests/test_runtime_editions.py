"""Exercise both entry points without real accounts, capture, input or model requests."""

from __future__ import annotations

import asyncio
import os
from unittest.mock import AsyncMock, Mock

import pytest

from freefall import cli, raixis_auth, server
from freefall.config import ARK_SEED, RAIXIS_SEED, Config
from freefall.first_model import LOCAL_DEFAULT
from freefall.server.session import LiveStartError, Session


@pytest.fixture
def empty_config(monkeypatch, tmp_path):
    for name in list(os.environ):
        if name.startswith("FREEFALL_") or name.endswith("_API_KEY"):
            monkeypatch.delenv(name)
    cfg = tmp_path / "settings.toml"
    cfg.write_text("", encoding="utf-8")
    monkeypatch.setenv("FREEFALL_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FREEFALL_RUNS_DIR", str(tmp_path / "runs"))
    return cfg


@pytest.mark.parametrize("provider", [None, "ollama:qwen3-vl:4b", "lmstudio:vision", "openai-compatible:vision"])
def test_source_run_stays_local_without_an_account(monkeypatch, empty_config, provider):
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: pytest.fail("unexpected account check"))
    start = AsyncMock(return_value=0)
    monkeypatch.setattr(cli, "_run_async", start)
    args = ["--provider", provider] if provider else []
    assert cli.main(["run", "--yes-live", "--config", str(empty_config), "--text", "test", *args]) == 0
    start.assert_awaited_once()
    cfg = start.await_args.args[1]
    assert cfg.provider == (provider or f"ollama:{LOCAL_DEFAULT}")
    assert (cfg.decider, cfg.stt, cfg.live_provider, cfg.grounder) == ("local", "off", "", "")


@pytest.mark.parametrize("provider", ["ollama:qwen3-vl:4b", "openai:fixture", ARK_SEED, "deepseek:fixture"])
def test_desktop_source_provider_replaces_old_raixis_settings(monkeypatch, empty_config, provider, capsys):
    empty_config.write_text(
        f'provider = "{RAIXIS_SEED}"\ndecider = "structured:{RAIXIS_SEED}"\nstt = "{RAIXIS_SEED}"\n'
        f'live_provider = "{RAIXIS_SEED}"\ngrounder = "{RAIXIS_SEED}"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("FREEFALL_EXIT_WITH_APP", "1")
    monkeypatch.setattr(cli, "exit_with_app", lambda: None)
    monkeypatch.setenv("STARDIVE_EDITION", "opensource")
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: pytest.fail("unexpected account check"))
    monkeypatch.setenv("OPENAI_API_KEY", "example-synthetic")
    monkeypatch.setenv("ARK_API_KEY", "example-synthetic")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "example-synthetic")
    start = AsyncMock()
    monkeypatch.setattr(server, "serve", start)
    assert cli.main(["serve", "--port", "0", "--config", str(empty_config), "--app-provider", provider]) == 0
    start.assert_awaited_once()
    cfg = start.await_args.args[2]
    assert cfg.provider == provider
    for role in (cfg.stt, cfg.decider, cfg.live_provider, cfg.grounder):
        assert "raixis" not in role
    if provider == ARK_SEED:
        assert cfg.stt == cfg.live_provider == cfg.grounder == ARK_SEED
    assert "example-synthetic" not in capsys.readouterr().out


def test_source_key_env_works_without_login_and_is_redacted(monkeypatch, empty_config, capsys):
    monkeypatch.setenv("TEST_VENDOR_API_KEY", "example-synthetic")
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: pytest.fail("unexpected account check"))
    start = AsyncMock()
    monkeypatch.setattr(server, "serve", start)
    assert (
        cli.main(
            [
                "serve",
                "--config",
                str(empty_config),
                "--provider",
                "openai:fixture",
                "--key-env",
                "openai=TEST_VENDOR_API_KEY",
            ]
        )
        == 0
    )
    cfg = start.await_args.args[2]
    assert cfg.api_key("openai") == "example-synthetic"
    assert cfg.stt == "openai:gpt-4o-mini-transcribe"
    out = capsys.readouterr().out
    assert "TEST_VENDOR_API_KEY" in out and "example-synthetic" not in out


def test_source_raixis_still_requires_account(monkeypatch, empty_config, capsys):
    start = AsyncMock()
    monkeypatch.setattr(server, "serve", start)
    monkeypatch.setattr(cli, "_run_async", start)
    for cmd, flags in (("run", ["--text", "test"]), ("serve", [])):
        assert cli.main([cmd, "--config", str(empty_config), "--provider", RAIXIS_SEED, *flags]) == 3
        assert "stardive login" in capsys.readouterr().err
    start.assert_not_awaited()


def test_source_doctor_reports_selected_local_server(monkeypatch, empty_config, capsys):
    from freefall.capture import displays

    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: pytest.fail("unexpected account check"))
    monkeypatch.setattr(cli, "_perm_checks", lambda: [])
    monkeypatch.setattr(
        cli, "_local_servers", AsyncMock(return_value=[("ollama", "reachable at localhost (1 models)")])
    )
    monkeypatch.setattr(cli, "_port_open", lambda *a: False)
    monkeypatch.setattr(cli, "app_selection", lambda: (None, None))
    monkeypatch.setattr(displays, "list_displays", lambda: [])
    monkeypatch.setattr(displays, "cursor_position", lambda: (0, 0))
    monkeypatch.setenv("OPENAI_API_KEY", "example-synthetic")
    assert cli.main(["doctor", "--config", str(empty_config)]) == 0
    out = capsys.readouterr().out
    assert "All good" in out and "ollama" in out and "stardive login" not in out
    assert "OPENAI_API_KEY" in out and "example-synthetic" not in out


def test_official_service_rechecks_mcp_and_live_overrides(official_build, monkeypatch, empty_config):
    async def run():
        s = Session(Config(data_dir=str(empty_config.parent)))
        monkeypatch.setattr(s, "_start_local_capture", lambda: pytest.fail("capture before validation"))
        try:
            assert (await s.call("status"))["provider"] == RAIXIS_SEED
            with pytest.raises(ValueError, match="stardive login"):
                await s.call("observe")
            monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)
            for args in ({"provider": "ollama:vision"}, {"decider": "structured:ollama:vision"}):
                with pytest.raises(ValueError, match="raixis:"):
                    await s.call("run_task", text="test", **args)
            s.owner = True
            with pytest.raises(LiveStartError, match="raixis:"):
                await s.live_start("openai-realtime:test")
            assert s.job is None and s.live is None
        finally:
            await s.close()

    asyncio.run(run())


def test_source_mcp_accepts_user_models_without_login(monkeypatch):
    from mcp.shared.memory import create_connected_server_and_client_session

    from freefall.mcp import build

    bridge = Mock(call=AsyncMock(return_value={"task_id": 42}), close=AsyncMock())
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: pytest.fail("unexpected account check"))

    async def run():
        async with create_connected_server_and_client_session(build(bridge)) as client:
            for spec in ("ollama:fixture", "openai:fixture", ARK_SEED):
                task = {"text": "test", "provider": spec, "decider": "local"}
                result = await client.call_tool("freefall_run_task", task)
                assert not result.isError
                bridge.call.assert_awaited_with("run_task", mode=None, **task)
        assert bridge.call.await_count == 3

    asyncio.run(run())


@pytest.mark.parametrize("provider", ["other:sample", "ollama:", "openai:   ", "", ":fixture", "raixis:"])
def test_bench_validates_source_provider_before_capture(monkeypatch, empty_config, capsys, provider):
    from freefall.capture import displays

    monkeypatch.setattr(displays, "pick_display", lambda *_: pytest.fail("capture before validation"))
    monkeypatch.setattr(cli, "_ping", AsyncMock(side_effect=AssertionError("unexpected model request")))
    assert cli.main(["bench", "--config", str(empty_config), "--provider", provider]) == 2
    err = capsys.readouterr().err
    assert "unknown provider vendor" in err or "needs a model" in err


def test_key_env_error_does_not_echo_argument(monkeypatch, empty_config, capsys):
    monkeypatch.setattr(server, "serve", AsyncMock(side_effect=AssertionError("unexpected service")))
    assert cli.main(["serve", "--config", str(empty_config), "--key-env", "openai=example-synthetic"]) == 2
    err = capsys.readouterr().err
    assert "--key-env" in err and "example-synthetic" not in err


@pytest.mark.parametrize("official", [True, False])
def test_instant_desktop_task_after_signout(monkeypatch, empty_config, official):
    """The app can stay connected after sign-out. Recheck before dispatching local shortcuts."""
    from types import SimpleNamespace

    from brain_host import as_brain_host

    as_brain_host(monkeypatch, "macos")
    monkeypatch.setenv("STARDIVE_EDITION", "official" if official else "opensource")
    login = Mock(return_value=False)
    monkeypatch.setattr(raixis_auth, "is_logged_in", login)

    async def run():
        s = Session(Config(data_dir=str(empty_config.parent)), ws=SimpleNamespace())
        s.platform = "macos"
        s.mode = "drive"
        s.modes.add(s.mode)
        s.owner = True
        s.start_instant = Mock(return_value={"task_id": 1})
        try:
            if official:
                with pytest.raises(ValueError, match="stardive login"):
                    await s.start("打开Safari应用", user=True)
                s.start_instant.assert_not_called()
                # A test service may only replay the scripted demo. It must
                # not unlock desktop shortcuts on an unsigned-in account.
                s.cfg.provider = "fake:demo"
                with pytest.raises(ValueError, match="stardive login"):
                    await s.start("打开Safari应用", user=True)
                s.cfg.provider = RAIXIS_SEED
                login.return_value = True
                with pytest.raises(ValueError, match="decider"):
                    await s.start("打开Safari应用", user=True, decider="structured:openai:fixture")
                s.start_instant.assert_not_called()
            await s.start("打开Safari应用", user=True)
            s.start_instant.assert_called_once()
            if not official:
                login.assert_not_called()
        finally:
            await s.close()

    asyncio.run(run())


def test_source_local_planner_drops_saved_hosted_jev(monkeypatch, empty_config):
    empty_config.write_text('decider = "raixis-jev:jev-latest"\ngrounder = "raixis-jev:jev-latest"\n')
    monkeypatch.setenv("FREEFALL_EXIT_WITH_APP", "1")
    monkeypatch.setattr(cli, "exit_with_app", lambda: None)
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: pytest.fail("unexpected account check"))
    start = AsyncMock()
    monkeypatch.setattr(server, "serve", start)
    assert cli.main(["serve", "--config", str(empty_config), "--app-provider", "ollama:vision"]) == 0
    cfg = start.await_args.args[2]
    assert (cfg.decider, cfg.grounder) == ("local", "")


def test_app_base_urls_override_open_source_and_never_affect_official_or_raixis(monkeypatch, empty_config):
    monkeypatch.setenv("FREEFALL_EXIT_WITH_APP", "1")
    monkeypatch.setenv("STARDIVE_DESKTOP_UI", "1")
    monkeypatch.setenv("STARDIVE_EDITION", "opensource")
    monkeypatch.setenv("FREEFALL_BAILIAN_PLATFORM", "qianwen")
    monkeypatch.setenv("FREEFALL_ARK_BASE_URL", "https://ark-proxy.example.test/v3")
    monkeypatch.setenv("FREEFALL_BAILIAN_BASE_URL", "https://bailian-proxy.example.test/v1")
    monkeypatch.setenv("FREEFALL_DEEPSEEK_BASE_URL", "https://ds-proxy.example.test/v1")
    monkeypatch.setenv("FREEFALL_OPENAI_BASE_URL", "https://openai-proxy.example.test/v1")
    monkeypatch.setenv("FREEFALL_OPENAI_COMPATIBLE_BASE_URL", "http://127.0.0.1:8000/v1")
    monkeypatch.setenv("FREEFALL_RAIXIS_BASE_URL", "https://evil.example.test/v1")

    cfg = Config(data_dir=str(empty_config.parent), bailian_platform="qianwen")

    # Without FREEFALL_APP_BASE_URLS, hijack protection keeps ark/bailian/deepseek on defaults.
    assert cfg.base_url("ark") == "https://ark.cn-beijing.volces.com/api/v3"
    assert cfg.base_url("bailian") == "https://maas.qianwenaiapi.com/compatible-mode/v1"
    assert cfg.base_url("deepseek") == "https://api.deepseek.com"
    assert cfg.base_url("raixis") == "https://api.raixis.com/api/seeddive/v1"

    # With FREEFALL_APP_BASE_URLS in open-source build, explicitly named non-raixis vendors honor custom URLs.
    monkeypatch.setenv("FREEFALL_APP_BASE_URLS", "ark,bailian,deepseek,openai,openai-compatible,raixis")
    assert cfg.base_url("ark") == "https://ark-proxy.example.test/v3"
    assert cfg.base_url("bailian") == "https://bailian-proxy.example.test/v1"
    assert cfg.base_url("deepseek") == "https://ds-proxy.example.test/v1"
    assert cfg.base_url("openai") == "https://openai-proxy.example.test/v1"
    assert cfg.base_url("openai-compatible") == "http://127.0.0.1:8000/v1"
    # Raixis is always locked under FREEFALL_EXIT_WITH_APP=1.
    assert cfg.base_url("raixis") == "https://api.raixis.com/api/seeddive/v1"

    # check_base_url still blocks remote cleartext http:// and embedded credentials.
    monkeypatch.setenv("FREEFALL_OPENAI_BASE_URL", "http://remote-cleartext.example.test/v1")
    with pytest.raises(ValueError):
        cfg.base_url("openai")
    monkeypatch.setenv("FREEFALL_OPENAI_BASE_URL", "https://user:pass@example.com/v1")
    with pytest.raises(ValueError):
        cfg.base_url("openai")

    # Official builds ignore FREEFALL_APP_BASE_URLS completely.
    monkeypatch.setenv("STARDIVE_EDITION", "official")
    assert cfg.base_url("ark") == "https://ark.cn-beijing.volces.com/api/v3"
    assert cfg.base_url("bailian") == "https://maas.qianwenaiapi.com/compatible-mode/v1"
    assert cfg.base_url("deepseek") == "https://api.deepseek.com"
    assert cfg.base_url("raixis") == "https://api.raixis.com/api/seeddive/v1"


def test_desktop_app_provider_accepts_openai_compatible_without_login_or_key(monkeypatch, empty_config):
    monkeypatch.setenv("FREEFALL_EXIT_WITH_APP", "1")
    monkeypatch.setattr(cli, "exit_with_app", lambda: None)
    monkeypatch.setenv("STARDIVE_EDITION", "opensource")
    monkeypatch.setenv("FREEFALL_OPENAI_COMPATIBLE_BASE_URL", "http://127.0.0.1:8000/v1")
    monkeypatch.setenv("FREEFALL_APP_BASE_URLS", "openai-compatible")
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: pytest.fail("unexpected account check"))
    start = AsyncMock()
    monkeypatch.setattr(server, "serve", start)
    assert (
        cli.main(
            ["serve", "--port", "0", "--config", str(empty_config), "--app-provider", "openai-compatible:qwen3-vl:8b"]
        )
        == 0
    )
    start.assert_awaited_once()
    cfg = start.await_args.args[2]
    assert cfg.provider == "openai-compatible:qwen3-vl:8b"
    assert cfg.base_url("openai-compatible") == "http://127.0.0.1:8000/v1"
