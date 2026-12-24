"""Every spec name maps to the vendor whose key it reads.

A spec name with no alias in cli._key_vendor looks up a key under its own name
(say "openai-responses"), finds none, and the app refuses it with "No key"
even when the key it actually reads (OPENAI_API_KEY) is set.
"""

import asyncio

import pytest
from test_firstrun import ALL_OK, _clear_keys, _session

from freefall import raixis_auth
from freefall.cli import _key_vendor, _vendor_has_key, doctor_fixes, serve_notes
from freefall.config import DEFAULT_KEY_ENVS, RAIXIS_REALTIME, SEED_REALTIME, Config
from freefall.decide import DECIDERS
from freefall.live import LIVE_VENDORS
from freefall.providers import VENDORS
from freefall.server.dispatch import MissingKey

# STT vendors make_stt accepts (audio/stt.py). groq has no default key env:
# its endpoint and key both come from config (base_urls, key_envs).
STT_VENDORS = {"openai", "groq", "openai-compatible", "deepseek", "gemini", "whisper-local", "fake"}
CONFIGURED_ONLY = {"groq"}


@pytest.mark.parametrize("vendor", sorted(set(VENDORS) | set(DECIDERS) | set(LIVE_VENDORS) | STT_VENDORS))
def test_every_spec_name_reads_a_known_key(vendor):
    # structured:<provider spec> reads the key of the provider it wraps.
    model = "openai-responses:gpt-5.4-mini" if vendor == "structured" else "some-model"
    key = _key_vendor(f"{vendor}:{model}")
    assert key is None or key in DEFAULT_KEY_ENVS or vendor in CONFIGURED_ONLY, (vendor, key)


def test_qwen_direct_checks_the_same_dashscope_key_as_the_live_agent(monkeypatch):
    spec = "qwen-direct:qwen3.8-omni-flash-realtime"
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("QWEN_API_KEY", raising=False)
    cfg = Config()
    assert not _vendor_has_key(cfg, spec)
    monkeypatch.setenv("DASHSCOPE_API_KEY", "test-only")
    assert _vendor_has_key(cfg, spec)
    assert _key_vendor(spec) == "dashscope"


@pytest.mark.parametrize("signed_in", [False, True])
def test_raixis_realtime_uses_account_login_even_when_a_direct_seed_key_exists(monkeypatch, signed_in):
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: signed_in)
    monkeypatch.setenv("SEED_REALTIME_API_KEY", "fixture")
    assert _key_vendor(RAIXIS_REALTIME) is None
    assert _vendor_has_key(Config(), RAIXIS_REALTIME) is signed_in
    assert _key_vendor(SEED_REALTIME) == "seed-realtime"


def test_openai_responses_reads_the_openai_key(monkeypatch):
    _clear_keys(monkeypatch)
    spec = "openai-responses:gpt-5.4-mini"
    assert _key_vendor(spec) == "openai"
    assert not _vendor_has_key(Config(), spec)
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    assert _vendor_has_key(Config(), spec)
    notes = serve_notes(Config(provider=spec, decider="local", stt="whisper-local"))
    assert f"model {spec} uses OPENAI_API_KEY, from this environment" in notes


def test_app_runs_openai_responses_when_openai_key_is_set(monkeypatch):
    _clear_keys(monkeypatch)
    spec = "openai-responses:gpt-5.4-mini"

    async def run():
        async with _session(Config(provider=spec, decider="local"), "dry-run") as (_, s):
            with pytest.raises(MissingKey) as exc:
                s.require_key(spec)
            assert exc.value.env == "OPENAI_API_KEY"
            monkeypatch.setenv("OPENAI_API_KEY", "x")
            s.require_key(spec)  # the key it reads is set: must not raise

    asyncio.run(run())


def test_doctor_compares_the_key_vendor_with_the_app_provider(official_build, monkeypatch):
    """Non-Raixis overrides are flagged as unsupported on the Raixis-only CLI."""
    _clear_keys(monkeypatch)
    cfg = Config(provider="claude:claude-haiku-5-5", decider="local")
    fixes = doctor_fixes(ALL_OK, set(), {"ollama"}, cfg, app=("Anthropic", False))
    assert any("no longer supported" in f for f in fixes)
    assert any("StarDive.app needs a Raixis login" in f for f in fixes)
