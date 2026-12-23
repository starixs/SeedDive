"""Exercise doctor --ping with Raixis-only enforcement without network requests."""

import pytest

from freefall import cli, raixis_auth
from freefall.config import RAIXIS_SEED, Config
from freefall.providers import raixis as raixis_provider
from freefall.providers.base import ProviderError


@pytest.fixture
def doctor(official_build, monkeypatch, capsys):
    cfg = Config(provider=RAIXIS_SEED, decider="local")
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)
    monkeypatch.setattr(raixis_auth, "get_access_token", lambda *a, **k: "synthetic-token")
    monkeypatch.setattr(cli, "_config_from_args", lambda args: cfg)
    monkeypatch.setattr(cli, "_perm_checks", lambda: [])
    monkeypatch.setattr(cli, "_port_open", lambda *args: True)
    monkeypatch.setattr(cli, "app_selection", lambda: (None, None))
    for check in ("pointer_check", "voice_check"):
        monkeypatch.setattr(cli, check, lambda cfg: ("ok", None))

    from freefall.capture import displays

    monkeypatch.setattr(displays, "list_displays", lambda: [])
    monkeypatch.setattr(displays, "cursor_position", lambda: (0, 0))

    def run(*args, reply_text="ok", provider=RAIXIS_SEED, fail=False):
        cfg.provider = provider
        calls = []

        async def stream(url, **kwargs):
            calls.append(kwargs.get("payload", {}).get("model"))
            if fail:
                raise ProviderError("model unavailable")
            if reply_text is not None:
                yield {"type": "response.output_text.delta", "delta": reply_text}
                yield {"type": "response.output_text.done", "text": reply_text}
                yield {"type": "response.completed", "response": {"status": "completed"}}

        monkeypatch.setattr(raixis_provider, "sse_json", stream)
        assert cli.main(["doctor", *args]) == 0
        return calls, capsys.readouterr().out

    return run


@pytest.mark.parametrize("provider", [RAIXIS_SEED, "raixis:doubao-seed-custom"])
def test_ping_uses_configured_raixis_model(doctor, provider):
    calls, output = doctor("--ping", provider=provider)
    assert calls == [provider.split(":", 1)[1]]
    assert "All good" in output


@pytest.mark.parametrize("reply_text", [None, "", "  "])
def test_empty_reply_is_not_a_success(doctor, reply_text):
    _, output = doctor("--ping", reply_text=reply_text)
    assert f"  {RAIXIS_SEED}" in output and "FAIL" in output
    assert "To fix" in output and "All good" not in output


def test_explicit_pings_refuse_non_raixis_and_surface_failures(doctor):
    calls, output = doctor("--ping", "--ping-spec", "gemini:first", "--ping-spec", "raixis:second", fail=True)
    assert calls == ["second"]
    assert "raixis:*" in output
    assert "Raixis request failed" in output
    assert "To fix" in output and "All good" not in output


def test_plain_doctor_does_not_ping(doctor):
    assert doctor()[0] == []


def test_shared_key_does_not_turn_a_text_ping_into_a_live_session(monkeypatch):
    cfg = Config(provider="gemini-live:voice", key_envs={"gemini": ["TEST_GEMINI_KEY"]})
    monkeypatch.setenv("TEST_GEMINI_KEY", "fixture")
    assert cli._ping_specs(cfg) == [cli.DEFAULT_PING_MODELS["gemini"]]


def test_only_selected_adapter_replaces_its_default(monkeypatch):
    cfg = Config(provider="claude:chosen", key_envs={"anthropic": ["TEST_A"], "gemini": ["TEST_G"]})
    monkeypatch.setenv("TEST_A", "fixture")
    monkeypatch.setenv("TEST_G", "fixture")
    assert cli._ping_specs(cfg) == ["claude:chosen", cli.DEFAULT_PING_MODELS["gemini"]]
    monkeypatch.delenv("TEST_A")
    assert cli._ping_specs(cfg) == [cli.DEFAULT_PING_MODELS["gemini"]]
