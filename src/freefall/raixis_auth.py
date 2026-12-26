"""Raixis desktop OAuth (PKCE) login, Keychain/file credential storage, and account lookup.

Shared between the `stardive` CLI (`login` / `logout` / `whoami`), the Raixis
model provider, MCP tools, and StarDive.app (via the macOS login Keychain item
`com.starixs.StarDive` / `RAIXIS_SESSION`).

Security invariants:
- Tokens are only ever sent over HTTPS (or loopback HTTP for local testing).
- HTTP requests never follow redirects (`follow_redirects=False`), preventing
  `Authorization` header leakage across origins.
- macOS Keychain writes pass the base64-encoded session via `/usr/bin/security -i`
  stdin, never on CLI argv.
- File fallback creates an owner-only `0700` directory and replaces the file
  atomically via an `O_CREAT | O_EXCL | O_WRONLY` `0600` temp file while
  refusing symlinks.
- Access tokens, refresh tokens, auth codes, and PKCE verifiers never appear in
  `repr()`, logs, callback HTML, or error messages.
"""

from __future__ import annotations

import atexit
import base64
import contextlib
import errno
import hashlib
import hmac
import json
import logging
import math
import os
import platform
import re
import secrets
import stat
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Protocol
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from freefall import __version__
from freefall.config import (
    RAIXIS_API,
    RAIXIS_SEED,
    RAIXIS_SKYDIVE,
    RAIXIS_TEST,
    Config,
    ConfigError,
    _is_loopback,
    split_spec,
)
from freefall.edition import is_official_build as is_official_build
from freefall.redact import error_text, redact_provider_text

_log = logging.getLogger(__name__)

DEFAULT_WEB_BASE = "https://test.raixis.com" if RAIXIS_TEST else "https://www.raixis.com"
DEFAULT_API_BASE = RAIXIS_API
RECHARGE_URL = "https://www.raixis.com/recharge?tab=credits&from=stardive"

RAIXIS_ONLY_ERROR = "StarDive 官方发行版仅支持锐识账号接入（raixis:*）。请运行 `stardive login` 注册或登录锐识账号。"
LOGIN_REQUIRED_ERROR = "尚未登录锐识账号。请先运行 `stardive login` 注册或登录锐识账号后再使用 StarDive。"

KEYCHAIN_SERVICE = "com.starixs.StarDive"
KEYCHAIN_ACCOUNT = "RAIXIS_TEST_SESSION" if RAIXIS_TEST else "RAIXIS_SESSION"

REFRESH_SKEW_S = 60.0
HTTP_TIMEOUT_S = 20.0
LOGIN_TIMEOUT_S = 300.0

_PLATFORM_LABELS: dict[str, tuple[str, str]] = {
    "darwin": ("macos", "macOS"),
    "win32": ("windows", "Windows"),
    "cygwin": ("windows", "Windows"),
    "msys": ("windows", "Windows"),
    "linux": ("linux", "Linux"),
}
_ARCH_ALIASES: dict[str, str] = {
    "arm64": "arm64",
    "aarch64": "arm64",
    "x86_64": "x64",
    "amd64": "x64",
    "x64": "x64",
    "x86": "x86",
    "i386": "x86",
    "i686": "x86",
}


def client_platform(*, platform_name: str | None = None) -> str | None:
    """Canonical coarse OS family sent to authenticated Raixis endpoints."""
    raw = (sys.platform if platform_name is None else platform_name).strip().lower()
    if raw.startswith("linux"):
        return "linux"
    mapped = _PLATFORM_LABELS.get(raw)
    return mapped[0] if mapped is not None else None


def _client_arch(machine: str | None = None) -> str | None:
    raw = (platform.machine() if machine is None else machine).strip().lower()
    return _ARCH_ALIASES.get(raw)


def client_user_agent(
    *,
    version: str = __version__,
    platform_name: str | None = None,
    machine: str | None = None,
) -> str:
    """Coarse User-Agent for Raixis auth/gateway requests (version + OS + CPU arch only)."""
    plat = client_platform(platform_name=platform_name)
    if plat is None:
        return f"StarDive/{version}"
    os_label = {"macos": "macOS", "windows": "Windows", "linux": "Linux"}[plat]
    arch = _client_arch(machine)
    return f"StarDive/{version} ({os_label}; {arch})" if arch else f"StarDive/{version} ({os_label})"


def client_headers(
    *,
    version: str = __version__,
    platform_name: str | None = None,
    machine: str | None = None,
) -> dict[str, str]:
    """Standard client identification headers for authenticated Raixis gateway calls."""
    headers = {
        "User-Agent": client_user_agent(version=version, platform_name=platform_name, machine=machine),
        "X-StarDive-Version": version,
    }
    plat = client_platform(platform_name=platform_name)
    if plat is not None:
        headers["X-StarDive-Platform"] = plat
    return headers


USER_AGENT = client_user_agent()

_MAX_SESSION_BYTES = 64 * 1024
_MAX_SECURITY_LINE_BYTES = 4000
_SAFE_KEYCHAIN_TOKEN = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:@/-]{0,254}\Z")
_SHARING_RETRY_S = (0.001, 0.004, 0.016, 0.032, 0.064)
_REFRESH_LOCK = threading.Lock()

_HTML_OK = (
    "<!doctype html><html><head><meta charset='utf-8'><title>StarDive</title></head>"
    "<body><h1>Signed in to StarDive</h1>"
    "<p>You can close this tab and return to StarDive.</p></body></html>"
)
_HTML_ALREADY = (
    "<!doctype html><html><head><meta charset='utf-8'><title>StarDive</title></head>"
    "<body><h1>Sign-in already completed</h1>"
    "<p>You can close this tab and return to StarDive.</p></body></html>"
)
_HTML_BAD_STATE = (
    "<!doctype html><html><head><meta charset='utf-8'><title>StarDive</title></head>"
    "<body><h1>Invalid sign-in request</h1>"
    "<p>State verification failed. Please start sign-in again from StarDive.</p></body></html>"
)
_HTML_MISSING_CODE = (
    "<!doctype html><html><head><meta charset='utf-8'><title>StarDive</title></head>"
    "<body><h1>Missing authorization code</h1>"
    "<p>Please start sign-in again from StarDive.</p></body></html>"
)
_HTML_DENIED = (
    "<!doctype html><html><head><meta charset='utf-8'><title>StarDive</title></head>"
    "<body><h1>Sign-in canceled</h1>"
    "<p>Authorization was canceled or denied. You can close this tab.</p></body></html>"
)
_HTML_NOT_FOUND = (
    "<!doctype html><html><head><meta charset='utf-8'><title>StarDive</title></head>"
    "<body><h1>Not found</h1></body></html>"
)


class RaixisAuthError(RuntimeError):
    """Raised when Raixis authentication, refresh, or account lookup fails."""

    def __init__(self, message: str, *, status_code: int | None = None, retry_after_s: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_s = retry_after_s


# ------------------------------------------------------------------ URL checks


def validate_base_url(url: str, *, label: str = "Raixis URL") -> str:
    """Validate that `url` is HTTPS (or loopback HTTP for local testing) with no credentials."""
    raw = (url or "").strip().rstrip("/")
    if not raw:
        raise RaixisAuthError(f"{label} cannot be empty")
    try:
        parts = urlsplit(raw)
        host = parts.hostname
        _ = parts.port
    except ValueError:
        raise RaixisAuthError(f"{label} is not a valid URL") from None
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise RaixisAuthError(f"{label} must not contain credentials")
    if parts.query or parts.fragment:
        raise RaixisAuthError(f"{label} must not contain a query string or fragment")
    if not host:
        raise RaixisAuthError(f"{label} must include a hostname")
    if parts.scheme == "https":
        return raw
    if parts.scheme == "http" and _is_loopback(host):
        return raw
    if parts.scheme == "http":
        raise RaixisAuthError(f"{label} uses cleartext http:// for non-loopback host {host!r}; use https:// instead")
    raise RaixisAuthError(f"{label} must use https://")


def _env_with_fallback(primary: str, fallback: str) -> tuple[str | None, str]:
    primary_val = (os.environ.get(primary) or "").strip()
    if primary_val:
        return primary_val, primary
    fallback_val = (os.environ.get(fallback) or "").strip()
    if fallback_val:
        return fallback_val, fallback
    return None, primary


def api_base(override: str | None = None) -> str:
    if override is not None:
        return validate_base_url(override, label="STARDIVE_RAIXIS_API_BASE")
    if is_official_build() or os.environ.get("FREEFALL_EXIT_WITH_APP") == "1":
        return DEFAULT_API_BASE
    raw, label = _env_with_fallback("STARDIVE_RAIXIS_API_BASE", "SEEDDIVE_RAIXIS_API_BASE")
    return validate_base_url(raw if raw is not None else DEFAULT_API_BASE, label=label)


def web_base(override: str | None = None) -> str:
    if override is not None:
        return validate_base_url(override, label="STARDIVE_RAIXIS_WEB_BASE")
    if is_official_build() or os.environ.get("FREEFALL_EXIT_WITH_APP") == "1":
        return DEFAULT_WEB_BASE
    raw, label = _env_with_fallback("STARDIVE_RAIXIS_WEB_BASE", "SEEDDIVE_RAIXIS_WEB_BASE")
    return validate_base_url(raw if raw is not None else DEFAULT_WEB_BASE, label=label)


# --------------------------------------------------------------------- session


def _non_empty_str(val: Any) -> str | None:
    if isinstance(val, str):
        stripped = val.strip()
        if stripped:
            return stripped
    return None


def _normalize_user_id(val: Any) -> str | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (str, int)):
        stripped = str(val).strip()
        return stripped or None
    return None


def _while_shared(op: Callable[[], Any]) -> Any:
    """Retry brief Windows file-sharing violations (WinError 5 or 32)."""
    for delay in _SHARING_RETRY_S:
        try:
            return op()
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in (5, 32):
                raise
            time.sleep(delay)
    return op()


@dataclass(frozen=True)
class RaixisSession:
    """Saved Raixis OAuth session. Tokens are excluded from `repr()`."""

    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    expires_at: float
    token_type: str = "bearer"
    email: str | None = None
    display_name: str | None = None
    user_id: str | None = None
    tier: str | None = None

    def is_expired(self, *, now: float | None = None, skew_s: float = REFRESH_SKEW_S) -> bool:
        current = time.time() if now is None else now
        return current + skew_s >= self.expires_at

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "expires_at": float(self.expires_at),
            "token_type": self.token_type,
        }
        for key in ("email", "display_name", "user_id", "tier"):
            val = getattr(self, key)
            if val is not None:
                out[key] = val
        return out

    def public_dict(self) -> dict[str, Any]:
        """Non-secret session metadata only."""
        return {
            "expires_at": float(self.expires_at),
            "token_type": self.token_type,
            "email": self.email,
            "display_name": self.display_name,
            "user_id": self.user_id,
            "tier": self.tier,
        }

    @classmethod
    def from_dict(cls, data: Any) -> RaixisSession | None:
        if not isinstance(data, dict):
            return None
        access = data.get("access_token")
        refresh = data.get("refresh_token")
        expires_at = data.get("expires_at")
        if not isinstance(access, str) or not access.strip():
            return None
        if not isinstance(refresh, str) or not refresh.strip():
            return None
        if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)) or not math.isfinite(expires_at):
            return None
        token_type = data.get("token_type")
        if not isinstance(token_type, str) or not token_type.strip():
            token_type = "bearer"
        return cls(
            access_token=access.strip(),
            refresh_token=refresh.strip(),
            expires_at=float(expires_at),
            token_type=token_type.strip(),
            email=_non_empty_str(data.get("email")),
            display_name=_non_empty_str(data.get("display_name")),
            user_id=_normalize_user_id(data.get("user_id")),
            tier=_non_empty_str(data.get("tier")),
        )

    @classmethod
    def from_token_response(
        cls,
        payload: Any,
        *,
        now: float | None = None,
        fallback_refresh_token: str | None = None,
        previous: RaixisSession | None = None,
    ) -> RaixisSession:
        if not isinstance(payload, dict):
            raise RaixisAuthError("Raixis returned an invalid token payload")
        access = payload.get("access_token")
        refresh = payload.get("refresh_token") or fallback_refresh_token
        expires_in = payload.get("expires_in")
        if not isinstance(access, str) or not access.strip():
            raise RaixisAuthError("Raixis token payload is missing access_token")
        if not isinstance(refresh, str) or not refresh.strip():
            raise RaixisAuthError("Raixis token payload is missing refresh_token")
        if (
            isinstance(expires_in, bool)
            or not isinstance(expires_in, (int, float))
            or not math.isfinite(expires_in)
            or expires_in <= 0
        ):
            raise RaixisAuthError("Raixis token payload has an invalid expires_in")
        token_type = payload.get("token_type")
        if not isinstance(token_type, str) or not token_type.strip():
            token_type = "bearer"
        base_now = time.time() if now is None else now
        return cls(
            access_token=access.strip(),
            refresh_token=refresh.strip(),
            expires_at=base_now + float(expires_in),
            token_type=token_type.strip(),
            email=previous.email if previous else None,
            display_name=previous.display_name if previous else None,
            user_id=previous.user_id if previous else None,
            tier=previous.tier if previous else None,
        )


# ----------------------------------------------------------- credential stores


class CredentialStore(Protocol):
    def load(self) -> RaixisSession | None: ...

    def save(self, session: RaixisSession) -> None: ...

    def clear(self) -> None: ...


def _decode_session_payload(raw: str) -> RaixisSession | None:
    """Decode raw JSON, base64-encoded JSON, or hex-encoded UTF-8 JSON."""
    text = raw.strip()
    if not text:
        return None
    for candidate in (_try_json, _try_base64_json, _try_hex_json):
        parsed = candidate(text)
        if parsed is not None:
            return RaixisSession.from_dict(parsed)
    return None


def _try_json(text: str) -> dict[str, Any] | None:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _try_base64_json(text: str) -> dict[str, Any] | None:
    try:
        decoded = base64.b64decode(text, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    return _try_json(decoded)


def _try_hex_json(text: str) -> dict[str, Any] | None:
    try:
        decoded = bytes.fromhex(text).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    return _try_json(decoded)


def _windows_session_bytes(data: bytes, *, protect: bool) -> bytes:
    """Use current-user DPAPI for the Windows desktop's private session."""
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]

    buf = ctypes.create_string_buffer(data)
    src = Blob(len(data), ctypes.addressof(buf))
    dst = Blob()
    crypt = ctypes.WinDLL("crypt32", use_last_error=True)
    transform = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    # CRYPTPROTECT_UI_FORBIDDEN, no machine-wide access.
    if not transform(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(dst.data, dst.size)
    finally:
        ctypes.memset(dst.data, 0, dst.size)
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dst.data))


class FileCredentialStore:
    """Owner-only JSON credential store with atomic `0600` temp-file replacement."""

    def __init__(self, path: str | Path | None = None, *, protected: bool = False) -> None:
        self.protected = protected
        if path is None:
            raw_dir = os.environ.get("FREEFALL_DATA_DIR", "").strip()
            data_dir = Path(raw_dir or (Path.home() / ".stardive")).expanduser()
            self.path = data_dir / "raixis_session.json"
        else:
            self.path = Path(path).expanduser()

    def _ensure_private_parent(self) -> None:
        parent = self.path.parent
        if parent.is_symlink():
            raise PermissionError(f"{parent} must not be a symlink")
        if sys.platform == "win32":
            parent.mkdir(parents=True, exist_ok=True)
            return
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise PermissionError(f"{parent} must be a private directory (0700)")
        if info.st_uid == os.getuid() and (info.st_mode & 0o077) and not (info.st_mode & 0o022):
            parent.chmod(0o700)
            info = parent.lstat()
        if info.st_uid != os.getuid() or (info.st_mode & 0o077):
            raise PermissionError(f"{parent} must be private (0700)")

    def load(self) -> RaixisSession | None:
        if self.path.is_symlink():
            _log.warning("raixis_cred_file_refused reason=symlink")
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        try:
            fd = os.open(self.path, flags)
        except OSError as exc:
            if exc.errno != errno.ENOENT:
                _log.warning(
                    "raixis_cred_file_open_failed exc_type=%s errno=%s",
                    type(exc).__name__,
                    exc.errno,
                )
            return None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                _log.warning("raixis_cred_file_refused reason=not_regular_file")
                return None
            if sys.platform != "win32" and (st.st_uid != os.getuid() or (st.st_mode & 0o077) != 0):
                _log.warning(
                    "raixis_cred_file_refused reason=insecure_permissions mode=%03o",
                    st.st_mode & 0o777,
                )
                return None
            with os.fdopen(fd, "rb") as fh:
                fd = -1
                raw = fh.read(_MAX_SESSION_BYTES + 1)
        except OSError as exc:
            _log.warning(
                "raixis_cred_file_read_failed exc_type=%s errno=%s",
                type(exc).__name__,
                exc.errno,
            )
            return None
        finally:
            if fd >= 0:
                os.close(fd)
        if len(raw) > _MAX_SESSION_BYTES:
            _log.warning("raixis_cred_file_refused reason=oversized")
            return None
        try:
            if self.protected:
                raw = _windows_session_bytes(raw, protect=False)
            text = raw.decode("utf-8")
        except (UnicodeDecodeError, OSError) as exc:
            _log.warning(
                "raixis_cred_file_decrypt_failed protected=%s exc_type=%s",
                self.protected,
                type(exc).__name__,
            )
            return None
        return _decode_session_payload(text)

    def save(self, session: RaixisSession) -> None:
        self._ensure_private_parent()
        if self.path.is_symlink():
            raise PermissionError("refusing to overwrite symlink credential file")
        if self.path.exists() and not self.path.is_file():
            raise PermissionError("credential path is not a regular file")
        payload = json.dumps(session.to_dict(), ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        if self.protected:
            payload = _windows_session_bytes(payload, protect=True)
            if len(payload) > _MAX_SESSION_BYTES:
                raise OSError("encrypted session is too large")
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd: int | None = None
        tmp_path: Path | None = None
        for _ in range(16):
            candidate = self.path.parent / f".{self.path.name}.{secrets.token_hex(8)}.tmp"
            try:
                fd = os.open(candidate, flags, 0o600)
                tmp_path = candidate
                break
            except FileExistsError:
                continue
        if fd is None or tmp_path is None:
            raise OSError("could not create temporary credential file")
        try:
            if sys.platform != "win32":
                os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fd = None
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            if self.path.is_symlink():
                raise PermissionError("refusing to overwrite symlink credential file")
            _while_shared(lambda: os.replace(tmp_path, self.path))
            tmp_path = None
        finally:
            if fd is not None:
                os.close(fd)
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    def clear(self) -> None:
        if self.path.is_symlink():
            raise PermissionError("refusing to remove symlink credential file")
        try:
            _while_shared(self.path.unlink)
        except FileNotFoundError:
            pass


class MacOSKeychainStore:
    """macOS login Keychain store shared with StarDive.app.

    Writes pass the base64-encoded JSON session over `/usr/bin/security -i`
    stdin so tokens never appear in process argv.
    """

    def __init__(
        self,
        service: str | None = None,
        account: str = KEYCHAIN_ACCOUNT,
        *,
        runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
        security_bin: str = "/usr/bin/security",
    ) -> None:
        self.service = (
            service if service is not None else (os.environ.get("FREEFALL_KEYCHAIN_SERVICE") or KEYCHAIN_SERVICE)
        )
        self.account = account
        self._runner = runner
        self._security = security_bin

    def _validate_identifiers(self) -> None:
        if not _SAFE_KEYCHAIN_TOKEN.fullmatch(self.service) or not _SAFE_KEYCHAIN_TOKEN.fullmatch(self.account):
            raise RaixisAuthError("invalid Keychain service or account identifier")

    def _exec(self, argv: list[str], *, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
        run = self._runner or subprocess.run
        try:
            return run(
                argv,
                input=input_text,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RaixisAuthError(f"macOS Keychain command failed: {type(exc).__name__}") from None

    def save(self, session: RaixisSession) -> None:
        self._validate_identifiers()
        raw = json.dumps(session.to_dict(), ensure_ascii=True, separators=(",", ":")).encode("utf-8")
        encoded = base64.b64encode(raw).decode("ascii")
        cmd = f'add-generic-password -U -s "{self.service}" -a "{self.account}" -w "{encoded}"\n'
        if len(cmd.encode("ascii")) > _MAX_SECURITY_LINE_BYTES:
            raise RaixisAuthError("Raixis session payload exceeds macOS Keychain command limit")
        proc = self._exec([self._security, "-i"], input_text=cmd)
        if proc.returncode != 0:
            raise RaixisAuthError(f"failed to save Raixis session to macOS Keychain (exit {proc.returncode})")

    def load(self) -> RaixisSession | None:
        self._validate_identifiers()
        try:
            proc = self._exec([self._security, "find-generic-password", "-s", self.service, "-a", self.account, "-w"])
        except RaixisAuthError as exc:
            _log.warning(
                "raixis_keychain_load_error service=%s exc_type=%s err=%s",
                self.service,
                type(exc).__name__,
                error_text(exc, limit=120),
            )
            return None
        if proc.returncode != 0:
            # Exit 44 (errSecItemNotFound) is normal when not signed in.
            if proc.returncode != 44:
                _log.warning(
                    "raixis_keychain_load_failed service=%s returncode=%d",
                    self.service,
                    proc.returncode,
                )
            return None
        stdout = proc.stdout or ""
        if len(stdout.encode("utf-8", errors="ignore")) > _MAX_SESSION_BYTES:
            _log.warning("raixis_keychain_payload_oversized service=%s", self.service)
            return None
        session = _decode_session_payload(stdout)
        if session is None and stdout.strip():
            _log.warning("raixis_keychain_payload_invalid service=%s", self.service)
        return session

    def clear(self) -> None:
        self._validate_identifiers()
        proc = self._exec([self._security, "delete-generic-password", "-s", self.service, "-a", self.account])
        if proc.returncode not in (0, 44):
            raise RaixisAuthError(f"failed to remove Raixis session from macOS Keychain (exit {proc.returncode})")


def default_store() -> CredentialStore:
    custom, _ = _env_with_fallback("STARDIVE_RAIXIS_CREDENTIAL_FILE", "SEEDDIVE_RAIXIS_CREDENTIAL_FILE")
    if custom:
        return FileCredentialStore(custom)
    if sys.platform == "darwin":
        return MacOSKeychainStore()
    if sys.platform == "win32" and (
        os.environ.get("STARDIVE_DESKTOP_UI") == "1" or os.environ.get("FREEFALL_EXIT_WITH_APP") == "1"
    ):
        return FileCredentialStore(Path.home() / ".stardive" / "raixis_session.bin", protected=True)
    return FileCredentialStore()


# ------------------------------------------------------------------------ PKCE


def make_pkce_pair() -> tuple[str, str]:
    """Return an RFC 7636 S256 `(code_verifier, code_challenge)` pair."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def make_state() -> str:
    return secrets.token_urlsafe(24)


def build_authorize_url(
    port: int,
    state: str,
    challenge: str,
    *,
    web_base_url: str | None = None,
) -> str:
    if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
        raise RaixisAuthError(f"invalid loopback callback port: {port!r}")
    if not isinstance(state, str) or not state.strip():
        raise RaixisAuthError("state must be a non-empty string")
    if not isinstance(challenge, str) or not challenge.strip():
        raise RaixisAuthError("challenge must be a non-empty string")
    base = web_base(web_base_url)
    query = urlencode({"port": str(port), "state": state, "challenge": challenge})
    return f"{base}/authorize/desktop?{query}"


# ---------------------------------------------------------------- HTTP helpers


def _http_client(
    base_url: str,
    *,
    transport: httpx.BaseTransport | None = None,
    timeout: float = HTTP_TIMEOUT_S,
) -> httpx.Client:
    host = urlsplit(base_url).hostname
    return httpx.Client(
        timeout=timeout,
        follow_redirects=False,
        trust_env=not _is_loopback(host),
        transport=transport,
        headers={**client_headers(), "accept": "application/json"},
    )


def _extract_error_detail(body: Any) -> str:
    if not isinstance(body, dict):
        return ""
    detail = body.get("detail")
    if isinstance(detail, str) and detail.strip():
        return detail.strip()
    if isinstance(detail, dict):
        for key in ("message", "error_description", "error", "detail", "code"):
            val = detail.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    for key in ("message", "error_description", "error", "code"):
        val = body.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _http_error_message(
    response: httpx.Response,
    *,
    action: str,
    secrets_to_scrub: tuple[str, ...] = (),
) -> str:
    if 300 <= response.status_code < 400:
        return f"{action} failed: unexpected HTTP redirect ({response.status_code})"
    try:
        body = response.json()
    except ValueError:
        body = None
    detail = _extract_error_detail(body)
    if detail:
        safe = redact_provider_text(detail, extra=secrets_to_scrub).strip()[:200]
        return f"{action} failed (HTTP {response.status_code}): {safe}"
    return f"{action} failed (HTTP {response.status_code})"


def _network_error_message(exc: BaseException, *, action: str, secrets_to_scrub: tuple[str, ...] = ()) -> str:
    raw = error_text(exc, limit=4096)
    safe = redact_provider_text(raw, extra=secrets_to_scrub)[:300]
    return f"{action} failed: {safe}"


# ------------------------------------------------------------------- auth flow


def exchange_code(
    code: str,
    verifier: str,
    *,
    store: CredentialStore | None = None,
    api_base_url: str | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout: float = HTTP_TIMEOUT_S,
) -> RaixisSession:
    if not isinstance(code, str) or not code.strip():
        raise RaixisAuthError("authorization code is required")
    if not isinstance(verifier, str) or not verifier.strip():
        raise RaixisAuthError("PKCE verifier is required")
    base = api_base(api_base_url)
    secrets_to_scrub = (code, verifier)
    try:
        with _http_client(base, transport=transport, timeout=timeout) as client:
            resp = client.post(f"{base}/api/auth/desktop/token", json={"code": code, "verifier": verifier})
    except httpx.HTTPError as exc:
        raise RaixisAuthError(
            _network_error_message(exc, action="token exchange", secrets_to_scrub=secrets_to_scrub)
        ) from None
    if resp.status_code != 200:
        raise RaixisAuthError(
            _http_error_message(resp, action="token exchange", secrets_to_scrub=secrets_to_scrub),
            status_code=resp.status_code,
        )
    try:
        payload = resp.json()
    except ValueError:
        raise RaixisAuthError("token exchange failed: reply was not valid JSON") from None
    session = RaixisSession.from_token_response(payload)
    (store or default_store()).save(session)
    return session


def _refresh_lock_path(cred_store: CredentialStore) -> Path | None:
    explicit = getattr(cred_store, "lock_path", None)
    if isinstance(explicit, (str, Path)):
        return Path(explicit).expanduser()
    if isinstance(cred_store, FileCredentialStore):
        return cred_store.path.parent / f".{cred_store.path.name}.lock"
    if isinstance(cred_store, MacOSKeychainStore):
        raw_dir = os.environ.get("FREEFALL_DATA_DIR", "").strip()
        data_dir = Path(raw_dir or (Path.home() / ".stardive")).expanduser()
        return data_dir / "raixis_refresh.lock"
    return None


@contextlib.contextmanager
def _cross_process_refresh_lock(cred_store: CredentialStore) -> Iterator[None]:
    """Serialize token refreshes across threads and local StarDive processes."""
    with _REFRESH_LOCK:
        lock_path = _refresh_lock_path(cred_store)
        if lock_path is None:
            yield
            return
        fd: int | None = None
        locked = False
        try:
            parent = lock_path.parent
            if parent.is_symlink() or lock_path.is_symlink():
                fd = None
            else:
                if sys.platform == "win32":
                    parent.mkdir(parents=True, exist_ok=True)
                else:
                    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
                fd = os.open(lock_path, flags, 0o600)
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or (sys.platform != "win32" and st.st_uid != os.getuid()):
                    os.close(fd)
                    fd = None
                elif sys.platform == "win32":
                    import msvcrt

                    deadline = time.monotonic() + 15.0
                    while True:
                        try:
                            os.lseek(fd, 0, os.SEEK_SET)
                            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                            locked = True
                            break
                        except OSError:
                            if time.monotonic() >= deadline:
                                break
                            time.sleep(0.05)
                else:
                    import fcntl

                    if (st.st_mode & 0o077) != 0:
                        with contextlib.suppress(OSError):
                            os.fchmod(fd, 0o600)
                    fcntl.flock(fd, fcntl.LOCK_EX)
                    locked = True
        except OSError:
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
                fd = None
        try:
            yield
        finally:
            if fd is not None:
                if locked:
                    with contextlib.suppress(OSError):
                        if sys.platform == "win32":
                            import msvcrt

                            os.lseek(fd, 0, os.SEEK_SET)
                            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl

                            fcntl.flock(fd, fcntl.LOCK_UN)
                with contextlib.suppress(OSError):
                    os.close(fd)


def _refresh_locked(
    *,
    cred_store: CredentialStore,
    current: RaixisSession | None = None,
    api_base_url: str | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout: float = HTTP_TIMEOUT_S,
    failed_access_token: str | None = None,
    now: float | None = None,
    skew_s: float = REFRESH_SKEW_S,
) -> RaixisSession:
    session = current if current is not None else cred_store.load()
    if session is None or not session.refresh_token:
        raise RaixisAuthError("not signed in to Raixis; run `stardive login`")
    if (
        failed_access_token is not None
        and session.access_token != failed_access_token
        and not session.is_expired(now=now, skew_s=skew_s)
    ):
        return session
    base = api_base(api_base_url)
    secrets_to_scrub = (session.access_token, session.refresh_token)
    try:
        with _http_client(base, transport=transport, timeout=timeout) as client:
            resp = client.post(f"{base}/api/auth/refresh", json={"refresh_token": session.refresh_token})
    except httpx.HTTPError as exc:
        raise RaixisAuthError(
            _network_error_message(exc, action="token refresh", secrets_to_scrub=secrets_to_scrub)
        ) from None
    if resp.status_code in (401, 403):
        # Another local process (e.g. StarDive.app or CLI) may have rotated the
        # refresh token concurrently. Re-read the store before declaring logout.
        reloaded = cred_store.load()
        if (
            reloaded is not None
            and (reloaded.refresh_token != session.refresh_token or reloaded.access_token != session.access_token)
            and (failed_access_token is None or reloaded.access_token != failed_access_token)
            and not reloaded.is_expired(now=now, skew_s=skew_s)
        ):
            return reloaded
        raise RaixisAuthError(
            "Raixis session expired; run `stardive login` again",
            status_code=resp.status_code,
        )
    if resp.status_code != 200:
        raise RaixisAuthError(
            _http_error_message(resp, action="token refresh", secrets_to_scrub=secrets_to_scrub),
            status_code=resp.status_code,
        )
    try:
        payload = resp.json()
    except ValueError:
        raise RaixisAuthError("token refresh failed: reply was not valid JSON") from None
    updated = RaixisSession.from_token_response(
        payload,
        now=now,
        fallback_refresh_token=session.refresh_token,
        previous=session,
    )
    cred_store.save(updated)
    return updated


def refresh_saved_session(
    *,
    store: CredentialStore | None = None,
    api_base_url: str | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout: float = HTTP_TIMEOUT_S,
    failed_access_token: str | None = None,
    now: float | None = None,
    skew_s: float = REFRESH_SKEW_S,
) -> RaixisSession:
    cred_store = store or default_store()
    with _cross_process_refresh_lock(cred_store):
        return _refresh_locked(
            cred_store=cred_store,
            api_base_url=api_base_url,
            transport=transport,
            timeout=timeout,
            failed_access_token=failed_access_token,
            now=now,
            skew_s=skew_s,
        )


def retry_after_seconds(value: str | None) -> int | None:
    if value and value.isascii() and value.isdecimal() and len(value) <= 10:
        return int(value)
    return None


def is_logged_in(*, store: CredentialStore | None = None) -> bool:
    """Local-only check for an env override token or a saved Raixis session."""
    if os.environ.get("RAIXIS_ACCESS_TOKEN", "").strip():
        return True
    return (store or default_store()).load() is not None


def get_access_token(
    *,
    store: CredentialStore | None = None,
    api_base_url: str | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout: float = HTTP_TIMEOUT_S,
    skew_s: float = REFRESH_SKEW_S,
    now: float | None = None,
    use_env_token: bool = True,
) -> str | None:
    if use_env_token:
        env_token = os.environ.get("RAIXIS_ACCESS_TOKEN", "").strip()
        if env_token:
            return env_token
    cred_store = store or default_store()
    session = cred_store.load()
    if session is None:
        return None
    if not session.is_expired(now=now, skew_s=skew_s):
        return session.access_token
    with _cross_process_refresh_lock(cred_store):
        current = cred_store.load()
        if current is None:
            return None
        if not current.is_expired(now=now, skew_s=skew_s):
            return current.access_token
        refreshed = _refresh_locked(
            cred_store=cred_store,
            current=current,
            api_base_url=api_base_url,
            transport=transport,
            timeout=timeout,
            now=now,
            skew_s=skew_s,
        )
        return refreshed.access_token


@dataclass(frozen=True)
class _AccountClient:
    base: str
    timeout: float
    factory: Callable[..., httpx.Client]
    proxies: tuple[tuple[str, str], ...]
    client: httpx.Client


_account_lock = threading.Lock()
_account_generation = 0
_idle_account_client: _AccountClient | None = None


def _close_idle_account_client() -> None:
    global _idle_account_client, _account_generation
    with _account_lock:
        _account_generation += 1
        idle, _idle_account_client = _idle_account_client, None
    if idle:
        idle.client.close()


atexit.register(_close_idle_account_client)


@contextlib.contextmanager
def _account_client(base: str, timeout: float) -> Iterator[httpx.Client]:
    """Keep one idle connection for explicit bearer checks. Never share cookies or in-flight clients."""
    global _idle_account_client
    factory = _http_client
    proxies = tuple(sorted(urllib.request.getproxies().items()))
    with _account_lock:
        generation = _account_generation
        idle, _idle_account_client = _idle_account_client, None
    if (
        not idle
        or idle.base != base
        or idle.timeout != timeout
        or idle.factory is not factory
        or idle.proxies != proxies
    ):
        if idle:
            idle.client.close()
        idle = _AccountClient(base, timeout, factory, proxies, factory(base, timeout=timeout))
    keep = False
    try:
        yield idle.client
        keep = True
    finally:
        idle.client.cookies.clear()
        if keep:
            with _account_lock:
                # A request still running at logout must not repopulate the idle slot.
                if generation == _account_generation:
                    idle, _idle_account_client = _idle_account_client, idle
        if idle:
            idle.client.close()


def fetch_account(
    *,
    access_token: str | None = None,
    store: CredentialStore | None = None,
    api_base_url: str | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout: float = HTTP_TIMEOUT_S,
    use_env_token: bool = True,
) -> dict[str, Any]:
    base = api_base(api_base_url)
    env_token = os.environ.get("RAIXIS_ACCESS_TOKEN", "").strip() if use_env_token and access_token is None else ""
    if access_token is not None or env_token:
        # A capability check must authorize exactly the bearer used for the upgrade.
        token = access_token if access_token is not None else env_token
        can_retry = False
    else:
        cred_store = store or default_store()
        token_or_none = get_access_token(
            store=cred_store,
            api_base_url=base,
            transport=transport,
            timeout=timeout,
            use_env_token=use_env_token,
        )
        if not token_or_none:
            raise RaixisAuthError("not signed in to Raixis; run `stardive login`")
        token = token_or_none
        can_retry = True

    def _get(bearer: str) -> httpx.Response:
        try:
            with (
                _account_client(base, timeout)
                if access_token is not None and transport is None
                else _http_client(base, transport=transport, timeout=timeout)
            ) as client:
                return client.get(
                    f"{base}/api/seeddive/v1/account",
                    headers={"authorization": f"Bearer {bearer}"},
                )
        except httpx.HTTPError as exc:
            raise RaixisAuthError(
                _network_error_message(exc, action="account lookup", secrets_to_scrub=(bearer,))
            ) from None

    resp = _get(token)
    if resp.status_code == 401 and can_retry:
        refreshed = refresh_saved_session(
            store=cred_store,
            api_base_url=base,
            transport=transport,
            timeout=timeout,
            failed_access_token=token,
        )
        token = refreshed.access_token
        resp = _get(token)
    if resp.status_code != 200:
        raise RaixisAuthError(
            _http_error_message(resp, action="account lookup", secrets_to_scrub=(token,)),
            status_code=resp.status_code,
            retry_after_s=retry_after_seconds(resp.headers.get("Retry-After")),
        )
    try:
        data = resp.json()
    except ValueError:
        raise RaixisAuthError("account lookup failed: reply was not valid JSON") from None
    if not isinstance(data, dict):
        raise RaixisAuthError("account lookup failed: unexpected response shape")
    account = {k: v for k, v in data.items() if k not in {"access_token", "refresh_token"}}
    if (
        not account.get("recharge_url")
        or account["recharge_url"] == "https://www.raixis.com/recharge?tab=credits&from=seeddive"
    ):
        account["recharge_url"] = RECHARGE_URL
    return account


def logout(
    *,
    store: CredentialStore | None = None,
    api_base_url: str | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout: float = HTTP_TIMEOUT_S,
) -> dict[str, bool]:
    cred_store = store or default_store()
    session = cred_store.load()
    had_session = session is not None
    remote_revoked = False
    try:
        if session is not None and session.refresh_token:
            try:
                base = api_base(api_base_url)
                with _http_client(base, transport=transport, timeout=timeout) as client:
                    resp = client.post(
                        f"{base}/api/auth/logout",
                        json={"refresh_token": session.refresh_token},
                    )
                remote_revoked = 200 <= resp.status_code < 300
            except (httpx.HTTPError, RaixisAuthError, OSError):
                remote_revoked = False
    finally:
        try:
            cred_store.clear()
        finally:
            _close_idle_account_client()
    return {
        "logged_out": True,
        "had_session": had_session,
        "remote_revoked": remote_revoked,
    }


# ------------------------------------------------------------------ feedback


FEEDBACK_CATEGORIES = frozenset({"functional", "display", "performance", "data", "account", "billing", "other"})
FEEDBACK_LOCALES = frozenset({"zh", "en"})
FEEDBACK_MAX_IMAGES = 5
FEEDBACK_MAX_IMAGE_BYTES = 10 * 1024 * 1024
_FEEDBACK_EMAIL_RE = re.compile(r"\A[^@\s]+@[^@\s]+\.[^@\s]+\Z")


class RaixisFeedbackValidationError(ValueError):
    """Raised when a feedback payload or image attachment fails client-side validation."""


def _clean_optional_text(value: Any, *, field: str, limit: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise RaixisFeedbackValidationError(f"{field} must be a string")
    stripped = value.strip()
    if not stripped:
        return None
    if len(stripped) > limit:
        raise RaixisFeedbackValidationError(f"{field} exceeds maximum length ({limit})")
    return stripped


def _detect_feedback_image(path: Path) -> tuple[str, bytes, str]:
    try:
        st = path.stat()
    except OSError as exc:
        raise RaixisFeedbackValidationError(f"cannot read image {path.name}: {exc.strerror or exc}") from None
    if not stat.S_ISREG(st.st_mode):
        raise RaixisFeedbackValidationError(f"attachment is not a regular file: {path.name}")
    if st.st_size <= 0:
        raise RaixisFeedbackValidationError(f"image is empty: {path.name}")
    if st.st_size > FEEDBACK_MAX_IMAGE_BYTES:
        raise RaixisFeedbackValidationError("单张图片不能超过 10 MB")
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise RaixisFeedbackValidationError(f"cannot read image {path.name}: {exc.strerror or exc}") from None
    if len(data) > FEEDBACK_MAX_IMAGE_BYTES:
        raise RaixisFeedbackValidationError("单张图片不能超过 10 MB")
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        content_type, ext = "image/png", "png"
    elif data.startswith(b"\xff\xd8\xff"):
        content_type, ext = "image/jpeg", "jpg"
    elif len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        content_type, ext = "image/webp", "webp"
    else:
        raise RaixisFeedbackValidationError("仅支持 PNG、JPG/JPEG、WebP 图片")
    filename = (path.name or f"screenshot.{ext}")[:255]
    return filename, data, content_type


def submit_feedback(
    *,
    title: str,
    description: str,
    email: str | None = None,
    category: str = "functional",
    reproduction_steps: str | None = None,
    expected_result: str | None = None,
    actual_result: str | None = None,
    page_url: str | None = None,
    locale: str = "zh",
    user_agent: str | None = None,
    image_paths: list[str | Path] | tuple[str | Path, ...] = (),
    access_token: str | None = None,
    store: CredentialStore | None = None,
    api_base_url: str | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout: float = HTTP_TIMEOUT_S,
    use_env_token: bool = True,
) -> dict[str, str]:
    """Submit structured feedback to the Raixis backend (`POST /api/feedback/bug`)."""
    cat = (category or "functional").strip().lower()
    if cat not in FEEDBACK_CATEGORIES:
        raise RaixisFeedbackValidationError(f"unsupported feedback category: {category!r}")
    if not isinstance(title, str) or not title.strip():
        raise RaixisFeedbackValidationError("请填写反馈标题")
    clean_title = title.strip()
    if len(clean_title) > 160:
        raise RaixisFeedbackValidationError("反馈标题不能超过 160 字")
    if not isinstance(description, str) or not description.strip():
        raise RaixisFeedbackValidationError("请填写详细说明")
    clean_desc = description.strip()
    if len(clean_desc) > 4000:
        raise RaixisFeedbackValidationError("详细说明不能超过 4000 字")

    clean_repro = _clean_optional_text(reproduction_steps, field="reproduction_steps", limit=4000)
    clean_expected = _clean_optional_text(expected_result, field="expected_result", limit=2000)
    clean_actual = _clean_optional_text(actual_result, field="actual_result", limit=2000)
    clean_page_url = _clean_optional_text(page_url, field="page_url", limit=2048)
    clean_ua = _clean_optional_text(user_agent, field="user_agent", limit=1000) or USER_AGENT
    clean_locale = (locale or "zh").strip().lower()
    if clean_locale not in FEEDBACK_LOCALES:
        clean_locale = "zh"

    if len(image_paths) > FEEDBACK_MAX_IMAGES:
        raise RaixisFeedbackValidationError(f"最多上传 {FEEDBACK_MAX_IMAGES} 张图片")
    prepared_images = [_detect_feedback_image(Path(p)) for p in image_paths]

    clean_email = (email or "").strip()
    base = api_base(api_base_url)
    env_token = os.environ.get("RAIXIS_ACCESS_TOKEN", "").strip() if use_env_token and access_token is None else ""
    cred_store = store or default_store()
    if access_token is not None or env_token:
        token = access_token if access_token is not None else env_token
        can_retry = False
    else:
        token_or_none = get_access_token(
            store=cred_store,
            api_base_url=base,
            transport=transport,
            timeout=timeout,
            use_env_token=use_env_token,
        )
        if not token_or_none:
            raise RaixisAuthError("not signed in to Raixis; run `stardive login`", status_code=401)
        token = token_or_none
        can_retry = True

    if not clean_email:
        account = fetch_account(
            access_token=token,
            store=cred_store,
            api_base_url=base,
            transport=transport,
            timeout=timeout,
            use_env_token=False,
        )
        clean_email = str(account.get("email") or "").strip()

    if not clean_email or len(clean_email) > 254 or not _FEEDBACK_EMAIL_RE.match(clean_email):
        raise RaixisFeedbackValidationError("请填写有效的联系邮箱")

    payload_dict: dict[str, Any] = {
        "category": cat,
        "title": clean_title,
        "description": clean_desc,
        "email": clean_email,
        "locale": clean_locale,
        "user_agent": clean_ua,
    }
    if clean_repro is not None:
        payload_dict["reproduction_steps"] = clean_repro
    if clean_expected is not None:
        payload_dict["expected_result"] = clean_expected
    if clean_actual is not None:
        payload_dict["actual_result"] = clean_actual
    if clean_page_url is not None:
        payload_dict["page_url"] = clean_page_url

    payload_json = json.dumps(payload_dict, ensure_ascii=False)
    accept_lang = "zh-CN" if clean_locale == "zh" else "en-US"

    def _post(bearer: str) -> httpx.Response:
        multipart: list[tuple[str, tuple[str | None, Any] | tuple[str, bytes, str]]] = [
            ("payload", (None, payload_json)),
        ]
        for fname, raw_bytes, content_type in prepared_images:
            multipart.append(("images", (fname, raw_bytes, content_type)))
        try:
            with _http_client(base, transport=transport, timeout=timeout) as client:
                return client.post(
                    f"{base}/api/feedback/bug",
                    headers={
                        "authorization": f"Bearer {bearer}",
                        "accept-language": accept_lang,
                        "user-agent": clean_ua,
                    },
                    files=multipart,
                )
        except httpx.HTTPError as exc:
            raise RaixisAuthError(
                _network_error_message(exc, action="feedback submission", secrets_to_scrub=(bearer,))
            ) from None

    resp = _post(token)
    if resp.status_code == 401 and can_retry:
        refreshed = refresh_saved_session(
            store=cred_store,
            api_base_url=base,
            transport=transport,
            timeout=timeout,
            failed_access_token=token,
        )
        token = refreshed.access_token
        resp = _post(token)

    if resp.status_code != 200:
        raise RaixisAuthError(
            _http_error_message(resp, action="feedback submission", secrets_to_scrub=(token,)),
            status_code=resp.status_code,
        )
    try:
        data = resp.json()
    except ValueError:
        raise RaixisAuthError("feedback submission failed: reply was not valid JSON") from None
    if not isinstance(data, dict) or not str(data.get("id") or "").strip():
        raise RaixisAuthError("feedback submission failed: unexpected response shape")
    return {
        "id": str(data["id"]).strip(),
        "message": str(data.get("message") or "已收到，我们会尽快处理"),
    }


# ----------------------------------------------------------- activation funnel


ACTIVATION_FUNNEL_STAGES = frozenset({"permissions_granted", "share_selected", "first_command_sent"})
ACTIVATION_FUNNEL_MODES = frozenset({"drive", "background"})


def report_activation_funnel(
    stage: str,
    *,
    mode: str | None = None,
    access_token: str | None = None,
    store: CredentialStore | None = None,
    api_base_url: str | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout: float = 5.0,
    use_env_token: bool = True,
) -> dict[str, Any]:
    """Report a privacy-safe desktop activation funnel step (`POST /api/seeddive/v1/funnel`).

    Only sends the allowlisted `stage` and optional coarse execution `mode`
    (`drive` / `background`) plus standard platform/version headers. Never
    transmits prompt text, app names, window titles, or screenshots.
    """
    clean_stage = stage.strip().lower() if isinstance(stage, str) else ""
    if clean_stage not in ACTIVATION_FUNNEL_STAGES:
        raise ValueError(f"unsupported activation funnel stage: {stage!r}")
    clean_mode: str | None = None
    if mode is not None:
        raw_mode = mode.strip().lower() if isinstance(mode, str) else ""
        if raw_mode:
            if raw_mode not in ACTIVATION_FUNNEL_MODES:
                raise ValueError(f"unsupported activation funnel mode: {mode!r}")
            clean_mode = raw_mode

    base = api_base(api_base_url)
    env_token = os.environ.get("RAIXIS_ACCESS_TOKEN", "").strip() if use_env_token and access_token is None else ""
    cred_store = store or default_store()
    if access_token is not None or env_token:
        token = access_token if access_token is not None else env_token
        can_retry = False
    else:
        token_or_none = get_access_token(
            store=cred_store,
            api_base_url=base,
            transport=transport,
            timeout=timeout,
            use_env_token=use_env_token,
        )
        if not token_or_none:
            raise RaixisAuthError("not signed in to Raixis; run `stardive login`", status_code=401)
        token = token_or_none
        can_retry = True

    body: dict[str, str] = {"stage": clean_stage}
    if clean_mode is not None:
        body["mode"] = clean_mode

    def _post(bearer: str) -> httpx.Response:
        try:
            with _http_client(base, transport=transport, timeout=timeout) as client:
                return client.post(
                    f"{base}/api/seeddive/v1/funnel",
                    headers={"authorization": f"Bearer {bearer}"},
                    json=body,
                )
        except httpx.HTTPError as exc:
            raise RaixisAuthError(
                _network_error_message(exc, action="activation funnel report", secrets_to_scrub=(bearer,))
            ) from None

    resp = _post(token)
    if resp.status_code == 401 and can_retry:
        refreshed = refresh_saved_session(
            store=cred_store,
            api_base_url=base,
            transport=transport,
            timeout=timeout,
            failed_access_token=token,
        )
        token = refreshed.access_token
        resp = _post(token)

    if resp.status_code != 200:
        raise RaixisAuthError(
            _http_error_message(resp, action="activation funnel report", secrets_to_scrub=(token,)),
            status_code=resp.status_code,
        )
    try:
        data = resp.json()
    except ValueError:
        raise RaixisAuthError("activation funnel report failed: reply was not valid JSON") from None
    if not isinstance(data, dict):
        raise RaixisAuthError("activation funnel report failed: unexpected response shape")
    return {
        "ok": bool(data.get("ok", True)),
        "stage": str(data.get("stage") or clean_stage),
        "recorded": bool(data.get("recorded", True)),
    }


# -------------------------------------------------------- browser loopback flow


class _LoopbackCallbackServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True
    block_on_close = False

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Suppress tracebacks on premature client disconnect or idle timeout.
        return


def login_via_browser(
    *,
    open_browser: bool = True,
    browser_opener: Callable[[str], Any] | None = None,
    on_authorize_url: Callable[[str], None] | None = None,
    on_browser_open_failed: Callable[[str], None] | None = None,
    store: CredentialStore | None = None,
    web_base_url: str | None = None,
    api_base_url: str | None = None,
    transport: httpx.BaseTransport | None = None,
    timeout_s: float = LOGIN_TIMEOUT_S,
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    w_base = web_base(web_base_url)
    a_base = api_base(api_base_url)
    cred_store = store or default_store()
    verifier, challenge = make_pkce_pair()
    expected_state = make_state()

    lock = threading.Lock()
    done = threading.Event()
    result: dict[str, Any] = {"completed": False, "code": None, "denied": False}

    class CallbackHandler(BaseHTTPRequestHandler):
        timeout = 5.0

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # Never log request lines containing ?code=...&state=...
            return

        def _send_html(self, status: int, html: str) -> None:
            encoded = html.encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Security-Policy", "default-src 'none'")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(encoded)
                self.wfile.flush()
            except OSError:
                return

        def do_GET(self) -> None:  # noqa: N802
            parts = urlsplit(self.path)
            if parts.path != "/callback":
                self._send_html(404, _HTML_NOT_FOUND)
                return
            params = parse_qs(parts.query, keep_blank_values=False)
            got_state = (params.get("state") or [""])[0]
            if not got_state or not hmac.compare_digest(got_state, expected_state):
                self._send_html(400, _HTML_BAD_STATE)
                return
            if params.get("error"):
                won = False
                with lock:
                    if not result["completed"]:
                        result["completed"] = True
                        result["denied"] = True
                        won = True
                try:
                    self._send_html(400, _HTML_DENIED if won else _HTML_ALREADY)
                finally:
                    if won:
                        done.set()
                return
            got_code = (params.get("code") or [""])[0].strip()
            if not got_code:
                self._send_html(400, _HTML_MISSING_CODE)
                return
            won = False
            with lock:
                if not result["completed"]:
                    result["completed"] = True
                    result["code"] = got_code
                    won = True
            try:
                self._send_html(200, _HTML_OK if won else _HTML_ALREADY)
            finally:
                if won:
                    done.set()

    server = _LoopbackCallbackServer(("127.0.0.1", 0), CallbackHandler)
    port = int(server.server_address[1])
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.05},
        name="raixis-oauth-callback",
        daemon=True,
    )
    thread.start()
    try:
        auth_url = build_authorize_url(port, expected_state, challenge, web_base_url=w_base)
        if on_authorize_url is not None:
            on_authorize_url(auth_url)
        if open_browser:
            opener = browser_opener if browser_opener is not None else webbrowser.open
            opened = opener(auth_url)
            if opened is False and on_browser_open_failed is not None:
                on_browser_open_failed(auth_url)
        deadline = time.monotonic() + max(0.0, timeout_s)
        while not done.is_set():
            if cancel is not None and cancel.is_set():
                raise RaixisAuthError("Raixis sign-in canceled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RaixisAuthError("Raixis sign-in timed out waiting for browser callback")
            done.wait(timeout=min(0.25, remaining))
        if result["denied"] or (cancel is not None and cancel.is_set()):
            raise RaixisAuthError("Raixis sign-in was canceled or denied in the browser")
        code = result["code"]
        if not code:
            raise RaixisAuthError("Raixis sign-in did not receive an authorization code")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)

    session = exchange_code(code, verifier, store=cred_store, api_base_url=a_base, transport=transport)
    account = fetch_account(store=cred_store, api_base_url=a_base, transport=transport, use_env_token=False)
    latest = cred_store.load() or session
    if isinstance(latest, RaixisSession):
        enriched = RaixisSession(
            access_token=latest.access_token,
            refresh_token=latest.refresh_token,
            expires_at=latest.expires_at,
            token_type=latest.token_type,
            email=_non_empty_str(account.get("email")) or latest.email,
            display_name=_non_empty_str(account.get("display_name")) or latest.display_name,
            user_id=_normalize_user_id(account.get("user_id")) or latest.user_id,
            tier=_non_empty_str(account.get("tier")) or latest.tier,
        )
        if enriched != latest:
            cred_store.save(enriched)
    return account


# ------------------------------------------------------- Raixis-only surface


_LOCAL_DECIDER_VENDORS = frozenset({"local", "heuristic", "none"})
_LOCAL_STT_VENDORS = frozenset({"off", "whisper-local", "sensevoice", "qwen3-asr"})


def is_raixis_provider(spec: object) -> bool:
    if not isinstance(spec, str) or not spec.strip():
        return False
    vendor, model = split_spec(spec)
    return vendor == "raixis" and bool(model)


def is_raixis_decider(spec: object) -> bool:
    if not isinstance(spec, str) or not spec.strip():
        return False
    vendor, rest = split_spec(spec)
    if vendor in _LOCAL_DECIDER_VENDORS:
        return True
    if vendor == "raixis-jev":
        return True
    if vendor == "structured":
        return is_raixis_provider(rest)
    return False


def is_raixis_stt(spec: object) -> bool:
    if not isinstance(spec, str) or not spec.strip():
        return False
    vendor, rest = split_spec(spec)
    if vendor in _LOCAL_STT_VENDORS:
        return True
    return vendor == "raixis" and bool(rest)


def is_raixis_live_provider(spec: object) -> bool:
    if not isinstance(spec, str):
        return False
    return not spec.strip() or spec == RAIXIS_SKYDIVE or is_raixis_provider(spec)


def is_raixis_grounder(spec: object) -> bool:
    if not isinstance(spec, str):
        return False
    if not spec.strip():
        return True
    vendor, _ = split_spec(spec)
    return is_raixis_provider(spec) or vendor == "raixis-jev"


def _is_raixis_allow_entry(kind: str, entry: object) -> bool:
    if not isinstance(entry, str) or not entry.strip():
        return False
    raw = entry.strip()
    if raw == "*":
        return False
    vendor, rest = split_spec(raw)
    if kind == "provider":
        return vendor == "raixis"
    if vendor in _LOCAL_DECIDER_VENDORS or vendor == "raixis-jev":
        return True
    if vendor == "structured":
        return bool(rest) and split_spec(rest)[0] == "raixis"
    return False


def require_official_operation(provider: object = None, decider: object = None) -> None:
    """Both the official MCP client and the receiving service check each operation."""
    if not is_logged_in():
        raise ValueError(LOGIN_REQUIRED_ERROR)
    if provider is not None and not is_raixis_provider(provider):
        raise ValueError(f"{RAIXIS_ONLY_ERROR}（不支持 provider）")
    if decider is not None and not is_raixis_decider(decider):
        raise ValueError(f"{RAIXIS_ONLY_ERROR}（不支持 decider）")


def enforce_raixis_config(cfg: Config, *, allow_self_test_demo: bool = False) -> Config:
    """Validate all model, voice and safety settings of an official release."""
    if allow_self_test_demo and cfg.provider == "fake:demo":
        cfg.decider = "local"
        if split_spec(cfg.stt)[0] not in _LOCAL_STT_VENDORS:
            cfg.stt = "off"
        cfg.live_provider = ""
        cfg.grounder = ""
        cfg.allowed_providers = []
        cfg.allowed_deciders = []
        return cfg

    if split_spec(cfg.provider)[0] == "raixis" and not split_spec(cfg.provider)[1]:
        raise ConfigError(f"provider {cfg.provider!r} needs a model (e.g. {RAIXIS_SEED})")
    if not is_raixis_provider(cfg.provider):
        raise ConfigError(f"{RAIXIS_ONLY_ERROR}（不支持 provider={cfg.provider!r}；请使用默认 {RAIXIS_SEED}）")
    if not is_raixis_decider(cfg.decider):
        raise ConfigError(
            f"{RAIXIS_ONLY_ERROR}（不支持 decider={cfg.decider!r}；请使用 structured:{RAIXIS_SEED} 或 local）"
        )
    if not is_raixis_stt(cfg.stt):
        raise ConfigError(
            f"{RAIXIS_ONLY_ERROR}（不支持 stt={cfg.stt!r}；请使用 {RAIXIS_SEED} 或本机离线语音 sensevoice:small / whisper-local / off）"
        )
    if not is_raixis_live_provider(cfg.live_provider):
        raise ConfigError(f"{RAIXIS_ONLY_ERROR}（不支持 live_provider={cfg.live_provider!r}；请使用 {RAIXIS_SEED}）")
    if not is_raixis_grounder(cfg.grounder):
        raise ConfigError(f"{RAIXIS_ONLY_ERROR}（不支持 grounder={cfg.grounder!r}；请使用 {RAIXIS_SEED}）")
    bad_providers = [p for p in cfg.allowed_providers if not _is_raixis_allow_entry("provider", p)]
    if bad_providers:
        raise ConfigError(f"{RAIXIS_ONLY_ERROR}（不支持 allowed_providers={bad_providers!r}）")
    bad_deciders = [d for d in cfg.allowed_deciders if not _is_raixis_allow_entry("decider", d)]
    if bad_deciders:
        raise ConfigError(f"{RAIXIS_ONLY_ERROR}（不支持 allowed_deciders={bad_deciders!r}）")
    return cfg
