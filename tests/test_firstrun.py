"""First-run helpers: doctor fixes in plain words, serve fallbacks, the no-key demo."""

import asyncio
import json
from contextlib import asynccontextmanager
from io import BytesIO

from PIL import Image

import pytest

from ws_test_server import APP_OWNER_TOKEN, owner_fields, socket_dir, ws_connection

from freefall.cli import (
    app_selection,
    build_parser,
    doctor_fixes,
    doctor_notes,
    exit_with_app,
    main,
    selected_key_report,
    serve_notes,
)
from freefall.commands import Command, parse_all, parse_line
from freefall.config import Config
from freefall.providers import get_provider
from freefall.providers.fake import DEMO_SCRIPT
from freefall.server import Hub
from freefall.server.dispatch import DryRunOnly, WireSink
from freefall.server.session import HEADER, Session

FAKE_OR_KEY = "sk-or-v1-" + "x" * 24  # synthetic, built at runtime
ALL_OK = [
    ("Screen Recording", "ok", ""),
    ("Input Monitoring", "ok", ""),
    ("Post events", "ok", ""),
    ("Accessibility", "ok", ""),
    ("Microphone", "ok", ""),
]


def _clear_keys(monkeypatch):
    for name in (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "CLAUDE_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENROUTER_API_KEY",
        "ARK_API_KEY",
        "DEEPSEEK_API_KEY",
        "TYPESAFE_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)


def test_doctor_all_good(official_build, monkeypatch):
    from freefall import raixis_auth

    _clear_keys(monkeypatch)
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)
    assert doctor_fixes(ALL_OK, set(), {"raixis"}, Config()) == []
    assert doctor_notes(Config()) == []


def test_doctor_explains_missing_permissions_and_keys(official_build, monkeypatch):
    from freefall import raixis_auth

    _clear_keys(monkeypatch)
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: False)
    perms = [("Screen Recording", "MISSING", ""), ("Accessibility", "ok", ""), ("Microphone", "DENIED", "")]
    fixes = doctor_fixes(perms, set(), set(), Config(), host_app="Terminal")
    text = "\n".join(fixes)
    assert len(fixes) == 3
    assert "Screen Recording is off" in text and "turn on Terminal" in text
    assert "Privacy_ScreenCapture" in text
    assert "Microphone is blocked for Terminal" in text
    assert "Not signed in to Raixis" in text and "stardive login" in text
    assert not any("MISSING" in f for f in fixes)
    assert "offline 'local' checker" in doctor_notes(Config())[0]
    assert "stardive login" in doctor_notes(Config())[0]
    # A Gemini Decision checker names the key it reads.
    note = doctor_notes(Config(decider="gemini-decision"))[0]
    assert "gemini-decision has no key" in note and "set GEMINI_API_KEY" in note and "OPENAI" not in note


def test_doctor_flags_non_raixis_provider_even_when_third_party_keys_exist(official_build, monkeypatch):
    _clear_keys(monkeypatch)
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    fixes = doctor_fixes(ALL_OK, {"gemini"}, set(), Config(provider="anthropic:claude-haiku-5-5"))
    assert any("no longer supported" in f and "stardive login" in f for f in fixes)


def test_doctor_flags_local_server_override_in_raixis_only_mode(official_build, monkeypatch):
    _clear_keys(monkeypatch)
    fixes = doctor_fixes(ALL_OK, set(), {"ollama"}, Config(provider="ollama:llama3", decider="local"))
    assert len(fixes) == 1 and "no longer supported" in fixes[0]


@pytest.mark.parametrize("local_voice", [False, True])
def test_serve_skips_inapplicable_fallback_login_checks(official_build, monkeypatch, local_voice):
    from unittest.mock import Mock

    from freefall import raixis_auth

    signed_in = Mock(return_value=True)
    monkeypatch.setattr(raixis_auth, "is_logged_in", signed_in)
    cfg = Config(stt="sensevoice:small", named=frozenset({"stt"})) if local_voice else Config()
    before = cfg.decider, cfg.stt, cfg.provider
    assert serve_notes(cfg) == [f"model {cfg.provider} uses saved Raixis session"]
    assert (cfg.decider, cfg.stt, cfg.provider) == before
    # Each hosted role still checks readiness. No lookup just to fall back to itself.
    assert signed_in.call_count == (2 if local_voice else 3)


def test_serve_checks_each_hosted_role_again_if_login_changes(official_build, monkeypatch):
    from freefall import raixis_auth

    states = iter([True, False, True])  # checker, speech, planner
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: next(states))
    cfg = Config()
    checker = cfg.decider
    notes = serve_notes(cfg)
    assert cfg.decider == checker and cfg.stt == "off"
    assert any("push to talk is off" in note for note in notes)
    assert f"model {cfg.provider} uses saved Raixis session" in notes


def test_serve_falls_back_to_local_decider(official_build, monkeypatch):
    _clear_keys(monkeypatch)
    cfg = Config(provider="fake:demo", decider="openai:gpt-6-luna")
    notes = serve_notes(cfg)
    assert cfg.decider == "local" and "offline" in notes[0]
    # public #1250: the speech-to-text without its key is off too, said once.
    assert cfg.stt == "off" and len(notes) == 2 and "push to talk is off" in notes[1]
    cfg = Config(provider="openrouter:google/gemini-3.1-flash-lite", decider="local")
    assert any("OPENROUTER_API_KEY" in n for n in serve_notes(cfg))


@pytest.mark.parametrize("env", ["OPENAI_API_KEY", "TEST_OPENAI_KEY", None])
def test_openai_responses_key(monkeypatch, env):
    _clear_keys(monkeypatch)
    provider = "openai-responses:test"
    cfg = Config(provider=provider, decider=f"structured:{provider}")
    if env == "TEST_OPENAI_KEY":
        cfg.set_key_env("openai", env)
    if env:
        monkeypatch.setenv(env, "synthetic-key")

    report = "\n".join(selected_key_report(cfg, None, None))
    notes = "\n".join(serve_notes(cfg))
    assert "synthetic-key" not in report + notes
    if env:
        assert cfg.decider == f"structured:{provider}"
        assert f"${env}" in report and f"uses {env}" in notes
    else:
        assert cfg.decider == "local"
        assert "NOT set" in report and "needs OPENAI_API_KEY" in notes


def test_serve_dictates_with_deepseek_only_when_it_is_the_planner(official_build, monkeypatch):
    from freefall import raixis_auth

    _clear_keys(monkeypatch)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "x")
    cfg = Config(provider="deepseek:deepseek-flash", decider="local")
    assert any("deepseek:asr" in n for n in serve_notes(cfg)) and cfg.stt == "deepseek:asr"
    other = Config(provider="fake:demo", decider="local")  # voice never goes to a vendor the app did not name
    serve_notes(other)
    assert other.stt == "off"  # not signed in to Raixis: off, not DeepSeek (public #1250)
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)
    cfg = Config(provider="deepseek:deepseek-flash", decider="local")
    serve_notes(cfg)
    assert cfg.stt == Config().stt


def test_serve_says_where_the_key_came_from(monkeypatch):
    _clear_keys(monkeypatch)
    monkeypatch.setenv("OPENROUTER_API_KEY", FAKE_OR_KEY)
    monkeypatch.setenv("FREEFALL_APP_KEYS", "OPENROUTER_API_KEY")
    notes = serve_notes(Config(provider="openrouter:x/y", decider="local", stt="openai:gpt-4o-mini-transcribe"))
    assert notes[-1] == "model openrouter:x/y uses OPENROUTER_API_KEY, from StarDive.app (Keychain)"
    assert len(notes) == 2 and "push to talk is off" in notes[0]  # no OpenAI key for speech (public #1250)
    assert not any("sk-or" in n for n in notes)
    monkeypatch.delenv("FREEFALL_APP_KEYS")
    assert serve_notes(Config(provider="openrouter:x/y", decider="local"))[-1].endswith("from this environment")


def test_serve_without_key_says_who_should_supply_it(monkeypatch):
    _clear_keys(monkeypatch)
    monkeypatch.setenv("FREEFALL_APP_KEYS", "")  # started by the app, nothing saved
    assert "not saved in StarDive.app" in serve_notes(Config(provider="openrouter:x/y", decider="local"))[-1]
    monkeypatch.delenv("FREEFALL_APP_KEYS")  # started by hand
    monkeypatch.setattr("sys.platform", "darwin")
    note = serve_notes(Config(provider="openrouter:x/y", decider="local"))[-1]
    assert "export OPENROUTER_API_KEY=" in note and "reach only the brain the app starts" in note


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_missing_key_advice_matches_preview_platform(monkeypatch, platform):
    _clear_keys(monkeypatch)
    monkeypatch.delenv("FREEFALL_APP_KEYS", raising=False)
    monkeypatch.setattr("sys.platform", platform)
    note = serve_notes(Config(provider="openrouter:x/y", decider="local"))[-1]
    assert "needs OPENROUTER_API_KEY" in note and "StarDive.app" not in note
    if platform == "win32":
        assert "user environment variables" in note and "export " not in note
        assert "restart" in note
    else:
        assert "export OPENROUTER_API_KEY=" in note


class _Run:
    def __init__(self, provider, has_key):
        self.provider, self.has_key, self.calls = provider, has_key, []

    def __call__(self, argv):
        from types import SimpleNamespace

        self.calls.append(argv)
        if argv[0].endswith("defaults"):
            return SimpleNamespace(returncode=0 if self.provider else 1, stdout=(self.provider or "") + "\n")
        return SimpleNamespace(returncode=0 if self.has_key else 44, stdout="")


def test_doctor_names_the_selected_model_and_its_key(monkeypatch):
    _clear_keys(monkeypatch)
    monkeypatch.setenv("FREEFALL_KEYCHAIN_SERVICE", "com.starixs.StarDive.test")
    run = _Run("OpenRouter", True)
    app = app_selection(run)
    assert app == ("OpenRouter", True)
    keychain_call = run.calls[1]
    assert keychain_call[:2] == ["/usr/bin/security", "find-generic-password"]
    assert "-w" not in keychain_call and "-g" not in keychain_call  # never reads the secret
    assert keychain_call[keychain_call.index("-s") + 1] == "com.starixs.StarDive.test"
    lines = selected_key_report(Config(provider="openrouter:x/y"), *app)
    assert lines[0] == (
        "Selected model: openrouter:x/y. FAIL: its key OPENROUTER_API_KEY is NOT set in this terminal, "
        "so every request to a brain started here fails."
    )
    assert "saved in the Keychain" in lines[1] and "only to the brain the app starts" in lines[1]

    monkeypatch.setenv("OPENROUTER_API_KEY", FAKE_OR_KEY)
    lines = selected_key_report(Config(provider="openrouter:x/y"), *app_selection(_Run("OpenRouter", False)))
    assert "available here (from $OPENROUTER_API_KEY)" in lines[0]
    assert "no OPENROUTER_API_KEY is saved in the app" in lines[1]
    assert not any("sk-or" in line for line in lines)

    assert selected_key_report(Config(provider="fake:demo"), *app_selection(_Run("Demo", True))) == [
        "Selected model: fake:demo (needs no key)",
        "StarDive.app uses Demo, which needs no key.",
    ]
    assert app_selection(_Run(None, True)) == (None, None)  # app never opened


def test_brain_exits_when_the_app_closes_its_stdin(monkeypatch):
    import os
    import signal
    import threading

    fired = threading.Event()
    monkeypatch.setattr(os, "kill", lambda pid, sig: fired.set() if sig == signal.SIGTERM else None)
    monkeypatch.setattr("freefall.cli.hard_stop_after", lambda seconds: None)  # it would end pytest
    r, w = os.pipe()
    with os.fdopen(r, "rb") as reader:
        try:
            exit_with_app(reader)
            assert not fired.wait(0.2)  # the app is still there
        finally:
            os.close(w)  # the app went away
        assert fired.wait(2)


def test_serve_parser_accepts_provider_flags():
    args = build_parser().parse_args(["serve", "--port", "9999", "--provider", "fake:demo", "--decider", "local"])
    assert args.port == 9999 and args.provider == "fake:demo"


def test_serve_treats_off_and_none_pointer_as_disabled(monkeypatch, capsys):
    async def fake_serve(host, port, cfg, *, on_ready):
        on_ready(host, port)

    monkeypatch.setattr("freefall.server.serve", fake_serve)
    for value in ("off", "none"):
        args = build_parser().parse_args(
            ["serve", "--self-test", "--provider", "fake:demo", "--decider", "local", "--pointer", value]
        )
        assert args.func(args) in (None, 0)
    captured = capsys.readouterr()
    assert "unknown pointer" not in captured.err and captured.out.count("brain listening on") == 2


def test_demo_script_is_valid_and_harmless():
    parsed = parse_all(DEMO_SCRIPT, width=1280, height=800)
    assert all(isinstance(p, Command) for p in parsed), parsed
    assert [p.verb for p in parsed] == ["say", "move", "click", "type", "done"]
    assert get_provider("fake:demo", Config()).scripts == [DEMO_SCRIPT]


def _frame(seq=1):
    buf = BytesIO()
    Image.new("RGB", (1280, 800), "white").save(buf, "JPEG")
    return HEADER.pack(1, 0.5, seq) + buf.getvalue()


async def _send(ws, kind, **data):
    await ws.send(json.dumps(dict(type=kind, data=data)))


def test_demo_runs_end_to_end_in_dry_run():
    """What the app's "Try a dry run" button does, with no key and no network."""

    async def run():
        hub = Hub(Config(provider="fake:demo", decider="local"))
        with socket_dir() as tmp:
            async with ws_connection(hub.websocket, tmp + "/ws") as ws:
                await _send(ws, "session.create", mode="dry-run", modes=["dry-run"])
                await ws.send(_frame())
                await _send(ws, "input.text.append", text="show me a dry run")
                lines, said = [], []
                async with asyncio.timeout(10):
                    while True:
                        ev = json.loads(await ws.recv())
                        d = ev["data"]
                        if ev["type"] == "computer.commands":
                            for c in d["cmds"]:
                                lines.append(c["line"])
                                await _send(
                                    ws, "computer.command.results", results=[dict(cmd_id=c["cmd_id"], at=1, ok=True)]
                                )
                        elif ev["type"] == "say":
                            said.append(d["text"])
                        elif ev["type"] == "error":
                            raise AssertionError(d)
                        elif ev["type"] == "task.updated" and d["state"] in ("done", "stopped"):
                            assert d["state"] == "done", d
                            break
                return lines, said

    lines, said = asyncio.run(run())
    assert any(line.startswith("click") for line in lines)
    assert any(line.startswith("type") for line in lines)


@asynccontextmanager
async def _session(cfg, mode):
    hub = Hub(cfg, owner_token=APP_OWNER_TOKEN)  # the app that started the brain
    with socket_dir() as tmp:
        async with ws_connection(hub.websocket, tmp + "/ws") as ws:
            await _send(
                ws,
                "session.create",
                mode=mode,
                modes=["dry-run", "background", "drive"],
                drive_consent=True,
                **owner_fields(),
            )
            await ws.send(_frame())
            async with asyncio.timeout(5):
                while not hub.sessions:
                    await asyncio.sleep(0.01)
            yield ws, next(iter(hub.sessions))


@pytest.mark.parametrize("mode", ["background", "drive"])
def test_scripted_model_never_acts_outside_dry_run(mode):
    """Demo picked, Drive allowed: the scripted click and typing must not reach a real app."""

    async def run():
        async with _session(Config(provider="fake:demo", decider="local"), mode) as (ws, s):
            await _send(ws, "input.text.append", text="hi")
            async with asyncio.timeout(5):
                while True:
                    ev = json.loads(await ws.recv())
                    assert ev["type"] != "computer.commands", ev
                    if ev["type"] == "error":
                        assert ev["data"]["code"] == "dry_run_only", ev
                        assert "dry-run only" in ev["data"]["message"]
                        break
            # The MCP/control path and a per-task provider override are refused too.
            with pytest.raises(DryRunOnly):
                await s.call("run_task", text="hi", mode=mode)
            assert s.job is None and s.mode == mode

    asyncio.run(run())


def test_per_task_scripted_provider_refused_outside_dry_run():
    async def run():
        async with _session(Config(provider="openrouter:some/model", decider="local"), "background") as (_, s):
            with pytest.raises(DryRunOnly):
                await s.call("run_task", text="hi", provider="fake:demo")
            assert s.job is None

    asyncio.run(run())


def test_scripted_sink_refuses_each_line_outside_dry_run():
    """Defence in depth: even if the mode changed mid-task, scripted lines stay unsent."""
    s = Session(Config())
    s.mode = "background"
    res = asyncio.run(WireSink(s, scripted=True).execute(parse_line("click 640 360"), None))
    assert res.error == "dry_run_only"
    s.tasks.close()


def test_serve_explains_a_busy_port_on_any_platform(monkeypatch, capsys):
    import errno

    import freefall.server as server

    async def busy(*args, **kwargs):
        raise OSError(errno.EADDRINUSE, "address already in use")

    monkeypatch.setattr(server, "serve", busy)
    assert main(["serve", "--self-test", "--port", "8799", "--provider", "fake:demo"]) == 2
    captured = capsys.readouterr()
    assert "port 8799 is already in use" in captured.err
    assert "brain listening" not in captured.out


def test_cli_refuses_live_with_scripted_model(official_build, capsys):
    assert main(["run", "--live", "--yes-live", "--provider", "fake:demo", "--text", "hi", "--no-tap"]) == 2
    assert "raixis:*" in capsys.readouterr().err


def test_cli_live_without_a_terminal_aborts_cleanly(monkeypatch, capsys):
    """--live with no terminal for the confirmation aborts instead of raising EOFError."""
    from freefall import raixis_auth

    def no_tty(prompt=""):
        raise EOFError

    def fail_run(*args, **kwargs):
        raise AssertionError("_run_async should not be reached without a terminal")

    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)
    monkeypatch.setattr("builtins.input", no_tty)
    monkeypatch.setattr("freefall.cli._run_async", fail_run)
    assert main(["run", "--live", "--text", "hi"]) == 2
    assert "no terminal" in capsys.readouterr().out


def test_voice_that_stays_on_this_mac_is_never_moved_to_deepseek(monkeypatch):
    """whisper-local needs no key, so the DeepSeek dictation fallback never
    replaces it: the audio stays on this Mac even with DeepSeek as the planner."""
    _clear_keys(monkeypatch)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "x")
    cfg = Config(provider="deepseek:deepseek-flash", decider="local", stt="whisper-local")
    notes = serve_notes(cfg)
    assert cfg.stt == "whisper-local" and not any("deepseek:asr" in n for n in notes)
    # No DeepSeek key: DeepSeek is not used for anything, voice included.
    monkeypatch.delenv("DEEPSEEK_API_KEY")
    cfg = Config(provider="deepseek:deepseek-flash", decider="local")
    serve_notes(cfg)
    assert cfg.stt == "off"  # nor OpenAI without its key (public #1250)


def test_ark_push_to_talk_requires_selected_planner_and_unconfigured_default(official_build, monkeypatch):
    _clear_keys(monkeypatch)
    seed = "ark:coze-2-2-turbo-261215"
    cfg = Config(provider=seed)
    serve_notes(cfg)
    assert cfg.stt == "off"
    monkeypatch.setenv("ARK_API_KEY", "test-key")
    cfg = Config(provider=seed)
    serve_notes(cfg)
    assert cfg.stt == seed
    for other in ("off", "whisper-local", "whisper-local:custom", "sensevoice:small", "openai-compatible:custom"):
        cfg = Config(provider=seed, stt=other)
        serve_notes(cfg)
        assert cfg.stt == other
    cfg = Config(provider=seed, stt="gemini:other")
    serve_notes(cfg)
    assert cfg.stt == "off"  # an unavailable choice must not send audio to Ark
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    cfg = Config(provider=seed, stt="gemini:other")
    serve_notes(cfg)
    assert cfg.stt == "gemini:other"
    for planner in ("fake:demo", "ark:deepseek-example", "ark:doubao-pro-32k"):
        cfg = Config(provider=planner)
        serve_notes(cfg)
        assert cfg.stt == "off"
    for planner in ("ark:ep-custom", "ark:coze-2-3-turbo-261230", "ark:doubao-seed-2-3-turbo-261230"):
        cfg = Config(provider=planner)
        serve_notes(cfg)
        assert cfg.stt == planner
    cfg = Config(provider=seed, stt="ark:ep-explicit")
    serve_notes(cfg)
    assert cfg.stt == "ark:ep-explicit"
    from freefall import raixis_auth

    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)
    cfg = Config(provider=seed)
    serve_notes(cfg)
    assert cfg.stt == Config().stt


def test_an_ark_key_preserves_disabled_speech_for_a_local_planner(tmp_path, monkeypatch):
    from freefall.config import load_config

    _clear_keys(monkeypatch)
    monkeypatch.setenv("ARK_API_KEY", "test")
    monkeypatch.delenv("FREEFALL_STT", raising=False)
    monkeypatch.setenv("FREEFALL_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    settings = tmp_path / "local.toml"
    settings.write_text("", encoding="utf-8")
    cfg = load_config(settings, {"provider": "ollama:fixture"})
    assert cfg.stt == "off"
    serve_notes(cfg)
    assert cfg.provider == "ollama:fixture" and cfg.stt == "off"


@pytest.mark.parametrize("source", ["config", "env", "flag"])
@pytest.mark.parametrize("with_key", [False, True])
def test_ark_does_not_reroute_an_explicit_default_stt(official_build, tmp_path, monkeypatch, source, with_key):
    from freefall import raixis_auth
    from freefall.config import load_config

    _clear_keys(monkeypatch)
    monkeypatch.setenv("ARK_API_KEY", "test")
    monkeypatch.delenv("FREEFALL_STT", raising=False)
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: with_key)
    default = Config().stt
    path = tmp_path / "voice.toml"
    path.write_text(f'stt = "{default}"' if source == "config" else "", encoding="utf-8")
    if source == "env":
        monkeypatch.setenv("FREEFALL_STT", default)
    cfg = load_config(path, {"provider": "ark:coze-2-2-turbo-261215", "stt": default if source == "flag" else None})
    serve_notes(cfg)
    assert cfg.stt == (default if with_key else "off")
