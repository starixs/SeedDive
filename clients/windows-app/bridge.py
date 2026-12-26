"""One local operation per stdio channel. No web content chooses a binary or endpoint."""

import base64
import asyncio
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess as sp
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
from native import apps, dismissible_dialog, focus_bound_app, prepare_bound_app, screens, u
from freefall.windows_timing import Timeline
from freefall.config import ARK_SEED, DEFAULT_BASE_URLS, RAIXIS_SEED, _is_loopback, check_base_url
from freefall.raixis_auth import _windows_session_bytes, is_official_build
from freefall.windows_pipe import lines

ROOT = Path(__file__).resolve().parent
BOOT = ROOT / "brain" / "boot.py"
RAW_CLI = [sys.executable, "-I", "-B", "-X", "utf8", "-u", "-m", "freefall.cli"]
CLI = [sys.executable, "-I", "-B", "-X", "utf8", "-u", str(BOOT), "-m", "freefall.cli"] if BOOT.is_file() else RAW_CLI
CLIENT = ROOT / "bin/stardive-windows.exe"
RECIPIENT = "hosted services the brain sends screen, text or audio to: Raixis (planner)"
ARK_RECIPIENT = "hosted services the brain sends screen, text or audio to: Volcengine Ark (Doubao) (planner)"
DEEPSEEK_RECIPIENT = "hosted services the brain sends screen, text or audio to: DeepSeek (planner)"
OPENAI_RECIPIENT = "hosted services the brain sends screen, text or audio to: OpenAI (planner)"
ANTHROPIC_RECIPIENT = "hosted services the brain sends screen, text or audio to: Anthropic (planner)"
GEMINI_RECIPIENT = "hosted services the brain sends screen, text or audio to: Google (planner)"
OPENROUTER_RECIPIENT = "hosted services the brain sends screen, text or audio to: OpenRouter (planner)"
BAILIAN_RECIPIENT = "hosted services the brain sends screen, text or audio to: Alibaba Cloud (planner)"
LOCAL_RECIPIENT = "hosted services: none, the brain's planner, safety check and speech-to-text stay on this computer"
DEEPSEEK_FLASH = "deepseek:deepseek-flash"
BAILIAN_DEFAULT_BASE_URL = "https://maas.qianwenaiapi.com/compatible-mode/v1"
DIRECT = {
    "ark": ("火山方舟北京区", ARK_SEED, "ARK_API_KEY"),
    "deepseek": ("DeepSeek", DEEPSEEK_FLASH, "DEEPSEEK_API_KEY"),
    "bailian": ("千问", "bailian:qwen3-vl-plus", "DASHSCOPE_API_KEY"),
    "openai": ("OpenAI", "openai:gpt-6-luna", "OPENAI_API_KEY"),
    "anthropic": ("Anthropic", "anthropic:claude-haiku-5-5", "ANTHROPIC_API_KEY"),
    "gemini": ("Gemini", "gemini:gemini-3.1-flash-lite", "GEMINI_API_KEY"),
    "openrouter": ("OpenRouter", "openrouter:anthropic/claude-haiku-5.5", "OPENROUTER_API_KEY"),
    "openai-compatible": ("自定义（OpenAI 兼容）", "openai-compatible:", "OPENAI_COMPATIBLE_API_KEY"),
}
KEY_OPTIONAL_PROVIDERS = frozenset({"openai-compatible"})
KEY_OPS = frozenset({f"{p}_{act}" for p in DIRECT for act in ("status", "save", "remove", "verify")}) | frozenset(
    {"seed_status", "seed_save", "seed_remove"}
)
WATCH_KEY_OPS = frozenset({f"{p}_{act}" for p in DIRECT for act in ("remove", "verify")}) | frozenset({"seed_remove"})
RECIPIENTS = {
    "ark": ARK_RECIPIENT,
    "raixis": RECIPIENT,
    "deepseek": DEEPSEEK_RECIPIENT,
    "openai": OPENAI_RECIPIENT,
    "anthropic": ANTHROPIC_RECIPIENT,
    "gemini": GEMINI_RECIPIENT,
    "openrouter": OPENROUTER_RECIPIENT,
    "bailian": BAILIAN_RECIPIENT,
    "ollama": LOCAL_RECIPIENT,
}
_ROUTED_COMPANIES = {
    "google": "Google",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "meta-llama": "Meta",
    "meta": "Meta",
    "mistralai": "Mistral",
    "mistral": "Mistral",
    "qwen": "Alibaba Cloud",
    "x-ai": "xAI",
    "xai": "xAI",
    "deepseek": "DeepSeek",
    "moonshotai": "Moonshot AI",
    "z-ai": "Zhipu AI",
    "amazon": "Amazon",
    "microsoft": "Microsoft",
    "cohere": "Cohere",
}
MODES = {"drive": "前台控制", "background": "后台操作"}
send_lock = threading.Lock()


class Failure(Exception):
    pass


CLIENT_LOG_MAX_BYTES = 4 * 1024 * 1024
CLIENT_LOG_BACKUPS = 2
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_ERROR_ACCESS_DENIED = 5


def _spawn_breakaway(args, *, base_flags=None, **kwargs):
    """Spawn a third-party user process outside StarDive's ChildJob.

    Falls back to `base_flags` if a nested host Job disallows breakaway
    (`ERROR_ACCESS_DENIED` / WinError 5).
    """
    if base_flags is None:
        base_flags = getattr(sp, "CREATE_NO_WINDOW", 0)
    try:
        return sp.Popen(args, creationflags=base_flags | CREATE_BREAKAWAY_FROM_JOB, **kwargs)
    except OSError as exc:
        if getattr(exc, "winerror", None) == _ERROR_ACCESS_DENIED:
            return sp.Popen(args, creationflags=base_flags, **kwargs)
        raise


def _open_external_url(url):
    """Open a browser URL detached from StarDive's ChildJob on Windows."""
    if (
        sys.platform == "win32"
        and isinstance(url, str)
        and url.startswith(("https://", "http://"))
        and not any(ch.isspace() or ch == '"' for ch in url)
    ):
        rundll = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "rundll32.exe")
        try:
            _spawn_breakaway(
                [rundll, "url.dll,FileProtocolHandler", url],
                stdin=sp.DEVNULL,
                stdout=sp.DEVNULL,
                stderr=sp.DEVNULL,
            )
            return True
        except OSError:
            pass
    import webbrowser

    return bool(webbrowser.open(url))


def _rotate_log_file(log_dir, stem, max_bytes, backups):
    log_path = log_dir / f"{stem}.log"
    if log_path.is_file() and not log_path.is_symlink() and log_path.stat().st_size > max_bytes:
        for idx in range(backups, 0, -1):
            dst = log_dir / f"{stem}.{idx}.log"
            src = log_dir / (f"{stem}.log" if idx == 1 else f"{stem}.{idx - 1}.log")
            if src.is_file() and not src.is_symlink():
                dst.unlink(missing_ok=True)
                src.replace(dst)
    return log_path


def _open_service_log():
    try:
        log_dir = Path.home() / ".stardive" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "desktop-service.log"
        try:
            _rotate_log_file(log_dir, "desktop-service", 262_144, 1)
        except OSError:
            pass
        if log_path.is_symlink():
            return None
        return log_path.open("ab")
    except OSError:
        return None


def _open_client_log(max_bytes=CLIENT_LOG_MAX_BYTES, backups=CLIENT_LOG_BACKUPS):
    try:
        log_dir = Path.home() / ".stardive" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_dir / "desktop-client.log"
        try:
            _rotate_log_file(log_dir, "desktop-client", max_bytes, backups)
        except OSError:
            pass
        if log_path.is_symlink():
            return None
        return log_path.open("ab")
    except OSError:
        return None


def emit(event, **fields):
    with send_lock:
        print(json.dumps(dict(event=event, **fields), ensure_ascii=True), flush=True)


def private_row(row):
    if os.environ.get("STARDIVE_JOURNAL") == "1":
        try:
            emit("journal", row=row)
        except (OSError, ValueError):
            pass


def conversation(role, text):
    if not text or os.environ.get("STARDIVE_JOURNAL") != "1":
        return
    if role in ("user", "agent", "dictation", "error"):
        private_row(dict(event="dialogue", role=role, unix_ms=time.time_ns() // 1_000_000))


def confirm(title, text, seconds=60):
    # Default No. Only the native dialog can authorize the operation.
    return u.MessageBoxTimeoutW(None, text, title, 0x40000 | 0x100 | 0x30 | 4, 0, int(seconds * 1000)) == 6


def confirmation_limit(req):
    if req.get("op") == "live":
        return 30
    seconds = req.get("confirmTimeout")
    return min(10, max(1, seconds)) if type(seconds) is int else 3


def operation_prompt(scope_note, summary, seconds):
    """Distinguish an explicit No, expiry and a failed native dialog."""
    if seconds <= 0:
        return "approval_timeout"
    note = f"{scope_note}\n\n本步操作\n{summary}\n\n仅允许这一步？约 {math.ceil(seconds)} 秒内有效，默认否。"
    result = u.MessageBoxTimeoutW(
        None, note, "确认本次敏感操作", 0x40000 | 0x100 | 0x30 | 4, 0, max(1, int(seconds * 1000))
    )
    return {6: "approved", 7: "declined", 32000: "approval_timeout"}.get(result, "approval_error")


def watch_shutdown():
    # The GUI owns this helper. No recording or consent request outlives it.
    for line in sys.stdin.buffer:
        if json.loads(line).get("stop"):
            break
    os._exit(2)


def read_request():
    """Keep track of stop bytes prefetched along with the first JSON line."""
    stream = sys.stdin.buffer
    body = bytearray()
    while block := stream.peek(1):
        end = block.find(b"\n")
        if end < 0:
            body.extend(stream.read(len(block)))
            continue
        body.extend(stream.read(end + 1))
        req = json.loads(body)
        extra = stream.read(len(block) - end - 1) if req.get("op") in ("voice", "live", "task", "login") else b""
        return req, extra
    raise EOFError


def watch_voice(timeout, extra):
    # Rust gives us a read-only pipe. Changing its mode fails with WinError 5,
    # and a blocking CRT read can stall NumPy's native DLL initialization.
    import ctypes
    import msvcrt
    from ctypes import wintypes

    handle = wintypes.HANDLE(msvcrt.get_osfhandle(sys.stdin.fileno()))
    peek = ctypes.WinDLL("kernel32").PeekNamedPipe
    available = wintypes.DWORD()
    deadline = time.monotonic() + timeout
    pending = bytearray(extra)
    try:
        while time.monotonic() < deadline:
            while b"\n" in pending:
                line, _, pending = pending.partition(b"\n")
                if json.loads(line).get("stop"):
                    return
            if not peek(handle, None, 0, None, ctypes.byref(available), None):
                return
            if not available.value:
                time.sleep(0.05)
                continue
            chunk = sys.stdin.buffer.read1(min(4096, available.value))
            if not chunk:
                return
            pending.extend(chunk)
        emit("failure", text="语音转写超时，请重试。")
    finally:
        os._exit(2)


def _browser_login(extra):
    from freefall import raixis_auth
    from freefall.windows_pipe import lines

    cancel = threading.Event()

    def watch():
        try:
            for line in lines(sys.stdin.buffer, extra):
                msg = json.loads(line)
                if msg.get("cancel_login") or msg.get("stop"):
                    break
        finally:
            cancel.set()

    threading.Thread(target=watch, daemon=True).start()
    try:
        profile = raixis_auth.login_via_browser(cancel=cancel, browser_opener=_open_external_url)
    except (raixis_auth.RaixisAuthError, OSError):
        raise Failure("已取消登录。" if cancel.is_set() else "浏览器登录未完成，请重试。") from None
    return _profile(profile)


def _profile(data):
    models = data.get("realtime_models")
    qwen = (
        isinstance(models, list)
        and all(isinstance(model, str) for model in models)
        and "qwen3.8-omni-flash-realtime" in models
    )
    unlock = data.get("onboarding_unlock")
    return dict(
        signed=True,
        name=data.get("display_name") or data.get("email") or "锐识",
        email=data.get("email") or "",
        realtime=qwen or data.get("realtime_available") is True,
        qwenRealtime=qwen,
        credits=int(data.get("credits") or 0),
        debt=int(data.get("credit_debt") or 0),
        timedCredits=int(data.get("timed_credits") or 0),
        timedCreditsExpiresAt=str(data.get("timed_credits_expires_at") or ""),
        onboardingUnlock=unlock if isinstance(unlock, dict) else None,
    )


_FUNNEL_LOCK = threading.Lock()
_FUNNEL_REPORTED: set[str] = set()
_FUNNEL_IN_FLIGHT: set[str] = set()


def _funnel_state_path():
    return Path.home() / ".stardive" / "funnel-state.json"


def _load_funnel_reported() -> set[str]:
    path = _funnel_state_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return {s for s in raw if isinstance(s, str)}
    except (OSError, ValueError):
        pass
    return set()


def _save_funnel_reported(stages: set[str]) -> None:
    path = _funnel_state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(sorted(stages), ensure_ascii=True), encoding="utf-8")
    except OSError:
        pass


def _report_activation_funnel(stage: str, mode: str | None = None) -> None:
    """Fire-and-forget, locally deduplicated privacy-safe activation funnel report."""
    from freefall import raixis_auth

    if stage not in raixis_auth.ACTIVATION_FUNNEL_STAGES:
        return
    clean_mode = mode if mode in raixis_auth.ACTIVATION_FUNNEL_MODES else None
    with _FUNNEL_LOCK:
        if not _FUNNEL_REPORTED:
            _FUNNEL_REPORTED.update(_load_funnel_reported())
        if stage in _FUNNEL_REPORTED or stage in _FUNNEL_IN_FLIGHT:
            return
        _FUNNEL_IN_FLIGHT.add(stage)

    def _worker():
        try:
            raixis_auth.report_activation_funnel(stage, mode=clean_mode, timeout=5.0)
        except Exception:
            with _FUNNEL_LOCK:
                _FUNNEL_IN_FLIGHT.discard(stage)
            return
        with _FUNNEL_LOCK:
            _FUNNEL_IN_FLIGHT.discard(stage)
            _FUNNEL_REPORTED.add(stage)
            _save_funnel_reported(_FUNNEL_REPORTED)

    threading.Thread(target=_worker, name=f"stardive-funnel-{stage}", daemon=True).start()


def account(action, extra=b""):
    if action not in ("whoami", "login", "logout"):
        raise Failure("不支持的账号操作")
    if action == "logout" and not confirm("退出锐识", "退出本机锐识账号？"):
        raise Failure("已取消退出")
    if action == "login":
        return _browser_login(extra)
    result = sp.run(
        [*CLI, action, "--json"],
        capture_output=True,
        stdin=sp.DEVNULL,
        timeout=35,
        creationflags=sp.CREATE_NO_WINDOW,
    )
    data = json.loads(result.stdout)
    if result.returncode or data.get("ok") is not True:
        # The CLI also reports authenticated=false for network failures.
        # Only its explicit missing/expired session errors mean signed out.
        if action == "whoami" and data.get("authenticated") is False:
            if data.get("error") == "not signed in to Raixis; run `stardive login`":
                return dict(signed=False)
            if data.get("error") == "Raixis session expired; run `stardive login` again":
                return dict(signed=False, expired=True)
        raise Failure("未能验证锐识账号，请检查登录状态或网络。")
    if action == "logout":
        if not data.get("logged_out"):
            raise Failure("退出失败")
        return dict(signed=False)
    if not (data.get("authenticated") or data.get("logged_in")):
        raise Failure("请先登录锐识账号")
    return _profile(data)


def allowed_account():
    a = account("whoami")
    if not a["signed"]:
        raise Failure("登录已过期，请重新登录锐识账号。" if a.get("expired") else "请先登录锐识账号")
    if a["debt"] > 0 or a["credits"] <= 0:
        raise Failure("锐识积分不足或存在欠费，请检查账号。")
    return a


RAIXIS_QWEN_LIVE = "raixis-realtime:qwen3.8-omni-flash-realtime"
HOSTED_QWEN_LIVE_MESSAGES = frozenset(
    {
        "锐识实时语音请求无效，请更新客户端或稍后重试。",
        "锐识登录已过期，请重新登录。",
        "锐识积分不足，请充值后恢复监听。",
        "请确认锐识账号已开通千问实时语音。",
        "锐识实时请求过于频繁，请稍后重试。",
        "锐识实时连接过多，请关闭其他监听后重试。",
        "锐识实时语音连接超时，请稍后重试。",
        "锐识实时服务暂不可用，请稍后重试。",
        "锐识实时服务拒绝了请求，请检查模型权限。",
        "锐识实时连接失败，请检查网络和登录状态。",
        "请先登录锐识账号。",
        "当前锐识账号未开通千问实时语音。",
    }
)


def live_route(speech, profile):
    # Mirror AppState.hostedVoice. Only the authenticated account can select
    # hosted A/V, never a model name or a capability supplied by the webview.
    if speech == "raixis-live" and profile.get("signed") and profile.get("realtime") is True:
        return "Raixis-Qwen" if profile.get("qwenRealtime") is True else "Raixis-Realtime"
    return "Raixis-Live"


def text_live_provider(provider, mode, profile):
    """Route typed commands through hosted Qwen Live when the verified account supports it."""
    if provider == "raixis" and mode in ("drive", "background") and profile and profile.get("qwenRealtime") is True:
        return RAIXIS_QWEN_LIVE
    return None


def key_path(provider):
    if provider not in DIRECT and provider != "seed":
        raise Failure("未知密钥类型。")
    path = Path.home() / ".stardive" / f"{provider}_key.bin"
    if path.parent.is_symlink() or path.parent.is_junction() or path.is_symlink():
        raise Failure("密钥目录异常。")
    return path


def saved_key(provider):
    try:
        path = key_path(provider)
        if not path.is_file() or path.stat().st_size > 8192:
            return None
        raw = _windows_session_bytes(path.read_bytes(), protect=False)
        # Do not accept a different DPAPI credential (e.g. a login session).
        if raw.startswith(f"stardive-{provider}-v1\0".encode("ascii")):
            key = raw.split(b"\0", 1)[1].decode("ascii")
            if re.fullmatch(r"[!-~]{1,4096}", key):
                return key
    except (OSError, UnicodeError):
        pass
    return None


def check_key_format(value):
    key = value.strip() if isinstance(value, str) else ""
    if any(mask in key for mask in ("*", "•", "…", "...")):
        raise Failure("密钥包含遮挡符号，请复制完整的 API Key 原文。")
    if (
        not re.fullmatch(r"[!-~]{1,4096}", key)
        or key.lower().startswith(
            (
                "ark_api_key=",
                "deepseek_api_key=",
                "seed_realtime_api_key=",
                "x-api-key:",
                "authorization:",
                "https://",
                "http://",
            )
        )
        or any(c in key for c in ("'", '"', chr(96)))
    ):
        raise Failure("请输入完整的 API Key，不要包含引号、变量名、Bearer 或空格。")
    return key


def check_model_id(provider, raw_model):
    if provider == "ollama":
        model = raw_model.strip() if isinstance(raw_model, str) else ""
        if (
            not isinstance(raw_model, str)
            or not 1 <= len(model) <= 128
            or not re.fullmatch(r"[\w.-]+(?:/[\w.-]+)*(?::[\w.-]+)?", model, re.ASCII)
            or model.lower().endswith(("-cloud", ":cloud"))
        ):
            raise Failure("请填写本机 Ollama 的视觉模型名称，例如 qwen3-vl:4b-instruct。")
        return model
    if provider not in DIRECT:
        raise Failure("请重新选择模型服务。")
    default_model = DIRECT[provider][1].split(":", 1)[1]
    if raw_model is None or (isinstance(raw_model, str) and not raw_model.strip()):
        if not default_model:
            raise Failure(f"请填写{DIRECT[provider][0]}的模型 ID，例如 gpt-4o-mini。")
        return default_model
    if not isinstance(raw_model, str):
        raise Failure("模型 ID 格式无效。")
    model = raw_model.strip()
    if not 1 <= len(model) <= 128 or not re.fullmatch(r"[A-Za-z0-9._:@/+-]{1,128}", model):
        raise Failure("模型 ID 仅支持字母、数字及 . _ : @ / + -，且不能包含空格或换行。")
    return model


def check_custom_base_url(provider, raw_url):
    if raw_url is None or (isinstance(raw_url, str) and not raw_url.strip()):
        if provider == "openai-compatible":
            raise Failure("请填写自定义（OpenAI 兼容）服务的接口地址（Base URL）。")
        return None
    if not isinstance(raw_url, str):
        raise Failure("接口地址格式无效。")
    url = raw_url.strip()
    if len(url) > 2048 or any(ord(c) <= 32 or ord(c) == 127 for c in url):
        raise Failure("接口地址包含无效字符或长度超限。")
    try:
        check_base_url(provider, url)
    except ValueError:
        raise Failure("接口地址无效：请使用 https://（本机地址可用 http://），且不要包含用户名或密码。") from None
    if provider in ("openai-compatible", "ollama") and "?" in url:
        return url
    return url.rstrip("/")


def _catalog_url(provider, custom_base_url=None):
    base = custom_base_url
    if not base:
        if provider == "bailian":
            base = BAILIAN_DEFAULT_BASE_URL
        else:
            base = DEFAULT_BASE_URLS.get(provider, "")
    base = base.strip()
    if not base:
        return ""
    # Only the path identifies the endpoint. Gateway query values can also end in slashes.
    parts = urlsplit(base)
    path = parts.path.rstrip("/")
    if path.lower().endswith("/chat/completions"):
        path = path[: -len("/chat/completions")].rstrip("/")
    return parts._replace(path=path + "/models").geturl()


def _catalog_headers(provider, key):
    if not key:
        return {"Accept": "application/json"}
    if provider == "anthropic":
        return {"x-api-key": key, "anthropic-version": "2023-06-01", "Accept": "application/json"}
    if provider == "gemini":
        return {"x-goog-api-key": key, "Accept": "application/json"}
    return {"Authorization": "Bearer " + key, "Accept": "application/json"}


def _parse_catalog_ids(provider, payload):
    if not isinstance(payload, dict):
        raise ValueError
    if provider == "gemini" and isinstance(payload.get("models"), list):
        ids = set()
        for item in payload["models"]:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                raise ValueError
            ids.add(item["name"].removeprefix("models/").strip())
        return ids
    rows = payload.get("data")
    if rows is None and isinstance(payload.get("Result"), dict):
        rows = payload["Result"].get("Items")
    if not isinstance(rows, list):
        raise ValueError
    ids = set()
    for item in rows:
        if not isinstance(item, dict):
            raise ValueError
        raw_id = item.get("id") if isinstance(item.get("id"), str) else item.get("Id")
        if not isinstance(raw_id, str):
            raise ValueError
        ids.add(raw_id.strip())
    return ids


def check_catalog(provider, key, *, model=None, base_url=None):
    """One explicit metadata request. Never expose raw headers, body or errors."""
    import httpx

    label, default_spec, _ = DIRECT[provider]
    if key is not None and key != "":
        key = check_key_format(key)
    elif provider not in KEY_OPTIONAL_PROVIDERS:
        raise Failure(f"请先保存 {label} API Key。")
    else:
        key = None
    custom_url = check_custom_base_url(provider, base_url)
    catalog_url = _catalog_url(provider, custom_url)
    if not catalog_url:
        raise Failure(f"请先填写 {label} 的接口地址。")
    target_model = (model or "").strip() or default_spec.split(":", 1)[1]
    is_loopback = _is_loopback(urlsplit(catalog_url).hostname)
    try:
        with httpx.Client(trust_env=not is_loopback, follow_redirects=False, timeout=12) as client:
            resp = client.get(catalog_url, headers=_catalog_headers(provider, key))
        status = resp.status_code
        if status != 200:
            code = ""
            try:
                err = resp.json().get("error")
                if isinstance(err, dict) and isinstance(err.get("code"), str):
                    code = err["code"]
            except (ValueError, KeyError, TypeError, AttributeError):
                pass
            return dict(status=status, code=code)
        ids = _parse_catalog_ids(provider, resp.json())
        return dict(status=200, visible=(target_model in ids) if target_model else bool(ids), count=len(ids))
    except httpx.HTTPError:
        raise Failure(f"{label} 模型列表请求未完成，请检查网络连接和接口地址。") from None
    except (ValueError, KeyError, TypeError):
        raise Failure(f"{label} 模型列表格式异常，暂时无法确认模型权限。") from None


def key_settings(req):
    provider, op = req["op"].split("_", 1)
    label = "豆包语音 Seed-Realtime" if provider == "seed" else DIRECT[provider][0]
    if op == "status":
        return dict(saved=bool(saved_key(provider)))
    if op == "verify":
        custom_url = check_custom_base_url(provider, req.get("baseUrl"))
        key = saved_key(provider)
        if not key and provider not in KEY_OPTIONAL_PROVIDERS:
            raise Failure(f"请先保存 {label} API Key。")
        if key:
            check_key_format(key)
        host = urlsplit(custom_url).hostname if custom_url else ""
        dest = f"{label}（{host}）" if host else label
        auth_note = "使用已保存的密钥" if key else "不携带密钥"
        if not confirm("验证连接", f"{auth_note}向 {dest} 查询一次模型列表？不发画面或指令，不调用推理。"):
            raise Failure("已取消验证。")
        return dict(saved=bool(key), **check_catalog(provider, key, model=req.get("model"), base_url=custom_url))
    path = key_path(provider)
    try:
        if op == "remove":
            if not confirm("移除密钥", f"从当前 Windows 用户中移除 StarDive 保存的 {label} API Key？"):
                raise Failure("已取消移除。")
            path.unlink(missing_ok=True)
            return dict(saved=False)
        key = check_key_format(req.get("key"))
        payload = _windows_session_bytes(
            f"stardive-{provider}-v1\0".encode("ascii") + key.encode("ascii"), protect=True
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        # Protect before writing, then atomically replace the previous key.
        with tempfile.NamedTemporaryFile(dir=path.parent, delete_on_close=False) as tmp:
            tmp.write(payload)
            tmp.close()
            os.replace(tmp.name, path)
        return dict(saved=True)
    except OSError:
        raise Failure("无法更新本机加密密钥，请检查 Windows 用户权限。") from None


def task_base_url(provider, req):
    if provider == "raixis" or is_official_build():
        return None
    return check_custom_base_url(provider, req.get("baseUrl"))


def task_service(provider, req):
    """Select the disclosed task destination. No key comes from the task request."""
    if provider == "raixis":
        return RAIXIS_SEED, "星图锐识", "由星图锐识处理", {}
    if is_official_build():
        raise Failure("官方版仅支持锐识账号接入，请先登录锐识账号。")
    if provider == "ollama":
        raw_model = req.get("model") if req.get("model") not in (None, "") else req.get("ollamaModel")
        model = check_model_id("ollama", raw_model)
        base_url = check_custom_base_url("ollama", req.get("baseUrl"))
        host = urlsplit(base_url).hostname if base_url else None
        if host and not _is_loopback(host):
            return f"ollama:{model}", f"Ollama（{host}）", f"由 {host} 上的 Ollama 服务处理", {}
        return f"ollama:{model}", "本机 Ollama", "由本机 Ollama 服务处理", {}
    if isinstance(provider, str) and provider in DIRECT:
        label, _, key_env = DIRECT[provider]
        model = check_model_id(provider, req.get("model"))
        base_url = check_custom_base_url(provider, req.get("baseUrl"))
        key = saved_key(provider)
        if not key and provider not in KEY_OPTIONAL_PROVIDERS:
            raise Failure(f"请先在「模型与语音」保存 {label} API Key。")
        keys_env = {key_env: check_key_format(key)} if key else {}
        host = urlsplit(base_url).hostname if base_url else None
        display_label = f"{label}（{host}）" if host else label
        cost = (
            f"由 {host} 上的自定义兼容服务处理"
            if provider == "openai-compatible" and host
            else f"由{display_label}计费"
        )
        return f"{provider}:{model}", display_label, cost, keys_env
    raise Failure("请重新选择模型服务。")


def problem(message, provider="raixis"):
    if provider == "ollama":
        return "请检查 Ollama 服务是否已启动、接口地址是否正确，以及所选模型是否支持看图。"
    stripped = message.strip()
    if provider == "raixis" and stripped in HOSTED_QWEN_LIVE_MESSAGES:
        return stripped
    for notice in (
        "锐识实时语音请求无效",
        "锐识登录已过期，请重新登录",
        "锐识积分不足，请充值后恢复监听",
        "锐识实时语音未开通",
        "锐识实时语音连接过多",
        "锐识实时语音服务拒绝了请求",
        "请检查锐识账号登录和实时语音权限",
        "请先登录锐识账号",
    ):
        if notice in message:
            return notice
    if provider == "deepseek":
        match = re.search(r"\bHTTP (\d{3})\b", message)
        status = match[1] if match else ""
        return {
            "401": "DeepSeek 鉴权失败（401），请在「模型与语音」验证密钥。",
            "402": "DeepSeek 余额不足（402），请检查账号余额。",
            "403": "DeepSeek 拒绝访问（403），请检查账号权限。",
            "404": "DeepSeek 模型或接口不存在（404），请检查模型 ID 和接口地址。",
            "429": "DeepSeek 请求受限（429），请稍后重试。",
        }.get(status, "DeepSeek 请求未完成，请检查网络、接口地址和模型权限。")
    if provider == "ark":
        if re.search(r"\bArk HTTP 401\b", message):
            return "方舟鉴权失败（401）。请在「模型与语音」验证密钥。"
        if re.search(r"\bArk HTTP 404\b", message):
            return "方舟请求失败（404）。请在「模型与语音」核对模型或推理接入点 ID、接口地址和账号权限。"
        if re.search(r"\bArk HTTP 403\b", message):
            return "请检查方舟模型或推理接入点是否可用，以及账号的模型权限。"
        return "方舟请求未完成，请检查网络、接口地址和模型服务。"
    if provider in DIRECT:
        label = DIRECT[provider][0]
        match = re.search(r"\bHTTP (\d{3})\b", message)
        status = match[1] if match else ""
        return {
            "401": f"{label} 鉴权失败（401），请在「模型与语音」核对 API Key。",
            "402": f"{label} 余额不足（402），请检查账号额度。",
            "403": f"{label} 拒绝访问（403），请检查账号或模型权限。",
            "404": f"{label} 模型或接口不存在（404），请检查模型 ID 和接口地址。",
            "429": f"{label} 请求受限（429），请稍后重试。",
        }.get(status, f"{label} 请求未完成，请检查网络、接口地址、模型 ID 和权限。")
    if "upstream HTTP 401" in message:
        trace = re.search(r"Raixis HTTP 502 \(upstream HTTP 401\) trace=([0-9a-fA-F]{32})\Z", message)
        detail = f"请向服务方提供追踪号 {trace[1]}" if trace else "请联系服务方检查上游授权。"
        return "锐识上游模型授权失败（502 / 401）。" + detail
    if "502" in message:
        return "锐识模型服务暂不可用（502）。"
    if "401" in message:
        return "请重新验证锐识登录状态。"
    if "402" in message or "积分" in message:
        return "请检查锐识积分余额。"
    return "模型请求未完成，请检查网络和服务状态。"


REFUSAL_DETAILS = {
    "hit": "点击位置在共享范围外，或被其他窗口遮挡。已停止，请核对目标。",
    "landing": "实际光标偏离目标，已阻止按下。请核对已执行的步骤。",
    "changed": "落点处的窗口已变化，已阻止按下。请核对已执行的步骤。",
    "keys": "目标未取得前台焦点，按键未发送。",
    "typing": "输入时窗口发生切换，已停止。请检查已输入的内容。",
    "interrupted": "检测到接管或窗口变化，已停止操作。",
    "element_disabled": "目标控件当前不可用，已停止操作。",
}


def live_problem(code, message, refusal=None):
    """The desktop may refuse an action after a valid response from the gateway."""
    if code == "audio" and message in ("本机处理积压，已停止通话。", "本地语音过滤异常，已停止通话。"):
        return message
    if refusal in REFUSAL_DETAILS:
        return REFUSAL_DETAILS[refusal]
    if refusal in ("no_frame_mapping", "stale_target", "frame_changed"):
        return "画面已变化，未执行该步。请核对当前画面，已执行的步骤不会自动撤销。"
    if refusal == "ambiguous_app":
        return "找到多个目标窗口，未能确定应打开哪一个。"
    if refusal == "open_not_found":
        return "在已安装的应用中找不到指定名称，未打开目标。"
    if refusal == "unsupported_app":
        return "Windows 启动器不支持这个目标，未执行打开操作。"
    if refusal == "open_failed":
        return "Windows 未能启动目标应用。"
    if refusal == "open_needs_location":
        return "未能定位目标应用的窗口，没有发送输入。"
    if refusal in (
        "off_target_app",
        "off_target_window",
        "no_target_app",
        "app_not_foreground_on_display",
        "focus_unverified",
    ):
        return "目标窗口未在所选范围内或不在前台，该步已停止。"
    if refusal:
        return "本机未能执行这一步，请核对目标窗口及操作权限。"
    if message.startswith("Model call failed"):
        if "Raixis model stream failed" in message or "did not return a complete response" in message:
            return "模型响应中断，请核对已执行的步骤。"
        if "transport failed" in message:
            return "模型连接中断，请核对网络和当前画面。"
    if message.startswith("Waiting for a fresh screen"):
        return "尚未收到新画面，请核对共享窗口后再说。"
    if message.startswith("Doubao Live skipped a long recording"):
        return "语音过长，请分成短句。"
    if "Raixis HTTP" in message or "upstream HTTP" in message or "积分" in message:
        status = re.search(r"Raixis HTTP (\d{3})", message)
        if status and status[1] not in ("401", "402", "502"):
            return f"锐识网关请求失败（HTTP {status[1]}）。"
        return problem(message)
    if code == "voice_task" and message in (
        "当前任务还在进行，请说明要补充还是改做其他任务。",
        "上一步的操作结果还不确定，请先确认画面。",
        "当前任务已变化，请重新说明需求。",
    ):
        return message
    if code == "max_turns":
        return max_turns_notice(message)
    return {
        "voice_task": "本次语音指令未提交，请核对当前任务。",
        "instant": "快捷操作未得到执行确认，请核对目标窗口。",
        "stopped": "本轮操作已停止，请核对已执行的步骤。",
        "unverified": "未能确认任务完成，请核对当前画面。",
        "max_turns": "已达到操作步骤上限，请核对当前画面。",
        "stuck": "未观察到任务进展，已停止。",
        "timeout": "本轮等待超时，请核对当前结果。",
        "audio": "本句语音处理未完成，请稍后重试。",
        "provider": "模型服务未返回有效结果。",
        "agent_acting": "另一个任务正在操作电脑，本次指令未执行。",
        "acting_lock": "无法取得本机操作锁，本次指令未执行。",
        "error": "任务执行出错，请核对已执行的步骤。",
    }.get(code, "本句处理未完成，无法确定失败原因。")


def first_key_refused(phases):
    # Only a rejected *first* key batch is safe to re-plan. Never replay an
    # accepted action, a click, an uncertain submission or a stopped session.
    inputs = [
        p
        for p in phases
        if p in ("press", "click", "type", "scroll", "move", "drag", "step") or p.startswith(("refused_", "ack_"))
    ]
    return (
        inputs == ["press", "refused_off_target_window"]
        and phases.count("refused") == 1
        and phases[-1:] == ["task_stopped"]
        and not set(phases).intersection({"accepted", "manual", "pipe", "escape", "monitor", "approved", "denied"})
    )


def task_args(mode, app, text, *, island=False):
    if mode not in MODES or not text.strip() or len(text) > 2000 or "\0" in text:
        raise Failure("请检查操作模式和指令。")
    if island and any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in text):
        raise Failure("请使用单行指令。")
    if not island and mode == "drive":
        raise Failure("请从小岛提交前台指令。")
    args = []
    if island:
        args.append("--island-task")
    elif not app and mode == "background":
        args.append("--desktop-background")
    if app:
        args += ["--private", app]
    cli_mode = "drive" if (island or (not app and mode == "background")) else mode
    return args + ["--mode", cli_mode, "--seconds", "150", "--yes"] + ([] if island else ["--text", text])


def scope(req):
    key = req["target"]
    if req["scope"] == "app":
        for item in apps():
            if item["key"] == key:
                exec_name = item.get("exec") or item["label"]
                display = item.get("display_name") or item["label"]
                return exec_name, "仅共享应用 " + display + " 的窗口", {"STARDIVE_BOUND_INSTANCE": key}
        raise Failure("所选应用已关闭或重启，请重新选择。")
    if req["scope"] == "screen":
        for item in screens():
            if item["pointer"] if key == "pointer" else item["key"] == key:
                return None, item["label"] + " 上所有可见内容（可跨应用）", {"STARDIVE_DISPLAY": item["key"]}
    raise Failure("请重新选择共享范围。")


_COMPANY_NAMES = {
    "ark": "Volcengine Ark (Doubao)",
    "raixis": "Raixis",
    "deepseek": "DeepSeek",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "gemini": "Google",
    "openrouter": "OpenRouter",
    "bailian": "Alibaba Cloud",
}
_DEFAULT_HOSTS = {
    "ark": "ark.cn-beijing.volces.com",
    "deepseek": "api.deepseek.com",
    "openai": "api.openai.com",
    "anthropic": "api.anthropic.com",
    "gemini": "generativelanguage.googleapis.com",
    "openrouter": "openrouter.ai",
    "bailian": "maas.qianwenaiapi.com",
}


def _url_host(url):
    if not isinstance(url, str) or not url.strip():
        return None
    rest = url.strip().split("://", 1)[-1]
    authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
    authority = authority.rsplit("@", 1)[-1]
    if authority.startswith("["):
        return authority[1:].split("]", 1)[0] or None
    return authority.split(":", 1)[0] or None


def _custom_gateway_host(provider, base_url):
    default = _DEFAULT_HOSTS.get(provider)
    if not default or not base_url:
        return None
    host = _url_host(base_url)
    if not host:
        return None
    lower = host.lower()
    if provider == "bailian" and (
        lower == "maas.qianwenaiapi.com"
        or lower == "dashscope.aliyuncs.com"
        or lower.endswith(".dashscope.aliyuncs.com")
    ):
        return None
    if lower == default:
        return None
    return host


def expected_recipient(provider="raixis", *, spec=None, base_url=None):
    if provider == "ollama":
        host = _url_host(base_url)
        if host and not _is_loopback(host):
            return f"hosted services the brain sends screen, text or audio to: the Ollama server at {host} (planner)"
        return LOCAL_RECIPIENT
    if provider == "openai-compatible":
        host = _url_host(base_url)
        if not host:
            return None
        if _is_loopback(host):
            return LOCAL_RECIPIENT
        return f"hosted services the brain sends screen, text or audio to: the OpenAI-compatible server at {host} (planner)"
    company = _COMPANY_NAMES.get(provider)
    if not company:
        return None
    model = spec.split(":", 1)[1].strip() if isinstance(spec, str) and ":" in spec else ""
    routed = None
    if "/" in model:
        candidate = _ROUTED_COMPANIES.get(model.split("/", 1)[0].lower())
        if candidate and candidate != company:
            routed = candidate
    gateway = _custom_gateway_host(provider, base_url)
    if routed and gateway:
        return (
            f"hosted services the brain sends screen, text or audio to: {company} ({routed} model, {gateway}) (planner)"
        )
    if routed:
        return f"hosted services the brain sends screen, text or audio to: {company} ({routed} model) (planner)"
    if gateway:
        return f"hosted services the brain sends screen, text or audio to: {company} ({gateway}) (planner)"
    return f"hosted services the brain sends screen, text or audio to: {company} (planner)"


def verified(probe, provider="raixis", *, spec=None, base_url=None):
    expected = expected_recipient(provider, spec=spec, base_url=base_url)
    return (
        expected is not None
        and "brain verified: it is the brain this launch started" in probe.splitlines()
        and "connected, no screen sent" in probe
        and [line for line in probe.splitlines() if line.startswith("hosted services")] == [expected]
    )


REASONS = {
    "escape": "已连续按两次 Esc 停止。",
    "monitor": "键鼠安全监控不可用，已停止控制。",
    "pipe": "控制通道已断开，已停止控制。",
    "timeout": "任务超时，操作结果待核对。",
    "denied": "未授权本次共享，未发送画面。",
    "declined": "本次操作选择了否，已停止。",
    "approval_timeout": "操作确认已超时，该步未执行。请先核对当前结果。",
    "approval_error": "无法读取确认结果，该步未执行。",
    "approval_stale": "确认后无法核实原目标，已停止，不会自动重试。请核对已执行的步骤。",
    "capture": "无法继续捕获所选范围，请检查窗口、显示器和权限。",
    "target": "目标应用已变化，请重新选择。",
    "connection": "本机执行连接中断，操作结果待核对。",
    "task_stopped": "规划器停止了任务，操作结果待核对。",
    "unverified": "未能从新画面确认结果，请先核对，避免重复执行。",
    "stuck": "画面没有预期变化，已停止重试。",
    "max_turns": "已达到操作步数上限，请核对结果。",
    "refused": "操作被拒绝，未确认最终效果。",
}

MAX_TURNS_RE = re.compile(r"\bStopped after (\d+) turns?\b(?:\s*\(extended (\d+)\))?", re.I)


def max_turns_notice(message):
    match = MAX_TURNS_RE.search(message or "")
    if not match:
        return REASONS["max_turns"]
    turns = int(match.group(1))
    extended = int(match.group(2)) if match.group(2) else 0
    if extended > 0:
        return f"已执行 {turns} 步（已自动延长 {extended} 步），仍未完成，请核对当前画面。"
    return f"已执行 {turns} 步，达到当前步数上限，请核对当前画面。"


def terminal(output, code):
    # Only the native client's machine channel is read. Never parse say/log/stderr.
    lines = output.splitlines()
    states = [s[12:] for s in lines if s.startswith("SD terminal ")]
    if "SD stop monitor" in lines:
        return "monitor"
    if "SD stop pipe" in lines:
        return "pipe"
    if not states and code:
        return next(
            (s[9:] for s in lines if s in ("SD error capture", "SD error monitor", "SD error target")), "connection"
        )
    if len(states) != 1:
        return "connection"
    state = states[0]
    if state != "done":
        return state if state in REASONS else "connection"
    if code or lines.count("SD verified") != 1:
        return "connection"
    results = [s for s in lines if s in ("SD accepted", "SD refused")]
    return "refused" if results and results[-1] == "SD refused" else "done"


def _clean_options(raw):
    if not isinstance(raw, list):
        return []
    out = []
    seen = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        cleaned = " ".join(item.split()).strip()
        if not cleaned or len(cleaned) > 64:
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(cleaned)
        if len(out) >= 4:
            break
    return out


class Task:
    def __init__(self, extra=b""):
        self.extra = extra
        self.startup_lock = threading.Lock()
        self.awaiting_live = True
        self.service = self.client = None
        self.cancelled = threading.Event()
        self.failure = ""
        self.answers = []
        self.draws = set()
        self.pipe = threading.Lock()
        self.start = time.monotonic()
        self.trace = []
        self.problem_code = None
        self.approval_error = None
        self.confirm_limit = confirmation_limit({})
        self.prompt_lock = threading.Lock()
        self.pending_prompt = None
        self.needs_input = False
        self.question_options = []
        self.trace_lock = threading.Lock()
        self.timeline = None
        self.first_pcm = True
        self.partial_received = False
        self.live_id = None
        self.live_ready = False
        self.live_ended_cleanly = False
        self.live_error = None
        self.event_error = None
        self.live_audio = False
        self.reply_voice = False
        self.reply_generation = 0
        self.synthesizing = None
        self.voice_answer = ""
        self.refusal = None

    def record(self, phase):
        # Only fixed internal codes. Replace the previous run, never persist text or pixels.
        with self.trace_lock:
            self.trace.append([round((time.monotonic() - self.start) * 1000), phase])
            if self.timeline is not None:
                self.timeline.add(phase, legacy=self.trace[-120:])
                return
            try:
                dest = Path.home() / ".stardive" / "desktop-last.json"
                dest.parent.mkdir(exist_ok=True)
                tmp = dest.with_suffix(".tmp")
                tmp.write_text(json.dumps(self.trace[-120:]), encoding="ascii")
                # A Windows log viewer can briefly deny rename. Keep the
                # last receipt visible even if it was reading planner_done.
                for delay in (0, 0.015, 0.04, 0.08, 0.16):
                    if delay:
                        time.sleep(delay)
                    try:
                        tmp.replace(dest)
                        break
                    except PermissionError:
                        continue
            except OSError:
                pass

    def finish(self, output, code, expired=False):
        for line in output.splitlines():
            if line in ("SD verified", "SD accepted", "SD refused"):
                self.record(line[3:])
            elif line in ("SD landing uia_focus", "SD landing uia_hit", "SD landing visual_hit", "SD landing settled"):
                self.record(line[3:].replace(" ", "_"))
        if expired and self.live_id:
            self.record("live_watchdog")
            raise Failure("本机执行端在 345 秒内未退出，已停止通话。最后一步结果待核对，请勿重复提交。")
        state = "timeout" if expired else terminal(output, code)
        if self.live_id and "SD live_limit" in output.splitlines() and state == "done":
            self.record("live_limit")
            return dict(text="本次通话已达到设定时限，已停止共享。请核对最后一步。", limit=True)
        if self.live_id and self.live_ended_cleanly and state in ("pipe", "done"):
            self.record("live_muted_done")
            return dict(text="\n".join(self.answers) or "已暂停聆听，停止语音和画面共享。", muted=True)
        if state == "task_stopped":
            if self.approval_error:
                state = self.approval_error
            elif self.problem_code in ("timeout", "unverified", "stuck", "max_turns"):
                state = self.problem_code
            elif self.failure and self.problem_code in ("error", "provider", "model", "task"):
                self.record("model_error")
                raise Failure(self.failure)
        elif state == "connection" and self.failure and self.problem_code == "task":
            self.record("model_error")
            raise Failure(self.failure)
        if state != "done":
            self.record("stopped_after_approval" if state == "approval_stale" else state)
            if state == "max_turns" and self.failure:
                raise Failure(self.failure)
            if state in ("refused", "task_stopped") and self.refusal in REFUSAL_DETAILS:
                raise Failure(REFUSAL_DETAILS[self.refusal])
            raise Failure(REASONS[state])
        self.record("needs_input" if self.needs_input else "done")
        result = dict(text="\n".join(self.answers) or "任务已结束，请核对结果。", needs_input=self.needs_input)
        if self.question_options:
            result["options"] = list(self.question_options)
        return result

    def reply(self, ident, ok, **extra):
        with self.pipe:
            if self.service and self.service.poll() is None and not self.cancelled.is_set():
                self.service.stdin.write((json.dumps(dict(id=ident, ok=ok, **extra)) + "\n").encode())
                self.service.stdin.flush()

    def commands(self):
        reason = "pipe"
        try:
            for line in lines(sys.stdin.buffer, self.extra):
                data = json.loads(line)
                if data.get("stop"):
                    reason = "manual"
                    break
                if data.get("action") == "clear":
                    self.reply(None, True, action="clear")
                    continue
                if "ink" in data:
                    if self.timeline is not None:
                        self.timeline.ink(data)
                    continue
                if data.get("played") is True and self.reply_voice and data.get("stream") == self.live_id:
                    self.record("voice_played")
                    continue
                if "live_audio" in data:
                    active = data["live_audio"]
                    if (
                        self.live_id
                        and self.live_ready
                        and data.get("stream") == self.live_id
                        and isinstance(active, bool)
                    ):
                        with self.pipe:
                            if self.service and self.service.poll() is None:
                                try:
                                    self.service.stdin.write((json.dumps({"live_audio": active}) + "\n").encode())
                                    self.service.stdin.flush()
                                except (OSError, ValueError):
                                    pass
                    continue
                if "text" in data:
                    text = data["text"]
                    if (
                        self.live_id
                        and self.live_ready
                        and data.get("stream") == self.live_id
                        and isinstance(text, str)
                    ):
                        cleaned = text.strip()
                        if cleaned and len(cleaned) <= 200:
                            with self.pipe:
                                if self.service and self.service.poll() is None:
                                    try:
                                        self.service.stdin.write((json.dumps({"live_text": cleaned}) + "\n").encode())
                                        self.service.stdin.flush()
                                    except (OSError, ValueError):
                                        pass
                    continue
                if "pcm" in data:
                    pcm = data["pcm"]
                    if (
                        self.live_id
                        and self.live_ready
                        and data.get("stream") == self.live_id
                        and isinstance(pcm, str)
                        and len(pcm) == 2732
                        and re.fullmatch(r"[A-Za-z0-9+/]{2731}=", pcm)
                    ):
                        with self.pipe:
                            if self.service and self.service.poll() is None:
                                try:
                                    self.service.stdin.write((json.dumps({"pcm": pcm}) + "\n").encode())
                                    self.service.stdin.flush()
                                    if self.first_pcm:
                                        self.first_pcm = False
                                        if self.timeline:
                                            self.timeline.add("first_pcm")
                                except (OSError, ValueError):
                                    # A final audio chunk can race service shutdown. Keep reading
                                    # stop requests and let run_once return the native result.
                                    self.live_ready = False
                                    self.record("live_audio_closed")
                                    if self.client and self.client.poll() is None:
                                        self.live_error = "实时音频通道已断开，已停止本次操作。"
                                        self.client.stdin.close()
                    continue
                ident = data.get("draw")
                if ident in self.draws:
                    self.draws.remove(ident)
                    self.reply(ident, data.get("ok") is True)
        finally:
            self.cancelled.set()
            try:
                self.record(reason)
            except Exception:
                pass
            if self.client:
                try:
                    if self.client.stdin:
                        self.client.stdin.close()
                except Exception:
                    pass
            if self.service:
                try:
                    if self.service.poll() is None:
                        self.service.kill()
                except Exception:
                    pass
                try:
                    self.service.wait(timeout=3)
                except Exception:
                    pass
            # Close any outstanding native consent window by exiting this
            # one-shot helper. The Rust client observes pipe EOF and releases input.
            if self.client:
                try:
                    if self.client.poll() is None:
                        self.client.wait(3)
                except sp.TimeoutExpired:
                    # Includes a native Drive prompt that never received an answer.
                    try:
                        self.client.kill()
                    except Exception:
                        pass
                    try:
                        self.client.wait(2)
                    except Exception:
                        pass
                except Exception:
                    try:
                        self.client.kill()
                    except Exception:
                        pass
            os._exit(2)

    def dismiss_prompt(self, ident=None):
        with self.prompt_lock:
            pending = self.pending_prompt
            if pending and (ident is None or pending[0] == ident):
                pending[1].set()
                self.pending_prompt = None

    def begin_prompt(self, ident, msg):
        # Never run a modal message loop on the voice/event reader. The
        # server still owns the deadline, request ID and post-approval check.
        seconds = float(msg["seconds"])
        if not math.isfinite(seconds) or seconds <= 0:
            self.reply(ident, False)
            return
        deadline = time.monotonic() + min(self.confirm_limit, seconds)
        cancel = threading.Event()
        with self.prompt_lock:
            pending = self.pending_prompt
            if not pending:
                self.pending_prompt = (ident, cancel)
        if pending:
            if pending[0] != ident:
                self.record("approval_busy")
                self.reply(ident, False)
            return
        emit("status", text="等待操作确认 · 请核对目标")
        threading.Thread(
            target=self.wait_for_prompt,
            args=(ident, cancel, deadline, msg["summary"]),
            name="StarDive-approval",
            daemon=True,
        ).start()

    def wait_for_prompt(self, ident, cancel, deadline, summary):
        # Preserve the preview delay, counting it against the original timeout.
        remaining = max(0, deadline - time.monotonic())
        if cancel.wait(min(0.9, remaining / 2)) or self.cancelled.is_set():
            return
        try:
            with dismissible_dialog(cancel):
                answer = operation_prompt(self.scope_note, summary, deadline - time.monotonic())
        except Exception:
            answer = "approval_error"
        with self.prompt_lock:
            if cancel.is_set() or self.cancelled.is_set() or self.pending_prompt != (ident, cancel):
                return
            self.pending_prompt = None
            if time.monotonic() >= deadline:
                answer = "approval_timeout"
            if answer != "approved":
                self.approval_error = answer
        self.record(answer)
        try:
            self.reply(ident, answer == "approved")
        except (OSError, ValueError):
            # The service can exit while the dialog is closing. Never retry.
            self.record("approval_pipe_closed")

    def expire_live_start(self):
        with self.startup_lock:
            if not self.awaiting_live or self.cancelled.is_set() or self.client.poll() is not None:
                return
            self.awaiting_live = False
            self.live_error = "连续语音启动超时，已停止。请检查语音服务后重试。"
            self.record("live_start_timeout")
            self.client.kill()

    def events(self):
        try:
            self.read_events()
        except Exception as exc:
            if self.cancelled.is_set():
                return
            # A dead reader would leave the island waiting for live_ready or
            # an action receipt. Stop this run without logging the payload.
            self.live_ready = False
            self.event_error = "本机状态接收异常，已停止本次操作。请重新启动任务。"
            self.record("event_reader_" + type(exc).__name__)
            if self.service.poll() is None:
                self.service.kill()
        finally:
            self.dismiss_prompt()

    def read_events(self):
        for line in self.service.stdout:
            if not line.startswith(b"SDUI ") or self.cancelled.is_set():
                continue
            msg = json.loads(line[5:])
            event, ident = msg.get("event"), msg.get("id")
            text = str(msg.get("text", ""))
            if event == "timing":
                if self.timeline is not None:
                    self.timeline.service(msg)
                continue
            if event in ("mic_loading", "mic_ready", "mic_failed") and self.live_id:
                self.record(event)
                if event == "mic_failed":
                    self.live_error = "本机人声模型加载失败，请检查声纹设置和模型文件。"
                elif event == "mic_loading":
                    emit("status", text="正在加载本机人声模型")
            elif event == "speech_stage" and self.live_id and self.provider == "raixis":
                stage = msg.get("stage")
                if stage in ("onset", "checking", "recognizing", "preview", "preview_error", "understood", "ignored"):
                    self.record("speech_" + stage)
                    if stage != "preview_error":
                        emit("live", stream=self.live_id, kind="speech", stage=stage, text=text[:400])
            elif event == "private_context":
                emit("private_context", value=msg["value"])
            elif event == "live" and self.live_id:
                kind = msg.get("kind")
                if kind == "reply_only":
                    emit("live", stream=self.live_id, kind="reply_only")
                if kind == "audio_paused":
                    paused = msg.get("paused") is True
                    self.record("live_audio_paused" if paused else "live_audio_resumed")
                    extra = {"error": str(msg["error"])[:200]} if msg.get("error") else {}
                    emit("live", stream=self.live_id, kind="audio_paused", paused=paused, **extra)
                if kind == "ended":
                    self.live_ended_cleanly = True
                    self.live_ready = False
                    self.record("live_ended_muted")
                    emit("live", stream=self.live_id, kind="state", on=False)
                    if self.client and not self.client.stdin.closed:
                        self.client.stdin.close()
                if kind == "view" and msg.get("status") in ("stale", "ready"):
                    self.record("live_view_" + msg["status"])
                    emit("live", stream=self.live_id, kind="view", status=msg["status"])
                if kind == "turn" and self.provider == "raixis" and msg.get("state") in ("done", "asked"):
                    self.record("live_turn_" + msg["state"])
                    emit("live", stream=self.live_id, kind="turn", state=msg["state"])
                    answer, self.voice_answer = self.voice_answer, ""
                    if self.reply_voice and self.live_ready and answer:
                        self.queue_reply(answer)
                if kind == "state":
                    if msg.get("on") is False and msg.get("task_active") is True:
                        self.record("live_audio_paused")
                        emit("live", stream=self.live_id, kind="audio_paused", paused=True)
                        continue
                    with self.startup_lock:
                        if not self.awaiting_live and self.live_error:
                            continue
                        self.awaiting_live = False
                        self.live_ready = msg.get("on") is True
                    self.record("live_on" if self.live_ready else "live_off")
                    emit("live", stream=self.live_id, kind="state", on=self.live_ready)
                    if not self.live_ready:
                        reason = str(msg.get("error", ""))
                        if reason:
                            self.live_error = (
                                problem(reason, self.provider)
                                if self.provider == "raixis"
                                else "请检查豆包语音密钥和实时音视频权限。"
                                if "key" in reason.lower()
                                else "实时音视频连接中断，请检查网络和服务状态。"
                            )
                            self.record("live_error")
                        if self.client and not self.client.stdin.closed:
                            self.client.stdin.close()
                elif kind == "audio" and self.live_ready:
                    if not self.live_audio:
                        self.record("live_audio")
                        self.live_audio = True
                    emit("live", stream=self.live_id, kind=kind, pcm=msg["pcm"])
                elif kind == "transcript" and msg.get("role") in ("agent", "user"):
                    final = msg.get("final") is True
                    after_reply = msg.get("after_reply") is True
                    acting = msg.get("acting") is True
                    if final:
                        conversation(msg["role"], text)
                    if not final and not self.partial_received:
                        self.partial_received = True
                        if self.timeline:
                            self.timeline.add("partial_" + msg["role"])
                    if final:
                        self.partial_received = False
                        if msg["role"] == "user" and not after_reply:
                            self.live_audio = False
                        self.record("live_" + msg["role"])
                        if msg["role"] == "user" and not after_reply:
                            if self.provider == "raixis":
                                self.reply_generation += 1
                                self.synthesizing = None
                                if self.reply_voice:
                                    emit("live", stream=self.live_id, kind="interrupted")
                            self.voice_answer = ""
                            self.refusal = None
                            self.failure = ""
                            self.problem_code = None
                    question = msg.get("question") is True and msg["role"] == "agent"
                    options = _clean_options(msg.get("options")) if question else []
                    extra = {}
                    if question:
                        extra["question"] = True
                        if options:
                            extra["options"] = options
                    if after_reply:
                        extra["after_reply"] = True
                    if acting:
                        extra["acting"] = True
                    emit(
                        "live",
                        stream=self.live_id,
                        kind=kind,
                        role=msg["role"],
                        final=final,
                        text=text[:400],
                        **extra,
                    )
                elif kind == "activity":
                    if msg.get("interrupted"):
                        self.voice_answer = ""
                        self.refusal = None
                        self.record("live_interrupt")
                        # A VAD onset can be a click or other short noise. Actions
                        # still stop immediately. Until the first audio arrives,
                        # supersede completed replies only on a real transcript.
                        if self.provider == "raixis" and self.synthesizing == self.reply_generation:
                            self.record("voice_pending_at_onset")
                        else:
                            self.reply_generation += 1
                            emit("live", stream=self.live_id, kind="interrupted")
                    elif msg.get("who") == "user" and msg.get("active") is False:
                        self.live_audio = False
                        self.voice_answer = ""
                        self.refusal = None
                        self.failure = ""
                        self.problem_code = None
                        emit("live", stream=self.live_id, kind="user_turn")
            elif event == "status" and self.live_id:
                label = msg.get("label")
                if label in ("Listening", "Working"):
                    emit("live", stream=self.live_id, kind="status", label=label)
            elif event == "approve":
                self.begin_prompt(ident, msg)
            elif event == "dismiss" and ident:
                self.dismiss_prompt(ident)
            elif event in ("readback_begin", "readback_only"):
                self.record(event)
                if self.live_id:
                    emit("live", stream=self.live_id, kind="review")
            elif event == "post_frame":
                self.record("fresh_after_input" if msg.get("fresh") is True else "missing_after_input")
            elif event in ("approval_pending", "ack"):
                if event == "ack":
                    self.refusal = None
                    if msg.get("channel") in ("uia", "postmessage", "sendinput", "native_open"):
                        self.record("via_" + msg["channel"])
                verb = msg.get("verb")
                if verb not in (
                    "open",
                    "click",
                    "double",
                    "type",
                    "press",
                    "scroll",
                    "move",
                    "inspect",
                    "drag",
                    "el_type",
                    "el_focus",
                    "el_press",
                ):
                    verb = "other"
                self.record(event + "_" + verb)
                if event == "ack" and verb in ("move", "double", "click", "drag", "scroll"):
                    posted = msg.get("channel") in ("sendinput", "postmessage")
                    emit("pointer_end", cmd_id=msg.get("cmd_id"), verb=verb, ok=posted)
            elif event == "speech_cancelled_job" and self.live_id:
                self.record("speech_cancelled_job")
            elif (
                event == "speaker"
                and self.live_id
                and msg.get("state") in ("short", "other", "recognizing", "locked", "matched", "ignored", "retry")
            ):
                self.record("speaker_" + msg["state"])
                emit("live", stream=self.live_id, kind="speaker", state=msg["state"])
            elif event == "caption" and msg.get("state") in (
                "found",
                "unclear",
                "near",
                "elsewhere",
                "still_visible",
                "changed",
                "unverified",
            ):
                self.record("caption_" + msg["state"])
            elif event == "frame_refresh":
                self.record("frame_" + ("rechecked" if msg.get("same") else "replan"))
            elif event == "input_refused":
                emit("pointer_end", ok=False)
                reason = msg.get("reason")
                if reason not in (
                    "off_target_window",
                    "no_frame_mapping",
                    "stale_target",
                    "bad_command",
                    "ambiguous_app",
                    "unsupported_app",
                    "app_not_foreground_on_display",
                    "open_failed",
                    "open_needs_location",
                    "open_not_found",
                    "focus_unverified",
                    "off_target_app",
                    "element_disabled",
                    "no_target_app",
                    "input",
                    "modifier_held",
                ):
                    reason = "other"
                detail = msg.get("detail")
                self.refusal = detail if isinstance(detail, str) and detail in REFUSAL_DETAILS else reason
                if self.refusal != reason:
                    self.record("guard_" + self.refusal)
                self.record("refused_" + reason)
            elif event in ("approval_timeout", "approval_stale"):
                if ident:
                    self.dismiss_prompt(ident)
                self.approval_error = event
                cause = msg.get("cause")
                if event == "approval_stale" and cause in ("pixels", "geometry", "age", "no_frame", "point", "client"):
                    self.record("mismatch_" + cause)
                self.record(event)
            elif event == "preview":
                emit("step", verb="待确认位置", point=msg.get("point"), surface=msg.get("surface"))
            elif event == "problem":
                self.problem_code = msg.get("code")
                self.failure = (
                    max_turns_notice(text) if self.problem_code == "max_turns" else problem(text, self.provider)
                )
                if self.live_id and self.provider == "raixis":
                    self.record("live_turn_error")
                    if self.problem_code == "timeout":
                        self.record("live_turn_timeout")
                    self.failure = live_problem(self.problem_code, text, self.refusal)
                    conversation("error", self.failure)
                    self.voice_answer = ""
                    emit("live", stream=self.live_id, kind="turn_error", text=self.failure)
                    if self.reply_voice and self.live_ready:
                        notice = REFUSAL_DETAILS.get(self.refusal, "这一步没有完成，请查看小岛提示。")
                        self.queue_reply(notice)
                else:
                    conversation("error", self.failure)
            elif event == "task":
                self.needs_input = msg.get("needs_input") is True
                if msg.get("state") == "active":
                    self.question_options = []
                if msg.get("state") in ("active", "done", "stopped"):
                    self.record("planner_" + msg["state"])
                    if self.live_id:
                        emit("live", stream=self.live_id, kind="task", state=msg["state"], needs_input=self.needs_input)
            elif event == "summary" and not self.live_id:
                if text and not self.answers:
                    conversation("agent", text)
                    self.answers.append(text)
                    self.record("summary_received")
            elif event == "say":
                question = msg.get("question") is True
                options = _clean_options(msg.get("options")) if question else []
                self.answer(text, question=question, options=options)
            elif event == "step":
                verb = msg.get("verb")
                known = ("open", "click", "type", "press", "scroll", "move", "inspect", "drag", "wait", "do", "done")
                self.record(verb if verb in known else "step")
                if self.timeline and msg.get("point") and msg.get("surface") and self.pointer and verb != "inspect":
                    self.timeline.add("overlay_requested", cmd_id=msg.get("cmd_id"), verb=verb)
                emit("step", cmd_id=msg.get("cmd_id"), verb=verb, point=msg.get("point"), surface=msg.get("surface"))
            elif event == "draw":
                if msg.get("shape") in ("box", "rect"):
                    self.record("annotation_box")
                if msg.get("shape") == "answer":
                    self.answer(str(msg["args"].get("text", "")), drawing=True)
                    self.reply(ident, True)
                else:
                    self.draws.add(ident)
                    emit("draw", drawing=msg)

    def queue_reply(self, text):
        self.reply_generation += 1
        self.synthesizing = self.reply_generation
        self.record("voice_requested")
        threading.Thread(target=self.speak_reply, args=(text, self.reply_generation), daemon=True).start()

    def speak_reply(self, text, generation):
        def current():
            return self.live_ready and not self.cancelled.is_set() and self.reply_generation == generation

        if not current() or not self.reply_voice or self.provider != "raixis":
            return
        try:
            from freefall.live.seed_realtime import SeedRealtimeBackend

            key = saved_key("seed")
            if not key:
                raise Failure("请先保存豆包语音密钥。")
            if not current():
                return
            pcm = asyncio.run(SeedRealtimeBackend(api_key=key).render_reply(text))
            if current():
                self.synthesizing = None
                self.record("voice_received")
            for offset in range(0, len(pcm), 24000):
                if not current():
                    return
                emit(
                    "live",
                    stream=self.live_id,
                    kind="audio",
                    last=offset + 24000 >= len(pcm),
                    pcm=base64.b64encode(pcm[offset : offset + 24000]).decode("ascii"),
                )
        except Exception as exc:
            if current():
                self.synthesizing = None
                self.record("voice_failed")
                emit(
                    "live",
                    stream=self.live_id,
                    kind="voice_error",
                    text=str(exc) if isinstance(exc, Failure) else "豆包语音播报失败，请检查语音密钥和实时音视频权限。",
                )

    def answer(self, text, *, drawing=False, question=False, options=None):
        conversation("agent", text)
        cleaned = _clean_options(options) if question else []
        if question:
            self.needs_input = True
        if cleaned:
            self.question_options = cleaned
        elif not drawing:
            self.question_options = []
        extra = {"question": True, **({"options": cleaned} if cleaned else {})} if question else {}
        if self.live_id and self.provider == "raixis":
            self.voice_answer = text.strip()[:400]
            self.record("live_agent")
            emit("live", stream=self.live_id, kind="transcript", role="agent", final=True, text=text[:400], **extra)
        else:
            self.answers.append(text)
            if not drawing:
                emit("answer", text=text, **extra)

    def run(self, req):
        self.confirm_limit = confirmation_limit(req)
        self.pointer = req.get("pointer") is True
        self.timeline = Timeline("live" if req.get("op") == "live" else "task")
        if os.environ.get("STARDIVE_JOURNAL") == "1":
            self.timeline.observer = private_row
            if req.get("op") == "task":
                conversation("user", req.get("text"))
        try:
            return self._run(req)
        except Exception:
            self.timeline.add("failed")
            raise
        finally:
            self.timeline.add("ended")
            self.timeline.close()

    def _run(self, req):
        self.record("start")
        threading.Thread(target=self.commands, daemon=True).start()
        island = os.environ.pop("STARDIVE_ISLAND_INPUT", "") == "1" and os.environ.get("STARDIVE_DESKTOP_UI") == "1"
        if req.get("op") == "live":
            route = (req.get("provider", "raixis"), req.get("speech"))
            if (
                not island
                or route[0] != "raixis"
                or route[1] not in ("raixis-live", "local-live")
                or req.get("mode") not in ("drive", "background")
                or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", str(req.get("stream")))
            ):
                raise Failure("StarDive 仅支持通过锐识网关使用连续语音，请从小岛使用前台或后台模式。")
            if req["speech"] == "local-live":
                local_model(req)
            self.live_id = req["stream"]
            self.reply_voice = False
            req = dict(req, provider="raixis", text="Raixis-Live")
        self.provider = req.get("provider", "raixis")
        service = task_service(self.provider, req)
        selected = scope(req)
        self.binding = None
        for attempt in range(2):
            start = len(self.trace)
            try:
                return self.run_once(req, island, selected, service)
            except Failure:
                phases = [phase for _, phase in self.trace[start:]]
                if self.event_error:
                    raise Failure(self.event_error) from None
                if self.live_id or not (island and req["mode"] == "drive" and first_key_refused(phases)):
                    raise
                if (
                    attempt
                    or not self.binding
                    or self.cancelled.is_set()
                    or self.approval_error
                    or self.problem_code in ("timeout", "unverified", "stuck")
                ):
                    raise Failure("前台窗口不在目标范围内，按键未执行。请核对目标应用和显示器。") from None
                self.record("focus_reobserve")
                emit("status", text="首次按键未执行，正在重新定位窗口")
                if self.cancelled.wait(0.15):
                    raise Failure("已停止。") from None
                # Fresh service, frame and plan. Never re-inject the old key.
                self.client = self.service = None
                self.answers.clear()
                self.draws.clear()
                self.failure = ""
                self.problem_code = None
                self.needs_input = False

    def run_once(self, req, island, selected, service):
        app, description, original_pin = selected
        pin = original_pin.copy()
        mode, text = req["mode"], req["text"].strip()
        spec, label, cost, service_keys = service
        profile = None
        if self.provider == "raixis":
            emit("status", text="正在验证锐识账号")
            self.record("account_start")
            try:
                profile = allowed_account()
            except Exception:
                self.record("account_failed")
                raise
            self.record("account_ready")
            if self.live_id:
                text = live_route(req["speech"], profile)
                hosted = text in ("Raixis-Qwen", "Raixis-Realtime")
                emit("live", stream=self.live_id, kind="route", hosted=hosted)
                self.record("realtime_gateway" if hosted else "voice_disabled")
        text_live = None if self.live_id else text_live_provider(self.provider, mode, profile)
        if text_live:
            self.record("text_qwen_live")
        self.scope_note = f"{description}\n本次指令：{text[:150]}{'…' if len(text) > 150 else ''}"
        args = task_args(mode, app, text, island=island)
        self.record(self.provider)
        if self.live_id:
            self.record("live_connect")
        self.record(mode)
        foreground = island and mode == "drive"
        focus = app
        if foreground and self.binding and self.binding != (focus, pin.get("STARDIVE_BOUND_INSTANCE")):
            raise Failure("重新定位时目标已变化，未重试。")
        if foreground and focus:
            if self.cancelled.is_set():
                raise Failure("已停止。")
            self.binding = (focus, pin["STARDIVE_BOUND_INSTANCE"])
            state = focus_bound_app(*self.binding, pin.get("STARDIVE_DISPLAY"))
            self.record(state)
            if state == "target_other_display":
                raise Failure("目标窗口不在所选显示器，未发送键鼠操作。")
            if state not in ("target_ready", "target_focused"):
                raise Failure("所选窗口已变化或无法切到前台，未执行任何操作。")
        elif focus:
            if self.cancelled.is_set():
                raise Failure("已停止。")
            state = prepare_bound_app(
                focus, pin["STARDIVE_BOUND_INSTANCE"], mode=mode, display=pin.get("STARDIVE_DISPLAY")
            )
            if state in ("target_restored", "target_woken"):
                self.record(state)
            elif state == "target_other_display":
                raise Failure("目标窗口不在所选显示器，未发送键鼠操作。")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = str(s.getsockname()[1])
        url = "ws://127.0.0.1:" + port + "/v1/session"
        # Same preference as Mac. Only an explicit false from the local
        # island applies to this owned session. Unknown callers default to ask.
        ask = not (island and req.get("confirmRisky") is False)
        self.record("confirm_on" if ask else "confirm_off")
        env = dict(
            os.environ,
            FREEFALL_OWNER_TOKEN=secrets.token_hex(32),
            FREEFALL_OWNER_BRAIN=url,
            STARDIVE_LIVE="1" if self.live_id else "0",
            STARDIVE_SPEAKER="off",
            STARDIVE_GATEWAY_MIC="1" if self.live_id and self.provider == "raixis" else "0",
            STARDIVE_TIMELINE="1",
            STARDIVE_SPEECH_LANGUAGE=speech_language(req),
            FREEFALL_EXIT_WITH_APP="1",
            STARDIVE_CONFIRM_RISKY="1" if ask else "0",
            STARDIVE_PACE=str([0, 1, 2][int(req["pace"])]),
            STARDIVE_POINTER_TOLERANCE=req["tolerance"],
        )
        env.pop("FREEFALL_APP_BASE_URLS", None)
        env.pop("STARDIVE_TEXT_LIVE_PROVIDER", None)
        if text_live:
            env["STARDIVE_TEXT_LIVE_PROVIDER"] = text_live
        base_url = task_base_url(self.provider, req)
        if self.provider == "ollama":
            env["FREEFALL_OLLAMA_BASE_URL"] = base_url or DEFAULT_BASE_URLS["ollama"]
            if base_url:
                env["FREEFALL_APP_BASE_URLS"] = "ollama"
        elif not is_official_build() and self.provider != "raixis":
            if self.provider == "bailian" and not base_url:
                env["FREEFALL_BAILIAN_PLATFORM"] = "qianwen"
            if base_url:
                env[f"FREEFALL_{self.provider.upper().replace('-', '_')}_BASE_URL"] = base_url
                env["FREEFALL_APP_BASE_URLS"] = self.provider
        if self.live_id and self.provider == "raixis":
            from freefall.audio.speaker_profile import default_windows_profile_path

            speaker = req.get("speaker", "session")
            if speaker not in ("off", "session", "saved"):
                raise Failure("请重新选择说话人校验模式。")
            if speaker == "saved" and not default_windows_profile_path().is_file():
                raise Failure("请先在语音设置里录入声纹，或改为仅本次通话。")
            env["STARDIVE_SPEAKER"] = speaker
            if req.get("speech") == "local-live":
                env["STARDIVE_WINDOWS_ASR"] = local_model(req)
        options = dict(creationflags=sp.CREATE_NO_WINDOW, stdout=sp.PIPE, stdin=sp.PIPE, stderr=sp.DEVNULL)
        emit("status", text="正在连接本机服务")
        previous = None
        if island and self.provider in ("ark", "raixis"):
            env["STARDIVE_MEMORY_PROVIDER"] = self.provider
            previous = req.get("_previous")
            if previous:
                env["STARDIVE_CONTEXT_PIPE"] = "1"
        service_log = _open_service_log()
        service_options = {**options, "stderr": service_log if service_log is not None else sp.DEVNULL}
        try:
            self.service = sp.Popen(
                [
                    *CLI,
                    "serve",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    port,
                    "--only-named-hosted",
                    "--config",
                    "desktop.toml",
                    "--stt",
                    "off",
                    "--provider",
                    spec,
                ],
                env={**env, **service_keys},
                **service_options,
            )
        finally:
            if service_log is not None:
                service_log.close()
        if previous:
            with self.pipe:
                self.service.stdin.write((json.dumps(previous, ensure_ascii=False) + "\n").encode())
                self.service.stdin.flush()
        reader = threading.Thread(target=self.events, daemon=True)
        reader.start()
        try:
            deadline = time.monotonic() + 35
            while True:
                if self.service.poll() is not None:
                    reader.join(timeout=1)
                    raise Failure(self.live_error or "本机服务启动失败。")
                if time.monotonic() >= deadline:
                    self.record("service_start_timeout")
                    raise Failure("本机服务启动超时，已停止。")
                try:
                    with socket.create_connection(("127.0.0.1", int(port)), 0.2):
                        break
                except OSError:
                    time.sleep(0.12)
            probe_log = _open_client_log()
            probe_options = {**options, "stderr": probe_log if probe_log is not None else sp.DEVNULL}
            try:
                probe = sp.run([CLIENT, "--brain", url], timeout=12, env=env, **probe_options)
            finally:
                if probe_log is not None:
                    probe_log.close()
            if probe.returncode or not verified(
                probe.stdout.decode("utf8", "replace"), self.provider, spec=spec, base_url=base_url
            ):
                raise Failure("本机服务身份或接收方不符，已取消共享。")
            if not island:
                # Legacy non-island callers have no visible destination indicator.
                self.record("consent")
                note = (
                    f"{description}\n{label} / {MODES[mode]}\n{spec.split(':', 1)[1]}\n\n"
                    f"将发送任务、画面和控件信息，{cost}。连按两次 Esc 停止。\n\n{text[:320]}"
                )
                if not confirm("StarDive · 确认本次共享", note):
                    self.record("denied")
                    raise Failure("已取消，未共享屏幕。")
            if self.cancelled.is_set():
                raise Failure("已停止。")
            if self.service.poll() is not None:
                raise Failure("服务已退出。")
            emit("status", text="正在处理 · " + description)
            client_log = _open_client_log()
            client_options = {**options, "stderr": client_log if client_log is not None else sp.DEVNULL}
            try:
                self.client = sp.Popen(
                    [CLIENT, *args, "--brain", url],
                    env={
                        **env,
                        **pin,
                        "STARDIVE_RESULT": "1",
                        "STARDIVE_GLIDE": "1" if req.get("pointer") is True else "0",
                    },
                    **client_options,
                )
            finally:
                if client_log is not None:
                    client_log.close()
            if island:
                # One instruction over the existing pipe. Closing it still stops input.
                if self.cancelled.is_set():
                    self.client.stdin.close()
                    raise Failure("已停止。")
                self.client.stdin.write(f"{mode}\t{text}\n".encode("utf-8"))
                self.client.stdin.flush()
                self.record("submitted")
            # communicate() would close stdin and signal an emergency stop.
            expired = threading.Event()

            def expire():
                if self.client.poll() is None:
                    expired.set()
                    self.client.kill()

            # Continuous live sessions no longer impose a 5-minute total-duration cutoff;
            # idle silence is handled by auto-pausing listening in the UI (matching macOS).
            timer = None if self.live_id else threading.Timer(220, expire)
            startup = threading.Timer(25, self.expire_live_start) if self.live_id else None
            if startup:
                startup.start()
            if timer:
                timer.start()
            try:
                lines_out = []
                for raw in self.client.stdout:
                    if raw.startswith(b"SD timing "):
                        if self.timeline:
                            self.timeline.native(raw)
                    else:
                        lines_out.append(raw)
                output = b"".join(lines_out).decode("utf8", "replace")
                code = self.client.wait()
            finally:
                if startup:
                    startup.cancel()
                if timer:
                    timer.cancel()
            self.live_ready = False
            self.service.kill()
            reader.join(timeout=1)
            if self.cancelled.is_set():
                raise Failure("已停止。")
            if self.event_error:
                raise Failure(self.event_error)
            if self.live_error:
                raise Failure(self.live_error)
            return self.finish(output, code, expired.is_set())
        finally:
            if self.client:
                try:
                    if self.client.poll() is None and self.client.stdin:
                        self.client.stdin.close()
                except Exception:
                    pass
                try:
                    if self.client.poll() is None:
                        self.client.wait(timeout=3)
                except Exception:
                    try:
                        self.client.kill()
                    except Exception:
                        pass
                    try:
                        self.client.wait(timeout=2)
                    except Exception:
                        pass
            if self.service:
                try:
                    if self.service.poll() is None:
                        self.service.kill()
                except Exception:
                    pass
                try:
                    self.service.wait(timeout=3)
                except Exception:
                    pass


def local_model(req):
    from freefall.audio import windows_asr as asr

    spec = req.get("asrModel", asr.DEFAULT)
    if spec != asr.DEFAULT:
        if spec not in (asr.SMALL, asr.LARGE):
            raise Failure("请选择支持的本机语音模型。")
        if not asr.installed(spec):
            raise Failure("请先在「模型与语音 → 语音」下载所选千问模型。")
    return spec


def run(req, extra=b""):
    op = req["op"]
    if op == "recharge":
        from freefall import raixis_auth

        # Do not accept a URL from the WebView. Use the Mac account page and
        # its HTTPS Raixis host restriction for server-provided links.
        profile = raixis_auth.fetch_account()
        url = profile.get("recharge_url")
        if not isinstance(url, str) or not re.fullmatch(
            r"https://(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)*raixis\.com(?:\:443)?(?:/[^\s\\]*)?", url, re.I | re.ASCII
        ):
            url = "https://www.raixis.com/recharge?tab=credits&from=stardive"
        if not _open_external_url(url):
            raise Failure("无法打开锐识充值页面，请检查默认浏览器。")
        return {}
    if op == "asr_model":
        from freefall.audio import windows_asr as asr

        spec = req.get("asrModel")
        last = -1

        def progress(done, total):
            nonlocal last
            percent = min(99, done * 100 // total)
            if percent != last:
                emit("asr_progress", model=spec, percent=percent)
                last = percent

        try:
            if req.get("action") == "install":
                asr.install(spec, progress)
            elif req.get("action") != "status":
                raise Failure("未知语音模型操作。")
            return dict(installed=asr.installed(spec))
        except asr.ModelError as exc:
            raise Failure(str(exc)) from None
        except OSError:
            raise Failure("模型文件读写失败，请检查磁盘空间和文件权限。") from None
    if op == "speaker":
        try:
            action = req.get("action")
            if action == "enroll":
                audio = req.get("pcm")
                if not isinstance(audio, str) or len(audio) > 960000:
                    raise ValueError
                pcm_bytes = base64.b64decode(audio, validate=True)
                _enroll_voice_profile(pcm_bytes, enabled=True)
            elif action == "remove":
                _delete_voice_profile()
            elif action != "read":
                raise ValueError
            return dict(saved=_voice_profile_status()["enrolled"])
        except Failure:
            raise
        except (OSError, ValueError, RuntimeError):
            raise Failure("声纹操作失败。录入时请单独连续说话至少 4 秒，并检查本机模型。") from None
    if op == "voice_profile":
        try:
            action = req.get("action")
            raw = req.get("pcm", "")
            if not isinstance(raw, str) or len(raw) > 960000:
                raise Failure("声纹录音长度无效。")
            pcm_bytes = base64.b64decode(raw, validate=True) if raw else b""
            if action == "status":
                return dict(_voice_profile_status(), modelReady=_windows_voice_models_ready())
            if action == "prepare":
                _ensure_windows_voice_models()
                return dict(_voice_profile_status(), modelReady=True)
            if action == "enroll":
                enabled = True if req.get("enabled") is None else bool(req.get("enabled"))
                return _enroll_voice_profile(pcm_bytes, enabled=enabled)
            if action == "toggle":
                return _toggle_voice_profile(bool(req.get("enabled")))
            if action == "delete":
                return _delete_voice_profile()
            raise Failure("未知声纹操作。")
        except Failure:
            raise
        except Exception:
            raise Failure("无法准备本地声纹，请检查网络、模型及本机存储权限。") from None
    if op in KEY_OPS:
        if is_official_build() or op.startswith("seed_"):
            raise Failure("当前版本不支持此 API 密钥。")
        return key_settings(req)
    if op == "notes":
        from freefall.app_notes import AppNotes
        from freefall.server.windows_memory import clean

        notes = AppNotes.in_data_dir(Path.home() / ".stardive")
        action, name, text, index = req.get("action"), req.get("app"), req.get("text"), req.get("index")
        try:
            current = apps()
            valid_names = (
                {a.get("exec") or a["label"] for a in current}
                | {a["label"] for a in current}
                | {a.get("display_name") or a["label"] for a in current}
            )
            if action == "add" and name in valid_names and isinstance(text, str) and clean(text) == text.strip():
                notes.add(name, text)
            elif action == "update" and isinstance(name, str) and isinstance(text, str) and clean(text) == text.strip():
                notes.update_line(name, index, text)
            elif action == "remove_line" and isinstance(name, str):
                notes.remove_line(name, index)
            elif action == "remove":
                notes.remove(name)
            elif action != "read":
                raise ValueError
            return dict(notes=notes.all(), choices=[a.get("display_name") or a["label"] for a in current])
        except (OSError, ValueError):
            raise Failure("请检查应用是否仍在运行，备注需为单行且不含敏感信息，每个应用最多 5 条。") from None
    if op == "memory":
        from freefall.server.windows_memory import Memory

        provider = req.get("provider", "raixis")
        if provider != "raixis" and is_official_build():
            raise Failure("官方版仅支持锐识账号服务。")
        if provider not in ("raixis", "ark"):
            raise Failure("当前模型服务没有本机记忆。")
        try:
            return Memory(provider).update(req)
        except (OSError, ValueError):
            raise Failure("未能更新本机记忆，请检查内容是否为空或包含敏感信息，以及本机存储权限。") from None
    if op == "version_info":
        from freefall import __version__, hotfix

        st = hotfix.runtime_status(brain_dir=ROOT / "brain")
        return dict(
            version=st["effective_version"] or __version__,
            bundled_version=st["bundled_version"] or __version__,
            patch_version=st["patch_version"],
            patch_healthy=st["patch_healthy"],
        )
    if op == "update_check":
        from freefall import __version__, hotfix, update

        st = hotfix.runtime_status(brain_dir=ROOT / "brain")
        current = st["effective_version"] or __version__
        shell = st["bundled_version"] or __version__
        try:
            out = update._pick_combined_update(
                current,
                "windows-x64",
                shell_version=shell,
                deps_sha256=st["deps_sha256"],
                patch_root=None,
                windows_desktop=True,
            )
        except update.UpdateError as exc:
            raise Failure(f"检查更新失败：{exc}") from None
        asset = out.get("asset") or {}
        return dict(
            status=out.get("status", "error"),
            kind=out.get("kind", "installer"),
            current=out.get("current", current),
            version=out.get("version"),
            size=asset.get("size"),
            source=out.get("source"),
            notes_url=out.get("notes_url"),
            releases_url=out.get("releases_url"),
            message=out.get("message") or "",
        )
    if op == "update_apply":
        from freefall import __version__, hotfix, update

        st = hotfix.runtime_status(brain_dir=ROOT / "brain")
        current = st["effective_version"] or __version__
        shell = st["bundled_version"] or __version__
        try:
            out = hotfix.download_and_apply(
                current,
                shell_version=shell,
                deps_sha256=st["deps_sha256"],
                platform="windows-x64",
            )
        except update.UpdateError as exc:
            raise Failure(f"热更新失败：{exc}") from None
        return dict(
            status=out.get("status", "applied"),
            version=out.get("version"),
            current=current,
            files=out.get("files", 0),
        )
    if op == "update_download":
        return download_windows_installer(req)
    if op == "history":
        return handle_history(req)
    if op == "diagnostic_report":
        return build_diagnostic_report(req)
    if op == "funnel":
        from freefall import raixis_auth

        stage = req.get("stage")
        if not isinstance(stage, str) or stage not in raixis_auth.ACTIVATION_FUNNEL_STAGES:
            raise Failure("无效的激活漏斗阶段。")
        _report_activation_funnel(stage, mode=req.get("mode"))
        return dict(ok=True, stage=stage)
    if op == "feedback_qr":
        return fetch_feedback_qr(req)
    if op == "screens":
        return screens()
    if op == "apps":
        return apps()
    if op == "task":
        if req.get("provider", "raixis") == "raixis":
            _report_activation_funnel("first_command_sent", mode=req.get("mode"))
        started = time.time()
        try:
            res = Task(extra).run(req)
        except Failure as exc:
            record_history_entry(
                req,
                status="stopped" if str(exc).startswith(("已停止", "已取消", "已连续")) else "error",
                result=str(exc),
                started=started,
            )
            raise
        record_history_entry(
            req,
            status="needs_input" if res.get("needs_input") else "done",
            result=str(res.get("text") or ""),
            started=started,
        )
        return res
    if op == "live":
        return Task(extra).run(req)
    if op == "voice":
        timeline = Timeline("voice")
        if os.environ.get("STARDIVE_JOURNAL") == "1":
            timeline.observer = private_row
        try:
            timeline.add("recording_received")
            return transcribe_voice(req, timeline)
        except Exception:
            timeline.add("failed")
            raise
        finally:
            timeline.close()
    return account(op, extra)


WINDOWS_INSTALLER_NAME = "StarDive-windows-x64.exe"
WINDOWS_PUBLISHER = "Beijing Starixs Technology Co., Ltd"
HISTORY_LIMIT = 60


def _history_path():
    return Path.home() / ".stardive" / "task-history.json"


def _acquire_history_lock(fh):
    deadline = time.monotonic() + 2.0
    if sys.platform == "win32":
        import msvcrt

        while True:
            try:
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    return
                time.sleep(0.02)
    else:
        import fcntl

        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError:
                if time.monotonic() >= deadline:
                    return
                time.sleep(0.02)


def _release_history_lock(fh):
    try:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


class _HistoryLock:
    def __init__(self):
        self.fh = None

    def __enter__(self):
        lock_path = _history_path().with_suffix(".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.fh = lock_path.open("a+b")
            _acquire_history_lock(self.fh)
        except OSError:
            self.fh = None
        return self

    def __exit__(self, *_):
        if self.fh is not None:
            _release_history_lock(self.fh)
            try:
                self.fh.close()
            except OSError:
                pass
            self.fh = None


def _load_history():
    path = _history_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def _save_history(entries):
    path = _history_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=".task-history-", suffix=".tmp", delete=False
        ) as fh:
            tmp = Path(fh.name)
            fh.write(json.dumps(entries[:HISTORY_LIMIT], ensure_ascii=False, indent=2))
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def record_history_entry(req, *, status, result, started):
    try:
        from freefall.redact import redact

        title = redact(str(req.get("text") or "").strip())[:200]
        if not title:
            return
        entry = dict(
            id=f"{int(started * 1000)}-{os.getpid()}",
            title=title,
            status=status,
            mode=str(req.get("mode") or "drive"),
            provider=str(req.get("provider") or "raixis"),
            scope=str(req.get("label") or req.get("scope") or ""),
            result=redact(str(result or "").strip())[:600],
            startedAt=int(started * 1000),
            durationMs=max(0, int((time.time() - started) * 1000)),
        )
        with _HistoryLock():
            items = _load_history()
            items.insert(0, entry)
            _save_history(items)
    except Exception:
        pass


def handle_history(req):
    action = req.get("action") or "list"
    if action == "clear":
        try:
            with _HistoryLock():
                _save_history([])
        except OSError:
            raise Failure("无法清空任务记录，请检查本机存储权限。") from None
        return dict(items=[])
    if action == "list":
        with _HistoryLock():
            return dict(items=_load_history())
    raise Failure("不支持的任务记录操作。")


def _verify_windows_installer(file_path, expected_version):
    script = (
        "$ErrorActionPreference='Stop';"
        "$s=Get-AuthenticodeSignature -LiteralPath $env:STARDIVE_INSTALLER;"
        "if($s.Status -ne 'Valid' -or !$s.TimeStamperCertificate -or "
        "$s.SignerCertificate.GetNameInfo('SimpleName',$false) -cne 'Beijing Starixs Technology Co., Ltd'){exit 1};"
        "if((Get-Item -LiteralPath $env:STARDIVE_INSTALLER).VersionInfo.FileVersion -ne ($env:STARDIVE_VERSION + '.0')){exit 2};"
        "exit 0"
    )
    ps_exe = (
        Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    )
    env = {
        **os.environ,
        "STARDIVE_INSTALLER": str(file_path),
        "STARDIVE_VERSION": expected_version,
    }
    proc = sp.run(
        [str(ps_exe), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
        env=env,
        capture_output=True,
        timeout=60,
        creationflags=getattr(sp, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        raise Failure("安装包数字签名或版本号校验未通过，已自动删除。")


def download_windows_installer(req):
    from freefall import __version__, hotfix, update

    st = hotfix.runtime_status(brain_dir=ROOT / "brain")
    current = st["effective_version"] or __version__
    cur4 = hotfix.parse_version4(current)
    base_current_3 = f"{cur4[0]}.{cur4[1]}.{cur4[2]}"
    expected = str(req.get("version") or "").strip()
    if expected and not re.fullmatch(r"\d+\.\d+\.\d+", expected):
        raise Failure("无效的目标版本号。")

    desktop_feeds = [
        update.Feed.starixs_mirror(update.OFFICIAL_OSS_BASE + "/windows"),
        update.Feed.starixs_mirror(update.OFFICIAL_MIRROR_BASE + "/windows"),
    ]
    checked = None
    active_feed = None
    last_err = None
    for idx, feed in enumerate(desktop_feeds):
        try:
            checked = update.check(base_current_3, "windows-x64", feed=feed)
            active_feed = feed
            break
        except update.UpdateError as exc:
            if not exc.recoverable or idx == len(desktop_feeds) - 1:
                raise Failure(f"检查安装包失败：{exc}") from None
            last_err = exc
    if checked is None or active_feed is None:
        raise Failure(f"检查安装包失败：{last_err or '无法连接更新服务'}")
    if checked.get("status") != "available":
        raise Failure("当前已是最新版本，无需下载安装包。")
    asset = checked.get("asset") or {}
    version = str(checked.get("version") or "")
    if asset.get("name") != WINDOWS_INSTALLER_NAME or asset.get("publisher") != WINDOWS_PUBLISHER:
        raise Failure("更新清单中的安装包名称或发布者不受信任，已取消下载。")
    if expected and version != expected:
        raise Failure(f"线上最新版本已更新为 {version}，请重新检查更新后再下载。")

    out_dir = Path.home() / ".stardive" / "updates" / version
    out_dir.mkdir(parents=True, exist_ok=True)
    last_pct = [-1]

    def on_progress(got, total):
        pct = int(got * 100 // max(total, 1))
        if pct != last_pct[0]:
            last_pct[0] = pct
            emit("update_progress", got=int(got), total=int(total), percent=pct, version=version)

    try:
        saved = update.download(base_current_3, out_dir, "windows-x64", feed=active_feed, progress=on_progress)
    except update.UpdateError as exc:
        raise Failure(f"下载安装包失败：{exc}") from None
    saved_asset = saved.get("asset") or {}
    final_path = Path(saved.get("path") or "")
    if (
        saved.get("version") != version
        or saved_asset.get("name") != WINDOWS_INSTALLER_NAME
        or saved_asset.get("publisher") != WINDOWS_PUBLISHER
        or final_path.resolve() != (out_dir / WINDOWS_INSTALLER_NAME).resolve()
    ):
        final_path.unlink(missing_ok=True)
        raise Failure("下载完成后文件校验不匹配，已删除。")
    try:
        _verify_windows_installer(final_path, version)
    except Exception:
        final_path.unlink(missing_ok=True)
        raise
    receipt = dict(
        version=version,
        name=WINDOWS_INSTALLER_NAME,
        sha256=saved_asset.get("sha256"),
        size=saved_asset.get("size"),
        publisher=WINDOWS_PUBLISHER,
    )
    (out_dir / "verified.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8")
    return dict(
        status="downloaded",
        version=version,
        sha256=saved_asset.get("sha256"),
        size=saved_asset.get("size"),
        path=str(final_path),
    )


def _saved_secrets_for_redaction():
    secret_values = []
    for provider in (*DIRECT, "seed"):
        try:
            key = saved_key(provider)
            if key:
                secret_values.append(key)
        except Exception:
            pass
    try:
        from freefall import raixis_auth

        session = raixis_auth.default_store().load()
        if session is not None:
            for token in (session.access_token, session.refresh_token):
                if isinstance(token, str) and token:
                    secret_values.append(token)
    except Exception:
        pass
    for env_name in ("RAIXIS_ACCESS_TOKEN", "RAIXIS_REFRESH_TOKEN"):
        val = os.environ.get(env_name)
        if val:
            secret_values.append(val)
    return list(dict.fromkeys(secret_values))


def _redact_traceback_text(tb_text):
    try:
        from freefall.redact import redact

        out = redact(tb_text)
    except Exception:
        out = tb_text
    home = str(Path.home())
    if home and home not in ("/", "\\"):
        out = out.replace(home, "~")
    for secret in sorted(_saved_secrets_for_redaction(), key=len, reverse=True):
        if secret and len(secret) >= 8:
            out = out.replace(secret, "[redacted]")
    return out


def _log_redacted_exception(exc, *, op=None, stream=None):
    import traceback

    target = sys.stderr if stream is None else stream
    try:
        safe_op = op if isinstance(op, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,40}", op) else "unknown"
        tb = _redact_traceback_text(traceback.format_exc())
        print(f"ERROR stardive bridge_unhandled op={safe_op} exc={type(exc).__name__}", file=target)
        if tb and tb.strip() != "NoneType: None":
            print(tb.rstrip(), file=target)
        target.flush()
    except Exception:
        pass


def _service_logs_for_report(max_bytes=128 * 1024):
    log_dir = Path.home() / ".stardive" / "logs"
    out = []
    for name in (
        "stardive-brain.log",
        "stardive-brain.1.log",
        "desktop-service.log",
        "desktop-service.1.log",
        "desktop-bridge.log",
        "desktop-bridge.1.log",
        "desktop-client.log",
        "desktop-client.1.log",
        "desktop-client.2.log",
    ):
        path = log_dir / name
        try:
            if not path.is_file() or path.is_symlink():
                continue
            with path.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - max_bytes))
                data = fh.read(max_bytes)
            out.append((name, data.decode("utf-8", "replace")))
        except OSError:
            continue
    return out


def build_diagnostic_report(req):
    import platform as _plat
    from freefall import __version__, hotfix
    from freefall.agent_trace import filter_diagnostic_log_lines

    st = hotfix.runtime_status(brain_dir=ROOT / "brain")
    lines = [
        "StarDive Diagnostic Report (Windows)",
        f"edition: {'official' if is_official_build() else 'open-source'}",
        f"effective_version: {st.get('effective_version') or __version__}",
        f"bundled_version: {st.get('bundled_version') or __version__}",
        f"patch_version: {st.get('patch_version') or 'none'}",
        f"patch_healthy: {bool(st.get('patch_healthy'))}",
        f"os: {_plat.system()} {_plat.release()} ({_plat.machine()})",
        f"python: {sys.version.split()[0]}",
        f"mode: {req.get('mode') or 'unknown'}",
        f"provider: {req.get('provider') or 'unknown'}",
        f"scope: {req.get('scope') or 'unknown'}",
        f"speech: {req.get('speech') or 'unknown'}",
        f"confirm_risky: {bool(req.get('confirmRisky', True))}",
        "excluded: API keys, prompt text, screenshots, personal notes",
    ]
    secrets = _saved_secrets_for_redaction()
    home_str = str(Path.home())
    for name, text in _service_logs_for_report():
        kept, left = filter_diagnostic_log_lines(text, secrets=secrets, home=home_str)
        lines.append("")
        lines.append(f"--- {name}: {len(kept)} lines kept, {left} left out ---")
        lines.extend(kept)
    return dict(report="\n".join(lines))


FEEDBACK_QR_DEFAULT_URL = "https://api.raixis.com/api/feedback/stardive-wechat-qr.png"
FEEDBACK_QR_MAX_BYTES = 2 * 1024 * 1024
FEEDBACK_QR_CACHE_NAME = "wechat-feedback-qr.png"
_FEEDBACK_QR_ALLOWED_HOSTS = ("raixis.com", "starixs.com")


def validate_feedback_qr_url(raw):
    """Only allow https:// URLs on raixis.com, starixs.com, or subdomains on port 443."""
    if not isinstance(raw, str):
        return None
    trimmed = raw.strip()
    if not trimmed:
        return None
    parsed = urllib.parse.urlsplit(trimmed)
    if parsed.scheme.lower() != "https":
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port not in (None, 443):
        return None
    host_raw = parsed.hostname
    netloc_host = parsed.netloc.split(":", 1)[0] if parsed.netloc else ""
    if not host_raw or "%" in netloc_host:
        return None
    stripped = host_raw[:-1] if host_raw.endswith(".") else host_raw
    if not stripped or stripped.startswith(".") or ".." in stripped:
        return None
    host = stripped.lower()
    labels = host.split(".")
    if not labels or any(
        not lb
        or lb.startswith("-")
        or lb.endswith("-")
        or not all("a" <= c <= "z" or "0" <= c <= "9" or c == "-" for c in lb)
        for lb in labels
    ):
        return None
    if not any(host == dom or host.endswith("." + dom) for dom in _FEEDBACK_QR_ALLOWED_HOSTS):
        return None
    return trimmed


def detect_feedback_qr_mime(data):
    """Validate image bytes (PNG/JPEG/WebP, <= 2 MiB) so HTML error pages never overwrite cache."""
    if not isinstance(data, (bytes, bytearray)):
        return None
    if len(data) < 12 or len(data) > FEEDBACK_QR_MAX_BYTES:
        return None
    head = bytes(data[:12])
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    return None


def _feedback_qr_cache_path():
    return Path.home() / ".stardive" / "cache" / FEEDBACK_QR_CACHE_NAME


def _read_cached_feedback_qr(cache_path):
    try:
        data = cache_path.read_bytes()
    except OSError:
        return None, None
    mime = detect_feedback_qr_mime(data)
    if not mime:
        return None, None
    return data, mime


def _write_cached_feedback_qr(cache_path, data):
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_suffix(".tmp")
        tmp.write_bytes(data)
        os.replace(tmp, cache_path)
    except OSError:
        pass


class _SafeQRRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if not validate_feedback_qr_url(resolved):
            raise urllib.error.URLError("blocked unsafe QR redirect")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _download_feedback_qr(url, timeout=8.0):
    safe_url = validate_feedback_qr_url(url)
    if not safe_url:
        return None, None
    req = urllib.request.Request(
        safe_url,
        headers={
            "Accept": "image/png,image/jpeg,image/webp;q=0.9",
            "Cache-Control": "no-cache",
            "User-Agent": "StarDive-Windows",
        },
        method="GET",
    )
    opener = urllib.request.build_opener(_SafeQRRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            if getattr(resp, "status", None) != 200:
                return None, None
            final_url = getattr(resp, "geturl", lambda: safe_url)()
            if not validate_feedback_qr_url(final_url):
                return None, None
            data = resp.read(FEEDBACK_QR_MAX_BYTES + 1)
    except Exception:
        return None, None
    mime = detect_feedback_qr_mime(data)
    if not mime:
        return None, None
    return data, mime


def fetch_feedback_qr(req, *, cache_path=None, fetcher=None):
    """Fetch/cache official WeChat feedback group QR with strict host & image-header checks."""
    if not is_official_build():
        return dict(ok=True, source="disabled", dataUrl="")
    target_cache = Path(cache_path) if cache_path is not None else _feedback_qr_cache_path()
    allow_remote = bool(req.get("remote", True))
    remote_url = validate_feedback_qr_url(FEEDBACK_QR_DEFAULT_URL)
    if allow_remote and remote_url:
        fetch_fn = fetcher if fetcher is not None else _download_feedback_qr
        data, mime = fetch_fn(remote_url)
        if data and mime:
            _write_cached_feedback_qr(target_cache, data)
            b64 = base64.b64encode(data).decode("ascii")
            return dict(ok=True, source="remote", dataUrl=f"data:{mime};base64,{b64}")
    cached_data, cached_mime = _read_cached_feedback_qr(target_cache)
    if cached_data and cached_mime:
        b64 = base64.b64encode(cached_data).decode("ascii")
        return dict(ok=True, source="cache", dataUrl=f"data:{cached_mime};base64,{b64}")
    return dict(ok=True, source="bundled", dataUrl="")


def _voice_profile_store():
    from freefall.audio.speaker_profile import DpapiProfileBackend, SpeakerProfileStore

    return SpeakerProfileStore(DpapiProfileBackend())


def _voice_profile_status():
    from freefall.audio import speaker_embedding as speaker
    from freefall.audio.speaker_profile import SpeakerProfileError, has_legacy_windows_profile

    store = _voice_profile_store()
    try:
        record = store.load(expected_model_sha256=speaker.MODEL_SHA256)
    except SpeakerProfileError:
        return dict(enrolled=False, enabled=False, broken=True, migrated=False)
    if record is not None:
        return dict(enrolled=True, enabled=bool(record.enabled), broken=False, migrated=False)
    return dict(enrolled=False, enabled=False, broken=False, migrated=has_legacy_windows_profile())


def _windows_voice_models_ready() -> bool:
    from freefall.audio import speaker_embedding as speaker

    root = speaker.default_speaker_models_root()
    try:
        speaker.checked(root, speaker.SPEAKER)
    except speaker.SpeakerModelUnavailableError:
        return False
    return speaker.firered_dir(root) is not None


def _ensure_windows_voice_models():
    from freefall.audio import speaker_embedding as speaker

    root = speaker.default_speaker_models_root()
    if speaker.firered_dir(root) is not None:
        names = (speaker.SPEAKER,)
    else:
        names = (speaker.SPEAKER, speaker.FIRERED, speaker.CMVN)

    def report(name, received, total):
        # The ERes2NetV2 release is pinned by SHA-256. Some mirrors omit Content-Length.
        if not total and name == speaker.SPEAKER:
            total = 71_441_527
        emit("voice_model_progress", received=received, total=total, speaker=name == speaker.SPEAKER)

    try:
        speaker.prepare_models(root, names=names, on_download=report)
    except speaker.SpeakerModelUnavailableError:
        raise Failure("声纹模型下载或校验失败，请检查网络后重试。") from None
    return root


def _enroll_voice_profile(pcm_bytes: bytes, *, enabled: bool = True):
    from freefall.audio import speaker_embedding as speaker
    from freefall.audio.speaker_profile import cleanup_legacy_windows_profiles
    from freefall.live.base import resample_pcm16

    if not 4 * 48000 <= len(pcm_bytes) <= 15 * 48000 or len(pcm_bytes) % 2:
        raise Failure("声纹录音长度无效，请独自连续朗读 10 秒。")
    root = _ensure_windows_voice_models()
    pcm16k = resample_pcm16(pcm_bytes, 24000, 16000)
    try:
        vector = speaker.SpeakerEncoder(root).enroll_16k(pcm16k)
    except ValueError:
        raise Failure("未录到足够清晰的人声，请保持安静环境独自朗读 10 秒。") from None
    except speaker.SpeakerModelUnavailableError:
        raise Failure("本机声纹模型未就绪，请检查安装环境或重新准备模型。") from None
    store = _voice_profile_store()
    store.save_enrollment(vector, model_sha256=speaker.MODEL_SHA256, enabled=bool(enabled))
    cleanup_legacy_windows_profiles()
    return _voice_profile_status()


def _toggle_voice_profile(enabled: bool):
    from freefall.audio import speaker_embedding as speaker
    from freefall.audio.speaker_profile import SpeakerProfileError

    store = _voice_profile_store()
    try:
        store.set_enabled(bool(enabled), expected_model_sha256=speaker.MODEL_SHA256)
    except SpeakerProfileError:
        raise Failure("请先录制个人声纹后再开启过滤。") from None
    return _voice_profile_status()


def _delete_voice_profile():
    from freefall.audio.speaker_profile import cleanup_legacy_windows_profiles

    _voice_profile_store().delete()
    cleanup_legacy_windows_profiles()
    return _voice_profile_status()


def filter_voice_pcm(pcm: bytes) -> bytes:
    """Filter single-shot 24 kHz PCM16 audio with strict FireRedVAD + optional ERes2NetV2 owner check."""
    from freefall.audio import speaker_embedding as speaker
    from freefall.audio.speaker_profile import SpeakerProfileError, WindowsVoiceFilter

    store = _voice_profile_store()
    try:
        profile = store.load(expected_model_sha256=speaker.MODEL_SHA256)
    except SpeakerProfileError:
        raise Failure("本机声纹无法读取，请前往「设置 → 语音」删除并重新录制。") from None
    encoder = None
    if profile is not None and profile.enabled:
        root = speaker.default_speaker_models_root()
        if not speaker.models_ready(root):
            raise Failure("本机个人声纹模型未就绪，请前往「设置 → 语音」修复或关闭个人声纹。")
        encoder = speaker.SpeakerEncoder(root)
    try:
        return WindowsVoiceFilter(profile=profile, encoder=encoder).process(pcm)
    except SpeakerProfileError as exc:
        raise Failure(str(exc)) from None


def speech_language(req):
    code = req.get("speechLanguage")
    return code if code in ("zh", "yue", "en", "ja", "ko") else ""


def transcribe_voice(req, timeline):
    import asyncio
    from freefall.audio.utterance import clean_transcript
    from freefall.server.windows_ui import transcribe

    pcm = base64.b64decode(req["pcm"], validate=True)
    if not 9600 <= len(pcm) <= 1440000 or len(pcm) % 2 or max(map(abs, memoryview(pcm).cast("h"))) < 100:
        raise Failure("录音太短或声音太轻，请重试。")
    try:
        timeline.add("filter_start")
        pcm = filter_voice_pcm(pcm)
        timeline.add("filter_end")
    except Failure:
        raise
    except Exception:
        raise Failure("本机语音过滤不可用，请检查模型与声纹设置。") from None
    if not pcm:
        raise Failure("没有识别到语音或声纹不匹配，请重试。")
    model = "whisper-local" if req.get("speech") == "whisper-local" else "sensevoice:small"
    if req.get("speech") == "local":
        model = local_model(req)
    if model == "whisper-local":
        # The desktop switch names one specific local service. Ignore CLI overrides.
        os.environ.pop("FREEFALL_WHISPER_LOCAL_BASE_URL", None)
    if req.get("speech") == "raixis":
        allowed_account()
        model = RAIXIS_SEED
    timeline.add("asr_request" if model == RAIXIS_SEED else "local_asr_request")
    os.environ["STARDIVE_SPEECH_LANGUAGE"] = speech_language(req) if model != RAIXIS_SEED else ""
    try:
        if model.startswith("qwen3-asr:"):
            from freefall.audio.windows_asr import recognizer

            text = clean_transcript(asyncio.run(recognizer(model).transcribe(pcm, 24000)))
        else:
            text = clean_transcript(asyncio.run(transcribe(model, pcm)))
    except Exception:
        if model == "whisper-local":
            raise Failure("本机 Whisper 转写失败，请检查 127.0.0.1:8178 上的语音服务。") from None
        raise
    if not text:
        raise Failure("没有识别到语音，请重试。")
    timeline.add("transcript_ready")
    conversation("dictation", text)
    return dict(text=text)


if __name__ == "__main__":
    request = {}
    try:
        request, extra = read_request()
        if request.get("op") == "voice":
            limit = 60 if request.get("speech") == "raixis" else 45
            threading.Thread(target=watch_voice, args=(limit, extra), daemon=True).start()
        elif request.get("op") in ({"asr_model", "logout"} | WATCH_KEY_OPS):
            threading.Thread(target=watch_shutdown, daemon=True).start()
        if request.get("op") in ("task", "voice", "live"):
            route = request.get("speech")
            model = request.get("asrModel")
            private_row(
                dict(
                    event="route",
                    speech=route
                    if route in ("local", "local-live", "whisper-local", "raixis", "raixis-live")
                    else None,
                    model=model
                    if route in ("local", "local-live")
                    and model in ("sensevoice:small", "qwen3-asr:0.6b", "qwen3-asr:1.7b")
                    else None,
                )
            )
        emit("result", value=run(request, extra))
    except Failure as exc:
        conversation("error", str(exc))
        emit("failure", text=str(exc))
    except sp.TimeoutExpired:
        emit("failure", text="等待服务超时，请重试。")
    except Exception as exc:
        _log_redacted_exception(exc, op=request.get("op") if isinstance(request, dict) else None)
        if isinstance(request, dict) and request.get("op") == "voice":
            code = getattr(exc, "winerror", None)
            detail = f"WinError {code}" if code is not None else type(exc).__name__
            emit("failure", text=f"语音服务异常（{detail}），请重试。")
        else:
            emit("failure", text="本机操作失败，请检查运行环境和权限。")
    # A daemon may be blocked in stdin.readline at interpreter shutdown.
    os._exit(0)
