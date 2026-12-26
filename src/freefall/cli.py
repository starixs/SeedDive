"""stardive run | doctor | replay | bench | serve | mcp | update | login | logout | whoami"""

from __future__ import annotations

import argparse
import asyncio
import errno
import json
import os
import shutil
import socket
import sys
import textwrap
import time
from contextlib import aclosing, suppress
from pathlib import Path
from statistics import median
from typing import Any, TextIO

from freefall import __version__, app_status, raixis_auth
from freefall.config import ARK_SEED, RAIXIS_SEED, Config, ConfigError, is_ark_live_spec, load_config, split_spec

DEFAULT_PING_MODELS = {
    "openai": "openai:gpt-6-luna",
    "anthropic": "anthropic:claude-haiku-5-5",
    "gemini": "gemini:gemini-3.1-flash-lite",
    "openrouter": "openrouter:google/gemini-3.1-flash-lite",
    "ark": ARK_SEED,
    "raixis": RAIXIS_SEED,
    "bailian": "bailian:qwen3-vl-plus",
    "deepseek": "deepseek:deepseek-flash",
}


# --------------------------------------------------------------------- helpers
# The narrowest terminal the report still reads on. Below this the wrap is
# tighter than a sentence, and a hanging indent costs more than it gives.
_REPORT_MIN_WIDTH = 24


def report_width() -> int:
    """How wide to print: COLUMNS when the shell sets it, the terminal's own
    width when it has one, 80 when there is nothing to ask (a pipe, a log)."""
    try:
        columns = shutil.get_terminal_size((80, 24)).columns
    except (OSError, ValueError):
        columns = 80
    return max(_REPORT_MIN_WIDTH, columns)


def report_lines(text: str, first: str = "", rest: str | None = None) -> list[str]:
    """`text` broken into lines that fit the terminal, with the continuation
    indented under `first`. A numbered fix keeps its number on the first line
    and its words under each other, instead of running back to the margin and
    losing the list on a narrow window."""
    width = report_width()
    if first.strip() and len(first) > width - 8:
        # The columns in front of the text are already wider than the window:
        # put the text under them instead of letting it hang off the edge.
        indent = "    "
        return [first.rstrip()] + textwrap.wrap(
            text,
            width=width,
            initial_indent=indent,
            subsequent_indent=indent,
            break_long_words=False,
            break_on_hyphens=False,
        )
    out = textwrap.wrap(
        text,
        width=width,
        initial_indent=first,
        subsequent_indent=rest if rest is not None else " " * len(first),
        break_long_words=False,
        break_on_hyphens=False,
    )
    return out or [first]


def emit(text: str, *, file: TextIO | None = None) -> None:
    # Redirected Windows streams can have a narrower encoding than the stored text.
    if file is None:
        file = sys.stdout
    try:
        print(text, file=file)
    except UnicodeEncodeError:
        safe = text.encode(file.encoding, errors="backslashreplace").decode(file.encoding)
        print(safe, file=file)


def print_report(text: str, first: str = "", rest: str | None = None) -> None:
    for line in report_lines(text, first, rest):
        emit(line)


def _apply_key_envs(cfg: Config, pairs: list[str] | None) -> None:
    for pair in pairs or []:
        vendor, sep, env = pair.partition("=")
        if not sep or not vendor.strip() or not env.strip().isidentifier():
            raise ConfigError("--key-env expects VENDOR=ENV_NAME. Supply the variable name, never its value.")
        cfg.set_key_env(vendor.strip().lower(), env.strip())


def _command_config(args) -> Config:
    """Resolve the selected desktop profile before applying the release policy."""
    cfg = _config_from_args(args)
    if raixis_auth.is_official_build():
        return raixis_auth.enforce_raixis_config(cfg, allow_self_test_demo=getattr(args, "self_test", False))
    from .providers import parse_provider_spec

    parse_provider_spec(cfg.provider)
    return cfg


def _require_cli_login() -> bool:
    if raixis_auth.is_logged_in():
        return True
    emit(f"error: {raixis_auth.LOGIN_REQUIRED_ERROR}", file=sys.stderr)
    return False


def _config_from_args(args) -> Config:
    overrides = {
        "provider": getattr(args, "provider", None),
        "decider": getattr(args, "decider", None),
        "max_turns": getattr(args, "max_turns", None),
        "fps": getattr(args, "fps", None),
        "display": getattr(args, "display", None),
        "stt": getattr(args, "stt", None),
        "stt_language": getattr(args, "stt_language", None),
        "runs_dir": getattr(args, "runs_dir", None),
        "pointer": getattr(args, "pointer", None),
    }
    extra = {"app_provider": args.app_provider} if getattr(args, "app_provider", None) else {}
    cfg = load_config(getattr(args, "config", None), overrides, **extra)
    from .audio.stt import normalize_language

    try:
        cfg.stt_language = normalize_language(cfg.stt_language)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    if getattr(args, "exclude_app", None):
        cfg.exclude_bundle_ids = list(cfg.exclude_bundle_ids) + list(args.exclude_app)
    if key_envs := getattr(args, "key_env", None):
        if raixis_auth.is_official_build():
            raise ConfigError(f"{raixis_auth.RAIXIS_ONLY_ERROR}（不支持 --key-env）")
        _apply_key_envs(cfg, key_envs)
    _desktop_profile(cfg, overrides, extra.get("app_provider"))
    return cfg


def _desktop_profile(cfg: Config, overrides: dict, app_spec: str | None) -> None:
    """Keep a StarDive launch on the disclosed vendor. A manual CLI retains explicit choices."""
    app = os.environ.get("FREEFALL_EXIT_WITH_APP") == "1"
    spec = app_spec if app and app_spec else cfg.provider
    vendor = split_spec(spec)[0]
    if vendor == "deepseek" and app and os.environ.get("STARDIVE_DESKTOP_UI") == "1":
        # The Windows task dialog authorizes only this visual planner.
        cfg.provider = spec
        cfg.provider_note = ""
        cfg.confirmations = True
        cfg.pointer = cfg.live_provider = ""
        cfg.grounder = spec
        cfg.decider = "local"
        cfg.stt = "off"
        cfg.allowed_providers = []
        cfg.allowed_deciders = []
        cfg.key_envs["deepseek"] = ["DEEPSEEK_API_KEY"]
        return
    if vendor not in ("ark", "raixis", "bailian"):
        if raixis_auth.is_official_build():
            return
        if app and app_spec:
            # A different desktop planner must not inherit another build's Raixis
            # account or auxiliary recipients from the shared user config.
            if _is_raixis_spec(cfg.decider) and not overrides.get("decider"):
                cfg.decider = "local"
            if _is_raixis_spec(cfg.stt) and not overrides.get("stt"):
                cfg.stt = "off"
            if _is_raixis_spec(cfg.grounder):
                cfg.grounder = ""
            if _is_raixis_spec(cfg.live_provider):
                cfg.live_provider = ""
        if "stt" not in cfg.named:
            if vendor == "deepseek":
                cfg.stt = "deepseek:asr"
            elif vendor in ("openai", "openai-responses"):
                cfg.stt = "openai:gpt-4o-mini-transcribe"
        return
    seed = vendor in ("ark", "raixis")
    if app:
        if seed and "seed_trace" not in cfg.named:
            cfg.seed_trace = True
        cfg.provider = spec
        cfg.provider_note = ""
        cfg.pointer = ""
        cfg.confirmations = True
        cfg.allowed_providers = []
        cfg.allowed_deciders = []
        if vendor == "ark":
            cfg.key_envs["ark"] = ["ARK_API_KEY"]
            cfg.key_envs["seed-realtime"] = ["SEED_REALTIME_API_KEY"]
        elif vendor == "bailian":
            cfg.key_envs["bailian"] = cfg.key_envs["dashscope"] = ["DASHSCOPE_API_KEY"]
    if app or "decider" not in cfg.named:
        cfg.decider = f"structured:{spec}"
    if app or "grounder" not in cfg.named:
        cfg.grounder = spec
    if app or "live_provider" not in cfg.named:
        cfg.live_provider = spec if seed else "qwen-direct:qwen3.8-omni-flash-realtime"
    # A local-voice selection always wins. Doubao Seed models and Ark / Raixis endpoints (`ep-*`) support voice clips.
    hosted_stt = _key_vendor(cfg.stt) is not None or _is_raixis_spec(cfg.stt)
    if "stt" not in cfg.named or (app and not overrides.get("stt") and hosted_stt):
        cfg.stt = (spec if is_ark_live_spec(spec) else "off") if seed else "bailian:qwen3-asr-flash"
    if "live_silence_ms" not in cfg.named:
        cfg.live_silence_ms = 700
    if "risk_timeout_s" not in cfg.named and cfg.decider.startswith("structured:"):
        cfg.risk_timeout_s = 8.0


_RAIXIS_LOGIN_VENDORS = ("raixis", "raixis-realtime", "raixis-jev")


def _is_raixis_spec(spec: str) -> bool:
    vendor, rest = split_spec(spec)
    if vendor == "structured":
        return _is_raixis_spec(rest)
    return vendor in _RAIXIS_LOGIN_VENDORS


def _key_vendor(spec: str) -> str | None:
    """The vendor whose API key a spec needs. Raixis checks account login separately."""
    vendor, rest = split_spec(spec)
    if vendor in _RAIXIS_LOGIN_VENDORS or vendor in {
        "local",
        "heuristic",
        "none",
        "fake",
        "off",  # push to talk turned off (audio/stt.py OffSTT)
        "nemotron",
        "ollama",
        "lmstudio",
        "vllm",
        "openai-compatible",
        "whisper-local",
        "chatgpt",
        "codex",
        "sensevoice",
        "qwen3-asr",
    }:
        return None
    if vendor == "structured":
        return _key_vendor(rest)
    if vendor in {"jev", "typesafe"} and rest.startswith("openrouter:"):
        return "openrouter"
    return {
        "openai-decisions": "openai",
        "decisions": "openai",
        "jev": "typesafe",
        "gemini-decision": "gemini",
        "claude": "anthropic",
        "google": "gemini",
        "gemini-live": "gemini",
        "gemini-duplex": "gemini",
        "gemini-computer-use": "gemini",
        "openai-responses": "openai",
        "openai-realtime": "openai",
        "realtime": "openai",
        "qwen": "dashscope",
        "qwen-omni": "dashscope",
        "qwen-direct": "dashscope",
    }.get(vendor, vendor)


def _vendor_has_key(cfg: Config, spec: str) -> bool:
    if _is_raixis_spec(spec):
        from . import raixis_auth

        return raixis_auth.is_logged_in()
    key_vendor = _key_vendor(spec)
    return key_vendor is None or cfg.api_key(key_vendor) is not None


# ---------------------------------------------------------------------- doctor
def _perm_checks_windows() -> list[tuple[str, str, str]]:
    """Windows has no TCC-style permission prompts; report what applies."""
    rows = []
    try:
        import ctypes

        elevated = bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        elevated = False
    rows.append(("Screen capture", "ok", "capture (no permission prompt on Windows)"))
    rows.append(
        (
            "Input injection",
            "ok" if elevated else "limited",
            "--live" + ("" if elevated else " (elevated targets need running as administrator)"),
        )
    )
    try:
        import sounddevice
    except ImportError:
        rows.append(("Microphone", "not checked", "--voice needs pip install 'stardive[voice]'"))
    except Exception:  # PortAudio missing or broken; doctor must still finish.
        rows.append(("Microphone", "unavailable", "--voice could not load PortAudio"))
    else:
        try:
            # Query the same format as mic_chunks without starting a recording.
            _call_with_timeout(
                lambda: sounddevice.check_input_settings(samplerate=16000, channels=1, dtype="int16"),
                _MIC_QUERY_TIMEOUT_S,
            )
        except TimeoutError:
            rows.append(
                (
                    "Microphone",
                    "unverified",
                    f"--voice: the default input did not answer the 16 kHz mono PCM16 query"
                    f" within {_MIC_QUERY_TIMEOUT_S:g} s (audio driver stuck?)",
                )
            )
        except Exception:
            rows.append(("Microphone", "unavailable", "--voice needs a default input supporting 16 kHz mono PCM16"))
        else:
            rows.append(("Microphone", "ok", "--voice (default input supports 16 kHz mono PCM16)"))
    return rows


# A stuck audio driver can block PortAudio's format query forever; doctor gives up after this.
_MIC_QUERY_TIMEOUT_S = 5.0


def _call_with_timeout(fn, timeout_s: float) -> None:
    """Run fn on a daemon thread; raise TimeoutError if it has not returned in time.

    A hung C call cannot be cancelled, so the thread is left behind; being a daemon,
    it does not keep the process alive. An exception raised by fn is re-raised here.
    """
    import threading

    done = threading.Event()
    failure: list[BaseException] = []

    def run() -> None:
        try:
            fn()
        except BaseException as exc:  # noqa: BLE001 - handed back to the caller
            failure.append(exc)
        finally:
            done.set()

    threading.Thread(target=run, name="doctor-mic-query", daemon=True).start()
    if not done.wait(timeout_s):
        raise TimeoutError(f"no answer within {timeout_s:g} s")
    if failure:
        raise failure[0]


def _perm_checks_macos() -> list[tuple[str, str, str]]:
    rows = []
    try:
        import Quartz as Q

        rows.append(("Screen Recording", "ok" if Q.CGPreflightScreenCaptureAccess() else "MISSING", "capture"))
        rows.append(
            (
                "Input Monitoring",
                "ok" if Q.CGPreflightListenEventAccess() else "MISSING",
                "user-input interrupt, Esc x2",
            )
        )
        rows.append(("Post events", "ok" if Q.CGPreflightPostEventAccess() else "MISSING", "--live injection"))
    except Exception as exc:
        rows.append(("Quartz", f"ERROR {exc}", ""))
    from .act.ax import is_trusted

    rows.append(("Accessibility", "ok" if is_trusted() else "MISSING", "AX inspect, --live injection"))
    try:
        import AVFoundation as AV

        status = AV.AVCaptureDevice.authorizationStatusForMediaType_(AV.AVMediaTypeAudio)
        names = {0: "not asked yet", 1: "restricted", 2: "DENIED", 3: "ok"}
        rows.append(("Microphone", names.get(int(status), str(status)), "--voice"))
    except Exception as exc:
        rows.append(("Microphone", f"unknown ({type(exc).__name__})", "--voice"))
    return rows


def _perm_checks() -> list[tuple[str, str, str]]:
    if sys.platform == "win32":
        return _perm_checks_windows()
    return _perm_checks_macos()


def _ping_specs(cfg: Config) -> list[str]:
    from . import raixis_auth
    from .providers import VENDORS

    # Match adapters, not keys: Gemini Live shares a key with the text adapter.
    selected, _ = split_spec(cfg.provider)
    return [
        cfg.provider if VENDORS.get(selected) == VENDORS[vendor] else default
        for vendor, default in DEFAULT_PING_MODELS.items()
        if (raixis_auth.is_logged_in() if vendor == "raixis" else cfg.api_key(vendor))
    ]


async def _ping(spec: str, cfg: Config) -> tuple[bool, str]:
    import httpx

    from .providers import get_provider
    from .providers._http import aclose_all
    from .providers.base import Message

    try:
        p = get_provider(spec, cfg)
        t0 = time.perf_counter()
        first = None
        text = ""
        async for chunk in p.stream([Message("user", "Reply with the single word: ok")], max_tokens=20):
            if first is None:
                first = (time.perf_counter() - t0) * 1000
            text += chunk
        total = (time.perf_counter() - t0) * 1000
        if not text.strip():
            return False, "FAIL no text returned within the 20-token ping limit"
        return True, f"ok  first token {first or 0:.0f} ms, total {total:.0f} ms, reply {text.strip()[:20]!r}"
    except Exception as exc:
        return False, f"FAIL {type(exc).__name__}: {str(exc)[:160]}"
    finally:
        # Doctor and bench give each ping its own asyncio.run(). Close the
        # pool before that loop ends, without masking the result on disconnect.
        with suppress(httpx.CloseError, OSError):
            await aclose_all()


def _is_loopback(url: str) -> bool:
    import ipaddress
    from urllib.parse import urlparse

    host = (urlparse(url).hostname or "").strip().lower()
    if host in {"localhost", "::1"} or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _local_server_status(r, url: str) -> str:
    if r.status_code != 200:
        return f"HTTP {r.status_code} ({url})"
    try:
        payload = r.json()
    except Exception:
        return f"unexpected response ({url})"
    if not isinstance(payload, dict) or "data" not in payload:
        return f"unexpected response ({url})"
    data = payload["data"]
    if data is None:
        return f"reachable at {url} (0 models)"
    if not isinstance(data, list):
        return f"unexpected response ({url})"
    return f"reachable at {url} ({len(data)} models)"


async def _local_servers(cfg: Config, transport=None) -> list[tuple[str, str]]:
    import httpx

    out = []
    # Loopback servers skip HTTP(S)_PROXY: a proxy cannot reach this Mac's localhost.
    async with (
        httpx.AsyncClient(timeout=0.5, trust_env=False, transport=transport) as local_c,
        httpx.AsyncClient(timeout=0.5, transport=transport) as remote_c,
    ):
        for vendor in ("ollama", "lmstudio", "vllm"):
            try:
                url = cfg.base_url(vendor)
            except ValueError as exc:
                out.append((vendor, f"misconfigured: {exc}"))
                continue
            c = local_c if _is_loopback(url) else remote_c
            # A gateway that asks for a key (public #1283): the vendor's own key,
            # to that vendor's configured address only.
            key = cfg.api_key(vendor)
            headers = {"authorization": f"Bearer {key}"} if key else None
            try:
                r = await c.get(f"{url}/models", headers=headers)
                out.append((vendor, _local_server_status(r, url)))
            except Exception:
                out.append((vendor, f"not running ({url})"))
    return out


LOCAL_SERVERS = {
    "ollama": ("Ollama", "ollama serve"),
    "lmstudio": ("LM Studio", "start the server in LM Studio"),
    "vllm": ("vLLM", "vllm serve <model>"),
}


def _local_up(local: list[tuple[str, str]]) -> set[str]:
    """Local servers that answered with at least one model: a server with none cannot run a turn."""
    return {v for v, s in local if s.startswith("reachable") and not s.endswith("(0 models)")}


KEY_ENV_FOR = {
    "openai": "OPENAI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "ark": "ARK_API_KEY",
    "bailian": "DASHSCOPE_API_KEY",
    "deepseek": "DEEPSEEK_API_KEY",
    "vercel": "AI_GATEWAY_API_KEY",
}

# StarDive.app: provider names in Settings -> brain vendor. Keys live in the
# login Keychain (service com.starixs.StarDive, account = env var name) and reach
# only the brain the app starts, as that process's environment.
APP_ID = "com.starixs.StarDive"
APP_PROVIDERS = {
    "openrouter": "openrouter",
    "openai": "openai",
    "anthropic": "anthropic",
    "gemini": "gemini",
    "doubao": "ark",
    "doubao (ark)": "ark",
    "raixis": "raixis",
    "qwen (china)": "bailian",
    "deepseek": "deepseek",
    "vercel": "vercel",
    "vercel ai gateway": "vercel",
    "openai compatible": "openai-compatible",
    "openai-compatible": "openai-compatible",
    "custom": "openai-compatible",
    "local": "ollama",
    "demo": "fake",
}
# Set by StarDive.app on the brain it starts: the key env var names it supplied
# from the Keychain (names only, never values). Present = the app started us.
APP_KEYS_ENV = "FREEFALL_APP_KEYS"


def app_keychain_service() -> str:
    return os.environ.get("FREEFALL_KEYCHAIN_SERVICE") or APP_ID


def _run_quiet(argv: list[str]):
    import subprocess

    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None


def app_selection(run=_run_quiet) -> tuple[str | None, bool | None]:
    """(provider picked in StarDive.app, is its key saved in the Keychain).

    Reads the app's settings and asks the Keychain whether an item exists
    (`security find-generic-password` without -g/-w: attributes only, the key
    is never read or printed, and there is no prompt)."""
    r = run(["/usr/bin/defaults", "read", APP_ID, "provider"])
    if r is None or r.returncode != 0 or not r.stdout.strip():
        return None, None
    name = r.stdout.strip()
    vendor = APP_PROVIDERS.get(name.lower(), "")
    if vendor == "raixis":
        from . import raixis_auth

        k = run(
            [
                "/usr/bin/security",
                "find-generic-password",
                "-s",
                app_keychain_service(),
                "-a",
                raixis_auth.KEYCHAIN_ACCOUNT,
            ]
        )
        return name, (None if k is None else k.returncode == 0)
    account = KEY_ENV_FOR.get(vendor)
    if account is None:
        return name, None
    k = run(["/usr/bin/security", "find-generic-password", "-s", app_keychain_service(), "-a", account])
    return name, (None if k is None else k.returncode == 0)


def selected_key_report(cfg: Config, app_provider: str | None, app_key_saved: bool | None) -> list[str]:
    """Plain words: the selected model, and whether its key is available. Never a key value."""
    lines = []
    key_vendor = _key_vendor(cfg.provider)
    if _is_raixis_spec(cfg.provider):
        if _vendor_has_key(cfg, cfg.provider):
            lines.append(f"Selected model: {cfg.provider} (signed in to Raixis).")
        else:
            lines.append(f"Selected model: {cfg.provider}. FAIL: not signed in to Raixis; run `stardive login`.")
    elif key_vendor is None:
        lines.append(f"Selected model: {cfg.provider} (needs no key)")
    else:
        env = " or ".join(cfg.key_envs.get(key_vendor, [])) or f"a {key_vendor} key"
        src = cfg.api_key_source(key_vendor)
        lines.append(
            f"Selected model: {cfg.provider}. Its key {env} is available here (from ${src})."
            if src
            else f"Selected model: {cfg.provider}. FAIL: its key {env} is NOT set in this terminal, so every "
            "request to a brain started here fails."
        )
    if app_provider:
        app_vendor = APP_PROVIDERS.get(app_provider.lower(), "")
        account = KEY_ENV_FOR.get(app_vendor)
        if app_vendor == "raixis":
            from . import raixis_auth

            signed_in = raixis_auth.is_logged_in() if app_key_saved is None else bool(app_key_saved)
            if signed_in:
                lines.append(f"StarDive.app uses {app_provider} (signed in to Raixis).")
            else:
                lines.append(
                    f"FAIL: StarDive.app uses {app_provider}, but no Raixis login is saved yet, so every "
                    "request in the app fails. Sign in via StarDive > Settings > Models or run `stardive login`."
                )
        elif account is None:
            lines.append(f"StarDive.app uses {app_provider}, which needs no key.")
        elif app_key_saved:
            lines.append(
                f"StarDive.app uses {app_provider}. Its key {account} is saved in the Keychain and goes "
                "only to the brain the app starts. A brain you start here reads this terminal instead."
            )
        elif app_key_saved is False:
            lines.append(
                f"FAIL: StarDive.app uses {app_provider}, but no {account} is saved in the app yet, so every "
                "request in the app fails. Paste it in StarDive > Settings > Models."
            )
        else:
            lines.append(f"StarDive.app uses {app_provider}; could not check the Keychain for {account}.")
    return lines


PERM_PANES = {
    "Screen Recording": (
        "Privacy_ScreenCapture",
        "Screen & System Audio Recording",
        "StarDive cannot see the screen, so the model gets no frames.",
    ),
    "Accessibility": ("Privacy_Accessibility", "Accessibility", "StarDive cannot press buttons or type in live mode."),
    "Input Monitoring": (
        "Privacy_ListenEvent",
        "Input Monitoring",
        "Esc twice (the stop key) and stop-on-touch do not work.",
    ),
    "Post events": ("Privacy_Accessibility", "Accessibility", "live mode cannot post clicks or keys."),
}


def _host_app() -> str:
    """Plain name of the app that owns this terminal's permissions."""
    term = os.environ.get("TERM_PROGRAM", "")
    return {
        "Apple_Terminal": "Terminal",
        "iTerm.app": "iTerm",
        "vscode": "Visual Studio Code (or Cursor)",
        "WezTerm": "WezTerm",
        "ghostty": "Ghostty",
        "WarpTerminal": "Warp",
    }.get(term, term or "your terminal app")


def doctor_fixes(
    perms: list[tuple[str, str, str]],
    key_vendors: set[str],
    local_up: set[str],
    cfg: Config,
    host_app: str = "your terminal app",
    app: tuple[str | None, bool | None] = (None, None),
    app_installed: bool = False,
) -> list[str]:
    """Plain-word fixes for what `doctor` found. Empty list = nothing to fix.

    `app` is app_selection(): the provider picked in StarDive.app and whether
    its key is saved. A keyed provider with no key fails every request, so it
    is always a fix, never "All good".

    `app_installed`: StarDive.app is on this Mac. The terminal's permissions
    are then not fixes (they only matter for `stardive run` in this terminal, and
    turning them on does nothing for the app); see terminal_permission_fixes."""
    fixes: list[str] = [] if app_installed else terminal_permission_fixes(perms, host_app)
    _model_fixes(fixes, key_vendors, local_up, cfg, app)
    return fixes


CLI_TRY = 'stardive run --text "open the Downloads folder"'


def all_good_line(has_app: bool, terminal_ready: bool) -> str:
    """What to try when nothing needs fixing. With StarDive.app installed the
    terminal's grants are notes, not fixes, so `stardive run` is suggested only
    when this terminal has them: otherwise it fails here and sends people
    back to granting the terminal."""
    if not has_app:
        return f"All good. Try a safe dry run: {CLI_TRY}"
    line = "All good. Try a request in StarDive.app: hold the talk shortcut, or click its menu bar icon and type."
    if terminal_ready:
        line += f" From this terminal: {CLI_TRY}"
    return line


def terminal_permission_fixes(perms: list[tuple[str, str, str]], host_app: str) -> list[str]:
    """Fixes for the permissions of the app that runs this terminal."""
    fixes: list[str] = []
    for name, status, _why in perms:
        if name == "Microphone":
            if status == "DENIED":
                fixes.append(
                    f"Microphone is blocked for {host_app}. Only needed for --voice. Turn it on in "
                    "System Settings > Privacy & Security > Microphone, then restart the app."
                )
            continue
        if status == "ok" or name not in PERM_PANES:
            continue
        pane, label, effect = PERM_PANES[name]
        fixes.append(
            f"{name} is off, so {effect} Open System Settings > Privacy & Security > {label}, turn on "
            f"{host_app}, then quit and reopen it. Shortcut: "
            f"open 'x-apple.systempreferences:com.apple.preference.security?{pane}'"
        )
    return fixes


def _model_fixes(
    fixes: list[str],
    key_vendors: set[str],
    local_up: set[str],
    cfg: Config,
    app: tuple[str | None, bool | None],
) -> None:
    official = raixis_auth.is_official_build()
    vendor = split_spec(cfg.provider)[0]
    if official and not raixis_auth.is_raixis_provider(cfg.provider):
        fixes.append(
            f"Configured model {cfg.provider} is no longer supported on the CLI. "
            "Remove custom provider overrides in ~/.config/stardive/config.toml and run `stardive login`."
        )
    elif _is_raixis_spec(cfg.provider):
        if not _vendor_has_key(cfg, cfg.provider):
            fixes.append(f"Not signed in to Raixis for {cfg.provider}. Run `stardive login` to sign in.")
    elif not _vendor_has_key(cfg, cfg.provider):
        key_vendor = _key_vendor(cfg.provider) or vendor
        env = (cfg.key_envs.get(key_vendor) or [KEY_ENV_FOR.get(key_vendor, f"the {key_vendor} key")])[0]
        alt = next((DEFAULT_PING_MODELS[v] for v in DEFAULT_PING_MODELS if v in key_vendors), None)
        hint = f", or use --provider {alt}" if alt else ""
        fixes.append(f"The configured model {cfg.provider} needs {env}. Set {env} in your environment{hint}.")
    elif vendor in LOCAL_SERVERS and vendor not in local_up:
        name, start = LOCAL_SERVERS[vendor]
        fixes.append(f"The configured model {cfg.provider} needs {name}. Run {start} and load the model.")
    app_name, app_key_saved = app
    app_vendor = APP_PROVIDERS.get((app_name or "").lower(), "")
    if app_name and (official or app_vendor == "raixis"):
        signed_in = raixis_auth.is_logged_in() if app_key_saved is None else bool(app_key_saved)
        if not signed_in:
            fixes.append(
                "StarDive.app needs a Raixis login, but none is saved yet, so every request in the app fails. "
                "Sign in via StarDive > Settings > Models or run `stardive login`."
            )
    elif app_name and app_key_saved is False and (key := KEY_ENV_FOR.get(app_vendor)):
        fixes.append(f"StarDive.app uses {app_name}. Add {key} in StarDive > Settings > Models.")


def doctor_notes(cfg: Config) -> list[str]:
    """Things that work but could be better. Not problems."""
    notes = []
    if not _vendor_has_key(cfg, cfg.decider):
        if _is_raixis_spec(cfg.decider):
            notes.append(
                f"The safety checker {cfg.decider} is not signed in to Raixis, so StarDive uses the offline 'local' "
                "checker. That works; run `stardive login` for a smarter one."
            )
        else:
            # The variable this checker reads (GEMINI_API_KEY for gemini-decision).
            vendor = _key_vendor(cfg.decider) or "openai"
            env = (cfg.key_envs.get(vendor) or [KEY_ENV_FOR.get(vendor, "OPENAI_API_KEY")])[0]
            notes.append(
                f"The safety checker {cfg.decider} has no key, so StarDive uses the offline 'local' checker. "
                f"That works; set {env} for a smarter one."
            )
    return notes


def pointer_check(cfg: Config, probe=None) -> tuple[str, str | None]:
    """(status line, fix or None) for the pointer lane. Sends no frames."""
    if not cfg.pointer or cfg.pointer.strip().lower() in ("off", "none"):
        return "off (optional: FREEFALL_POINTER=dexter and FREEFALL_DEXTER_URL=ws://host:port/ws)", None
    from .point import PointerError, pointer_url
    from .point.dexter import cleartext_remote
    from .point.dexter import probe as dexter_probe

    try:
        url = pointer_url(cfg.pointer, cfg)
    except PointerError as exc:
        return f"MISCONFIGURED: {exc}", f"The pointer lane is on but {exc}."
    try:
        status = asyncio.run((probe or dexter_probe)(url, cfg.api_key("dexter")))
    except PointerError as exc:
        return f"NOT REACHABLE: {exc}", (
            f"The pointer lane is on but no dexter-server answers at {url}. Start one (on a Mac: "
            "dexter-server serve --host 127.0.0.1 --port 8770 --device mlx), fix FREEFALL_DEXTER_URL, "
            "or unset FREEFALL_POINTER."
        )
    line = f"{url} ok, {status}"
    if cleartext_remote(url):
        line += " (WARNING: ws:// to another host sends app frames unencrypted; use wss:// or an SSH tunnel)"
    return line + ". Frames flow only from a client with a target app.", None


LOCAL_STT_START = (
    "whisper-server --host 127.0.0.1 --port 8178 --inference-path /v1/audio/transcriptions -l auto -m <model.bin>"
)


def voice_check(cfg: Config, probe=None) -> tuple[str, str | None]:
    """(status line, fix or None) for speech-to-text. Sends no audio."""
    from .audio import local_speech
    from .audio.stt import LOCAL_VENDOR, language_name, probe_local

    vendor, _ = split_spec(cfg.stt)
    lang = f", language {language_name(cfg.stt_language)}" if cfg.stt_language else ", language auto"
    if vendor == "fake":
        return f"{cfg.stt} (scripted, no audio is sent anywhere){lang}", None
    if vendor == "off":
        # Not a problem to fix: typing works, and no audio goes anywhere.
        return (
            "off (use --stt sensevoice:small for local speech recognition or choose a service in Settings > Voice)",
            None,
        )
    if local_speech.is_local(cfg.stt):
        # Built-in on-device model: check the runtime and the weights, nothing is sent.
        issue = local_speech.problem(cfg.stt)
        status = "ready" if issue is None else "not ready"
        return f"{cfg.stt}, audio stays on this device: {status}{lang}", issue
    if vendor != LOCAL_VENDOR:
        where = "sent to " + (cfg.base_url(vendor) or vendor)
        if vendor == "raixis":
            missing = not _vendor_has_key(cfg, cfg.stt)
            line = f"{cfg.stt}, audio is {where}{lang}" + (" (not signed in)" if missing else "")
            fix = (
                f"Voice uses {cfg.stt}, which needs a Raixis login. Run `stardive login`, or keep "
                "the voice on this Mac with a local Whisper server: --stt whisper-local (README: Voice that stays on your Mac)."
                if missing
                else None
            )
            return line, fix
        key = _key_vendor(cfg.stt)
        missing = key is not None and cfg.api_key(key) is None
        line = f"{cfg.stt}, audio is {where}{lang}" + (" (key missing)" if missing else "")
        fix = None
        if missing:
            fix = (
                f"Voice uses {cfg.stt}, which needs {KEY_ENV_FOR.get(key, 'a ' + key + ' key')}. Set it, or keep "
                "the voice on this Mac with a local Whisper server: --stt whisper-local (README: Voice that stays on your Mac)."
            )
        return line, fix
    base = cfg.base_url_unchecked(LOCAL_VENDOR)
    status = asyncio.run((probe or probe_local)(base))
    line = f"{cfg.stt}, audio stays on this Mac: {status}{lang}"
    if status.startswith("answers"):
        return line, None
    if status.startswith("REFUSED"):
        return line, (
            f"The local speech-to-text URL is not on this Mac ({base}). Set "
            "FREEFALL_WHISPER_LOCAL_BASE_URL=http://127.0.0.1:8178/v1."
        )
    return line, (
        f"Voice is set to stay on this Mac, but no local Whisper server answers at {base}. "
        f"Start one (README: Voice that stays on your Mac): {LOCAL_STT_START}"
    )


def chatgpt_plan_check(cfg: Config, find=None, status=None) -> tuple[str, str | None]:
    """(status line, fix or None) for "Use my ChatGPT plan". Runs only
    `codex login status` and reports its category: never a token, never the
    CLI's own output, and Codex's credential files are never opened."""
    from .providers import chatgpt

    codex = (find or chatgpt.find_codex)(cfg)
    selected = split_spec(cfg.provider)[0] in ("chatgpt", "codex")
    if not codex:
        if chatgpt.ownership_issue():
            line = "Codex CLI lookup skipped (file ownership checks unavailable on this platform)"
            fix = "StarDive cannot verify Codex CLI file ownership. Choose another provider."
            return line, fix if selected else None
        return (
            "Codex CLI not found (optional: lets StarDive use your ChatGPT plan, provider chatgpt:)",
            chatgpt.INSTALL_HINT if selected else None,
        )
    state = (status or chatgpt.login_status)(codex)
    words = {
        "chatgpt": "signed in with ChatGPT",
        "api-key": "signed in with an API key (not a ChatGPT plan)",
        "signed-out": "not signed in",
        "unknown": "sign-in state unknown",
    }[state]
    line = f"Codex CLI at {codex}, {words}" + ("; selected" if selected else "; use it with --provider chatgpt:")
    fix = None
    if selected and state in ("signed-out", "unknown"):
        fix = f"The ChatGPT plan is selected but the Codex CLI is {words}. {chatgpt.SIGN_IN_HINT}"
    return line, fix


def agent_accounts_check(detect=None) -> list[str]:
    """`codex login status`, `claude auth status` and `agy login --status`, at
    once, each with a deadline; categories only, no credential file opened."""
    from . import accounts

    return accounts.summary((detect or accounts.detect)())


def _port_open(host: str, port: int) -> bool:
    import socket

    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex((host, port)) == 0


def cmd_doctor(args) -> int:
    cfg = _config_from_args(args)
    print(f"stardive {__version__} doctor\n")
    print_report(f"Permissions of {_host_app()}, the app that runs this terminal (only for stardive run here):")
    perms = _perm_checks()
    for name, status, why in perms:
        print_report(why, first=f"  {name:<17} {status:<14} ", rest=" " * 32)
    app_lines, app_fixes, has_app = ([], [], False) if sys.platform != "darwin" else app_status.check()
    if app_lines:
        print()
        for line in app_lines:
            lead = line[: len(line) - len(line.lstrip())]
            print_report(line.lstrip(), first=lead, rest=lead + "    ")
    try:
        from .capture.displays import cursor_position, list_displays

        print("\nDisplays:")
        unit = "px" if sys.platform == "win32" else "pt"
        for d in list_displays():
            main = " main" if d.is_main else ""
            print(
                f"  id {d.display_id}{main}: origin ({d.x:.0f},{d.y:.0f}) {d.width_pt:.0f}x{d.height_pt:.0f} {unit} @{d.scale:g}x"
            )
        cx, cy = cursor_position()
        print(f"  cursor at ({cx:.0f},{cy:.0f})")
    except Exception as exc:
        print(f"\nDisplays: error {exc}")
    print()
    official = raixis_auth.is_official_build()
    keys: set[str] = set()
    up: set[str] = set()
    if official or _is_raixis_spec(cfg.provider):
        signed_in = raixis_auth.is_logged_in()
        print_report(
            "Raixis account: "
            + (
                "signed in (run `stardive whoami` to inspect credits)"
                if signed_in
                else "not signed in (run `stardive login` to register or sign in)"
            ),
            rest="  ",
        )
        if signed_in:
            up.add("raixis")
    if not official:
        print_report("Provider keys (environment variable names only):")
        for vendor in cfg.key_envs:
            src = cfg.api_key_source(vendor)
            if src:
                keys.add(vendor)
            status = f"found in ${src}" if src else "missing (" + " | ".join(cfg.key_envs[vendor]) + ")"
            print_report(status, first=f"  {vendor:<18} ", rest=" " * 20)
        print("\nLocal OpenAI-compatible servers:")
        local = asyncio.run(_local_servers(cfg))
        up.update(_local_up(local))
        for vendor, status in local:
            print_report(status, first=f"  {vendor:<18} ", rest=" " * 20)
    from freefall.datadir import report as data_folder_report

    for line in data_folder_report(cfg.data_dir):
        if line.startswith("\n"):
            print()
        if line.startswith("  "):
            # A store row: its columns stay, its last words wrap under them.
            print_report(line.strip(), first="  ", rest="    ")
        else:
            print_report(line.strip(), rest="  ")
    print()
    print_report(f"Configured: provider={cfg.provider} decider={cfg.decider} stt={cfg.stt}", rest="  ")
    selection = (None, None) if sys.platform == "win32" else app_selection()
    for line in selected_key_report(cfg, *selection):
        print_report(line, rest="  ")
    brain_up = _port_open("127.0.0.1", 8765)
    if sys.platform == "win32":
        how = "start with stardive serve"
    else:
        how = "StarDive.app starts one by itself; by hand: stardive serve"
    print_report("Brain on 127.0.0.1:8765: " + ("running" if brain_up else f"not running ({how})"), rest="  ")
    failed_pings = []
    if args.ping:
        print("\nPing (tiny text requests, charges may apply):")
        if official:
            selected = cfg.provider if raixis_auth.is_raixis_provider(cfg.provider) else RAIXIS_SEED
            specs = args.ping_spec or ([selected] if "raixis" in up else [])
        else:
            specs = args.ping_spec or _ping_specs(cfg)
        for spec in specs:
            if official and not raixis_auth.is_raixis_provider(spec):
                emit(f"  {spec:<40} FAIL {raixis_auth.RAIXIS_ONLY_ERROR}")
                failed_pings.append(spec)
                continue
            ok, message = asyncio.run(_ping(spec, cfg))
            emit(f"  {spec:<40} {message}")
            if not ok:
                failed_pings.append(spec)
    point_line, point_fix = pointer_check(cfg)
    print_report(f"Pointer lane: {point_line}", rest="  ")
    voice_line, voice_fix = voice_check(cfg)
    print_report(f"Voice (speech-to-text): {voice_line}", rest="  ")
    if not official and split_spec(cfg.provider)[0] in {"chatgpt", "codex"}:
        plan_line, plan_fix = chatgpt_plan_check(cfg)
        print_report(f"ChatGPT plan: {plan_line}", rest="  ")
        if plan_fix:
            app_fixes.append(plan_fix)
    fixes = app_fixes + doctor_fixes(perms, keys, up, cfg, _host_app(), selection, app_installed=has_app)
    if has_app:
        # Not fixes: turning these on helps only `stardive run` in this terminal, never StarDive.app.
        for fix in terminal_permission_fixes(perms, _host_app()):
            print(f"\nNote (only for stardive run in this terminal, StarDive.app does not need it): {fix}")
    if failed_pings:
        fixes.append(f"Check the ping results above for {', '.join(failed_pings)}. Verify the model and access.")
    if point_fix:
        fixes.append(point_fix)
    if voice_fix:
        fixes.append(voice_fix)
    for note in doctor_notes(cfg):
        print()
        print_report(f"Note: {note}", rest="  ")
    if not fixes:
        print("\n" + all_good_line(has_app, terminal_ready=not terminal_permission_fixes(perms, _host_app())))
    else:
        print(f"\nTo fix ({len(fixes)}):")
        for i, fix in enumerate(fixes, 1):
            print_report(fix, first=f"  {i}. ")
    return 0


# ------------------------------------------------------------------------- run
def watch_user_input(brain, executor, loop):
    """Connect the CLI input monitor to the brain. Returns the monitor's
    on_user_input hook: each event goes to brain.interrupt on the loop. A
    type line stops only on a takeover the brain did not ignore (not on the
    keys that answer a terminal confirmation, which the raw monitor count
    would include)."""
    executor.user_event_count = lambda: brain.takeovers

    def on_user_input(kind, keycode=None, at=None):
        # `at`: when the monitor saw the key (UserInputMonitor.handle), else
        # now, on the monitor's thread. The loop may be busy and handle it
        # much later (Brain._answers_prompt).
        loop.call_soon_threadsafe(brain.interrupt, f"user {kind}", keycode, time.monotonic() if at is None else at)

    return on_user_input


async def _run_async(args, cfg: Config) -> int:
    from contextlib import AsyncExitStack

    async with AsyncExitStack() as cleanup:
        return await _run_session(args, cfg, cleanup)


async def _run_session(args, cfg: Config, cleanup) -> int:
    from .act.backend import make_input_backend
    from .act.executor import Executor
    from .brain import Brain, BrainConfig, Printer, timing_table
    from .capture.backends import make_backend
    from .capture.capturer import Capturer
    from .capture.displays import cursor_position, pick_display
    from .capture.gate import ChangeGate
    from .capture.ring import FrameRing
    from .clock import SessionClock
    from .decide import get_decider
    from .providers import get_provider
    from .providers._http import aclose_all
    from .safety import KillSwitch, SafetyGate, terminal_confirm
    from .tasks import TaskStore
    from .telemetry import Telemetry

    live = True
    clock = SessionClock()
    out = Printer(clock)
    tele = Telemetry(cfg.runs_dir, clock)
    cleanup.callback(tele.close)
    cleanup.push_async_callback(aclose_all)
    out(f"stardive {__version__} | mode=drive | session {tele.session_id}")

    provider = get_provider(cfg.provider, cfg)
    for note in cfg.kept_local:
        out(f"note: {note}")
    decider_spec = cfg.decider
    if not _vendor_has_key(cfg, decider_spec):
        if _is_raixis_spec(decider_spec):
            out(f"decider {decider_spec}: not signed in to Raixis, using offline 'local' decider")
        else:
            out(f"decider {decider_spec}: key missing, using offline 'local' decider")
        decider_spec = "local"
    decider = get_decider(decider_spec, cfg)
    out(f"provider={provider.name} decider={getattr(decider, 'name', decider_spec)}")
    tele.event(
        "session",
        version=__version__,
        live=live,
        provider=provider.name,
        decider=decider_spec,
        config={k: v for k, v in cfg.public_dict().items() if k not in {"key_envs", "base_urls"}},
    )

    try:
        display = pick_display(cfg.display)
        backend = make_backend(args.capture_backend, cfg.exclude_bundle_ids)
    except Exception as exc:
        out(f"capture unavailable: {exc}")
        return 2
    killswitch = KillSwitch()
    exec_backend = make_input_backend(live)
    executor = Executor(exec_backend, clock, killswitch, live=live)
    call_soon = asyncio.get_running_loop().call_soon_threadsafe

    def capture_lost() -> None:
        # Block new input immediately. Release held input on the planner
        # thread even if the model never sends another token.
        killswitch.trigger("screen capture failed")
        call_soon(executor.release_all)

    ring = FrameRing(cfg.ring_size)
    capturer = Capturer(
        backend,
        display,
        clock,
        ring,
        fps=cfg.fps,
        max_edge=cfg.max_edge,
        jpeg_quality=cfg.jpeg_quality,
        gate=ChangeGate(cfg.change_threshold, cfg.heartbeat_s),
        on_capture_lost=capture_lost,
    )
    unit = "px" if sys.platform == "win32" else "pt"
    out(
        f"capture: {backend.name} display {display.display_id} {display.width_pt:.0f}x{display.height_pt:.0f} {unit} "
        f"@{display.scale:g}x, <= {cfg.max_edge} px, {cfg.fps:g} fps max, change-gated"
    )
    gate = SafetyGate(
        decider,
        threshold=cfg.risk_threshold,
        timeout_s=cfg.risk_timeout_s,
        mode=cfg.risk_check,
        confirm=terminal_confirm,
        live=live,
        confirmations=cfg.confirmations and not getattr(args, "no_confirm", False),
        fast_path=cfg.risk_fast_path,
    )
    tasks = TaskStore(Path(cfg.data_dir) / "tasks.sqlite", session=tele.session_id)
    cleanup.callback(tasks.close)
    from .act.ax import element_chain
    from .act.focus import make_front_app
    from .modes import ExecutionMode

    soft_turns, hard_turns = cfg.turn_limits_for(ExecutionMode.DRIVE)
    brain = Brain(
        provider=provider,
        decider=decider,
        ring=ring,
        executor=executor,
        gate=gate,
        clock=clock,
        telemetry=tele,
        tasks=tasks,
        killswitch=killswitch,
        printer=out,
        cursor=cursor_position,
        ax_chain=None if sys.platform == "win32" else element_chain,
        # Keyboard lines after a terminal confirmation go back to the target
        # app first (issue #236).
        front_app=make_front_app(),
        config=BrainConfig(
            mode=ExecutionMode.DRIVE,
            max_turns=soft_turns,
            max_turns_hard=hard_turns,
            max_seconds=cfg.max_seconds,
            max_tokens=cfg.max_tokens,
            frames_per_turn=cfg.frames_per_turn,
            app_response_timeout_s=cfg.app_response_timeout_s,
            coordinate_space=cfg.coordinate_space,
            language=cfg.stt_language,
            show_events=not args.quiet,
        ),
    )

    # A cancelled transcription may release the last user of a retired pool.
    # Drain it before closing HTTP, even if a different teardown step fails.
    voice_task = None

    async def stop_voice() -> None:
        if voice_task is not None:
            voice_task.cancel()
            await asyncio.gather(voice_task, return_exceptions=True)

    cleanup.push_async_callback(stop_voice)
    if not args.no_tap:
        from .act.interrupt import UserInputMonitor

        loop = asyncio.get_running_loop()
        on_user_input = watch_user_input(brain, executor, loop)
        monitor = UserInputMonitor(
            killswitch,
            on_user_input=on_user_input if live else None,
            on_kill=lambda: loop.call_soon_threadsafe(out, "KILL SWITCH: Esc x2, stopping"),
        )
        cleanup.callback(monitor.stop)
        monitor.start()
        brain.user_idle = monitor.idle_for
        if monitor.error:
            out(f"warning: {monitor.error}; Esc x2 and user-input interruption are OFF")
            if live:
                out("refusing --live without the input monitor")
                return 2
        else:
            out(
                "input tap on: Esc twice within 1 s stops everything"
                + ("; your input pauses the agent" if live else "")
            )

    # Do not start collecting frames until the store, planner and input
    # monitor are ready. Register stop before starting the worker.
    cleanup.callback(capturer.stop)
    cleanup.callback(executor.release_all)
    capturer.start()
    task_text = args.text
    try:
        if args.voice or args.voice_file:
            from .audio.voice import TranscriptionFailed, VoiceDecisionFailed

            try:
                task_text = await _voice_start(args, cfg, decider, brain, out)
            except TranscriptionFailed as exc:
                out(
                    f"speech-to-text failed: {exc}; check the speech-to-text service, its key and the network. Nothing to do"
                )
                return 3
            except VoiceDecisionFailed:
                out(
                    "voice decision failed. Speech was transcribed, but the model could not tell "
                    "whether you were addressing StarDive. Check --decider and try again."
                )
                return 3
            except Exception as exc:
                out(f"voice input unavailable: {exc}")
                return 2
            if task_text is None:
                out("no utterance addressed to the agent; nothing to do")
                return 1
            voice_task = brain._voice_task  # type: ignore[attr-defined]
        if not task_text:
            out("nothing to do: pass --text or --voice/--voice-file")
            return 2
        # The database outlives this process. A new request owns its notes,
        # even if a previous command left an unfinished task active.
        request = tasks.add(task_text, activate=True)
        brain.note_task_id = request.id
        out(f"task: {task_text}")
        result = await brain.run(task_text)
    except KeyboardInterrupt:
        killswitch.trigger("Ctrl+C")
        raise
    else:
        # The planner can activate another task or finish this one explicitly.
        if result.status == "done" and (record := tasks.get(request.id)) and record.status != "done":
            tasks.done(request.id)

    # Release held input and stop capture before printing a potentially long report.
    await cleanup.aclose()

    if result.status == "unverified":
        out(
            f"result: unverified after {result.turns} turn(s), {result.commands} command(s); "
            f"model claimed: {result.summary}"
        )
        out(f"  why: {result.error}")
    else:
        out(
            f"result: {result.status} after {result.turns} turn(s), {result.commands} command(s)"
            + (f": {result.summary}" if result.summary else "")
            + (f" [{result.error}]" if result.error else "")
        )
    print(
        "\nPer-action clocks (ms): obs=observation net=transport inf=inference line=writing the line "
        "disp=dispatch app=app response fb=feedback"
    )
    print(timing_table(result.timings))
    cs = capturer.stats
    print(
        f"\ncapture: {cs['grabs']} grabs, {cs['kept']} kept by change gate, last grab {cs['grab_ms']} ms, "
        f"encode {cs['encode_ms']} ms" + (f", errors {cs['errors']} ({capturer.last_error})" if cs["errors"] else "")
    )
    print(f"log: {tele.path}")
    ok = {"done", "asked", "max_turns"}
    return 0 if result.status in ok else 1


async def _voice_start(args, cfg: Config, decider, brain, out):
    """Start the voice pipeline; return the first utterance addressed to us
    (possibly a partial, before the user finished speaking)."""
    from .audio import VoicePipeline, make_stt, mic_chunks, wav_chunks
    from .audio.stt import missing_key
    from .audio.voice import TranscriptionFailed, VoiceDecisionFailed
    from .audio.early import early_enabled

    if split_spec(cfg.stt)[0] == "off":
        # public #1220: refuse before recording anything.
        raise SystemExit(
            "speech-to-text: voice is off. Pass --stt with a speech model on this computer "
            "(sensevoice:small) or the hosted one you want."
        )
    try:
        stt = make_stt(cfg.stt, cfg)
    except ValueError as exc:  # unknown spec, or a local STT URL that is not loopback
        raise SystemExit(f"speech-to-text: {exc}") from None
    if missing_key(stt):
        # Listening without a key turns every utterance into a failure that a
        # live microphone never reports: refuse before recording anything.
        vendor = split_spec(stt.name)[0]
        if vendor == "raixis":
            raise SystemExit(
                f"Not signed in to Raixis for speech to text {stt.name}, so nothing was recorded. "
                "Run `stardive login`, pick another --stt, or run stardive doctor."
            )
        raise SystemExit(
            f"No key for speech to text {stt.name}, so nothing was recorded. Set "
            f"{KEY_ENV_FOR.get(vendor, 'an API key for ' + vendor)}, pick another --stt, or run stardive doctor."
        )
    first: asyncio.Future = asyncio.get_running_loop().create_future()

    def on_intent(text: str) -> None:
        out(f"voice intent: {text!r}")
        # A later request must not replace a final-only task as a correction.
        brain.task_from_partial = not pipe.final_only
        if not first.done():
            first.set_result(text)

    def on_final(text: str) -> None:
        out(f"voice final: {text!r}")
        brain.add_utterance(text)

    pipe = VoicePipeline(
        stt,
        decider,
        partial_every_s=cfg.partial_every_s,
        stt_language=getattr(cfg, "stt_language", ""),
        on_intent=on_intent,
        on_final=on_final,
        early=early_enabled(cfg),
    )
    source = wav_chunks(args.voice_file, realtime=True) if args.voice_file else mic_chunks()
    out(f"voice: {'file ' + args.voice_file if args.voice_file else 'microphone'} -> VAD -> {stt.name}")

    async def mic_with_feedback():
        # A microphone has no end of file. Report each kind of final failure
        # once while waiting for the first request, then let the user retry.
        warned_stt = warned_decision = False
        async for chunk in source:
            yield chunk
            if first.done():
                continue
            if not warned_stt and pipe.stt_failures:
                out(f"speech-to-text failed ({pipe.stt_failures[-1]}). Check --stt. Still listening.")
                warned_stt = True
            if not warned_decision and pipe.had_final_decision_failure:
                out(
                    "voice decision failed. StarDive could not tell if you were addressing it. "
                    "Check --decider. Still listening."
                )
                warned_decision = True

    async def run_pipe() -> None:
        try:
            async with aclosing(source):
                await pipe.run(source if args.voice_file else mic_with_feedback())
        except asyncio.CancelledError:
            first.cancel()
            raise
        except Exception as exc:
            if not first.done():
                first.set_exception(exc)
            elif not first.cancelled():
                out(f"voice input stopped: {exc}")
        else:
            if not first.done():
                if pipe.stt_failures:
                    # Speech was heard and could not be transcribed: not the
                    # same as silence (public issue #166).
                    n, reasons = len(pipe.stt_failures), ", ".join(dict.fromkeys(pipe.stt_failures))
                    first.set_exception(
                        TranscriptionFailed(
                            f"{stt.name} could not transcribe {n} utterance{'s' if n > 1 else ''} ({reasons})"
                        )
                    )
                elif pipe.had_final_decision_failure:
                    first.set_exception(VoiceDecisionFailed())
                else:
                    first.set_result(None)

    worker = asyncio.create_task(run_pipe())
    brain._voice_task = worker  # type: ignore[attr-defined]
    try:
        return await first
    except asyncio.CancelledError:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        raise


def cmd_run(args) -> int:
    cfg = _command_config(args)
    # A blank path is falsy below and would quietly fall back to the mic or --text.
    if args.voice_file is not None and not args.voice_file.strip():
        print("error: --voice-file requires a nonblank WAV path", file=sys.stderr)
        return 2
    if args.voice or args.voice_file:
        from freefall.audio import local_speech

        if local_speech.is_local(cfg.stt) and (why := local_speech.problem(cfg.stt)):
            print(f"error: {why}", file=sys.stderr)
            return 2
    if split_spec(cfg.provider)[0] == "fake":
        print(
            f"refusing run: {cfg.provider} is a scripted model that does not look at the screen. "
            "Pick a real model to run."
        )
        return 2
    if sys.platform == "win32" and args.no_tap:
        print("Windows live input requires the Esc and user-input hooks. Remove --no-tap.")
        return 2
    # Before the live confirmation and before capture starts.
    if not (args.voice or args.voice_file or (args.text or "").strip()):
        print("nothing to do: pass --text or --voice/--voice-file")
        return 2
    if _is_raixis_spec(cfg.provider) and not _require_cli_login():
        return 3
    if not args.yes_live:
        print("Drive mode moves your mouse and types on this computer. Esc twice stops it.")
        from .safety.terminal import ask_line

        try:
            answer = ask_line("Type 'live' to continue: ")
        except EOFError:
            print("aborted: no terminal to type the confirmation in; use --yes-live to skip it")
            return 2
        except Exception as exc:  # the flush failed: never read keys typed earlier
            print(f"aborted: could not clear the keys typed before the prompt ({exc})")
            return 2
        if answer.strip() != "live":
            print("aborted")
            return 2
    from .safety.acting import AgentActing

    try:
        return asyncio.run(_run_async(args, cfg))
    except KeyboardInterrupt:
        print("\nstopped (Ctrl+C); held keys released")
        return 130
    except AgentActing as exc:
        print(f"refusing --live: {exc}", file=sys.stderr)
        return 2


# ---------------------------------------------------------------------- replay
def cmd_replay(args) -> int:
    from .brain import timing_table
    from .clock import ActionTiming
    from .telemetry import RunRecordError, iter_run

    path = Path(args.run)
    if path.exists() and not path.is_dir() and not path.is_file():
        emit(f"cannot replay {path}: not a regular file", file=sys.stderr)
        return 1
    if path.is_dir():
        latest = max(
            (entry for entry in path.glob("*.jsonl") if entry.is_file()),
            key=lambda entry: (entry.stat().st_mtime_ns, entry.name),
            default=None,
        )
        if latest is None:
            emit(f"no runs in {path}")
            return 1
        path = latest
    events = []
    incomplete = False
    try:
        for event in iter_run(path):
            events.append(event)
    except RunRecordError as exc:
        if not exc.unterminated or not events:
            emit(f"cannot replay {path}: {exc}", file=sys.stderr)
            return 1
        incomplete = True
        emit(
            f"warning: {path}: {exc} at the end of the log; showing complete records only",
            file=sys.stderr,
        )
    except OSError as exc:
        emit(f"cannot replay {path}: {exc.strerror}", file=sys.stderr)
        return 1
    timings = []
    emit(f"replay {path}")
    for ev in events:
        kind = ev["type"]
        if kind == "session":
            emit(f"session: provider={ev.get('provider')} decider={ev.get('decider')} live={ev.get('live')}")
        elif kind == "turn":
            emit(f"[{ev['t']:7.3f}] turn {ev['turn']} frame #{ev['frame_seq']}")
        elif kind == "turn_done":
            for line in (ev.get("text") or "").splitlines():
                if line.strip():
                    emit(f"           | {line}")
        elif kind == "timing":
            fields = {k: ev.get(k) for k in ActionTiming.__dataclass_fields__}
            timings.append(ActionTiming(**fields))
        elif kind == "run_done":
            emit(f"[{ev['t']:7.3f}] {ev['status']}: {ev.get('summary', '')}")
    if timings:
        emit("\n" + timing_table(timings))
    return 1 if incomplete else 0


# ----------------------------------------------------------------------- bench
def cmd_bench(args) -> int:
    if args.target == "live" and sys.platform == "win32":
        print("bench live requires the macOS app", file=sys.stderr)
        return 2
    if args.target == "live":
        from freefall.bench_live import bench_live

        cfg = _command_config(args)
        specs = (args.live_provider, args.planner)
        if raixis_auth.is_official_build() and not all(raixis_auth.is_raixis_provider(s) for s in specs):
            raise ConfigError(raixis_auth.RAIXIS_ONLY_ERROR)
        if any(_is_raixis_spec(s) for s in specs) and not _require_cli_login():
            return 3
        try:
            return asyncio.run(bench_live(args, cfg))
        except KeyboardInterrupt:
            return 130
    if args.n < 1:
        raise ConfigError("bench capture: -n must be positive")

    from freefall.capture.backends import make_backend
    from freefall.capture.displays import pick_display
    from freefall.capture.gate import encode_jpeg

    cfg = _command_config(args)
    if args.provider is not None:
        # The benchmark pings the literal flag after measuring capture. Validate
        # that exact value now, even if a desktop profile changed cfg.provider.
        from .providers import parse_provider_spec

        if raixis_auth.is_official_build() and not raixis_auth.is_raixis_provider(args.provider):
            raise ConfigError(raixis_auth.RAIXIS_ONLY_ERROR)
        parse_provider_spec(args.provider)
        if _is_raixis_spec(args.provider) and not _require_cli_login():
            return 3
    try:
        display = pick_display(cfg.display)
        backend = make_backend(args.capture_backend, cfg.exclude_bundle_ids)
    except Exception as exc:
        print(f"capture unavailable: {exc}", file=sys.stderr)
        return 2
    grabs, encs, sizes = [], [], []
    for _ in range(args.n):
        t0 = time.perf_counter()
        img = backend.grab(display, cfg.max_edge)
        t1 = time.perf_counter()
        jpeg = encode_jpeg(img, cfg.jpeg_quality)
        t2 = time.perf_counter()
        grabs.append((t1 - t0) * 1000)
        encs.append((t2 - t1) * 1000)
        sizes.append(len(jpeg))
    print(
        f"capture {backend.name}: {img.width}x{img.height}, grab median {median(grabs):.1f} ms, "
        f"jpeg q{cfg.jpeg_quality} median {median(encs):.1f} ms, {int(median(sizes)) // 1024} KB"
    )
    if args.provider:
        for _ in range(args.provider_n):
            _, message = asyncio.run(_ping(args.provider, cfg))
            emit(f"{args.provider}: {message}")
    return 0


# ---------------------------------------------------------------------- models
def cmd_models(args) -> int:
    """Public OpenRouter and Vercel model catalogs, no key sent."""
    if raixis_auth.is_official_build():
        emit(f"error: {raixis_auth.RAIXIS_ONLY_ERROR}", file=sys.stderr)
        return 2
    from . import catalog

    cfg = _config_from_args(args)
    try:
        cat = catalog.load(args.catalog_vendor, cfg, refresh=args.refresh)
    except (catalog.CatalogError, ValueError) as exc:
        emit(f"error: {exc}", file=sys.stderr)
        return 1
    models = cat.filtered(vision=args.vision, tools=args.tools)
    if args.json:
        emit(json.dumps(catalog.to_json(cat, models), indent=1))
        return 0
    wants = " and ".join(w for w, on in (("take images", args.vision), ("call tools", args.tools)) if on)
    emit(
        f"{cat.vendor} models{' that ' + wants if wants else ''}: {len(models)} of {len(cat.models)} "
        f"(catalog from {cat.date}, {cat.source})"
    )
    for m in models:
        mark = "  tested with StarDive" if m.tested else ""
        caps = ",".join(c for c, on in (("images", m.vision), ("tools", m.tools)) if on) or "-"
        emit(f"  {cat.vendor}:{m.id:<48} {caps:<13}{mark}")
    if not args.vision or not args.tools:
        emit(f"StarDive needs both: stardive models --provider {cat.vendor} --vision --tools")
    return 0


# ------------------------------------------------------------------------ main
STT_LANGUAGE_HELP = (
    "spoken language as an ISO 639-1 code (es, fr, de, pt-BR, ar, hi, zh, ja, ko, ru ...) "
    "or auto (default): sent to speech-to-text and named in the planner prompt"
)


class _ExactArgs(argparse.ArgumentParser):
    """No flag abbreviations: `--yes` is not `--yes-live` and `--no-c` is not
    `--no-confirm` (public #63: a shortened flag could turn a run's checks off
    past a rule that looks for the full name). Subcommands inherit it, since
    argparse builds them from the parent's class."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)


def build_parser() -> argparse.ArgumentParser:
    official = raixis_auth.is_official_build()
    p = _ExactArgs(
        prog="stardive",
        description="StarDive | Desktop assistance with voice and screen context.",
        epilog="Sign in with stardive login to use Raixis credits."
        if official
        else "Use a local model or a provider API key. Check your setup with stardive doctor.",
    )
    p.add_argument("--version", action="version", version=f"stardive {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    def key_env(sp):
        sp.add_argument(
            "--key-env",
            action="append",
            metavar="VENDOR=ENV",
            help=argparse.SUPPRESS if official else "read VENDOR's key from environment variable ENV",
        )

    def common(sp):
        sp.add_argument("--config", help="TOML config path")
        key_env(sp)
        sp.add_argument("--display", type=int, help="0 = display under cursor (default), N = Nth display")
        sp.add_argument(
            "--exclude-app", action="append", metavar="BUNDLE_ID", help="hide an app from capture (macOS only)"
        )
        sp.add_argument("--capture-backend", default="auto", choices=["auto", "sck", "mss"])

    r = sub.add_parser("run", help="run the agent loop")
    common(r)
    provider_help = (
        f"Raixis model spec, default {RAIXIS_SEED}" if official else f"vendor:model, default {Config().provider}"
    )
    r.add_argument("--provider", help=provider_help)
    r.add_argument(
        "--decider",
        help=f"structured:{RAIXIS_SEED} | local" if official else "local | structured:<vendor:model>",
    )
    r.add_argument("--text", help="task text")
    r.add_argument("--voice", action="store_true", help="listen on the microphone")
    r.add_argument("--voice-file", help="use a 16-bit WAV file as the microphone")
    r.add_argument(
        "--stt",
        help=f"{RAIXIS_SEED} or on-device sensevoice:small / whisper-local / off"
        if official
        else "speech-to-text spec, e.g. sensevoice:small, whisper-local, openai:gpt-4o-mini-transcribe or off",
    )
    r.add_argument("--stt-language", metavar="CODE", help=STT_LANGUAGE_HELP)
    r.add_argument("--live", action="store_true", default=True, help="inject real input (default)")
    r.add_argument("--yes-live", action="store_true", help="skip the interactive live-mode confirmation")
    r.add_argument("--max-turns", type=int, help="turn limit (default: 10)")
    r.add_argument("--fps", type=float)
    r.add_argument("--runs-dir")
    r.add_argument("--no-tap", action="store_true", help="disable the input monitor (non-Windows only)")
    r.add_argument(
        "--no-confirm", action="store_true", help="never ask before sending, deleting, paying or entering credentials"
    )
    r.add_argument("--quiet", action="store_true", help="hide mapped OS events")
    r.set_defaults(func=cmd_run)

    d = sub.add_parser("doctor", help="check permissions, model access and local setup")
    common(d)
    d.add_argument(
        "--ping",
        action="store_true",
        help="send a tiny request to Raixis (credits may apply)"
        if official
        else "send tiny requests to available providers (charges may apply)",
    )
    d.add_argument("--ping-spec", action="append", help="model spec to ping (repeatable)")
    d.add_argument("--stt", help="check this speech-to-text spec instead of the configured one (e.g. sensevoice:small)")
    d.add_argument("--stt-language", metavar="CODE", help=STT_LANGUAGE_HELP)
    d.set_defaults(func=cmd_doctor)

    m = sub.add_parser("models", help=argparse.SUPPRESS if official else "list public OpenRouter or Vercel models")
    m.add_argument("--config", help="TOML config path")
    m.add_argument(
        "--provider",
        dest="catalog_vendor",
        choices=["openrouter", "vercel"],
        required=not official,
        help=argparse.SUPPRESS if official else "model catalog",
    )
    m.add_argument("--vision", action="store_true", help="only models that take images")
    m.add_argument("--tools", action="store_true", help="only models that call tools")
    m.add_argument("--json", action="store_true", help="machine-readable output for the app")
    m.add_argument("--refresh", action="store_true", help="bypass the 24-hour cache")
    m.set_defaults(func=cmd_models)

    rp = sub.add_parser("replay", help="print a recorded run (JSONL) with its timing table")
    rp.add_argument("run", nargs="?", default="runs", help="run file or runs/ directory (latest)")
    rp.set_defaults(func=cmd_replay)

    b = sub.add_parser("bench", help="measure capture and model latency, or Live mode vs the planner (bench live)")
    common(b)
    b.add_argument("target", nargs="?", default="capture", choices=["capture", "live"])
    b.add_argument("-n", type=int, default=10, help="number of capture samples for the medians (positive, default 10)")
    b.add_argument("--provider", help=provider_help)
    b.add_argument("--provider-n", type=int, default=3)
    lb = b.add_argument_group("bench live (FixtureApp, background mode, scripted WAV request)")
    lb.add_argument("--runs", type=int, default=10)
    lb.add_argument("--modes", default="live,planner", help="comma list: live, planner")
    lb.add_argument(
        "--clients",
        default="headless",
        help="comma list: headless, overlay (the client with the companion overlay the app shows)",
    )
    lb.add_argument("--live-provider", default=RAIXIS_SEED if official else "gemini-live:gemini-live-1")
    lb.add_argument(
        "--planner",
        default=RAIXIS_SEED if official else "gemini-computer-use:gemini-3.5-flash-lite",
        help="provider for the planner loop",
    )
    lb.add_argument("--decider", help="decider for the safety gate and check (default from config)")
    lb.add_argument("--stt", help="speech-to-text for the planner path")
    lb.add_argument(
        "--client", "--freefall", dest="freefall", help="path to the native client (default app/build/stardive-client)"
    )
    lb.add_argument("--fixture", help="path to FixtureApp.app (default app/build/FixtureApp.app)")
    lb.add_argument("--wav", help="complete, nonempty 16-bit mono request WAV; default: generated with `say`")
    lb.add_argument("--timeout", type=float, default=40.0, help="seconds per run")
    lb.add_argument("--pause", type=float, default=2.0, help="seconds between runs")
    lb.add_argument("--out-dir", help="logs and results.json (default: a temp dir)")
    lb.add_argument("--json", help="also copy results.json here")
    b.set_defaults(func=cmd_bench)
    serve = sub.add_parser("serve", help="listen for v1 app sessions")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument(
        "--allow-remote",
        action="store_true",
        help="allow listening on a non-loopback host (requires FREEFALL_OWNER_TOKEN)",
    )
    serve.add_argument("--provider", help=provider_help)
    key_env(serve)
    for key in ("decider", "stt", "config"):
        serve.add_argument("--" + key)
    serve.add_argument(
        "--app-provider",
        metavar="SPEC",
        help="the app's model choice",
    )
    serve.add_argument("--stt-language", metavar="CODE", help=STT_LANGUAGE_HELP)
    serve.add_argument("--runs-dir", help="write a JSONL timing log per app session here (local only)")
    serve.add_argument("--pointer", help="pointer lane for `point` lines: dexter or dexter:ws://host:port/ws")
    serve.add_argument(
        "--only-named-hosted",
        action="store_true",
        help="use a hosted safety checker or speech-to-text only when you named it (config file, "
        "FREEFALL_DECIDER / FREEFALL_STT or --decider / --stt), never just because its key is set",
    )
    serve.add_argument("--self-test", action="store_true", help=argparse.SUPPRESS)
    serve.set_defaults(func=cmd_serve)
    mic = sub.add_parser("mic-calibrate", help="Manage per-microphone acoustic calibration")
    mic.set_defaults(func=cmd_mic_calibrate)
    commands = mic.add_subparsers(dest="action", required=True)
    for name in ("status", "select", "set-mode", "calibrate", "delete"):
        command = commands.add_parser(name)
        command.add_argument("--mic-uid", required=name in ("select", "calibrate", "delete"))
        command.add_argument("--mic-name", default="")
        if name == "set-mode":
            command.add_argument("mode")
        if name == "calibrate":
            command.add_argument("--rate", default="24000")
            command.add_argument("--ambient-seconds", default="3")
            command.add_argument("--also-enroll-speaker", action="store_true")
    report = commands.add_parser("report")
    report.add_argument("--days", default="7")
    report.add_argument("--json", action="store_true")

    speaker = sub.add_parser("speaker-profile", help="Manage the optional Mac voiceprint")
    speaker.set_defaults(func=cmd_speaker_profile)
    actions = speaker.add_subparsers(dest="action", required=True)
    for action in ("status", "prepare", "delete"):
        actions.add_parser(action)
    actions.add_parser("toggle").add_argument("value", choices=("on", "off"))
    actions.add_parser("enroll").add_argument("--rate", type=int, choices=(24000, 16000), default=24000)

    speech = sub.add_parser("speech-model", help="on-device speech-to-text: download, check or remove the model")
    speech.add_argument("action", choices=["install", "status", "remove"])
    speech.add_argument(
        "model",
        nargs="?",
        default="sensevoice:small",
        choices=["sensevoice:small", "qwen3-asr:1.7b"],
    )
    speech.set_defaults(func=cmd_speech_model)
    mcp = sub.add_parser("mcp", help="expose local brain tools over stdio or HTTP")
    mcp.add_argument("--http", metavar="127.0.0.1:8766", type=_mcp_http)
    mcp.set_defaults(func=cmd_mcp)
    from .update import add_parser as add_update_parser

    add_update_parser(sub)  # stardive update check|download (design: src/freefall/update.py)

    notes = sub.add_parser("notes", help="per-app notes: instructions the model follows in one app only")
    notes.add_argument("--config", help="TOML config path")
    notes.add_argument("--json", action="store_true", help="one JSON object (StarDive.app reads it)")
    nsub = notes.add_subparsers(dest="notes_cmd")
    nsub.add_parser("list", help="show every app's notes (the default)")
    na = nsub.add_parser("add", help='add a note for an app: stardive notes add Mail "Sign emails with Best, Sam"')
    na.add_argument("app")
    na.add_argument("text")
    nu = nsub.add_parser("update", help="replace one note for an app by 0-based index")
    nu.add_argument("app")
    nu.add_argument("index", type=int)
    nu.add_argument("text")
    nrl = nsub.add_parser("remove-line", help="forget one note for an app by 0-based index")
    nrl.add_argument("app")
    nrl.add_argument("index", type=int)
    nr = nsub.add_parser("remove", help="forget every note for an app")
    nr.add_argument("app")
    for command in (nu, nrl, nr):
        command.add_argument(
            "--if-version", metavar="HEX", help="only change the displayed version of this app's notes"
        )
    nsub.add_parser("clear", help="forget all notes for all apps")
    notes.set_defaults(func=cmd_notes)

    login = sub.add_parser("login", help="register or sign in to a Raixis account in the browser")
    login.add_argument("--no-browser", action="store_true", help="print the sign-in URL without opening a browser")
    login.add_argument("--json", action="store_true", help="machine-readable JSON output")
    login.set_defaults(func=cmd_login)

    logout_p = sub.add_parser("logout", help="sign out of the saved Raixis account")
    logout_p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    logout_p.set_defaults(func=cmd_logout)

    whoami = sub.add_parser("whoami", help="show the signed-in Raixis account and credit balance")
    whoami.add_argument("--json", action="store_true", help="machine-readable JSON output")
    whoami.set_defaults(func=cmd_whoami)

    feedback = sub.add_parser("feedback", help="submit feedback to Raixis (reads JSON payload from stdin with --stdin)")
    feedback.add_argument("--stdin", action="store_true", help="read a JSON payload object from stdin")
    feedback.add_argument("--category", default="functional", help="feedback category")
    feedback.add_argument("--title", default="", help="short feedback title")
    feedback.add_argument("--description", default="", help="feedback details")
    feedback.add_argument("--email", default="", help="reply email (defaults to signed-in account email)")
    feedback.add_argument("--image", action="append", default=[], help="optional PNG/JPEG/WebP screenshot path")
    feedback.add_argument("--json", action="store_true", help="machine-readable JSON output")
    feedback.set_defaults(func=cmd_feedback)

    funnel = sub.add_parser("funnel", help="report a privacy-safe desktop activation funnel step to Raixis")
    funnel.add_argument("stage", choices=["first_command_sent", "permissions_granted", "share_selected"])
    funnel.add_argument("--mode", choices=["drive", "background"], default=None, help="optional coarse execution mode")
    funnel.add_argument("--json", action="store_true", help="machine-readable JSON output")
    funnel.set_defaults(func=cmd_funnel)
    return p


def _running_apps() -> list[tuple[str, str]]:
    """(bundle file name, name macOS shows) for each running app; empty off
    macOS or without AppKit."""
    if sys.platform != "darwin":
        return []
    try:
        from AppKit import NSWorkspace
    except Exception:
        return []
    out = []
    for running in NSWorkspace.sharedWorkspace().runningApplications():
        shown, url = running.localizedName(), running.bundleURL()
        if shown and url is not None:
            out.append((str(url.lastPathComponent()), str(shown)))
    return out


def cmd_notes(args) -> int:
    from .app_notes import MAX_APPS, MAX_CHARS, MAX_LINES, AppNotes, AppNotesError, shown_name_hint

    try:
        cfg = _config_from_args(args)
    except ConfigError as exc:
        if not getattr(args, "json", False):
            raise
        # StarDive.app shows this line in Settings instead of a silent failure.
        message = f"The brain's config file has an error, so notes cannot be read or changed until it is fixed: {exc}"
        print(json.dumps({"ok": False, "error": message, "app": None, "apps": {}, "enabled": True}))
        return 2
    store = AppNotes.in_data_dir(cfg.data_dir)
    if getattr(args, "json", False):
        return _notes_json(args, cfg, store)
    try:
        match args.notes_cmd or "list":
            case "add":
                app, lines = store.add(args.app, args.text)
                print(f"{app}: {len(lines)} of {MAX_LINES} notes")
                if shown := shown_name_hint(app, _running_apps()):
                    print(
                        f'note: macOS shows this app as "{shown}" here, and notes are matched by that name, '
                        f'so these will not be used. Add them under it: stardive notes add "{shown}" "..."',
                        file=sys.stderr,
                    )
            case "update":
                app, lines = store.update_line(args.app, args.index, args.text, if_version=args.if_version)
                print(f"{app}: updated note #{args.index + 1} ({len(lines)} of {MAX_LINES})")
            case "remove-line":
                app, lines = store.remove_line(args.app, args.index, if_version=args.if_version)
                print(f"{app}: {len(lines)} of {MAX_LINES} notes remaining")
            case "remove":
                app = store.remove(args.app, if_version=args.if_version)
                if app is None:
                    print(f"no notes for {args.app.strip()}")
                    return 1
                print(f"removed the notes for {app}")
            case "clear":
                store.clear()
                print("removed all app notes")
            case _:
                notes = store.all()
                if not notes:
                    print('no app notes yet: stardive notes add <App> "<note>"')
                for app, lines in notes.items():
                    print(f"{app}:")
                    for line in lines:
                        print(f"  - {line}")
                print(
                    f"(up to {MAX_APPS} apps, {MAX_LINES} notes each, {MAX_CHARS} characters per note; "
                    f"stored in {store.path})"
                )
                if not cfg.app_notes:
                    print("note: app_notes is off in the config, so these are not sent to the model")
    except AppNotesError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"error: cannot change app notes: {exc.strerror or exc}", file=sys.stderr)
        return 2
    return 0


def _notes_json(args, cfg, store) -> int:
    """One JSON object for StarDive.app (Settings > Privacy): the outcome, the
    app name the notes are stored under, every app's notes, and whether notes
    are sent at all. Exit 0 when the action worked. ASCII only (\\u escapes,
    which Swift decodes): the output survives any locale's stdout encoding."""
    from .app_notes import AppNotesError

    out: dict[str, object] = {"ok": True, "error": None, "app": None, "apps": {}, "enabled": bool(cfg.app_notes)}
    try:
        match args.notes_cmd or "list":
            case "add":
                out["app"], _ = store.add(args.app, args.text)
            case "update":
                out["app"], _ = store.update_line(args.app, args.index, args.text, if_version=args.if_version)
            case "remove-line":
                out["app"], _ = store.remove_line(args.app, args.index, if_version=args.if_version)
            case "remove":
                out["app"] = store.remove(args.app, if_version=args.if_version)
                if out["app"] is None:
                    out.update(ok=False, error=f"no notes for {args.app.strip()}")
            case "clear":
                store.clear()
    except AppNotesError as exc:
        out.update(ok=False, error=str(exc))
    except OSError as exc:
        out.update(ok=False, error=f"cannot change app notes: {exc.strerror or exc}")
    try:
        out["apps"] = store.all()  # what is stored now, also after a refused change
    except AppNotesError as exc:
        out.update(ok=False, error=out["error"] or str(exc))
    print(json.dumps(out, ensure_ascii=True))
    return 0 if out["ok"] else 1


def serve_notes(cfg: Config) -> list[str]:
    """Adjust cfg for an unattended brain and say what changed, in plain words."""
    notes = list(cfg.kept_local)  # public #1220, applied by load_config
    if not _vendor_has_key(cfg, cfg.decider):
        if _is_raixis_spec(cfg.decider):
            notes.append(f"safety checker {cfg.decider} is not signed in to Raixis, using the offline 'local' checker")
        else:
            notes.append(f"safety checker {cfg.decider} has no key, using the offline 'local' checker")
        cfg.decider = "local"
    if (
        _key_vendor(cfg.provider) == "deepseek"
        and not _vendor_has_key(cfg, cfg.stt)
        and _vendor_has_key(cfg, cfg.provider)
    ):
        # Only when DeepSeek is the planner: it already gets the screen, so
        # voice never goes to a company the app did not name.
        notes.append(f"speech-to-text {cfg.stt} has no key, using deepseek:asr")
        cfg.stt = "deepseek:asr"
    if (
        is_ark_live_spec(cfg.provider)
        and "stt" not in cfg.named
        and cfg.stt != cfg.provider
        and cfg.stt == Config().stt
        and _vendor_has_key(cfg, cfg.provider)
        and not _vendor_has_key(cfg, cfg.stt)
    ):
        # Doubao Seed models and Ark endpoints share the configured Ark key for audio input.
        notes.append(f"speech-to-text {cfg.stt} has no key, using {cfg.provider}")
        cfg.stt = cfg.provider
    if not _vendor_has_key(cfg, cfg.stt):
        # As the checker above: a speech-to-text without its key is never
        # reported in session.created as a company the app must name (public
        # #1250), and push to talk says to pick a speech model instead.
        if _is_raixis_spec(cfg.stt):
            notes.append(
                f"speech-to-text {cfg.stt} is not signed in to Raixis, so push to talk is off until you "
                "sign in (`stardive login`) or pick a speech model on this computer"
            )
        else:
            notes.append(
                f"speech-to-text {cfg.stt} has no key, so push to talk is off until you pick a speech model "
                "on this computer or give it its key"
            )
        cfg.stt = "off"
    from_app = os.environ.get(APP_KEYS_ENV)
    key_vendor = _key_vendor(cfg.provider)
    if not _vendor_has_key(cfg, cfg.provider):
        if _is_raixis_spec(cfg.provider):
            notes.append(
                f"model {cfg.provider} needs a Raixis login: tasks will fail until you sign in (`stardive login`)"
            )
        else:
            env = KEY_ENV_FOR.get(key_vendor or "", f"a {key_vendor} key")
            if from_app is not None:
                notes.append(
                    f"model {cfg.provider} needs {env}, which is not saved in StarDive.app: tasks will fail "
                    "until you paste it in Settings > Models or pick another model"
                )
            elif sys.platform == "win32":
                notes.append(
                    f"model {cfg.provider} needs {env}, which is not set. Tasks will fail until you add "
                    f"{env} to your user environment variables and restart both the brain and StarDive, "
                    "or pick another model."
                )
            else:
                note = (
                    f"model {cfg.provider} needs {env}, which is not set: tasks will fail until you export "
                    f"{env}=... before starting this brain, or pick another model."
                )
                if sys.platform == "darwin":
                    note += " Keys saved in StarDive.app reach only the brain the app starts"
                notes.append(note)
    elif _is_raixis_spec(cfg.provider):
        notes.append(f"model {cfg.provider} uses saved Raixis session")
    elif key_vendor is not None:
        src = cfg.api_key_source(key_vendor)
        supplied = set(filter(None, (from_app or "").split(",")))
        where = "from StarDive.app (Keychain)" if src in supplied else "from this environment"
        notes.append(f"model {cfg.provider} uses {src}, {where}")
    from .audio.stt import LOCAL_VENDOR, LocalURLError, language_name, loopback_url

    if split_spec(cfg.stt)[0] == LOCAL_VENDOR:
        try:
            notes.append(
                f"speech-to-text {cfg.stt} at {loopback_url(cfg.base_url_unchecked(LOCAL_VENDOR))}: "
                "audio stays on this Mac"
            )
        except LocalURLError as exc:
            notes.append(f"speech-to-text {cfg.stt} is refused: {exc}")
    if cfg.stt_language:
        notes.append(f"spoken language: {language_name(cfg.stt_language)} ({cfg.stt_language})")
    return notes


def interpreter_line(executable: str | None = None, prefix: str | None = None, base_prefix: str | None = None) -> str:
    """One startup line naming the Python that runs this brain, so a log shows
    whether the app used its bundled runtime, a venv, or another Python."""
    import platform

    exe = executable or sys.executable
    prefix = prefix or sys.prefix
    base_prefix = base_prefix or sys.base_prefix
    p = Path(prefix)
    # The Windows desktop installer extends the MSI stage. Both ship
    # the same launcher next to brain/, even if a manifest is present.
    if (
        prefix == base_prefix
        and p.name == "python"
        and p.parent.name == "brain"
        and (p.parent.parent / "stardive-brain.cmd").is_file()
    ):
        origin = "bundled in StarDive for Windows"
    elif p.name == "python" and p.parent.name == "brain" and (p.parent / "manifest.json").exists():
        origin = "bundled in StarDive.app"
    elif prefix != base_prefix:
        origin = f"venv {prefix}"
    elif p.name == "python" and (p.parent / "AppRun").is_file() and (p.parent / "usr/bin/stardive-linux").is_file():
        origin = "bundled in StarDive AppImage"
    else:
        origin = "not bundled"
    return f"brain python: {exe} (Python {platform.python_version()}, {origin})"


def _watch_windows_stdin_pipe() -> bool:
    """Drain a Windows stdin pipe via non-blocking PeekNamedPipe until EOF.

    Returns True if stdin was a Windows pipe (and has now closed), or False
    when stdin is not a pipe (caller falls back to regular blocking read).
    A blocking synchronous ReadFile/os.read on an open Windows anonymous pipe
    holds the kernel synchronous file-object lock, which deadlocks DLL
    initializers (e.g. NumPy/OpenBLAS calling GetFileType(stdin) during import).
    """
    import ctypes
    from ctypes import wintypes
    import msvcrt

    FILE_TYPE_PIPE = 3
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetFileType.argtypes = [wintypes.HANDLE]
    k32.GetFileType.restype = wintypes.DWORD
    k32.PeekNamedPipe.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    k32.PeekNamedPipe.restype = wintypes.BOOL
    k32.ReadFile.argtypes = [
        wintypes.HANDLE,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.LPVOID,
    ]
    k32.ReadFile.restype = wintypes.BOOL

    try:
        handle = wintypes.HANDLE(msvcrt.get_osfhandle(sys.stdin.fileno()))
    except (OSError, ValueError):
        return False
    if k32.GetFileType(handle) != FILE_TYPE_PIPE:
        return False

    buf = ctypes.create_string_buffer(4096)
    avail = wintypes.DWORD(0)
    nread = wintypes.DWORD(0)
    while True:
        if not k32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(avail), None):
            return True
        if avail.value > 0:
            to_read = min(4096, avail.value)
            if not k32.ReadFile(handle, buf, to_read, ctypes.byref(nread), None) or nread.value == 0:
                return True
        else:
            time.sleep(0.05)


def exit_with_app(stdin=None) -> None:
    """StarDive.app keeps our stdin open; when the app goes away (even a crash
    or force quit) stdin closes and the brain it started exits with it, so a
    stale brain with old keys never outlives the app."""
    import functools
    import signal
    import threading

    # The real stdin is read through its file descriptor: a thread blocked in
    # sys.stdin.buffer.read() holds the buffer's lock, and a brain that shuts
    # down cleanly then aborts with "Fatal Python error: could not acquire
    # lock for <stdin> at interpreter shutdown" (public #1931).
    use_win_pipe = stdin is None and sys.platform == "win32"
    read = stdin.read if stdin is not None else functools.partial(os.read, sys.stdin.fileno())

    def watch():
        try:
            if not (use_win_pipe and _watch_windows_stdin_pipe()):
                while read(4096):
                    pass
        except (OSError, ValueError):
            pass
        # Started here, not only by the SIGTERM handler: a loop stuck in a
        # blocking call never runs that handler, and nobody else stops a
        # brain whose app has gone (public #1931).
        hard_stop_after(TERM_GRACE_S)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=watch, name="exit-with-app", daemon=True).start()


# How long a brain asked to stop with SIGTERM may take to shut down before it
# exits anyway. The app sends SIGKILL after 3 s; a brain whose app went away
# (exit_with_app) has nobody else to stop it.
TERM_GRACE_S = 5.0


def hard_stop_after(seconds: float) -> None:
    """Exit `seconds` from now even if shutdown hangs, so a brain asked to stop
    never outlives its app (the guarantee exit_with_app gives)."""
    import threading

    def stop():
        time.sleep(seconds)
        os._exit(143)

    threading.Thread(target=stop, name="hard-stop", daemon=True).start()


async def until_terminated(coro):
    """Run `coro`; on POSIX the first SIGTERM cancels it the way Ctrl+C does, so
    serve closes its sessions and removes its control socket (public #1931).
    The Mac app stops its brain with SIGTERM, and exit_with_app sends one when
    the app goes away; by default SIGTERM killed the brain before any cleanup.
    A second SIGTERM kills at once, and hard_stop_after bounds a hung shutdown."""
    import signal

    task = asyncio.ensure_future(coro)
    if sys.platform == "win32":
        return await task
    loop = asyncio.get_running_loop()
    terminated = False

    def on_sigterm():
        nonlocal terminated
        terminated = True
        loop.remove_signal_handler(signal.SIGTERM)  # the default again: a second one kills
        hard_stop_after(TERM_GRACE_S)
        task.cancel()

    loop.add_signal_handler(signal.SIGTERM, on_sigterm)
    try:
        return await task
    except asyncio.CancelledError:
        if terminated and task.cancelled():
            return None
        raise
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


def cmd_serve(args):
    from freefall.config import _is_loopback
    from freefall.server import OWNER_TOKEN_ENV, serve

    cfg = _command_config(args)
    # A port outside 0-65535 reaches bind() as an OverflowError traceback, and
    # a host that cannot be resolved reaches it as socket.gaierror: both are
    # values the user typed, so validate them before login/startup.
    if not 0 <= args.port <= 65535:
        print(f"error: port must be 0-65535, got {args.port}", file=sys.stderr)
        return 2
    try:
        addr_infos = socket.getaddrinfo(args.host, args.port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        print(f"error: cannot listen on {args.host}:{args.port}: {exc.strerror or exc}", file=sys.stderr)
        return 2
    resolved_hosts = [info[4][0] for info in (addr_infos or ()) if info and len(info) >= 5 and info[4]]
    is_loopback_target = _is_loopback(args.host) and (
        not resolved_hosts or all(_is_loopback(addr) for addr in resolved_hosts)
    )
    if not is_loopback_target:
        if not getattr(args, "allow_remote", False):
            print(
                f"error: refusing to listen on non-loopback host {args.host!r} without --allow-remote",
                file=sys.stderr,
            )
            return 2
        owner_token = os.environ.get(OWNER_TOKEN_ENV, "").strip()
        if not owner_token or len(owner_token) < 32:
            print(
                f"error: --allow-remote requires {OWNER_TOKEN_ENV} (at least 32 characters)",
                file=sys.stderr,
            )
            return 2
    if _is_raixis_spec(cfg.provider) and not _require_cli_login():
        return 3
    if getattr(args, "runs_dir", None):
        cfg.log_sessions = True
    if getattr(args, "only_named_hosted", False):
        from freefall.safety.egress import keep_unnamed_local

        cfg.kept_local += keep_unnamed_local(cfg, "this brain sends data only to hosted services you named")
    print(interpreter_line(), flush=True)
    if cfg.provider_note:
        print(f"note: {cfg.provider_note}", flush=True)
    for note in serve_notes(cfg):
        print(f"note: {note}", flush=True)
    if os.environ.get("FREEFALL_EXIT_WITH_APP") == "1":
        if sys.platform == "win32" and os.environ.get("STARDIVE_DESKTOP_UI") == "1":
            from .server import windows_ui

            windows_ui.start()
        else:
            exit_with_app()
    from .audio import local_speech

    if local_speech.is_local(cfg.stt):
        local_speech.preload(
            cfg.stt, report=lambda why: print(f"note: push to talk will not work yet. {why}", flush=True)
        )
    if cfg.pointer and cfg.pointer.strip().lower() not in ("off", "none"):
        from .point import PointerError, pointer_url

        try:
            print(
                f"pointer lane: {cfg.pointer} at {pointer_url(cfg.pointer, cfg)} "
                "(used only by clients with a target app)",
                flush=True,
            )
        except PointerError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    # A port outside 0-65535 reaches bind() as an OverflowError traceback, and
    # a host that cannot be resolved reaches it as socket.gaierror: both are
    # values the user typed, so say which one is wrong instead of crashing.
    if not 0 <= args.port <= 65535:
        print(f"error: port must be 0-65535, got {args.port}", file=sys.stderr)
        return 2

    def announce(host: str, port: int) -> None:
        # An IPv6 literal needs brackets in the client's URL, but not in the bind address.
        url_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
        print(
            f"brain listening on ws://{url_host}:{port}/v1/session (provider={cfg.provider} decider={cfg.decider})",
            flush=True,
        )

    try:
        asyncio.run(until_terminated(serve(args.host, args.port, cfg, on_ready=announce)))
    except OSError as exc:
        # 48 on macOS, 98 on Linux; Windows sockets report WSAEADDRINUSE (10048).
        if exc.errno in (errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", 10048)):
            check = f"netstat -ano | findstr :{args.port}" if sys.platform == "win32" else f"lsof -i :{args.port}"
            print(
                f"error: port {args.port} is already in use. Another brain may be running "
                f"(check with: {check}), or pass --port.",
                file=sys.stderr,
            )
            return 2
        if exc.errno is None and "AF_UNIX" in str(exc):
            print("error: unable to bind the local control socket. Check the home directory path.", file=sys.stderr)
            return 2
        if isinstance(exc, socket.gaierror) or exc.errno == errno.EADDRNOTAVAIL:
            print(f"error: cannot listen on {args.host}:{args.port}: {exc.strerror or exc}", file=sys.stderr)
            return 2
        raise
    except KeyboardInterrupt:
        return 0


def _mic_enroll(pcm):
    from importlib.util import find_spec

    from .audio import speaker_embedding as speaker
    from .audio.speaker_profile import MacSpeakerProfileStore

    try:
        root = speaker.default_speaker_models_root()
        if not find_spec("sherpa_onnx") or not speaker.models_ready(root):
            return False, "请先准备本机声纹组件和模型。"
        vector = speaker.SpeakerEncoder(root).enroll_16k(pcm)
        store = MacSpeakerProfileStore()
        enabled = store.status(expected_model_sha256=speaker.MODEL_SHA256) == "enabled"
        store.save_enrollment(vector, model_sha256=speaker.MODEL_SHA256, enabled=enabled)
        return True, "个人声纹已更新，开关保持原状。"
    except Exception:
        return False, "声纹未更新，请检查本机模型、钥匙串和录音。"


def cmd_mic_calibrate(args):
    from .audio.mic_calibration import MicProfileStore, analyze_calibration, format_eval_report, summarize_eval_log
    from .audio.silero import SileroDetector
    from .audio.sources import resample

    try:
        store = MicProfileStore()
        if args.action == "report":
            days = int(args.days)
            if days <= 0:
                raise ValueError
            rows = summarize_eval_log(store.path.with_name("audio-eval.jsonl"), days=days)
            print(json.dumps(rows, ensure_ascii=False) if args.json else format_eval_report(rows))
            return 0
        uid, name = args.mic_uid, args.mic_name
        if uid is not None and not uid.strip():
            raise ValueError
        updated, note = False, ""
        if args.action == "select":
            store.select_mic(uid, name)
        elif args.action == "delete":
            store.delete_profile(uid)
        elif args.action == "set-mode":
            store.set_mode(uid, args.mode, name)
        elif args.action == "calibrate":
            rate, seconds = int(args.rate), float(args.ambient_seconds)
            if not 8000 <= rate <= 192000 or not 2 <= seconds <= 6:
                raise ValueError
            split = int(rate * seconds) * 2
            pcm = sys.stdin.buffer.read(split + rate * 30 + 1)
            if len(pcm) % 2 or not rate * 8 <= len(pcm) - split <= rate * 30:
                raise ValueError
            speech = resample(pcm[split:], rate, 16000)
            ambient = resample(pcm[:split], rate, 16000)
            try:
                analysis = analyze_calibration(ambient, speech, vad=SileroDetector())
            except RuntimeError:
                analysis = analyze_calibration(ambient, speech)
            store.save_calibration(uid, name, analysis)
            if args.also_enroll_speaker:
                updated, note = _mic_enroll(speech)
        payload = store.status_payload(uid, name)
        payload.update(speaker_updated=updated, speaker_note=note)
        print(json.dumps(payload, ensure_ascii=False), flush=True)
        return 0
    except (ValueError, OverflowError):
        print("error 请检查参数和录音长度，确保自然朗读至少 1.5 秒。")
    except Exception:
        print("error 无法完成麦克风操作，请检查本机配置与目录权限。")
    return 1


def cmd_speaker_profile(args):
    import signal
    from importlib.util import find_spec

    from .audio import speaker_embedding as speaker
    from .audio.sources import resample
    from .audio.speaker_profile import MacSpeakerProfileStore, SpeakerProfileError

    root = speaker.default_speaker_models_root()
    runtime = find_spec("sherpa_onnx") is not None
    expected = {"expected_model_sha256": speaker.MODEL_SHA256}
    needs_model = args.action in ("prepare", "enroll") or (args.action == "toggle" and args.value == "on")
    if needs_model and not runtime:
        print("error 需要先安装本机声纹组件（sherpa-onnx）。", flush=True)
        return 1

    def cancel(*_):
        raise SystemExit(1)

    try:
        if args.action == "prepare":
            previous = signal.signal(signal.SIGTERM, cancel)
            try:
                speaker.prepare_models(root, progress=lambda n: print(f"progress {n:.2f}", flush=True))
            finally:
                signal.signal(signal.SIGTERM, previous)
            print("ready", flush=True)
        elif needs_model and not speaker.models_ready(root):
            print("error 请先准备声纹模型。", flush=True)
            return 1

        store = MacSpeakerProfileStore()
        if args.action == "enroll":
            limit = args.rate * 2 * 16
            pcm = sys.stdin.buffer.read(limit + 1)
            if len(pcm) > limit or len(pcm) % 2 or len(pcm) < args.rate * 2 * 4:
                raise ValueError
            vector = speaker.SpeakerEncoder(root).enroll_16k(resample(pcm, args.rate, speaker.RATE))
            store.save_enrollment(vector, model_sha256=speaker.MODEL_SHA256, enabled=False)
        elif args.action == "toggle":
            store.set_enabled(args.value == "on", **expected)
        elif args.action == "delete":
            store.delete()

        error = ""
        try:
            state = store.status(**expected)
        except SpeakerProfileError:
            state = "broken"
            error = "无法读取声纹。请检查钥匙串，若模板损坏或模型不匹配，请删除并重录。"
        print(
            json.dumps(
                {
                    "runtime": runtime,
                    "models_ready": speaker.models_ready(root),
                    "enrolled": state in ("enabled", "disabled"),
                    "enabled": state == "enabled",
                    "broken": state == "broken",
                    "error": error,
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        return 0
    except SpeakerProfileError:
        message = "请检查本机钥匙串和声纹录入状态，必要时删除并重录。"
    except ValueError:
        message = "录音时长或有效语音不足，请清晰朗读 10 秒后重试。"
    except speaker.SpeakerModelUnavailableError:
        message = "声纹模型不可用，请检查网络和本机组件后重新准备。"
    except Exception:
        message = "声纹操作失败，请检查本机组件和钥匙串后重试。"
    print(f"error {message}", flush=True)
    return 1


def cmd_speech_model(args):
    """Short lines StarDive.app reads. status: "unavailable" (wrong Python), or
    "needs-runtime" if the local-stt extra is missing, then "<spec>
    bundled|ready|missing|unsupported" per model. install: "progress 0.42"
    lines, then "ready" or "error <why>". The local-stt extra ships with the
    brain; nothing here installs Python packages."""
    import signal
    import threading

    from .audio import local_speech

    if args.action == "remove":
        try:
            local_speech.remove(args.model)
        except local_speech.LocalSpeechError as exc:
            print(f"error {exc}", flush=True)
            return 1
        print("bundled" if local_speech.is_bundled(args.model) else "missing", flush=True)
        return 0
    if args.action == "status":
        if not local_speech.python_supported():
            print("unavailable", flush=True)
            print(local_speech.UNSUPPORTED, file=sys.stderr)
            return 0
        base_runtime = local_speech.runtime_available()
        if not base_runtime:
            print("needs-runtime", flush=True)
        for spec in local_speech.MODELS:
            if not local_speech.platform_supported(spec):
                print(spec, "unsupported", flush=True)
                continue
            spec_runtime = local_speech.runtime_available(spec) if base_runtime else False
            if not spec_runtime:
                print(spec, "missing", flush=True)
            elif local_speech.user_installed(spec):
                print(spec, "ready", flush=True)
            elif local_speech.is_bundled(spec):
                print(spec, "bundled", flush=True)
            else:
                print(spec, "missing", flush=True)
        return 0
    # Cancel in the app is a SIGTERM: exit through the cleanup, which deletes
    # the partial file.
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    shown = -1

    def progress(p):
        nonlocal shown
        if int(p * 100) > shown:
            shown = int(p * 100)
            print(f"progress {p:.2f}", flush=True)

    try:
        if not local_speech.python_supported():
            raise local_speech.LocalSpeechError(local_speech.UNSUPPORTED)
        if not local_speech.platform_supported(args.model):
            raise local_speech.LocalSpeechError(f"The speech model {args.model} requires Apple Silicon (arm64).")
        if not local_speech.runtime_available(args.model):
            raise local_speech.LocalSpeechError(local_speech.NO_RUNTIME)
        local_speech.install(args.model, progress)
    except local_speech.LocalSpeechError as exc:
        print(f"error {exc}", flush=True)
        return 1
    print("ready", flush=True)
    return 0


def _mcp_http(value: str) -> str:
    """`HOST:PORT` for the MCP HTTP listener, checked before anything binds.

    mcp.run() already refuses a host that is not loopback and lets bind() find
    an out-of-range port, but both arrive after the CLI has handed over, so
    every one of these ended in a traceback: `localhost` (no colon),
    `127.0.0.1:abc`, `127.0.0.1:99999`, `0.0.0.0:8799`, `:8799` and
    `127.0.0.1:8799:1`. They are argument errors, so they read like one and
    exit 2. The value is returned unchanged: mcp.run() parses it again for
    callers that are not the CLI.
    """
    if value.count(":") != 1:
        raise argparse.ArgumentTypeError("use HOST:PORT, e.g. 127.0.0.1:8766")
    host, _, port = value.partition(":")
    if host != "127.0.0.1":
        raise argparse.ArgumentTypeError("the host must be 127.0.0.1")
    try:
        number = int(port)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a whole port: {port!r}") from None
    if not 0 <= number <= 65535:
        raise argparse.ArgumentTypeError(f"the port must be 0-65535, not {number}")
    return value


def _print_raixis_account(account: dict[str, Any], *, heading: str | None = None) -> None:
    email = str(account.get("email") or "")
    display = str(account.get("display_name") or "")
    who = (
        f"{display} ({email})"
        if display and email and display != email
        else (display or email or str(account.get("user_id") or "unknown"))
    )
    emit(f"{heading}: {who}" if heading else f"Account: {who}")
    if tier := account.get("tier"):
        emit(f"Tier: {tier}")
    if account.get("credits") is not None:
        credits_line = str(account["credits"])
        sub = account.get("subscription_credits")
        perm = account.get("permanent_credits")
        if sub is not None and perm is not None:
            credits_line += f" (subscription {sub}, permanent {perm})"
        emit(f"Credits: {credits_line}")
    if model := account.get("default_model"):
        emit(f"Default model: {model}")
    if recharge := account.get("recharge_url"):
        emit(f"Recharge: {recharge}")


def cmd_login(args) -> int:
    from . import raixis_auth

    def show_url(url: str) -> None:
        if args.json:
            if args.no_browser:
                print(f"Open this URL in your browser to sign in: {url}", file=sys.stderr, flush=True)
            return
        if args.no_browser:
            print(f"Open this URL in your browser to sign in:\n  {url}", flush=True)
        else:
            print(
                f"Opening browser to sign in to Raixis...\nIf it does not open automatically, visit:\n  {url}",
                flush=True,
            )

    def show_open_fallback(url: str) -> None:
        print(f"Could not open browser automatically. Open this URL to sign in: {url}", file=sys.stderr, flush=True)

    try:
        account = raixis_auth.login_via_browser(
            open_browser=not args.no_browser,
            on_authorize_url=show_url,
            on_browser_open_failed=show_open_fallback,
        )
    except KeyboardInterrupt:
        if args.json:
            print(json.dumps({"ok": False, "authenticated": False, "error": "sign-in canceled"}, ensure_ascii=True))
            return 3
        print("\nsign-in canceled", file=sys.stderr)
        return 130
    except (raixis_auth.RaixisAuthError, OSError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "authenticated": False, "error": str(exc)}, ensure_ascii=True))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 3
    if args.json:
        print(json.dumps({**account, "ok": True, "authenticated": True}, ensure_ascii=True))
        return 0
    _print_raixis_account(account, heading="Signed in to Raixis")
    return 0


def cmd_whoami(args) -> int:
    from . import raixis_auth

    try:
        account = raixis_auth.fetch_account()
    except (raixis_auth.RaixisAuthError, OSError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "authenticated": False, "error": str(exc)}, ensure_ascii=True))
        else:
            emit(f"error: {exc}", file=sys.stderr)
        return 3
    if args.json:
        print(json.dumps({**account, "ok": True, "authenticated": True}, ensure_ascii=True))
        return 0
    _print_raixis_account(account)
    return 0


def cmd_logout(args) -> int:
    from . import raixis_auth

    try:
        result = raixis_auth.logout()
    except (raixis_auth.RaixisAuthError, OSError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "logged_out": False, "error": str(exc)}, ensure_ascii=True))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 3
    if args.json:
        print(json.dumps({**result, "ok": True, "authenticated": False}, ensure_ascii=True))
        return 0
    print("Signed out of Raixis." if result.get("had_session") else "Already signed out of Raixis.")
    if os.environ.get("RAIXIS_ACCESS_TOKEN", "").strip():
        print(
            "note: RAIXIS_ACCESS_TOKEN is set in this shell; unset it to stop overriding saved credentials.",
            file=sys.stderr,
        )
    return 0


def cmd_feedback(args) -> int:
    from . import raixis_auth

    def _fail(message: str, code: int, *, status_code: int | None = None, auth_required: bool = False) -> int:
        if args.json:
            body: dict[str, Any] = {"ok": False, "error": message}
            if status_code is not None:
                body["status_code"] = status_code
            if auth_required:
                body["auth_required"] = True
            print(json.dumps(body, ensure_ascii=True))
        else:
            print(f"error: {message}", file=sys.stderr)
        return code

    if args.stdin:
        raw = sys.stdin.read()
        try:
            data = json.loads(raw)
        except ValueError:
            return _fail("invalid JSON payload on stdin", 2)
        if not isinstance(data, dict):
            return _fail("stdin payload must be a JSON object", 2)
        images = data.get("images") or []
        if not isinstance(images, list) or not all(isinstance(item, str) for item in images):
            return _fail("images must be a list of file paths", 2)
        kwargs: dict[str, Any] = {
            "category": data.get("category", "functional"),
            "title": data.get("title", ""),
            "description": data.get("description", ""),
            "email": data.get("email"),
            "reproduction_steps": data.get("reproduction_steps"),
            "expected_result": data.get("expected_result"),
            "actual_result": data.get("actual_result"),
            "page_url": data.get("page_url"),
            "locale": data.get("locale", "zh"),
            "user_agent": data.get("user_agent"),
            "image_paths": images,
        }
    else:
        kwargs = {
            "category": args.category,
            "title": args.title,
            "description": args.description,
            "email": args.email or None,
            "image_paths": list(args.image or []),
        }

    try:
        result = raixis_auth.submit_feedback(**kwargs)
    except raixis_auth.RaixisFeedbackValidationError as exc:
        return _fail(str(exc), 2)
    except (raixis_auth.RaixisAuthError, OSError) as exc:
        status_code = exc.status_code if isinstance(exc, raixis_auth.RaixisAuthError) else None
        msg = str(exc)
        auth_required = status_code == 401 or "not signed in" in msg.lower()
        return _fail(msg, 3, status_code=status_code, auth_required=auth_required)

    if args.json:
        print(json.dumps({**result, "ok": True}, ensure_ascii=True))
        return 0
    print(f"Feedback submitted (id={result['id']}): {result['message']}")
    return 0


def cmd_funnel(args) -> int:
    from freefall import raixis_auth

    try:
        result = raixis_auth.report_activation_funnel(args.stage, mode=args.mode)
    except ValueError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=True))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 2
    except (raixis_auth.RaixisAuthError, OSError) as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=True))
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 3
    if args.json:
        print(json.dumps({**result, "ok": True}, ensure_ascii=True))
        return 0
    print(f"Funnel reported: {result['stage']}")
    return 0


def cmd_mcp(args):
    from .mcp import run

    try:
        run(args.http)
    except ValueError as exc:  # a bad address or a missing token, before anything binds
        print(f"error: {exc}", file=sys.stderr)
        return 2


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args) or 0)
    except ConfigError as exc:
        emit(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
