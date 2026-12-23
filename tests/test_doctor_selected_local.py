"""doctor flags non-Raixis local provider overrides as unsupported on the Raixis-only CLI."""

import pytest

from freefall import cli, raixis_auth
from freefall.cli import doctor_fixes, main
from freefall.config import RAIXIS_SEED, Config

pytestmark = pytest.mark.usefixtures("official_build")

ALL_OK = [
    ("Screen Recording", "ok", ""),
    ("Input Monitoring", "ok", ""),
    ("Post events", "ok", ""),
    ("Accessibility", "ok", ""),
    ("Microphone", "ok", ""),
]
PORTS = {"ollama": 11434, "lmstudio": 1234, "vllm": 8000}


def _doctor(monkeypatch, capsys, tmp_path, provider: str, *, signed_in: bool = True) -> str:
    """Run `stardive doctor` end to end with OS checks stubbed."""
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: signed_in)
    monkeypatch.chdir(tmp_path)
    toml = tmp_path / "stardive.toml"
    toml.write_text(f'provider = "{provider}"\ndecider = "local"\n')
    monkeypatch.setattr(cli, "_perm_checks", lambda: ALL_OK)
    monkeypatch.setattr(cli, "app_selection", lambda: (None, None))
    monkeypatch.setattr(cli, "_port_open", lambda host, port: True)
    monkeypatch.setattr(cli, "pointer_check", lambda cfg: ("ok", None))
    monkeypatch.setattr(cli, "voice_check", lambda cfg: ("ok", None))
    assert main(["doctor", "--config", str(toml)]) == 0
    return capsys.readouterr().out


@pytest.mark.parametrize("vendor", sorted(PORTS))
def test_doctor_flags_local_provider_override_as_unsupported_on_raixis_only_cli(monkeypatch, capsys, tmp_path, vendor):
    out = _doctor(monkeypatch, capsys, tmp_path, f"{vendor}:fixture", signed_in=True)
    assert "All good" not in out
    assert "To fix (1):" in out
    assert f"Configured model {vendor}:fixture is no longer supported" in " ".join(out.split())


def test_doctor_all_good_when_signed_in_to_raixis(monkeypatch, capsys, tmp_path):
    out = _doctor(monkeypatch, capsys, tmp_path, RAIXIS_SEED, signed_in=True)
    assert "All good" in out


def test_doctor_flags_signed_out_raixis(monkeypatch, capsys, tmp_path):
    out = _doctor(monkeypatch, capsys, tmp_path, RAIXIS_SEED, signed_in=False)
    assert "All good" not in out
    assert "stardive login" in out


@pytest.mark.parametrize("provider", ["ollama:llama3", "lmstudio:qwen", "vllm:qwen"])
def test_doctor_fixes_guides_local_provider_overrides_to_raixis(provider):
    fixes = doctor_fixes(ALL_OK, set(), {"ollama", "vllm", "lmstudio"}, Config(provider=provider, decider="local"))
    assert len(fixes) == 1
    assert f"Configured model {provider} is no longer supported" in fixes[0]
    assert "stardive login" in fixes[0]


def test_local_servers_with_no_models_are_not_up():
    local = [
        ("ollama", "reachable at http://127.0.0.1:11434/v1 (0 models)"),
        ("lmstudio", "reachable at http://127.0.0.1:1234/v1 (2 models)"),
        ("vllm", "not running (http://127.0.0.1:8000/v1)"),
    ]
    assert cli._local_up(local) == {"lmstudio"}
