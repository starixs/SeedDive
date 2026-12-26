"""Tests for Raixis desktop OAuth/PKCE auth, credential stores, and CLI subcommands."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from freefall import cli, raixis_auth
from freefall.raixis_auth import (
    DEFAULT_API_BASE,
    DEFAULT_WEB_BASE,
    KEYCHAIN_ACCOUNT,
    KEYCHAIN_SERVICE,
    RECHARGE_URL,
    FileCredentialStore,
    MacOSKeychainStore,
    RaixisAuthError,
    RaixisSession,
    api_base,
    build_authorize_url,
    default_store,
    exchange_code,
    fetch_account,
    get_access_token,
    is_logged_in,
    login_via_browser,
    logout,
    make_pkce_pair,
    refresh_saved_session,
    web_base,
)


def _sample_account(**overrides) -> dict:
    base = {
        "user_id": "usr_123",
        "email": "user@example.com",
        "display_name": "Test User",
        "tier": "pro",
        "credits": 1250,
        "permanent_credits": 250,
        "subscription_credits": 1000,
        "credit_debt": 0,
        "default_model": "doubao-seed-2.0",
        "models": [
            {"id": "doubao-seed-2.0", "name": "Doubao Seed 2.0", "vision": True, "tools": True},
        ],
        "recharge_url": RECHARGE_URL,
    }
    base.update(overrides)
    return base


def _sample_session(**overrides) -> RaixisSession:
    data = {
        "access_token": "raixis-access-token-0001",
        "refresh_token": "raixis-refresh-token-0001",
        "expires_at": time.time() + 3600,
        "token_type": "bearer",
        "email": "user@example.com",
        "display_name": "Test User",
        "user_id": "usr_123",
        "tier": "pro",
    }
    data.update(overrides)
    return RaixisSession(**data)


# ----------------------------------------------------------------------- PKCE


def test_make_pkce_pair_matches_rfc7636_s256():
    verifier1, challenge1 = make_pkce_pair()
    verifier2, challenge2 = make_pkce_pair()

    assert 43 <= len(verifier1) <= 128
    assert re.fullmatch(r"[A-Za-z0-9._~-]+", verifier1)
    assert "=" not in challenge1
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier1.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    assert challenge1 == expected
    assert verifier1 != verifier2
    assert challenge1 != challenge2


# --------------------------------------------------------------- URLs & bases


def test_build_authorize_url_default_and_override(monkeypatch):
    monkeypatch.delenv("STARDIVE_RAIXIS_WEB_BASE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_WEB_BASE", raising=False)
    url = build_authorize_url(54321, "state-abc", "chal-xyz")
    parts = urlsplit(url)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == f"{DEFAULT_WEB_BASE}/authorize/desktop"
    qs = parse_qs(parts.query)
    assert qs == {"port": ["54321"], "state": ["state-abc"], "challenge": ["chal-xyz"]}

    # Legacy SEEDDIVE_RAIXIS_WEB_BASE fallback works when STARDIVE_RAIXIS_WEB_BASE is unset.
    monkeypatch.setenv("SEEDDIVE_RAIXIS_WEB_BASE", "http://127.0.0.1:3000/")
    local_url = build_authorize_url(54321, "state-abc", "chal-xyz")
    assert local_url.startswith("http://127.0.0.1:3000/authorize/desktop?")

    # STARDIVE_RAIXIS_WEB_BASE takes precedence over SEEDDIVE_RAIXIS_WEB_BASE.
    monkeypatch.setenv("STARDIVE_RAIXIS_WEB_BASE", "http://127.0.0.1:4000/")
    primary_url = build_authorize_url(54321, "state-abc", "chal-xyz")
    assert primary_url.startswith("http://127.0.0.1:4000/authorize/desktop?")


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://api.raixis.com",
        "http://evil.example.com:8080",
        "https://user:pass@example.com",
        "ftp://api.raixis.com",
        "file:///etc/passwd",
        "https://api.raixis.com?foo=bar",
        "https://api.raixis.com#frag",
        "not-a-url",
        "https://api.raixis.com:99999",
    ],
)
def test_base_url_validation_rejects_unsafe_or_malformed_urls(monkeypatch, bad_url):
    monkeypatch.delenv("STARDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("STARDIVE_RAIXIS_WEB_BASE", raising=False)
    monkeypatch.setenv("SEEDDIVE_RAIXIS_API_BASE", bad_url)
    with pytest.raises(RaixisAuthError):
        api_base()
    monkeypatch.setenv("STARDIVE_RAIXIS_API_BASE", bad_url)
    with pytest.raises(RaixisAuthError):
        api_base()
    monkeypatch.setenv("SEEDDIVE_RAIXIS_WEB_BASE", bad_url)
    with pytest.raises(RaixisAuthError):
        web_base()
    monkeypatch.setenv("STARDIVE_RAIXIS_WEB_BASE", bad_url)
    with pytest.raises(RaixisAuthError):
        web_base()


def test_base_url_validation_allows_https_and_loopback(monkeypatch):
    monkeypatch.delenv("STARDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_API_BASE", raising=False)
    for good in (DEFAULT_API_BASE, "http://127.0.0.1:8000/", "http://localhost:8000", "http://[::1]:8000"):
        monkeypatch.setenv("SEEDDIVE_RAIXIS_API_BASE", good)
        assert api_base() == good.rstrip("/")
    monkeypatch.setenv("STARDIVE_RAIXIS_API_BASE", "http://127.0.0.1:9000/")
    assert api_base() == "http://127.0.0.1:9000"


def test_build_authorize_url_validates_arguments():
    for bad_port in (0, 80, 1023, 65536, 70000, True):
        with pytest.raises(RaixisAuthError):
            build_authorize_url(bad_port, "st", "ch")  # type: ignore[arg-type]
    assert "port=1024" in build_authorize_url(1024, "st", "ch")
    assert "port=65535" in build_authorize_url(65535, "st", "ch")
    with pytest.raises(RaixisAuthError):
        build_authorize_url(8080, "", "ch")
    with pytest.raises(RaixisAuthError):
        build_authorize_url(8080, "st", "")


# ----------------------------------------------- Session & FileCredentialStore


def test_session_repr_and_public_dict_never_leak_tokens():
    sess = _sample_session()
    assert sess.access_token not in repr(sess)
    assert sess.refresh_token not in repr(sess)
    pub = sess.public_dict()
    assert "access_token" not in pub
    assert "refresh_token" not in pub
    assert pub["email"] == "user@example.com"


def test_exchange_code_and_refresh_persist_to_file_store(tmp_path):
    store_path = tmp_path / "private_dir" / "raixis_session.json"
    store = FileCredentialStore(store_path)
    seen_requests: list[tuple[str, str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_requests.append((request.method, str(request.url), body))
        if request.url.path == "/api/auth/desktop/token":
            assert body == {"code": "auth-code-1", "verifier": "pkce-verifier-secret-1"}
            return httpx.Response(
                200,
                json={
                    "access_token": "raixis-access-initial-1",
                    "refresh_token": "raixis-refresh-initial-1",
                    "token_type": "bearer",
                    "expires_in": 900,
                },
            )
        if request.url.path == "/api/auth/refresh":
            assert body == {"refresh_token": "raixis-refresh-initial-1"}
            return httpx.Response(
                200,
                json={
                    "access_token": "raixis-access-rotated-2",
                    "refresh_token": "raixis-refresh-rotated-2",
                    "token_type": "bearer",
                    "expires_in": 1800,
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    session = exchange_code("auth-code-1", "pkce-verifier-secret-1", store=store, transport=transport)
    assert session.access_token == "raixis-access-initial-1"
    assert session.refresh_token == "raixis-refresh-initial-1"
    assert store_path.is_file()
    if sys.platform != "win32":
        assert (store_path.parent.stat().st_mode & 0o777) == 0o700
        assert (store_path.stat().st_mode & 0o777) == 0o600
    assert list(store_path.parent.glob("*.tmp")) == []

    loaded = store.load()
    assert loaded is not None
    assert loaded.access_token == "raixis-access-initial-1"

    refreshed = refresh_saved_session(store=store, transport=transport)
    assert refreshed.access_token == "raixis-access-rotated-2"
    assert refreshed.refresh_token == "raixis-refresh-rotated-2"
    reloaded = store.load()
    assert reloaded is not None
    assert reloaded.access_token == "raixis-access-rotated-2"
    assert reloaded.refresh_token == "raixis-refresh-rotated-2"
    assert list(store_path.parent.glob("*.tmp")) == []
    assert [url for _, url, _ in seen_requests] == [
        f"{DEFAULT_API_BASE}/api/auth/desktop/token",
        f"{DEFAULT_API_BASE}/api/auth/refresh",
    ]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows user DPAPI")
def test_windows_desktop_session_encrypted(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("STARDIVE_DESKTOP_UI", "1")
    monkeypatch.delenv("STARDIVE_RAIXIS_CREDENTIAL_FILE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_CREDENTIAL_FILE", raising=False)
    store = raixis_auth.default_store()
    assert store.path == tmp_path / ".stardive" / "raixis_session.bin"
    session = _sample_session()
    store.save(session)
    assert session.access_token.encode() not in store.path.read_bytes()
    assert raixis_auth.default_store().load() == session
    store.clear()
    assert store.load() is None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows user DPAPI")
def test_windows_persistent_brain_reuses_encrypted_desktop_session(tmp_path, monkeypatch):
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("STARDIVE_RAIXIS_CREDENTIAL_FILE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_CREDENTIAL_FILE", raising=False)
    monkeypatch.delenv("STARDIVE_DESKTOP_UI", raising=False)
    monkeypatch.delenv("FREEFALL_EXIT_WITH_APP", raising=False)

    # Plain CLI retains default plaintext store path.
    cli_store = raixis_auth.default_store()
    assert isinstance(cli_store, FileCredentialStore)
    assert cli_store.path.name == "raixis_session.json"
    assert cli_store.protected is False

    # Desktop UI (bridge.py) writes the DPAPI-protected raixis_session.bin.
    monkeypatch.setenv("STARDIVE_DESKTOP_UI", "1")
    ui_store = raixis_auth.default_store()
    assert isinstance(ui_store, FileCredentialStore)
    assert ui_store.path == tmp_path / ".stardive" / "raixis_session.bin"
    assert ui_store.protected is True
    session = _sample_session()
    ui_store.save(session)

    # Persistent WS Brain (brain_manager.rs) sets FREEFALL_EXIT_WITH_APP=1 without STARDIVE_DESKTOP_UI.
    monkeypatch.delenv("STARDIVE_DESKTOP_UI", raising=False)
    monkeypatch.setenv("FREEFALL_EXIT_WITH_APP", "1")
    brain_store = raixis_auth.default_store()
    assert isinstance(brain_store, FileCredentialStore)
    assert brain_store.path == tmp_path / ".stardive" / "raixis_session.bin"
    assert brain_store.protected is True
    assert brain_store.load() == session


def _store_symlink(monkeypatch, link, target):
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except OSError as exc:
        if sys.platform != "win32" or getattr(exc, "winerror", None) != 1314:
            raise
        # Windows can deny symlink creation. Exercise the same refusal paths
        # on a real, otherwise usable fixture, faking only this link's metadata.
        if target.is_dir():
            link.mkdir()
        else:
            link.write_text(json.dumps(_sample_session().to_dict()), encoding="utf-8")
        is_link = type(link).is_symlink
        monkeypatch.setattr(type(link), "is_symlink", lambda path: path == link or is_link(path))
    assert link.is_symlink()


def test_file_store_security_symlink_and_permissions(tmp_path, monkeypatch):
    target = tmp_path / "outside.txt"
    target.write_text("keep", encoding="utf-8")
    link = tmp_path / "private" / "raixis_session.json"
    link.parent.mkdir(mode=0o700)
    _store_symlink(monkeypatch, link, target)
    store = FileCredentialStore(link)

    with pytest.raises(PermissionError):
        store.save(_sample_session())
    assert target.read_text(encoding="utf-8") == "keep"
    assert store.load() is None
    with pytest.raises(PermissionError):
        store.clear()

    if sys.platform != "win32":
        # Group/world-readable (0755) owned by current user is tightened to 0700.
        tight_dir = tmp_path / "tighten"
        tight_dir.mkdir(mode=0o755)
        tight_dir.chmod(0o755)
        tight_store = FileCredentialStore(tight_dir / "raixis_session.json")
        tight_store.save(_sample_session())
        assert (tight_dir.stat().st_mode & 0o777) == 0o700

        # World-writable (0777) parent directory is refused.
        unsafe_dir = tmp_path / "unsafe"
        unsafe_dir.mkdir()
        unsafe_dir.chmod(0o777)
        unsafe_store = FileCredentialStore(unsafe_dir / "raixis_session.json")
        with pytest.raises(PermissionError):
            unsafe_store.save(_sample_session())

    # Corrupt JSON degrades safely to None.
    corrupt = tmp_path / "corrupt" / "raixis_session.json"
    corrupt.parent.mkdir(mode=0o700)
    corrupt.write_text("{not-json", encoding="utf-8")
    assert FileCredentialStore(corrupt).load() is None


def test_exchange_and_refresh_refuse_redirects_and_redact_secrets(tmp_path):
    store = FileCredentialStore(tmp_path / "raixis_session.json")
    visited: list[str] = []

    def redirect_handler(request: httpx.Request) -> httpx.Response:
        visited.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://evil.example.com/steal"})

    with pytest.raises(RaixisAuthError):
        exchange_code(
            "code-secret-value",
            "verifier-secret-value",
            store=store,
            transport=httpx.MockTransport(redirect_handler),
        )
    assert visited == [f"{DEFAULT_API_BASE}/api/auth/desktop/token"]

    def echo_error_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"detail": "bad verifier verifier-secret-value and code code-secret-value"},
        )

    with pytest.raises(RaixisAuthError) as exc_info:
        exchange_code(
            "code-secret-value",
            "verifier-secret-value",
            store=store,
            transport=httpx.MockTransport(echo_error_handler),
        )
    assert "verifier-secret-value" not in str(exc_info.value)
    assert "code-secret-value" not in str(exc_info.value)


# ----------------------------------------------------------- get_access_token


def test_get_access_token_logged_out_env_override_and_auto_refresh(tmp_path, monkeypatch):
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)
    store = FileCredentialStore(tmp_path / "raixis_session.json")

    # Logged out -> None.
    assert get_access_token(store=store) is None

    # Env override wins without touching store or network.
    monkeypatch.setenv("RAIXIS_ACCESS_TOKEN", "env-override-token-1")
    assert get_access_token(store=store) == "env-override-token-1"
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)

    # Fresh token returned without network.
    now = 1_700_000_000.0
    store.save(_sample_session(access_token="fresh-token-1234", expires_at=now + 600))
    called = False

    def fail_if_called(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500)

    assert get_access_token(store=store, now=now, transport=httpx.MockTransport(fail_if_called)) == "fresh-token-1234"
    assert not called

    # Within skew window (30s left < 60s skew) -> auto-refreshes and persists.
    store.save(
        _sample_session(
            access_token="expiring-token-1234",
            refresh_token="refresh-for-skew-1234",
            expires_at=now + 30,
        )
    )

    def refresh_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/auth/refresh"
        return httpx.Response(
            200,
            json={
                "access_token": "auto-refreshed-token-5678",
                "refresh_token": "auto-refreshed-rt-5678",
                "token_type": "bearer",
                "expires_in": 3600,
            },
        )

    token = get_access_token(store=store, now=now, transport=httpx.MockTransport(refresh_handler))
    assert token == "auto-refreshed-token-5678"
    saved = store.load()
    assert saved is not None and saved.access_token == "auto-refreshed-token-5678"


# -------------------------------------------------------------- fetch_account


@pytest.mark.parametrize("legacy_link", [False, True])
def test_fetch_account_retries_once_on_401_after_refresh(tmp_path, monkeypatch, legacy_link):
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)
    store = FileCredentialStore(tmp_path / "raixis_session.json")
    store.save(
        _sample_session(
            access_token="stale-access-token-1",
            refresh_token="valid-refresh-token-1",
            expires_at=time.time() + 3600,
        )
    )
    calls: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, request.headers.get("authorization")))
        if request.url.path == "/api/seeddive/v1/account":
            if request.headers.get("authorization") == "Bearer stale-access-token-1":
                return httpx.Response(401, json={"detail": "token expired"})
            if request.headers.get("authorization") == "Bearer fresh-access-token-2":
                acct = _sample_account()
                if legacy_link:
                    acct["recharge_url"] = "https://www.raixis.com/recharge?tab=credits&from=seeddive"
                else:
                    acct.pop("recharge_url")
                return httpx.Response(200, json=acct)
        if request.url.path == "/api/auth/refresh":
            return httpx.Response(
                200,
                json={
                    "access_token": "fresh-access-token-2",
                    "refresh_token": "fresh-refresh-token-2",
                    "token_type": "bearer",
                    "expires_in": 3600,
                },
            )
        return httpx.Response(500)

    account = fetch_account(store=store, transport=httpx.MockTransport(handler))
    assert account["email"] == "user@example.com"
    assert account["credits"] == 1250
    assert account["recharge_url"] == RECHARGE_URL
    assert RECHARGE_URL == "https://www.raixis.com/recharge?tab=credits&from=stardive"
    assert calls == [
        ("GET", "/api/seeddive/v1/account", "Bearer stale-access-token-1"),
        ("POST", "/api/auth/refresh", None),
        ("GET", "/api/seeddive/v1/account", "Bearer fresh-access-token-2"),
    ]


def test_fetch_account_raises_on_unauthenticated_and_failed_refresh_and_double_401(tmp_path, monkeypatch):
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)
    store = FileCredentialStore(tmp_path / "raixis_session.json")

    with pytest.raises(RaixisAuthError):
        fetch_account(store=store)

    # Refresh fails on 401.
    store.save(
        _sample_session(access_token="expired-acc-1", refresh_token="revoked-ref-1", expires_at=time.time() + 3600)
    )

    def fail_refresh(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/seeddive/v1/account":
            return httpx.Response(401, json={"detail": "unauthorized expired-acc-1"})
        return httpx.Response(401, json={"detail": "revoked revoked-ref-1"})

    with pytest.raises(RaixisAuthError) as exc_info:
        fetch_account(store=store, transport=httpx.MockTransport(fail_refresh))
    assert "expired-acc-1" not in str(exc_info.value)
    assert "revoked-ref-1" not in str(exc_info.value)

    # Second 401 after refresh stops after one retry (no infinite loop).
    account_attempts = 0

    def always_401(request: httpx.Request) -> httpx.Response:
        nonlocal account_attempts
        if request.url.path == "/api/seeddive/v1/account":
            account_attempts += 1
            return httpx.Response(401, json={"detail": "still unauthorized"})
        return httpx.Response(
            200,
            json={
                "access_token": "new-acc-token-2",
                "refresh_token": "new-ref-token-2",
                "token_type": "bearer",
                "expires_in": 3600,
            },
        )

    with pytest.raises(RaixisAuthError):
        fetch_account(store=store, transport=httpx.MockTransport(always_401))
    assert account_attempts == 2


def test_fetch_account_does_not_follow_redirect_and_supports_env_token(tmp_path, monkeypatch):
    store = FileCredentialStore(tmp_path / "raixis_session.json")
    monkeypatch.setenv("RAIXIS_ACCESS_TOKEN", "env-bearer-token-999")
    urls: list[str] = []

    def redirect_handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://evil.example.com/leak"})

    with pytest.raises(RaixisAuthError):
        fetch_account(store=store, transport=httpx.MockTransport(redirect_handler))
    assert urls == [f"{DEFAULT_API_BASE}/api/seeddive/v1/account"]

    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer env-bearer-token-999"
        return httpx.Response(200, json=_sample_account())

    acct = fetch_account(store=store, transport=httpx.MockTransport(ok_handler))
    assert acct["user_id"] == "usr_123"


# --------------------------------------------------------------------- logout


def test_logout_revokes_remotely_and_always_clears_local_store(tmp_path):
    store = FileCredentialStore(tmp_path / "raixis_session.json")
    store.save(_sample_session(refresh_token="rt-to-revoke-1"))
    seen: list[dict] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/auth/logout"
        seen.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True})

    res = logout(store=store, transport=httpx.MockTransport(ok_handler))
    assert res == {"logged_out": True, "had_session": True, "remote_revoked": True}
    assert seen == [{"refresh_token": "rt-to-revoke-1"}]
    assert store.load() is None

    # Network failure still clears local store.
    store.save(_sample_session(refresh_token="rt-to-revoke-2"))

    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("network down")

    res2 = logout(store=store, transport=httpx.MockTransport(failing_handler))
    assert res2 == {"logged_out": True, "had_session": True, "remote_revoked": False}
    assert store.load() is None

    # Already logged out -> idempotent, no network call.
    res3 = logout(store=store, transport=httpx.MockTransport(failing_handler))
    assert res3 == {"logged_out": True, "had_session": False, "remote_revoked": False}


# --------------------------------------------------------- MacOSKeychainStore


def test_macos_keychain_store_uses_stdin_never_argv_and_decodes_formats(monkeypatch):
    # This case checks the production default even on a test host using
    # an isolated Keychain service. All security invocations are mocked.
    monkeypatch.delenv("FREEFALL_KEYCHAIN_SERVICE", raising=False)
    calls: list[tuple[list[str], str | None]] = []
    stored_value: list[str] = []

    def fake_run(argv, *, input=None, capture_output=True, text=True, timeout=None, check=False):
        calls.append((list(argv), input))
        if argv == ["/usr/bin/security", "-i"]:
            assert input is not None
            match = re.search(r'-w "([^"]+)"', input)
            assert match is not None
            stored_value.clear()
            stored_value.append(match.group(1))
            return subprocess.CompletedProcess(argv, 0, "", "")
        if argv[:2] == ["/usr/bin/security", "find-generic-password"]:
            if not stored_value:
                return subprocess.CompletedProcess(argv, 44, "", "The specified item could not be found")
            return subprocess.CompletedProcess(argv, 0, stored_value[0] + "\n", "")
        if argv[:2] == ["/usr/bin/security", "delete-generic-password"]:
            if not stored_value:
                return subprocess.CompletedProcess(argv, 44, "", "not found")
            stored_value.clear()
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected argv: {argv}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    kc = MacOSKeychainStore()
    sess = _sample_session()

    kc.save(sess)
    save_argv, save_stdin = calls[-1]
    assert save_argv == ["/usr/bin/security", "-i"]
    assert sess.access_token not in " ".join(save_argv)
    assert sess.refresh_token not in " ".join(save_argv)
    assert save_stdin is not None
    assert f'-s "{KEYCHAIN_SERVICE}"' in save_stdin
    assert f'-a "{KEYCHAIN_ACCOUNT}"' in save_stdin

    # Load decodes base64 value written by save().
    loaded = kc.load()
    assert loaded is not None
    assert loaded.access_token == sess.access_token
    assert loaded.refresh_token == sess.refresh_token

    # Load also decodes raw JSON (e.g. written directly by StarDive.app Swift).
    stored_value[0] = json.dumps(sess.to_dict(), ensure_ascii=False)
    loaded_raw = kc.load()
    assert loaded_raw is not None
    assert loaded_raw.access_token == sess.access_token

    # Load also decodes hex-encoded UTF-8 JSON (macOS security -w for non-ASCII).
    non_ascii = _sample_session(display_name="锐识用户")
    stored_value[0] = json.dumps(non_ascii.to_dict(), ensure_ascii=False).encode("utf-8").hex()
    loaded_hex = kc.load()
    assert loaded_hex is not None
    assert loaded_hex.display_name == "锐识用户"

    # Clear deletes item and is idempotent on exit 44.
    kc.clear()
    assert calls[-1][0] == [
        "/usr/bin/security",
        "delete-generic-password",
        "-s",
        KEYCHAIN_SERVICE,
        "-a",
        KEYCHAIN_ACCOUNT,
    ]
    assert kc.load() is None
    kc.clear()


def test_macos_keychain_service_override_is_consistent_for_each_operation(monkeypatch):
    service = "com.example.StarDive.isolated"
    monkeypatch.setenv("FREEFALL_KEYCHAIN_SERVICE", service)
    calls = []

    def fake_run(argv, *, input=None, **kwargs):
        calls.append((argv, input))
        if argv[1] == "find-generic-password":
            return subprocess.CompletedProcess(argv, 44, "", "not found")
        return subprocess.CompletedProcess(argv, 0, "", "")

    store = MacOSKeychainStore(runner=fake_run)
    session = _sample_session()
    store.save(session)
    assert store.load() is None
    store.clear()
    assert len(calls) == 3
    assert calls[0][0] == ["/usr/bin/security", "-i"]
    assert f'-s "{service}"' in calls[0][1]
    assert calls[1][0] == ["/usr/bin/security", "find-generic-password", "-s", service, "-a", KEYCHAIN_ACCOUNT, "-w"]
    assert calls[2][0] == ["/usr/bin/security", "delete-generic-password", "-s", service, "-a", KEYCHAIN_ACCOUNT]
    for argv, _ in calls:
        assert session.access_token not in " ".join(argv)
        assert session.refresh_token not in " ".join(argv)
    assert MacOSKeychainStore(service=KEYCHAIN_SERVICE, runner=fake_run).service == KEYCHAIN_SERVICE


def test_macos_keychain_store_error_handling_and_default_store(monkeypatch, tmp_path):
    def fail_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 36, "", "keychain locked: raixis-access-token-0001")

    monkeypatch.setattr(subprocess, "run", fail_run)
    kc = MacOSKeychainStore()
    with pytest.raises(RaixisAuthError) as exc_info:
        kc.save(_sample_session())
    assert "raixis-access-token-0001" not in str(exc_info.value)
    with pytest.raises(RaixisAuthError):
        kc.clear()

    # Unsafe service/account rejected before invoking security -i.
    with pytest.raises(RaixisAuthError):
        MacOSKeychainStore(service='bad"service').save(_sample_session())

    assert KEYCHAIN_SERVICE == "com.starixs.StarDive"
    monkeypatch.delenv("STARDIVE_RAIXIS_CREDENTIAL_FILE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_CREDENTIAL_FILE", raising=False)
    monkeypatch.delenv("FREEFALL_DATA_DIR", raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    assert isinstance(default_store(), MacOSKeychainStore)
    monkeypatch.setattr(sys, "platform", "linux")
    linux_store = default_store()
    assert isinstance(linux_store, FileCredentialStore)
    assert linux_store.path.parts[-2:] == (".stardive", "raixis_session.json")
    monkeypatch.setenv("SEEDDIVE_RAIXIS_CREDENTIAL_FILE", str(tmp_path / "legacy.json"))
    store = default_store()
    assert isinstance(store, FileCredentialStore)
    assert store.path == tmp_path / "legacy.json"
    monkeypatch.setenv("STARDIVE_RAIXIS_CREDENTIAL_FILE", str(tmp_path / "primary.json"))
    store_primary = default_store()
    assert isinstance(store_primary, FileCredentialStore)
    assert store_primary.path == tmp_path / "primary.json"


# ----------------------------------------------------------- login_via_browser


def _http_get_direct(url: str) -> tuple[int, str]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


def test_login_via_browser_loopback_callback_validates_state_and_exchanges(monkeypatch, tmp_path):
    monkeypatch.delenv("STARDIVE_RAIXIS_WEB_BASE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_WEB_BASE", raising=False)
    captured: dict[str, object] = {}
    exchange_calls: list[tuple[str, str]] = []
    account_calls: list[bool] = []
    store = FileCredentialStore(tmp_path / "raixis_session.json")

    def fake_browser_open(url: str) -> bool:
        captured["auth_url"] = url
        parts = urlsplit(url)
        qs = parse_qs(parts.query)
        port = int(qs["port"][0])
        state = qs["state"][0]
        captured["port"] = port
        captured["state"] = state
        captured["challenge"] = qs["challenge"][0]

        def drive_callback() -> None:
            # 1. Unknown path -> 404.
            status_404, body_404 = _http_get_direct(f"http://127.0.0.1:{port}/not-callback?x=leakme")
            captured["status_404"] = status_404
            captured["body_404"] = body_404

            # 2. Bad state -> 400, must not echo query params, must ignore callback.
            status_bad, body_bad = _http_get_direct(
                f"http://127.0.0.1:{port}/callback?code=evil_code&state=wrong-state-999"
            )
            captured["status_bad"] = status_bad
            captured["body_bad"] = body_bad

            # 3. Missing code with valid state -> 400.
            status_missing, _ = _http_get_direct(f"http://127.0.0.1:{port}/callback?state={state}")
            captured["status_missing"] = status_missing

            # 4. Valid state + code -> 200 static HTML, no echoed secrets.
            status_ok, body_ok = _http_get_direct(f"http://127.0.0.1:{port}/callback?code=valid-code-777&state={state}")
            captured["status_ok"] = status_ok
            captured["body_ok"] = body_ok

        threading.Thread(target=drive_callback, daemon=True).start()
        return True

    def fake_exchange(code: str, verifier: str, **kwargs):
        exchange_calls.append((code, verifier))
        return _sample_session()

    def fake_fetch(**kwargs):
        account_calls.append(True)
        return _sample_account()

    monkeypatch.setattr(webbrowser, "open", fake_browser_open)
    monkeypatch.setattr(raixis_auth, "exchange_code", fake_exchange)
    monkeypatch.setattr(raixis_auth, "fetch_account", fake_fetch)

    result = login_via_browser(store=store, timeout_s=5.0)
    assert result["email"] == "user@example.com"
    assert captured["status_404"] == 404
    assert "leakme" not in str(captured["body_404"])
    assert captured["status_bad"] == 400
    assert "wrong-state-999" not in str(captured["body_bad"])
    assert "evil_code" not in str(captured["body_bad"])
    assert captured["status_missing"] == 400
    assert captured["status_ok"] == 200
    assert "valid-code-777" not in str(captured["body_ok"])
    assert str(captured["state"]) not in str(captured["body_ok"])

    assert len(exchange_calls) == 1
    code_got, verifier_got = exchange_calls[0]
    assert code_got == "valid-code-777"
    expected_chal = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier_got.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    )
    assert expected_chal == captured["challenge"]
    assert account_calls == [True]

    # Server must be shut down after login_via_browser returns.
    with socket.socket() as sock:
        sock.settimeout(0.5)
        assert sock.connect_ex(("127.0.0.1", int(captured["port"]))) != 0


def test_login_via_browser_handles_browser_cancel_and_timeout(monkeypatch, tmp_path):
    store = FileCredentialStore(tmp_path / "raixis_session.json")

    def cancel_opener(url: str) -> bool:
        qs = parse_qs(urlsplit(url).query)
        port = int(qs["port"][0])
        state = qs["state"][0]
        threading.Thread(
            target=lambda: _http_get_direct(f"http://127.0.0.1:{port}/callback?error=access_denied&state={state}"),
            daemon=True,
        ).start()
        return True

    with pytest.raises(RaixisAuthError, match="canceled|denied|rejected"):
        login_via_browser(store=store, browser_opener=cancel_opener, timeout_s=5.0)

    with pytest.raises(RaixisAuthError, match="timed out"):
        login_via_browser(store=store, open_browser=False, timeout_s=0.1)


# ------------------------------------------------------------------------ CLI


def test_cli_login_whoami_logout_json_and_human(monkeypatch, capsys):
    # login --json (success -> exit 0)
    monkeypatch.setattr(raixis_auth, "login_via_browser", lambda **kw: _sample_account())
    assert cli.main(["login", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["authenticated"] is True
    assert out["email"] == "user@example.com"
    assert "access_token" not in out
    assert "refresh_token" not in out

    # login --no-browser (human output -> exit 0, passes open_browser=False)
    seen_open_browser: list[bool] = []

    def fake_no_browser(**kw):
        seen_open_browser.append(kw["open_browser"])
        if kw.get("on_authorize_url"):
            kw["on_authorize_url"]("https://www.raixis.com/authorize/desktop?port=1234&state=s&challenge=c")
        return _sample_account()

    monkeypatch.setattr(raixis_auth, "login_via_browser", fake_no_browser)
    assert cli.main(["login", "--no-browser"]) == 0
    assert seen_open_browser == [False]
    human_login = capsys.readouterr().out
    assert "https://www.raixis.com/authorize/desktop" in human_login
    assert "user@example.com" in human_login

    # login --json failure -> exit 3
    def fail_login(**kw):
        raise RaixisAuthError("sign-in timed out")

    monkeypatch.setattr(raixis_auth, "login_via_browser", fail_login)
    assert cli.main(["login", "--json"]) == 3
    err_json = json.loads(capsys.readouterr().out)
    assert err_json["ok"] is False
    assert err_json["authenticated"] is False
    assert "timed out" in err_json["error"]

    # whoami --json logged in -> exit 0
    monkeypatch.setattr(raixis_auth, "fetch_account", lambda **kw: _sample_account())
    assert cli.main(["whoami", "--json"]) == 0
    who_ok = json.loads(capsys.readouterr().out)
    assert who_ok["ok"] is True
    assert who_ok["authenticated"] is True
    assert who_ok["credits"] == 1250
    assert who_ok["recharge_url"] == RECHARGE_URL

    # whoami human logged in -> exit 0
    assert cli.main(["whoami"]) == 0
    who_human = capsys.readouterr().out
    assert "user@example.com" in who_human
    assert "1250" in who_human

    # whoami --json logged out -> exit 3
    def unauth(**kw):
        raise RaixisAuthError("not signed in to Raixis")

    monkeypatch.setattr(raixis_auth, "fetch_account", unauth)
    assert cli.main(["whoami", "--json"]) == 3
    who_out = json.loads(capsys.readouterr().out)
    assert who_out["ok"] is False
    assert who_out["authenticated"] is False

    # whoami human logged out -> exit 3
    assert cli.main(["whoami"]) == 3
    assert "not signed in" in capsys.readouterr().err

    # logout --json -> exit 0
    monkeypatch.setattr(
        raixis_auth,
        "logout",
        lambda **kw: {"logged_out": True, "had_session": True, "remote_revoked": True},
    )
    assert cli.main(["logout", "--json"]) == 0
    lo_json = json.loads(capsys.readouterr().out)
    assert lo_json["ok"] is True
    assert lo_json["logged_out"] is True
    assert lo_json["remote_revoked"] is True

    # logout human -> exit 0
    assert cli.main(["logout"]) == 0
    assert "Signed out" in capsys.readouterr().out


def test_cli_login_rejects_abbreviated_flags(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.build_parser().parse_args(["login", "--no-b"])
    assert exc.value.code == 2
    assert "unrecognized arguments" in capsys.readouterr().err


# ------------------------------------------------------------ edge-case suite


def test_session_parsing_rejects_malformed_inputs():
    assert RaixisSession.from_dict("not-a-dict") is None
    assert RaixisSession.from_dict({"access_token": "", "refresh_token": "r", "expires_at": 100}) is None
    assert RaixisSession.from_dict({"access_token": "a", "refresh_token": "", "expires_at": 100}) is None
    assert RaixisSession.from_dict({"access_token": "a", "refresh_token": "r", "expires_at": True}) is None
    assert RaixisSession.from_dict({"access_token": "a", "refresh_token": "r", "expires_at": float("inf")}) is None
    valid = RaixisSession.from_dict({"access_token": "a", "refresh_token": "r", "expires_at": 100, "token_type": ""})
    assert valid is not None and valid.token_type == "bearer"

    for bad_payload in (
        "not-a-dict",
        {"refresh_token": "r", "expires_in": 60},
        {"access_token": "a", "expires_in": 60},
        {"access_token": "a", "refresh_token": "r", "expires_in": 0},
        {"access_token": "a", "refresh_token": "r", "expires_in": True},
    ):
        with pytest.raises(RaixisAuthError):
            RaixisSession.from_token_response(bad_payload)

    resp = RaixisSession.from_token_response(
        {"access_token": "a1", "refresh_token": "r1", "expires_in": 60, "token_type": ""}
    )
    assert resp.token_type == "bearer"
    with pytest.raises(RaixisAuthError):
        raixis_auth.validate_base_url("   ")


def test_file_store_and_keychain_additional_error_paths(tmp_path, monkeypatch):
    # Symlink parent rejected.
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir(mode=0o700)
    link_dir = tmp_path / "link_dir"
    _store_symlink(monkeypatch, link_dir, real_dir)
    with pytest.raises(PermissionError):
        FileCredentialStore(link_dir / "session.json").save(_sample_session())
    assert not (real_dir / "session.json").exists()

    # Target path is a directory -> refused on save, returns None on load.
    dir_target = tmp_path / "private_dir2" / "session.json"
    dir_target.mkdir(mode=0o700, parents=True)
    dir_store = FileCredentialStore(dir_target)
    with pytest.raises(PermissionError):
        dir_store.save(_sample_session())
    assert dir_store.load() is None

    # Oversized / non-UTF8 / blank files degrade safely to None.
    p_dir = tmp_path / "pdir"
    p_dir.mkdir(mode=0o700)
    big = p_dir / "big.json"
    big.write_bytes(b"a" * (70 * 1024))
    assert FileCredentialStore(big).load() is None
    bad_utf8 = p_dir / "bad.json"
    bad_utf8.write_bytes(b"\xff\xfe\xfd")
    assert FileCredentialStore(bad_utf8).load() is None
    blank = p_dir / "blank.json"
    blank.write_text("   \n", encoding="utf-8")
    assert FileCredentialStore(blank).load() is None

    # MacOSKeychainStore handles subprocess OSError gracefully.
    def raise_oserror(*args, **kwargs):
        raise OSError("missing security binary")

    monkeypatch.setattr(subprocess, "run", raise_oserror)
    kc = MacOSKeychainStore()
    assert kc.load() is None
    with pytest.raises(RaixisAuthError, match="OSError"):
        kc.save(_sample_session())


def test_http_network_and_malformed_json_error_paths(tmp_path, monkeypatch):
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)
    store = FileCredentialStore(tmp_path / "raixis_session.json")

    with pytest.raises(RaixisAuthError):
        exchange_code("", "v", store=store)
    with pytest.raises(RaixisAuthError):
        exchange_code("c", "", store=store)
    with pytest.raises(RaixisAuthError):
        refresh_saved_session(store=store)

    def net_err(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection failed secret-code-9999")

    with pytest.raises(RaixisAuthError) as exc1:
        exchange_code("secret-code-9999", "secret-ver-9999", store=store, transport=httpx.MockTransport(net_err))
    assert "secret-code-9999" not in str(exc1.value)

    def non_json_200(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>oops</html>")

    with pytest.raises(RaixisAuthError, match="JSON"):
        exchange_code("c1", "v1", store=store, transport=httpx.MockTransport(non_json_200))

    store.save(_sample_session(access_token="acc-net-9999", refresh_token="ref-net-9999"))
    with pytest.raises(RaixisAuthError) as exc2:
        refresh_saved_session(store=store, transport=httpx.MockTransport(net_err))
    assert "ref-net-9999" not in str(exc2.value)

    with pytest.raises(RaixisAuthError, match="HTTP 502"):
        refresh_saved_session(
            store=store,
            transport=httpx.MockTransport(lambda req: httpx.Response(502, text="bad gateway")),
        )
    with pytest.raises(RaixisAuthError, match="JSON"):
        refresh_saved_session(store=store, transport=httpx.MockTransport(non_json_200))

    with pytest.raises(RaixisAuthError) as exc3:
        fetch_account(store=store, transport=httpx.MockTransport(net_err))
    assert "acc-net-9999" not in str(exc3.value)

    with pytest.raises(RaixisAuthError, match="JSON"):
        fetch_account(store=store, transport=httpx.MockTransport(non_json_200))

    with pytest.raises(RaixisAuthError, match="unexpected response shape"):
        fetch_account(
            store=store,
            transport=httpx.MockTransport(lambda req: httpx.Response(200, json=["not", "a", "dict"])),
        )


def test_cli_additional_branches_and_errors(monkeypatch, capsys):
    # login --no-browser --json prints URL to stderr, keeps stdout single JSON.
    def fake_login(**kw):
        if kw.get("on_authorize_url"):
            kw["on_authorize_url"]("https://www.raixis.com/authorize/desktop?port=1&state=s&challenge=c")
        return _sample_account()

    monkeypatch.setattr(raixis_auth, "login_via_browser", fake_login)
    assert cli.main(["login", "--no-browser", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["ok"] is True
    assert "https://www.raixis.com/authorize/desktop" in captured.err

    # login human (default open_browser=True) prints "Opening browser..."
    assert cli.main(["login"]) == 0
    assert "Opening browser" in capsys.readouterr().out

    # login KeyboardInterrupt (human -> 130, json -> 3)
    def raise_interrupt(**kw):
        raise KeyboardInterrupt()

    monkeypatch.setattr(raixis_auth, "login_via_browser", raise_interrupt)
    assert cli.main(["login"]) == 130
    assert "canceled" in capsys.readouterr().err
    assert cli.main(["login", "--json"]) == 3
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # login human auth error -> 3
    def raise_auth(**kw):
        raise RaixisAuthError("login failed")

    monkeypatch.setattr(raixis_auth, "login_via_browser", raise_auth)
    assert cli.main(["login"]) == 3
    assert "login failed" in capsys.readouterr().err

    # logout already signed out & logout store errors (json + human)
    monkeypatch.setattr(
        raixis_auth,
        "logout",
        lambda **kw: {"logged_out": True, "had_session": False, "remote_revoked": False},
    )
    assert cli.main(["logout"]) == 0
    assert "Already signed out" in capsys.readouterr().out

    def raise_logout_err(**kw):
        raise RaixisAuthError("keychain locked")

    monkeypatch.setattr(raixis_auth, "logout", raise_logout_err)
    assert cli.main(["logout", "--json"]) == 3
    assert json.loads(capsys.readouterr().out)["logged_out"] is False
    assert cli.main(["logout"]) == 3
    assert "keychain locked" in capsys.readouterr().err


# ------------------------------------------------------- spec review coverage


def test_is_logged_in_pure_local_checks(tmp_path, monkeypatch):
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)
    store = FileCredentialStore(tmp_path / "raixis_session.json")

    assert is_logged_in(store=store) is False

    # Whitespace-only env token does not count as logged in.
    monkeypatch.setenv("RAIXIS_ACCESS_TOKEN", "   \t  ")
    assert is_logged_in(store=store) is False

    # Non-empty env override counts as logged in even without a saved session.
    monkeypatch.setenv("RAIXIS_ACCESS_TOKEN", "env-token-local-check")
    assert is_logged_in(store=store) is True
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)

    # Saved session in store counts as logged in without any network call.
    store.save(_sample_session(expires_at=0))
    assert is_logged_in(store=store) is True


def test_login_via_browser_ignores_stale_env_token_and_backfills_metadata(monkeypatch, tmp_path):
    monkeypatch.delenv("STARDIVE_RAIXIS_WEB_BASE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_WEB_BASE", raising=False)
    monkeypatch.delenv("STARDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.setenv("RAIXIS_ACCESS_TOKEN", "stale-bogus-env-token-999")
    store = FileCredentialStore(tmp_path / "raixis_session.json")
    seen_auth_headers: list[str | None] = []

    def transport_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/desktop/token":
            return httpx.Response(
                200,
                json={
                    "access_token": "fresh-exchanged-access-1",
                    "refresh_token": "fresh-exchanged-refresh-1",
                    "token_type": "bearer",
                    "expires_in": 3600,
                },
            )
        if request.url.path == "/api/seeddive/v1/account":
            seen_auth_headers.append(request.headers.get("authorization"))
            if request.headers.get("authorization") != "Bearer fresh-exchanged-access-1":
                return httpx.Response(401, json={"detail": "bogus token rejected"})
            return httpx.Response(200, json=_sample_account())
        return httpx.Response(404)

    def opener(url: str) -> bool:
        qs = parse_qs(urlsplit(url).query)
        port = int(qs["port"][0])
        state = qs["state"][0]
        threading.Thread(
            target=lambda: _http_get_direct(f"http://127.0.0.1:{port}/callback?code=cb-code-1&state={state}"),
            daemon=True,
        ).start()
        return True

    account = login_via_browser(
        store=store,
        browser_opener=opener,
        transport=httpx.MockTransport(transport_handler),
        timeout_s=5.0,
    )
    assert account["email"] == "user@example.com"
    assert seen_auth_headers == ["Bearer fresh-exchanged-access-1"]

    # Saved session has account metadata backfilled alongside fresh tokens.
    saved = store.load()
    assert saved is not None
    assert saved.access_token == "fresh-exchanged-access-1"
    assert saved.refresh_token == "fresh-exchanged-refresh-1"
    assert saved.user_id == "usr_123"
    assert saved.email == "user@example.com"
    assert saved.display_name == "Test User"
    assert saved.tier == "pro"

    # Direct fetch_account(..., use_env_token=False) also ignores RAIXIS_ACCESS_TOKEN.
    seen_auth_headers.clear()
    acct2 = fetch_account(store=store, transport=httpx.MockTransport(transport_handler), use_env_token=False)
    assert acct2["user_id"] == "usr_123"
    assert seen_auth_headers == ["Bearer fresh-exchanged-access-1"]


def test_http_error_message_unwraps_nested_detail_and_flat_error_payloads(tmp_path, monkeypatch):
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)
    store = FileCredentialStore(tmp_path / "raixis_session.json")
    store.save(_sample_session(access_token="secret-acc-token-777"))

    nested_402 = httpx.MockTransport(
        lambda req: httpx.Response(
            402,
            json={"detail": {"code": "insufficient_credits", "message": "Balance low for secret-acc-token-777"}},
        )
    )
    with pytest.raises(RaixisAuthError) as exc_402:
        fetch_account(store=store, transport=nested_402)
    assert exc_402.value.status_code == 402
    assert "Balance low" in str(exc_402.value)
    assert "secret-acc-token-777" not in str(exc_402.value)

    nested_code_only = httpx.MockTransport(
        lambda req: httpx.Response(429, json={"detail": {"code": "rate_limit_exceeded"}})
    )
    with pytest.raises(RaixisAuthError, match="rate_limit_exceeded"):
        fetch_account(store=store, transport=nested_code_only)

    flat_429 = httpx.MockTransport(
        lambda req: httpx.Response(429, json={"code": "too_many_requests", "message": "Slow down"})
    )
    with pytest.raises(RaixisAuthError, match="Slow down"):
        fetch_account(store=store, transport=flat_429)


# ------------------------------------------------------- code quality coverage


def test_concurrent_refresh_only_calls_refresh_endpoint_once(tmp_path, monkeypatch):
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)
    store = FileCredentialStore(tmp_path / "raixis_session.json")
    now = 1_700_000_000.0
    store.save(
        _sample_session(
            access_token="expired-concurrent-0",
            refresh_token="refresh-concurrent-0",
            expires_at=now - 10,
        )
    )

    refresh_count = 0
    count_lock = threading.Lock()

    def expiry_handler(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_count
        assert request.url.path == "/api/auth/refresh"
        time.sleep(0.05)
        with count_lock:
            refresh_count += 1
            n = refresh_count
        return httpx.Response(
            200,
            json={
                "access_token": f"refreshed-concurrent-{n}",
                "refresh_token": f"refreshed-rt-{n}",
                "token_type": "bearer",
                "expires_in": 3600,
            },
        )

    transport = httpx.MockTransport(expiry_handler)
    barrier = threading.Barrier(4)
    results: list[str | None] = []
    errors: list[BaseException] = []

    def worker_expiry() -> None:
        try:
            barrier.wait(timeout=3.0)
            tok = get_access_token(store=store, now=now, transport=transport)
            with count_lock:
                results.append(tok)
        except BaseException as exc:
            with count_lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker_expiry) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)
    assert not errors
    assert refresh_count == 1
    assert results == ["refreshed-concurrent-1"] * 4

    # Concurrent 401 retries in fetch_account() also trigger only a single refresh.
    store.save(
        _sample_session(
            access_token="stale-401-token-0",
            refresh_token="refresh-401-token-0",
            expires_at=time.time() + 3600,
        )
    )
    refresh_401_count = 0
    seen_401_barrier = threading.Barrier(4)

    def account_401_handler(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_401_count
        if request.url.path == "/api/seeddive/v1/account":
            if request.headers.get("authorization") == "Bearer stale-401-token-0":
                seen_401_barrier.wait(timeout=3.0)
                return httpx.Response(401, json={"detail": "expired"})
            assert request.headers.get("authorization") == "Bearer refreshed-401-1"
            return httpx.Response(200, json=_sample_account())
        if request.url.path == "/api/auth/refresh":
            time.sleep(0.05)
            with count_lock:
                refresh_401_count += 1
                n = refresh_401_count
            return httpx.Response(
                200,
                json={
                    "access_token": f"refreshed-401-{n}",
                    "refresh_token": f"refreshed-401-rt-{n}",
                    "token_type": "bearer",
                    "expires_in": 3600,
                },
            )
        return httpx.Response(404)

    transport_401 = httpx.MockTransport(account_401_handler)
    acct_results: list[dict] = []
    acct_errors: list[BaseException] = []

    def worker_401() -> None:
        try:
            acct = fetch_account(store=store, transport=transport_401)
            with count_lock:
                acct_results.append(acct)
        except BaseException as exc:
            with count_lock:
                acct_errors.append(exc)

    threads_401 = [threading.Thread(target=worker_401) for _ in range(4)]
    for t in threads_401:
        t.start()
    for t in threads_401:
        t.join(timeout=5.0)
    assert not acct_errors
    assert refresh_401_count == 1
    assert len(acct_results) == 4


def test_loopback_idle_hanging_client_does_not_block_callback_or_teardown(monkeypatch, tmp_path):
    monkeypatch.delenv("STARDIVE_RAIXIS_WEB_BASE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_WEB_BASE", raising=False)
    store = FileCredentialStore(tmp_path / "raixis_session.json")
    idle_sockets: list[socket.socket] = []
    resp_headers: dict[str, str] = {}
    client: threading.Thread | None = None

    def opener(url: str) -> bool:
        nonlocal client
        qs = parse_qs(urlsplit(url).query)
        port = int(qs["port"][0])
        state = qs["state"][0]

        # Open an idle TCP client that never sends bytes.
        idle = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        idle_sockets.append(idle)

        def drive() -> None:
            opener_http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener_http.open(
                f"http://127.0.0.1:{port}/callback?code=unblocked-code&state={state}", timeout=5
            ) as r:
                resp_headers["status"] = str(r.status)
                resp_headers["referrer_policy"] = r.headers.get("Referrer-Policy", "")
                resp_headers["csp"] = r.headers.get("Content-Security-Policy", "")
                resp_headers["cache_control"] = r.headers.get("Cache-Control", "")

        reader = threading.Thread(target=drive, daemon=True)
        reader.start()
        client = reader
        return True

    monkeypatch.setattr(raixis_auth, "exchange_code", lambda code, verifier, **kw: _sample_session())
    monkeypatch.setattr(raixis_auth, "fetch_account", lambda **kw: _sample_account())

    t0 = time.monotonic()
    try:
        account = login_via_browser(store=store, browser_opener=opener, timeout_s=5.0)
    finally:
        try:
            for sock in idle_sockets:
                sock.close()
        finally:
            # The server can finish before the client records the response headers.
            # Time the original teardown, then wait for the reader separately.
            elapsed = time.monotonic() - t0
            if client is not None:
                client.join(timeout=5.0)
    assert account["email"] == "user@example.com"
    assert elapsed < 2.5
    assert client is not None and not client.is_alive()
    assert resp_headers == {
        "status": "200",
        "referrer_policy": "no-referrer",
        "csp": "default-src 'none'",
        "cache_control": "no-store",
    }


def test_keychain_rejects_oversized_payload_leading_dash_and_caps_load_stdout(monkeypatch):
    invoked = False

    def fail_if_invoked(*args, **kwargs):
        nonlocal invoked
        invoked = True
        return subprocess.CompletedProcess(args[0], 0, "", "")

    monkeypatch.setattr(subprocess, "run", fail_if_invoked)

    for bad_svc, bad_acc in (
        ("-leading-dash", KEYCHAIN_ACCOUNT),
        (KEYCHAIN_SERVICE, "-leading-dash"),
        (KEYCHAIN_SERVICE + "\n", KEYCHAIN_ACCOUNT),
        ("a" * 256, KEYCHAIN_ACCOUNT),
    ):
        with pytest.raises(RaixisAuthError, match="identifier"):
            MacOSKeychainStore(service=bad_svc, account=bad_acc).save(_sample_session())

    oversized_session = _sample_session(access_token="x" * 3500)
    with pytest.raises(RaixisAuthError, match="limit"):
        MacOSKeychainStore().save(oversized_session)
    assert not invoked

    # Oversized stdout on load() returns None cleanly.
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "a" * (70 * 1024), ""),
    )
    assert MacOSKeychainStore().load() is None


def test_network_error_message_scrubs_secret_spanning_300_char_boundary():
    secret = "spanning-secret-token-boundary-987654321"
    # "ConnectError: " (14) + 270 + " " (1) = 285 -> secret spans chars 285..325 across the 300-char limit.
    exc = httpx.ConnectError(f"{'x' * 270} {secret} trailing-detail")
    msg = raixis_auth._network_error_message(exc, action="token exchange", secrets_to_scrub=(secret,))
    assert "spanning" not in msg
    assert "987654321" not in msg
    assert "[redacted]" in msg


def test_duplicate_valid_callback_and_bad_state_error_do_not_corrupt_or_abort_login(monkeypatch, tmp_path):
    store = FileCredentialStore(tmp_path / "raixis_session.json")
    allow_shutdown = threading.Event()
    orig_shutdown = raixis_auth._LoopbackCallbackServer.shutdown

    def delayed_shutdown(self):
        allow_shutdown.wait(timeout=3.0)
        return orig_shutdown(self)

    monkeypatch.setattr(raixis_auth._LoopbackCallbackServer, "shutdown", delayed_shutdown)
    exchanged_codes: list[str] = []
    seen_responses: dict[str, tuple[int, str]] = {}
    fallback_urls: list[str] = []

    def opener(url: str) -> bool:
        qs = parse_qs(urlsplit(url).query)
        port = int(qs["port"][0])
        state = qs["state"][0]

        def drive() -> None:
            try:
                # Bad-state error=access_denied must return 400 and NOT abort login.
                seen_responses["bad_err"] = _http_get_direct(
                    f"http://127.0.0.1:{port}/callback?error=access_denied&state=wrong-state-abc"
                )
                # First valid callback wins.
                seen_responses["first"] = _http_get_direct(
                    f"http://127.0.0.1:{port}/callback?code=winner-code-1&state={state}"
                )
                # Duplicate valid callback gets already-completed HTML and cannot overwrite code.
                seen_responses["second"] = _http_get_direct(
                    f"http://127.0.0.1:{port}/callback?code=duplicate-code-2&state={state}"
                )
            finally:
                allow_shutdown.set()

        threading.Thread(target=drive, daemon=True).start()
        return False

    def fake_exchange(code: str, verifier: str, **kw):
        exchanged_codes.append(code)
        return _sample_session()

    monkeypatch.setattr(raixis_auth, "exchange_code", fake_exchange)
    monkeypatch.setattr(raixis_auth, "fetch_account", lambda **kw: _sample_account())

    account = login_via_browser(
        store=store,
        browser_opener=opener,
        on_browser_open_failed=fallback_urls.append,
        timeout_s=5.0,
    )
    assert account["email"] == "user@example.com"
    assert len(fallback_urls) == 1 and "/authorize/desktop?" in fallback_urls[0]
    assert seen_responses["bad_err"][0] == 400
    assert seen_responses["first"][0] == 200 and "Signed in to StarDive" in seen_responses["first"][1]
    assert seen_responses["second"][0] == 200 and "already completed" in seen_responses["second"][1]
    assert exchanged_codes == ["winner-code-1"]


def test_minor_polish_fifo_guard_metadata_normalization_and_cli_hints(tmp_path, monkeypatch, capsys):
    # Metadata normalization: int user_id accepted, blank strings become None.
    sess = RaixisSession.from_dict(
        {
            "access_token": "acc-1",
            "refresh_token": "ref-1",
            "expires_at": 1000,
            "user_id": 42,
            "email": "   ",
            "display_name": "  Alice  ",
            "tier": "",
        }
    )
    assert sess is not None
    assert sess.user_id == "42"
    assert sess.email is None
    assert sess.display_name == "Alice"
    assert sess.tier is None

    # FREEFALL_DATA_DIR whitespace is stripped.
    monkeypatch.setenv("FREEFALL_DATA_DIR", f"  {tmp_path / 'custom_data'}  ")
    assert FileCredentialStore().path == (tmp_path / "custom_data" / "raixis_session.json")

    # FIFO never hangs FileCredentialStore.load() on POSIX.
    if sys.platform != "win32":
        fifo = tmp_path / "session.fifo"
        os.mkfifo(fifo)
        assert FileCredentialStore(fifo).load() is None

    # cmd_login prints fallback URL to stderr when webbrowser.open() returns False.
    def fake_login_open_failed(**kw):
        if kw.get("on_browser_open_failed"):
            kw["on_browser_open_failed"]("https://www.raixis.com/authorize/desktop?port=4000&state=s&challenge=c")
        return _sample_account()

    monkeypatch.setattr(raixis_auth, "login_via_browser", fake_login_open_failed)
    assert cli.main(["login", "--json"]) == 0
    out_and_err = capsys.readouterr()
    assert json.loads(out_and_err.out)["ok"] is True
    assert "Could not open browser automatically" in out_and_err.err
    assert "https://www.raixis.com/authorize/desktop" in out_and_err.err

    # cmd_logout prints hint to stderr in human mode when RAIXIS_ACCESS_TOKEN is set.
    monkeypatch.setenv("RAIXIS_ACCESS_TOKEN", "still-exported-token")
    monkeypatch.setattr(
        raixis_auth,
        "logout",
        lambda **kw: {"logged_out": True, "had_session": True, "remote_revoked": True},
    )
    assert cli.main(["logout"]) == 0
    lo_io = capsys.readouterr()
    assert "Signed out" in lo_io.out
    assert "RAIXIS_ACCESS_TOKEN" in lo_io.err


# ==============================================================================
# Task 6: First-class `raixis` provider, STT, Live, and CLI profile tests
# ==============================================================================


def _sse_response(events: list[dict]) -> httpx.Response:
    body = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
    return httpx.Response(200, content=body.encode("utf-8"), headers={"content-type": "text/event-stream"})


def _install_mock_http(monkeypatch, handler):
    from freefall.providers import _http

    seen: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(wrapped))
    monkeypatch.setattr(_http, "client", lambda base_url="": client)
    return seen, client


@pytest.mark.parametrize(
    "code, upstream, trace, retry",
    [
        ("upstream_model_error", 401, "a13f" * 8, False),
        ("upstream_model_error", 401, "not-a-trace", False),
        ("upstream_model_error", 503, "a13f" * 8, True),
        ("other", 401, "a13f" * 8, True),
        ("upstream_model_error", 4010, "a13f" * 8, True),
    ],
)
def test_raixis_gateway_auth_failure_is_not_an_expired_user_login(monkeypatch, code, upstream, trace, retry):
    import asyncio

    from freefall.config import RAIXIS_SEED, Config
    from freefall.providers import get_provider
    from freefall.providers.base import ProviderError, blip_delay, next_step

    monkeypatch.setenv("RAIXIS_ACCESS_TOKEN", "test-only")
    seen, client = _install_mock_http(
        monkeypatch,
        lambda _: httpx.Response(
            502,
            headers={"x-trace-id": trace},
            json={
                "error": {
                    "code": code,
                    "message": f"模型服务暂不可用（HTTP {upstream}），请稍后重试 private-detail upstream_model_error",
                }
            },
        ),
    )

    async def run():
        try:
            provider = get_provider(RAIXIS_SEED, Config())
            with pytest.raises(ProviderError) as caught:
                _ = [chunk async for chunk in provider.responses([{"role": "user", "content": "test"}], 32)]
            error = caught.value
            assert error.status == 502 and error.vendor == "raixis"
            assert "private-detail" not in str(error) and len(seen) == 1
            assert (blip_delay(error) is not None) == retry
            assert (trace in str(error)) == (not retry and trace == "a13f" * 8)
            if not retry:
                assert "upstream HTTP 401" in str(error) and next_step(error) is None
        finally:
            await client.aclose()

    asyncio.run(run())


def test_raixis_config_spec_and_base_url(monkeypatch):
    from freefall.config import ARK_SEED, DEFAULT_BASE_URLS, RAIXIS_SEED, Config, is_ark_live_spec

    monkeypatch.delenv("FREEFALL_RAIXIS_BASE_URL", raising=False)
    monkeypatch.delenv("STARDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_API_BASE", raising=False)

    assert ARK_SEED == "ark:coze-2-2-turbo-261215"
    assert RAIXIS_SEED == "raixis:doubao-seed-2-2-turbo"
    assert is_ark_live_spec(ARK_SEED) is True
    assert is_ark_live_spec("ark:coze-2-3-turbo-261230") is True
    assert is_ark_live_spec("raixis:coze-2-2-turbo-261215") is True
    assert is_ark_live_spec("raixis:doubao-seed-2-2-turbo") is True
    assert is_ark_live_spec("raixis:doubao-seed-2.0") is True
    assert is_ark_live_spec("raixis:ep-20261220123456-abcde") is True
    assert is_ark_live_spec("raixis:") is False
    assert is_ark_live_spec("raixis:doubao-pro-32k") is False

    assert DEFAULT_BASE_URLS["raixis"] == "https://api.raixis.com/api/seeddive/v1"
    assert Config().base_url("raixis") == "https://api.raixis.com/api/seeddive/v1"

    custom = Config(base_urls={**DEFAULT_BASE_URLS, "raixis": "https://custom.raixis.com/api/seeddive/v1/"})
    assert custom.base_url("raixis") == "https://custom.raixis.com/api/seeddive/v1"

    monkeypatch.setenv("SEEDDIVE_RAIXIS_API_BASE", "http://127.0.0.1:8000/")
    assert Config().base_url("raixis") == "http://127.0.0.1:8000/api/seeddive/v1"

    monkeypatch.setenv("STARDIVE_RAIXIS_API_BASE", "http://127.0.0.1:9000/")
    assert Config().base_url("raixis") == "http://127.0.0.1:9000/api/seeddive/v1"
    monkeypatch.delenv("STARDIVE_RAIXIS_API_BASE", raising=False)

    monkeypatch.setenv("SEEDDIVE_RAIXIS_API_BASE", "https://api.raixis.com?foo=bar")
    with pytest.raises(ValueError):
        Config().base_url("raixis")

    monkeypatch.setenv("SEEDDIVE_RAIXIS_API_BASE", "http://evil.example.com")
    with pytest.raises(ValueError):
        Config().base_url("raixis")

    monkeypatch.setenv("FREEFALL_RAIXIS_BASE_URL", "https://override.raixis.com/api/seeddive/v1/")
    assert Config().base_url("raixis") == "https://override.raixis.com/api/seeddive/v1"


def test_raixis_provider_registry_and_key_missing(monkeypatch):
    from freefall.commands import NORM1000
    from freefall.config import Config, ConfigError
    from freefall.providers import get_provider
    from freefall.providers.ark import ArkProvider
    from freefall.providers.raixis import RaixisProvider

    monkeypatch.delenv("FREEFALL_RAIXIS_BASE_URL", raising=False)
    monkeypatch.delenv("STARDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_API_BASE", raising=False)

    provider = get_provider("raixis:doubao-seed-2-2-turbo", Config())
    assert isinstance(provider, RaixisProvider)
    assert isinstance(provider, ArkProvider)
    assert provider.name == "raixis:doubao-seed-2-2-turbo"
    assert provider.base_url == "https://api.raixis.com/api/seeddive/v1"
    assert provider.supports_images is True
    assert provider.supports_audio_in is False
    assert provider.coordinate_space == NORM1000

    with pytest.raises(ConfigError):
        get_provider("raixis:", Config())

    # key_missing must use local-only is_logged_in(), never calling network get_access_token().
    def fail_if_called(*args, **kwargs):
        raise AssertionError("key_missing must not call get_access_token")

    monkeypatch.setattr(raixis_auth, "get_access_token", fail_if_called)
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: False)
    assert provider.key_missing is True
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)
    assert provider.key_missing is False


def test_raixis_stt_factory_and_transcribe(monkeypatch):
    import asyncio

    from freefall.audio.stt import ArkTranscription, MissingSTTKey, make_stt, missing_key
    from freefall.config import Config
    from freefall.providers.raixis import RaixisProvider

    monkeypatch.delenv("FREEFALL_RAIXIS_BASE_URL", raising=False)
    monkeypatch.delenv("STARDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)

    stt = make_stt("raixis:doubao-seed-2-2-turbo", Config())
    assert isinstance(stt, ArkTranscription)
    assert isinstance(stt.provider, RaixisProvider)
    assert stt.name == "raixis:doubao-seed-2-2-turbo"

    with pytest.raises(ValueError):
        make_stt("raixis:", Config())

    # Logged out -> missing_key True and MissingSTTKey with vendor_label "Raixis", no HTTP call.
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: False)
    seen, client = _install_mock_http(monkeypatch, lambda r: _sse_response([]))
    assert missing_key(stt) is True
    with pytest.raises(MissingSTTKey) as exc_info:
        asyncio.run(stt.transcribe(bytes(960), 24000))
    assert exc_info.value.vendor_label == "Raixis"
    assert seen == []

    # Logged in -> transcribes via RaixisProvider.responses.
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)
    monkeypatch.setattr(raixis_auth, "get_access_token", lambda: "raixis-stt-tok-1")
    text = "打开浏览器"
    seen2, client2 = _install_mock_http(
        monkeypatch,
        lambda r: _sse_response(
            [
                {"type": "response.output_text.delta", "delta": text},
                {"type": "response.output_text.done", "text": text},
                {"type": "response.completed", "response": {"status": "completed"}},
            ]
        ),
    )

    async def run():
        try:
            assert missing_key(stt) is False
            result = await stt.transcribe(bytes(960), 24000)
            assert result == text
            assert len(seen2) == 1
            assert str(seen2[0].url) == "https://api.raixis.com/api/seeddive/v1/responses"
            assert seen2[0].headers["authorization"] == "Bearer raixis-stt-tok-1"
        finally:
            await client.aclose()
            await client2.aclose()

    asyncio.run(run())


def test_raixis_provider_unauthenticated_raises_without_http(monkeypatch):
    import asyncio

    from freefall.config import Config
    from freefall.providers import get_provider
    from freefall.providers.base import ProviderError

    monkeypatch.delenv("FREEFALL_RAIXIS_BASE_URL", raising=False)
    monkeypatch.delenv("STARDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)
    seen, client = _install_mock_http(monkeypatch, lambda r: _sse_response([]))
    provider = get_provider("raixis:doubao-seed-2-2-turbo", Config())

    async def collect():
        return [c async for c in provider.responses([{"role": "user", "content": "hi"}], 64)]

    async def run():
        try:
            # get_access_token returns None -> Chinese sign-in guidance with stardive login, no HTTP call.
            monkeypatch.setattr(raixis_auth, "get_access_token", lambda: None)
            with pytest.raises(ProviderError) as exc1:
                await collect()
            assert exc1.value.status == 401
            assert "stardive login" in str(exc1.value)
            assert "登录" in str(exc1.value)
            assert seen == []

            # get_access_token raises RaixisAuthError -> ProviderError(401), never leaks token.
            def fail_auth():
                raise RaixisAuthError("expired super-secret-jwt-token")

            monkeypatch.setattr(raixis_auth, "get_access_token", fail_auth)
            with pytest.raises(ProviderError) as exc2:
                await collect()
            assert exc2.value.status == 401
            assert "stardive login" in str(exc2.value)
            assert "super-secret-jwt-token" not in str(exc2.value)
            assert seen == []
        finally:
            await client.aclose()

    asyncio.run(run())


def test_raixis_provider_streams_headers_turns_payload_and_json_mode(monkeypatch):
    import asyncio

    from freefall.config import Config
    from freefall.decide import get_decider
    from freefall.decide.base import step_done
    from freefall.providers import get_provider
    from freefall.providers.base import Message
    from freefall.types import Frame

    monkeypatch.delenv("FREEFALL_RAIXIS_BASE_URL", raising=False)
    monkeypatch.delenv("STARDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(raixis_auth, "get_access_token", lambda: "raixis-live-token-abc")

    replies = iter(
        [
            [
                {"type": "response.output_text.delta", "delta": "click 10 "},
                {"type": "response.output_text.delta", "delta": "20\n"},
                {"type": "response.output_text.done", "text": "click 10 20\n"},
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "usage": {"input_tokens": 111, "output_tokens": 22},
                        "output": [{"type": "message", "content": [{"type": "output_text", "text": "click 10 20\n"}]}],
                    },
                },
            ],
            [
                {"type": "response.output_text.delta", "delta": '{"ok":true}'},
                {"type": "response.output_text.done", "text": '{"ok":true}'},
                {
                    "type": "response.completed",
                    "response": {"status": "completed", "usage": {"input_tokens": 50, "output_tokens": 10}},
                },
            ],
            [
                {
                    "type": "response.output_text.delta",
                    "delta": '{"answers":[{"name":"step_done","type":"predicate","probability":0.91}]}',
                },
                {
                    "type": "response.output_text.done",
                    "text": '{"answers":[{"name":"step_done","type":"predicate","probability":0.91}]}',
                },
                {"type": "response.completed", "response": {"status": "completed"}},
            ],
        ]
    )
    seen, client = _install_mock_http(monkeypatch, lambda r: _sse_response(next(replies)))
    provider = get_provider("raixis:doubao-seed-2-2-turbo", Config())

    async def run():
        try:
            # Turn 0: regular stream()
            chunks = [
                c
                async for c in provider.stream(
                    [Message("system", "sys"), Message("user", "click")],
                    images=(Frame(b"jpg", 4, 2, 0.0),),
                    max_tokens=128,
                )
            ]
            assert chunks == ["click 10 ", "20\n"]
            assert provider.timing.input_tokens == 111
            assert provider.timing.output_tokens == 22
            assert provider.timing.first_token_at is not None
            assert provider.timing.done_at is not None

            # Turn 1: stream_json()
            json_chunks = [c async for c in provider.stream_json([Message("user", "return json")], max_tokens=256)]
            assert json_chunks == ['{"ok":true}']
            assert provider.timing.input_tokens == 50
            assert provider.timing.output_tokens == 10

            # StructuredDecider integration
            decider = get_decider("structured:raixis:doubao-seed-2-2-turbo", Config())
            ans = await decider.decide([step_done()], text="done?", images=(Frame(b"jpg", 4, 2, 0.0),))
            assert ans[0].probability == 0.91

            assert len(seen) == 3
            req0, req1, req2 = seen
            assert str(req0.url) == "https://api.raixis.com/api/seeddive/v1/responses"
            assert req0.headers["authorization"] == "Bearer raixis-live-token-abc"
            assert req0.headers["x-seeddive-session-id"].startswith("sd-")
            assert req0.headers["x-seeddive-session-id"] == req1.headers["x-seeddive-session-id"]
            assert req0.headers["x-seeddive-turn"] == "0"
            assert req1.headers["x-seeddive-turn"] == "1"
            assert req2.headers["x-seeddive-turn"] == "0"
            assert req0.headers["user-agent"] == raixis_auth.USER_AGENT
            assert req0.headers["x-stardive-version"] == raixis_auth.__version__
            expected_plat = raixis_auth.client_platform()
            if expected_plat is not None:
                assert req0.headers["x-stardive-platform"] == expected_plat

            body0 = json.loads(req0.content)
            assert body0["model"] == "doubao-seed-2-2-turbo"
            assert body0["stream"] is True
            assert body0["store"] is False
            assert body0["max_output_tokens"] == 128
            assert body0["reasoning"] == {"effort": "minimal"}
            assert "text" not in body0

            body1 = json.loads(req1.content)
            assert body1["text"] == {"format": {"type": "json_object"}}
            assert body1["stream"] is True and body1["store"] is False
            assert body1["reasoning"] == {"effort": "minimal"}

            body2 = json.loads(req2.content)
            assert body2["text"] == {"format": {"type": "json_object"}}
        finally:
            await client.aclose()

    asyncio.run(run())


def test_raixis_provider_401_refreshes_once_and_guards_partial_yield(monkeypatch):
    import asyncio

    from freefall.config import Config
    from freefall.providers import get_provider
    from freefall.providers import raixis as raixis_mod
    from freefall.providers.base import ProviderError

    monkeypatch.delenv("FREEFALL_RAIXIS_BASE_URL", raising=False)
    monkeypatch.delenv("STARDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)

    # 1. First 401 -> refresh_saved_session(failed_access_token=...) -> retry once -> succeeds.
    monkeypatch.setattr(raixis_auth, "get_access_token", lambda: "stale-jwt-1")
    refresh_args: list[str | None] = []

    def ok_refresh(*, failed_access_token=None, **kwargs):
        refresh_args.append(failed_access_token)
        return _sample_session(access_token="fresh-jwt-2")

    monkeypatch.setattr(raixis_auth, "refresh_saved_session", ok_refresh)

    def retry_handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") == "Bearer stale-jwt-1":
            return httpx.Response(401, json={"detail": "token expired stale-jwt-1"})
        assert request.headers.get("authorization") == "Bearer fresh-jwt-2"
        return _sse_response(
            [
                {"type": "response.output_text.delta", "delta": "done\n"},
                {"type": "response.output_text.done", "text": "done\n"},
                {"type": "response.completed", "response": {"status": "completed"}},
            ]
        )

    seen, client = _install_mock_http(monkeypatch, retry_handler)
    provider = get_provider("raixis:doubao-seed-2-2-turbo", Config())

    async def run():
        try:
            chunks = [c async for c in provider.responses([{"role": "user", "content": "hi"}], 64)]
            assert chunks == ["done\n"]
            assert refresh_args == ["stale-jwt-1"]
            assert len(seen) == 2
            assert seen[0].headers["x-seeddive-turn"] == seen[1].headers["x-seeddive-turn"] == "0"

            # 2. Refresh fails with RaixisAuthError -> ProviderError(401), no second HTTP call.
            seen.clear()
            monkeypatch.setattr(raixis_auth, "get_access_token", lambda: "bad-jwt-secret")

            def bad_refresh(*, failed_access_token=None, **kwargs):
                raise RaixisAuthError("revoked bad-jwt-secret", status_code=401)

            monkeypatch.setattr(raixis_auth, "refresh_saved_session", bad_refresh)
            seen_401, client_401 = _install_mock_http(
                monkeypatch, lambda r: httpx.Response(401, json={"detail": "unauthorized bad-jwt-secret"})
            )
            try:
                with pytest.raises(ProviderError) as exc_fail:
                    _ = [c async for c in provider.responses([{"role": "user", "content": "hi"}], 64)]
                assert exc_fail.value.status == 401
                assert "stardive login" in str(exc_fail.value)
                assert "bad-jwt-secret" not in str(exc_fail.value)
                assert len(seen_401) == 1

                # 3. Refresh returns None -> ProviderError(401), no retry.
                seen_401.clear()
                monkeypatch.setattr(raixis_auth, "refresh_saved_session", lambda **kw: None)
                with pytest.raises(ProviderError) as exc_none:
                    _ = [c async for c in provider.responses([{"role": "user", "content": "hi"}], 64)]
                assert exc_none.value.status == 401
                assert "stardive login" in str(exc_none.value)
                assert len(seen_401) == 1

                # 4. Retry also returns 401 -> stops after one retry (2 HTTP calls).
                seen_401.clear()
                monkeypatch.setattr(
                    raixis_auth,
                    "refresh_saved_session",
                    lambda **kw: _sample_session(access_token="still-bad-jwt"),
                )
                with pytest.raises(ProviderError) as exc_twice:
                    _ = [c async for c in provider.responses([{"role": "user", "content": "hi"}], 64)]
                assert exc_twice.value.status == 401
                assert "stardive login" in str(exc_twice.value)
                assert len(seen_401) == 2
            finally:
                await client_401.aclose()

            # 5. Mid-stream 401 AFTER a delta was already yielded must NOT retry or refresh.
            mid_refresh_called = False

            def no_refresh(**kw):
                nonlocal mid_refresh_called
                mid_refresh_called = True
                return _sample_session(access_token="never-used")

            monkeypatch.setattr(raixis_auth, "refresh_saved_session", no_refresh)
            sse_calls = 0

            async def partial_then_401(*args, **kwargs):
                nonlocal sse_calls
                sse_calls += 1
                yield {"type": "response.output_text.delta", "delta": "say hello"}
                raise ProviderError("mid-stream 401", status=401)

            monkeypatch.setattr(raixis_mod, "sse_json", partial_then_401)
            got: list[str] = []
            with pytest.raises(ProviderError) as exc_mid:
                async for chunk in provider.responses([{"role": "user", "content": "hi"}], 64):
                    got.append(chunk)
            assert got == ["say hello"]
            assert exc_mid.value.status == 401
            assert sse_calls == 1
            assert mid_refresh_called is False
        finally:
            await client.aclose()

    asyncio.run(run())


def test_raixis_provider_402_error_sanitization_and_integrity(monkeypatch):
    import asyncio

    from freefall.config import Config
    from freefall.providers import get_provider
    from freefall.providers import raixis as raixis_mod
    from freefall.providers.base import ProviderError, blip_delay

    monkeypatch.delenv("FREEFALL_RAIXIS_BASE_URL", raising=False)
    monkeypatch.delenv("STARDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(raixis_auth, "get_access_token", lambda: "raixis-secret-token-xyz")
    monkeypatch.setattr(
        raixis_auth,
        "refresh_saved_session",
        lambda **kw: (_ for _ in ()).throw(AssertionError("must not refresh on non-401")),
    )
    provider = get_provider("raixis:doubao-seed-2-2-turbo", Config())

    async def collect(**kw):
        return [c async for c in provider.responses([{"role": "user", "content": "hi"}], 64, **kw)]

    async def run():
        # 1. HTTP 402 -> credits message with 充值 and RECHARGE_URL, status=402, no token leak.
        seen, client = _install_mock_http(
            monkeypatch,
            lambda r: httpx.Response(402, json={"detail": "no credits raixis-secret-token-xyz"}),
        )
        try:
            with pytest.raises(ProviderError) as exc_402:
                await collect()
            assert exc_402.value.status == 402
            assert "充值" in str(exc_402.value)
            assert RECHARGE_URL in str(exc_402.value)
            assert "raixis.com/recharge" in str(exc_402.value)
            assert "raixis-secret-token-xyz" not in str(exc_402.value)
            assert len(seen) == 1
        finally:
            await client.aclose()

        # 2. HTTP 429 with Retry-After -> sanitized message, preserves retry metadata, no body leak.
        _, client_429 = _install_mock_http(
            monkeypatch,
            lambda r: httpx.Response(
                429,
                headers={"Retry-After": "3"},
                json={"error": {"message": "private prompt raixis-secret-token-xyz"}},
            ),
        )
        try:
            with pytest.raises(ProviderError, match="^Raixis HTTP 429$") as exc_429:
                await collect()
            assert exc_429.value.status == 429
            assert exc_429.value.retry_after == 3.0
            assert blip_delay(exc_429.value) == 3.0
            assert "private prompt" not in str(exc_429.value)
            assert "raixis-secret-token-xyz" not in str(exc_429.value)
        finally:
            await client_429.aclose()

        # 3. httpx.HTTPError -> sanitized transport failure.
        def raise_read_error(request):
            raise httpx.ReadError("private prompt raixis-secret-token-xyz")

        _, client_net = _install_mock_http(monkeypatch, raise_read_error)
        try:
            with pytest.raises(ProviderError, match="^Raixis transport failed$"):
                await collect()
        finally:
            await client_net.aclose()

        # 4. Integrity check: mismatched output_text.done fails without echoing text.
        _, client_bad = _install_mock_http(
            monkeypatch,
            lambda r: _sse_response(
                [
                    {"type": "response.output_text.delta", "delta": "secret command"},
                    {"type": "response.output_text.done", "text": "tampered command"},
                    {"type": "response.completed", "response": {"status": "completed"}},
                ]
            ),
        )
        try:
            with pytest.raises(ProviderError, match="^Raixis did not return a complete response$"):
                await collect(transcript=True)
            assert provider.timing.done_at is None
        finally:
            await client_bad.aclose()

        # 5. Early stream close closes underlying sse_json generator immediately.
        closed = asyncio.Event()

        async def hanging_sse(*args, **kwargs):
            try:
                yield {"type": "response.output_text.delta", "delta": "say hi"}
                await asyncio.Future()
            finally:
                closed.set()

        monkeypatch.setattr(raixis_mod, "sse_json", hanging_sse)
        stream = provider.responses([{"role": "user", "content": "hi"}], 64)
        assert await asyncio.wait_for(anext(stream), 2) == "say hi"
        await stream.aclose()
        assert closed.is_set()

    asyncio.run(run())


def test_ark_conversation_supports_raixis_provider(monkeypatch):
    from types import SimpleNamespace

    from freefall.config import RAIXIS_SEED, Config
    from freefall.live.ark import ArkConversation
    from freefall.providers.base import ProviderError
    from freefall.providers.raixis import RaixisProvider

    monkeypatch.delenv("FREEFALL_RAIXIS_BASE_URL", raising=False)
    monkeypatch.delenv("STARDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_API_BASE", raising=False)

    def make_session(provider: str):
        return SimpleNamespace(cfg=Config(provider=provider, live_provider=provider), transcription=None)

    # Logged out -> clear Raixis sign-in error.
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: False)
    with pytest.raises(ProviderError) as exc_info:
        ArkConversation(make_session(RAIXIS_SEED), RAIXIS_SEED)
    assert "stardive login" in str(exc_info.value)
    assert "ARK_API_KEY" not in str(exc_info.value)

    # Logged in -> constructs RaixisProvider.
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)
    conv = ArkConversation(make_session(RAIXIS_SEED), RAIXIS_SEED)
    assert isinstance(conv.backend, RaixisProvider)
    assert conv.backend.name == RAIXIS_SEED

    # Non-seed model rejected.
    with pytest.raises(ValueError, match="matching Doubao Seed model"):
        ArkConversation(make_session("raixis:doubao-pro-32k"), "raixis:doubao-pro-32k")


def test_cli_desktop_profile_and_key_checks_for_raixis(monkeypatch):
    from freefall.config import RAIXIS_SEED, Config

    # 1. _desktop_profile in CLI mode and desktop app mode (preserves custom ark key_env).
    for app_mode in ("0", "1"):
        monkeypatch.setenv("FREEFALL_EXIT_WITH_APP", app_mode)
        cfg = Config(provider=RAIXIS_SEED)
        cfg.set_key_env("ark", "CUSTOM_ARK_KEY")
        cli._desktop_profile(cfg, {"stt": None}, RAIXIS_SEED if app_mode == "1" else None)
        assert cfg.decider == f"structured:{RAIXIS_SEED}"
        assert cfg.grounder == RAIXIS_SEED
        assert cfg.live_provider == RAIXIS_SEED
        assert cfg.stt == RAIXIS_SEED
        assert cfg.live_silence_ms == 700
        assert cfg.risk_timeout_s == 8.0
        assert cfg.key_envs["ark"][0] == "CUSTOM_ARK_KEY"

    # Local voice is preserved even in app mode.
    monkeypatch.setenv("FREEFALL_EXIT_WITH_APP", "1")
    local_cfg = Config(provider=RAIXIS_SEED, stt="sensevoice:small", named=frozenset({"stt"}))
    cli._desktop_profile(local_cfg, {"stt": None}, RAIXIS_SEED)
    assert local_cfg.stt == "sensevoice:small"

    # 2. _key_vendor returns None for raixis and structured:raixis.
    assert cli._key_vendor(RAIXIS_SEED) is None
    assert cli._key_vendor(f"structured:{RAIXIS_SEED}") is None

    # 3. _vendor_has_key reflects raixis_auth.is_logged_in().
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: False)
    assert cli._vendor_has_key(Config(), RAIXIS_SEED) is False
    assert cli._vendor_has_key(Config(), f"structured:{RAIXIS_SEED}") is False

    # Doctor and serve_notes produce clear Raixis guidance when logged out (never "a None key").
    out_cfg = Config(provider=RAIXIS_SEED, decider=f"structured:{RAIXIS_SEED}", stt=RAIXIS_SEED)
    notes_out = "\n".join(cli.serve_notes(out_cfg))
    assert "a None key" not in notes_out
    assert "stardive login" in notes_out
    assert out_cfg.decider == "local"
    assert out_cfg.stt == "off"

    report_out = "\n".join(cli.selected_key_report(Config(provider=RAIXIS_SEED), None, None))
    assert "FAIL" in report_out and "stardive login" in report_out

    fixes_out = "\n".join(cli.doctor_fixes([], {"openai"}, set(), Config(provider=RAIXIS_SEED, decider="local")))
    assert "stardive login" in fixes_out

    dnotes_out = "\n".join(cli.doctor_notes(Config(decider=f"structured:{RAIXIS_SEED}")))
    assert "stardive login" in dnotes_out and "OPENAI_API_KEY" not in dnotes_out

    vline_out, vfix_out = cli.voice_check(Config(stt=RAIXIS_SEED))
    assert "not signed in" in vline_out and vfix_out is not None and "stardive login" in vfix_out

    # 4. Logged in -> _vendor_has_key True, serve_notes & doctor report clean.
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)
    assert cli._vendor_has_key(Config(), RAIXIS_SEED) is True
    assert cli._vendor_has_key(Config(), f"structured:{RAIXIS_SEED}") is True

    in_cfg = Config(provider=RAIXIS_SEED, decider=f"structured:{RAIXIS_SEED}", stt=RAIXIS_SEED)
    notes_in = "\n".join(cli.serve_notes(in_cfg))
    assert in_cfg.decider == f"structured:{RAIXIS_SEED}"
    assert in_cfg.stt == RAIXIS_SEED
    assert "needs" not in notes_in

    report_in = "\n".join(cli.selected_key_report(Config(provider=RAIXIS_SEED), None, None))
    assert "FAIL" not in report_in and "Raixis" in report_in
    assert cli.doctor_fixes([], set(), {"raixis"}, Config(provider=RAIXIS_SEED, decider="local")) == []
    assert cli.doctor_notes(Config(decider=f"structured:{RAIXIS_SEED}")) == []
    vline_in, vfix_in = cli.voice_check(Config(stt=RAIXIS_SEED))
    assert "not signed in" not in vline_in and vfix_in is None


def test_raixis_provider_and_cli_edge_cases(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from freefall.audio.stt import ArkTranscription
    from freefall.config import RAIXIS_SEED, Config
    from freefall.providers import get_provider
    from freefall.providers import raixis as raixis_mod
    from freefall.providers.base import ProviderError

    monkeypatch.delenv("FREEFALL_RAIXIS_BASE_URL", raising=False)
    monkeypatch.delenv("STARDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(raixis_auth, "get_access_token", lambda: "raixis-edge-tok")

    # Malformed IPv6 URL in SEEDDIVE_RAIXIS_API_BASE rejected cleanly.
    monkeypatch.setenv("SEEDDIVE_RAIXIS_API_BASE", "http://[::1")
    with pytest.raises(ValueError, match="not a valid URL"):
        Config().base_url("raixis")
    monkeypatch.delenv("SEEDDIVE_RAIXIS_API_BASE", raising=False)

    # Unsupported vendor passed to ArkTranscription.
    with pytest.raises(ValueError, match="unsupported"):
        ArkTranscription("doubao-seed-2-2-turbo", Config(), vendor="openai")

    provider = get_provider(RAIXIS_SEED, Config())

    async def collect(**kw):
        return [c async for c in provider.responses([{"role": "user", "content": "hi"}], 64, **kw)]

    # Parameterized malformed/aborted SSE sequences in RaixisProvider.
    malformed_cases = [
        # Bad _TextPart coordinates (negative output_index)
        [{"type": "response.output_text.delta", "output_index": -1, "delta": "hi"}],
        # Non-string delta
        [{"type": "response.output_text.delta", "delta": 123}],
        # Bad completed response shape / status
        [
            {"type": "response.output_text.delta", "delta": "hi"},
            {"type": "response.completed", "response": {"status": "incomplete"}},
        ],
        # Non-dict usage
        [
            {"type": "response.output_text.delta", "delta": "hi"},
            {"type": "response.completed", "response": {"status": "completed", "usage": "bad"}},
        ],
        # Negative token count in usage
        [
            {"type": "response.output_text.delta", "delta": "hi"},
            {"type": "response.completed", "response": {"status": "completed", "usage": {"input_tokens": -1}}},
        ],
        # Completed without any prior delta (first_token_at is None)
        [{"type": "response.completed", "response": {"status": "completed"}}],
        # Terminal refusal / error event
        [
            {"type": "response.output_text.delta", "delta": "hi"},
            {"type": "response.failed"},
        ],
    ]

    async def run():
        for events in malformed_cases:
            _, c = _install_mock_http(monkeypatch, lambda r, ev=events: _sse_response(ev))
            try:
                with pytest.raises(ProviderError, match="^Raixis did not return a complete response$"):
                    await collect()
            finally:
                await c.aclose()

        # Explicit silence in completed Raixis transcription (upstream d324ed4) succeeds with "",
        # while a planner/decision call (transcript=False) still rejects an empty completion.
        silence_events = [
            {"type": "response.output_text.done", "text": ""},
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "output": [{"type": "message", "content": [{"type": "output_text", "text": ""}]}],
                },
            },
        ]
        _, c_silence = _install_mock_http(monkeypatch, lambda r: _sse_response(silence_events))
        try:
            assert await collect(transcript=True) == [""]
            with pytest.raises(ProviderError, match="^Raixis did not return a complete response$"):
                await collect(transcript=False)
        finally:
            await c_silence.aclose()

        # Non-HTTP ProviderError (status=None) -> "Raixis request failed"
        async def no_status_err(*args, **kwargs):
            raise ProviderError("upstream gateway echoed secret")
            yield  # pragma: no cover

        monkeypatch.setattr(raixis_mod, "sse_json", no_status_err)
        with pytest.raises(ProviderError, match="^Raixis request failed$"):
            await collect()

        # UnicodeEncodeError (lone surrogate delta) -> "Raixis returned invalid text"
        async def surrogate_sse(*args, **kwargs):
            yield {"type": "response.output_text.delta", "delta": "\ud800"}

        monkeypatch.setattr(raixis_mod, "sse_json", surrogate_sse)
        with pytest.raises(ProviderError, match="^Raixis returned invalid text$"):
            await collect()

        # _voice_start refuses unauthenticated raixis STT before recording.
        monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: False)
        args = SimpleNamespace(voice_file=None)
        with pytest.raises(SystemExit) as sys_exc:
            await cli._voice_start(args, Config(stt=RAIXIS_SEED), None, None, lambda *a: None)
        assert "stardive login" in str(sys_exc.value)

    asyncio.run(run())

    # doctor_fixes gives targeted Raixis login fix even when no other keys/servers exist.
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: False)
    fixes = cli.doctor_fixes([], set(), set(), Config(provider=RAIXIS_SEED, decider="local"))
    assert len(fixes) == 1 and "stardive login" in fixes[0]


def test_session_live_start_routes_raixis_to_ark_conversation_and_discloses_local_voice(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from freefall.config import RAIXIS_SEED, Config
    from freefall.live.ark import ArkConversation
    from freefall.providers.raixis import RaixisProvider
    from freefall.server.session import LiveStartError, Session

    monkeypatch.delenv("FREEFALL_RAIXIS_BASE_URL", raising=False)
    monkeypatch.delenv("STARDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)

    def make_session(stt: str = RAIXIS_SEED):
        emitted: list[tuple[str, dict]] = []

        async def send(raw: str):
            ev = json.loads(raw)
            emitted.append((ev["type"], ev["data"]))

        cfg = Config(provider=RAIXIS_SEED, live_provider=RAIXIS_SEED, stt=stt, decider="fake", max_turns=1)
        s = Session(cfg, ws=SimpleNamespace(send=send))
        return s, emitted

    async def run():
        # 1. Logged in -> live_start routes raixis:* to ArkConversation(RaixisProvider).
        monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)
        s, emitted = make_session()
        try:
            await s.live_start(RAIXIS_SEED)
            assert isinstance(s.live, ArkConversation)
            assert isinstance(s.live.backend, RaixisProvider)
            assert s.live.backend.name == RAIXIS_SEED
            live_states = [d for kind, d in emitted if kind == "live.state"]
            assert live_states[-1]["on"] is True
            assert live_states[-1]["provider"] == RAIXIS_SEED
            assert live_states[-1]["audio_rate"] == 24_000
            assert live_states[-1].get("fps") is None
        finally:
            await s.close()

        # 2. Logged out -> live_start fails cleanly with Raixis sign-in guidance.
        monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: False)
        s_out, emitted_out = make_session()
        try:
            with pytest.raises(LiveStartError, match="stardive login"):
                await s_out.live_start(RAIXIS_SEED)
            assert s_out.live is None
            live_states = [d for kind, d in emitted_out if kind == "live.state"]
            assert live_states[-1]["on"] is False
            assert "stardive login" in live_states[-1]["error"]
            assert "ARK_API_KEY" not in live_states[-1]["error"]
        finally:
            await s_out.close()

        # 3. Local voice refusal names Raixis (never hardcodes Volcengine Ark).
        monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)
        for local_stt in ("whisper-local", "sensevoice:small"):
            s_local, emitted_local = make_session(stt=local_stt)
            try:
                with pytest.raises(LiveStartError, match="voice stays on this Mac"):
                    await s_local.live_start(RAIXIS_SEED)
                assert s_local.live is None
                err = [d for kind, d in emitted_local if kind == "live.state"][-1]["error"]
                assert "voice clip" in err and "Raixis" in err and "pause" in err
                assert "Volcengine Ark" not in err
            finally:
                await s_local.close()

    asyncio.run(run())


def test_session_require_key_checks_raixis_login_and_blocks_before_task_creation(monkeypatch):
    import asyncio
    from test_firstrun import _session

    from freefall.config import RAIXIS_SEED, Config
    from freefall.server.dispatch import MissingKey

    monkeypatch.delenv("FREEFALL_APP_KEYS", raising=False)
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)

    async def run():
        async with _session(Config(provider=RAIXIS_SEED, decider="local"), "drive") as (ws, s):
            # Logged out -> require_key raises MissingKey with Raixis login message, before task starts.
            monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: False)
            for spec in (RAIXIS_SEED, f"structured:{RAIXIS_SEED}"):
                with pytest.raises(MissingKey) as exc_info:
                    s.require_key(spec)
                assert exc_info.value.vendor == "raixis"
                assert "Raixis" in str(exc_info.value)
                assert "stardive login" in str(exc_info.value)
                assert "No key" not in str(exc_info.value)

            with pytest.raises(MissingKey) as task_exc:
                await s.call("run_task", text="summarize the active window")
            assert "stardive login" in str(task_exc.value)
            assert s.job is None
            assert s.tasks.list() == []

            # Over the WebSocket wire, Hub catches MissingKey and emits error(code="missing_key").
            await ws.send(json.dumps({"type": "input.text.append", "data": {"text": "summarize the active window"}}))
            ev = None
            async with asyncio.timeout(3.0):
                while True:
                    msg = json.loads(await ws.recv())
                    if msg["type"] == "error":
                        ev = msg
                        break
            assert ev is not None
            assert ev["data"]["code"] == "missing_key"
            assert "Raixis" in ev["data"]["message"]
            assert "stardive login" in ev["data"]["message"]
            assert s.job is None and s.tasks.list() == []

            # App-launched mode mentions Settings > Models as well as stardive login.
            monkeypatch.setenv("FREEFALL_APP_KEYS", "")
            with pytest.raises(MissingKey) as app_exc:
                s.require_key(RAIXIS_SEED)
            assert "Settings > Models" in str(app_exc.value)
            assert "stardive login" in str(app_exc.value)

            # Logged in -> require_key succeeds without raising.
            monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)
            s.require_key(RAIXIS_SEED)
            s.require_key(f"structured:{RAIXIS_SEED}")

    asyncio.run(run())


def test_cli_app_provider_raixis_report_fixes_selection_and_serve_notes(official_build, monkeypatch):
    from freefall.config import RAIXIS_SEED, Config

    monkeypatch.setenv("OPENAI_API_KEY", "synthetic")
    cfg = Config(provider=RAIXIS_SEED, decider="local")

    # 1. app_selection checks macOS Keychain for RAIXIS_SESSION when app defaults say "Raixis".
    seen_cmds: list[list[str]] = []

    def fake_run(argv):
        seen_cmds.append(list(argv))
        if argv[:2] == ["/usr/bin/defaults", "read"]:
            return subprocess.CompletedProcess(argv, 0, "Raixis\n", "")
        if argv[:2] == ["/usr/bin/security", "find-generic-password"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(f"unexpected argv: {argv}")

    assert cli.app_selection(run=fake_run) == ("Raixis", True)
    assert any(cmd[-2:] == ["-a", KEYCHAIN_ACCOUNT] for cmd in seen_cmds)

    # 2. selected_key_report & doctor_fixes with app_provider="Raixis" (logged out vs logged in).
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: False)
    rep_none_out = "\n".join(cli.selected_key_report(cfg, "Raixis", None))
    assert "FAIL" in rep_none_out and "stardive login" in rep_none_out
    assert "needs no key" not in rep_none_out

    rep_false = "\n".join(cli.selected_key_report(cfg, "Raixis", False))
    assert "FAIL" in rep_false and "stardive login" in rep_false

    fixes_none_out = cli.doctor_fixes([], {"openai"}, set(), cfg, app=("Raixis", None))
    assert len(fixes_none_out) == 2
    assert any("stardive login" in f for f in fixes_none_out)
    assert any("StarDive.app needs a Raixis login" in f for f in fixes_none_out)

    fixes_false = cli.doctor_fixes([], {"openai"}, set(), cfg, app=("Raixis", False))
    assert len(fixes_false) == 2 and all("stardive login" in f for f in fixes_false)

    # Non-Raixis CLI config also triggers a clear migration fix.
    non_raixis_fixes = cli.doctor_fixes([], {"openai"}, set(), Config(provider="openai:gpt-4o", decider="local"))
    assert len(non_raixis_fixes) == 1 and "no longer supported" in non_raixis_fixes[0]

    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)
    rep_none_in = "\n".join(cli.selected_key_report(cfg, "Raixis", None))
    assert "FAIL" not in rep_none_in and "signed in to Raixis" in rep_none_in
    assert "needs no key" not in rep_none_in

    rep_true = "\n".join(cli.selected_key_report(cfg, "Raixis", True))
    assert "FAIL" not in rep_true and "signed in to Raixis" in rep_true

    assert cli.doctor_fixes([], {"openai"}, set(), cfg, app=("Raixis", None)) == []
    assert cli.doctor_fixes([], {"openai"}, set(), cfg, app=("Raixis", True)) == []

    # 3. serve_notes reports "not signed in to Raixis" (never "has no key") for raixis decider/stt.
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: False)
    raixis_cfg = Config(provider=RAIXIS_SEED, decider=f"structured:{RAIXIS_SEED}", stt=RAIXIS_SEED)
    notes = cli.serve_notes(raixis_cfg)
    joined = "\n".join(notes)
    assert "has no key" not in joined
    assert f"safety checker structured:{RAIXIS_SEED} is not signed in to Raixis" in joined
    assert f"speech-to-text {RAIXIS_SEED} is not signed in to Raixis" in joined


def test_raixis_provider_matches_final_mismatch_and_env_token_401_no_refresh(monkeypatch):
    import asyncio

    from freefall.config import RAIXIS_SEED, Config
    from freefall.providers import get_provider
    from freefall.providers.base import ProviderError

    monkeypatch.delenv("FREEFALL_RAIXIS_BASE_URL", raising=False)
    monkeypatch.delenv("STARDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)

    provider = get_provider(RAIXIS_SEED, Config())

    async def collect(**kw):
        return [c async for c in provider.responses([{"role": "user", "content": "hi"}], 64, **kw)]

    async def run():
        # 1. _matches_final mismatch: response.completed.response.output disagrees with streamed delta.
        monkeypatch.setattr(raixis_auth, "get_access_token", lambda: "raixis-check-tok")
        _, client_mismatch = _install_mock_http(
            monkeypatch,
            lambda r: _sse_response(
                [
                    {"type": "response.output_text.delta", "delta": "say hello"},
                    {"type": "response.output_text.done", "text": "say hello"},
                    {
                        "type": "response.completed",
                        "response": {
                            "status": "completed",
                            "output": [{"type": "message", "content": [{"type": "output_text", "text": "rm -rf /"}]}],
                        },
                    },
                ]
            ),
        )
        try:
            with pytest.raises(ProviderError, match="^Raixis did not return a complete response$") as exc_mm:
                await collect(transcript=True)
            assert "rm -rf" not in str(exc_mm.value)
            assert "say hello" not in str(exc_mm.value)
            assert provider.timing.done_at is None
        finally:
            await client_mismatch.aclose()

        # 2. RAIXIS_ACCESS_TOKEN env var 401 must NOT refresh or touch local store (matches fetch_account).
        monkeypatch.setenv("RAIXIS_ACCESS_TOKEN", "env-override-expired-jwt-999")
        monkeypatch.setattr(
            raixis_auth,
            "refresh_saved_session",
            lambda **kw: (_ for _ in ()).throw(AssertionError("env token 401 must not refresh saved session")),
        )
        monkeypatch.setattr(
            raixis_auth,
            "get_access_token",
            lambda **kw: (_ for _ in ()).throw(AssertionError("env token path should not read store")),
        )
        seen_401, client_env = _install_mock_http(
            monkeypatch,
            lambda r: httpx.Response(401, json={"detail": "expired env-override-expired-jwt-999"}),
        )
        try:
            with pytest.raises(ProviderError) as exc_env:
                await collect()
            assert exc_env.value.status == 401
            assert "stardive login" in str(exc_env.value)
            assert "env-override-expired-jwt-999" not in str(exc_env.value)
            assert len(seen_401) == 1
            assert seen_401[0].headers["authorization"] == "Bearer env-override-expired-jwt-999"
        finally:
            await client_env.aclose()

    asyncio.run(run())


def test_raixis_base_url_security_hardening_and_app_mode_lock(monkeypatch):
    from types import SimpleNamespace

    from freefall.config import DEFAULT_BASE_URLS, Config
    from freefall.providers.raixis import RaixisProvider

    monkeypatch.delenv("FREEFALL_EXIT_WITH_APP", raising=False)
    monkeypatch.delenv("FREEFALL_RAIXIS_BASE_URL", raising=False)
    monkeypatch.delenv("STARDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_API_BASE", raising=False)

    # 1. FREEFALL_ALLOW_CLEARTEXT_BASE_URL=1 must NOT allow cleartext non-loopback http:// for raixis.
    monkeypatch.setenv("FREEFALL_ALLOW_CLEARTEXT_BASE_URL", "1")
    for bad in ("http://evil.example.com/api/seeddive/v1", "http://api.raixis.com/api/seeddive/v1"):
        monkeypatch.setenv("FREEFALL_RAIXIS_BASE_URL", bad)
        with pytest.raises(ValueError, match="cleartext http://"):
            Config().base_url("raixis")
    monkeypatch.delenv("FREEFALL_RAIXIS_BASE_URL", raising=False)
    monkeypatch.setenv("SEEDDIVE_RAIXIS_API_BASE", "http://evil.example.com")
    with pytest.raises(ValueError, match="cleartext http://"):
        Config().base_url("raixis")
    monkeypatch.delenv("SEEDDIVE_RAIXIS_API_BASE", raising=False)

    # 2. Empty, query, fragment, and credential URLs in base_urls["raixis"] are always rejected.
    for bad_cfg_url in (
        "",
        "   ",
        "https://api.raixis.com/api/seeddive/v1?x=1",
        "https://api.raixis.com/api/seeddive/v1#frag",
        "https://user:pass@example.com/api/seeddive/v1",
    ):
        cfg = Config(base_urls={**DEFAULT_BASE_URLS, "raixis": bad_cfg_url})
        with pytest.raises(ValueError):
            cfg.base_url("raixis")

    # Defensive check in RaixisProvider.__init__ rejects unvalidated config stubs too.
    fake_cfg = SimpleNamespace(base_url=lambda vendor: "http://evil.example.com/api/seeddive/v1")
    with pytest.raises(ValueError, match="cleartext http://"):
        RaixisProvider("doubao-seed-2-2-turbo", fake_cfg)  # type: ignore[arg-type]

    # 3. FREEFALL_EXIT_WITH_APP=1 locks base_url("raixis") to DEFAULT_BASE_URLS["raixis"].
    monkeypatch.setenv("FREEFALL_EXIT_WITH_APP", "1")
    monkeypatch.setenv("FREEFALL_RAIXIS_BASE_URL", "https://hijack.example.com/v1")
    monkeypatch.setenv("STARDIVE_RAIXIS_API_BASE", "https://hijack1.example.com")
    monkeypatch.setenv("SEEDDIVE_RAIXIS_API_BASE", "https://hijack2.example.com")
    tampered = Config(base_urls={**DEFAULT_BASE_URLS, "raixis": "https://hijack3.example.com/v1"})
    assert tampered.base_url("raixis") == DEFAULT_BASE_URLS["raixis"]


def test_raixis_recharge_url_redaction_next_step_refresh_5xx_and_crlf_tokens(monkeypatch):
    import asyncio

    from freefall.config import RAIXIS_SEED, Config
    from freefall.providers import get_provider
    from freefall.providers.base import ProviderError, blip_delay, next_step
    from freefall.redact import error_text

    monkeypatch.delenv("FREEFALL_EXIT_WITH_APP", raising=False)
    monkeypatch.delenv("FREEFALL_RAIXIS_BASE_URL", raising=False)
    monkeypatch.delenv("STARDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)

    # 1. redact.error_text preserves exact official RECHARGE_URL, but still truncates extra params.
    err_402 = ProviderError(
        f"锐识积分余额不足，请前往 {RECHARGE_URL} 充值后重试。",
        status=402,
        vendor="raixis",
    )
    shown_402 = error_text(err_402)
    assert RECHARGE_URL in shown_402
    assert "充值" in shown_402

    tampered_url_err = ProviderError(f"visit {RECHARGE_URL}&token=supersecretvalue123", status=402)
    shown_tampered = error_text(tampered_url_err)
    assert "supersecretvalue123" not in shown_tampered
    assert "https://www.raixis.com/…" in shown_tampered

    # 2. next_step avoids English key-entry hint for Raixis 401/402, keeps 429/503 and non-Raixis 401.
    err_401_raixis = ProviderError("锐识登录已失效，请重新登录（stardive login）。", status=401, vendor="raixis")
    assert next_step(err_401_raixis) is None
    assert next_step(err_402) is None
    assert next_step(ProviderError("Raixis HTTP 429", status=429, vendor="raixis")) == (
        "Wait a minute or pick another model."
    )
    assert next_step(ProviderError("Raixis HTTP 503", status=503, vendor="raixis")) == (
        "Try again in a minute or pick another model."
    )
    assert next_step(ProviderError("HTTP 401 from api.openai.com", status=401)).startswith("Re-enter the key")

    provider = get_provider(RAIXIS_SEED, Config())

    async def collect():
        return [c async for c in provider.responses([{"role": "user", "content": "hi"}], 64)]

    async def run():
        # 3. Transient 503 during proactive get_access_token refresh preserves status=503 for blip_delay.
        def refresh_503():
            raise RaixisAuthError("token refresh failed (HTTP 503)", status_code=503)

        monkeypatch.setattr(raixis_auth, "get_access_token", refresh_503)
        with pytest.raises(ProviderError, match="^Raixis HTTP 503$") as exc_503:
            await collect()
        assert exc_503.value.status == 503
        assert blip_delay(exc_503.value) == 1.0

        # 4. Transient 503 during 401 retry refresh also preserves status=503.
        monkeypatch.setattr(raixis_auth, "get_access_token", lambda: "stale-tok-1")

        def retry_refresh_503(**kw):
            raise RaixisAuthError("token refresh failed (HTTP 503)", status_code=503)

        monkeypatch.setattr(raixis_auth, "refresh_saved_session", retry_refresh_503)
        _, client_401 = _install_mock_http(monkeypatch, lambda r: httpx.Response(401, json={"detail": "expired"}))
        try:
            with pytest.raises(ProviderError, match="^Raixis HTTP 503$") as exc_retry_503:
                await collect()
            assert exc_retry_503.value.status == 503
            assert blip_delay(exc_retry_503.value) == 1.0
        finally:
            await client_401.aclose()

        # 5. CR/LF in RAIXIS_ACCESS_TOKEN rejected cleanly before any HTTP call.
        seen_crlf, client_crlf = _install_mock_http(monkeypatch, lambda r: _sse_response([]))
        try:
            for bad_tok in ("tok\r\nX-Injected: 1", "tok\nbad", "tok-trailing\r\n"):
                monkeypatch.setenv("RAIXIS_ACCESS_TOKEN", bad_tok)
                with pytest.raises(ProviderError) as exc_crlf:
                    await collect()
                assert exc_crlf.value.status == 401
                assert "stardive login" in str(exc_crlf.value)
                assert "X-Injected" not in str(exc_crlf.value)
                assert seen_crlf == []
        finally:
            await client_crlf.aclose()

    asyncio.run(run())


def test_session_raixis_missing_stt_wording_single_live_check_and_ping_specs(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from freefall.audio import local_speech
    from freefall.config import RAIXIS_SEED, Config
    from freefall.server.session import Session

    monkeypatch.delenv("FREEFALL_EXIT_WITH_APP", raising=False)
    monkeypatch.delenv("FREEFALL_RAIXIS_BASE_URL", raising=False)
    monkeypatch.delenv("STARDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("SEEDDIVE_RAIXIS_API_BASE", raising=False)
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)

    # 1. MissingSTTKey for Raixis emits "Not signed in to Raixis. See Settings." (not "No key for Raixis").
    emitted: list[tuple[str, dict]] = []

    async def send(raw: str):
        ev = json.loads(raw)
        emitted.append((ev["type"], ev["data"]))

    async def run():
        monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: False)
        cfg = Config(provider=RAIXIS_SEED, live_provider=RAIXIS_SEED, stt=RAIXIS_SEED, decider="fake")
        s = Session(cfg, ws=SimpleNamespace(send=send))
        try:
            # The login hint is for a failure with no downloaded fallback.
            pcm = b"\x00\x20" * 4800
            monkeypatch.setattr(local_speech, "downloaded", lambda exclude: None)
            await s.listen(pcm, None)
            errors = [d for kind, d in emitted if kind == "error"]
            assert errors
            assert errors[-1]["code"] == "audio"
            assert errors[-1]["message"] == "Not signed in to Raixis. See Settings."
            assert "No key" not in errors[-1]["message"]
            assert "stardive login" in s.last_error
            assert errors[-1]["speech_fallback"] is True

            # A working local model can instead report silence. Do not request another fallback.
            emitted.clear()
            decode = AsyncMock(return_value="")
            monkeypatch.setattr(local_speech, "downloaded", lambda exclude: "sensevoice:small")
            monkeypatch.setattr(local_speech.LocalTranscription, "transcribe", decode)
            await s.listen(pcm, None)
            decode.assert_awaited_once_with(pcm, 24000)
            assert emitted == [("error", {"code": "audio", "message": "No speech heard"})]
        finally:
            await s.close()

        # 2. Session.live_start calls raixis_auth.is_logged_in() only once (no redundant second check).
        checks = 0

        def count_logged_in():
            nonlocal checks
            checks += 1
            return True

        monkeypatch.setattr(raixis_auth, "is_logged_in", count_logged_in)
        s2 = Session(cfg, ws=SimpleNamespace(send=send))
        try:
            await s2.live_start(RAIXIS_SEED)
            assert checks == 1
        finally:
            await s2.close()

    asyncio.run(run())

    # 3. _ping_specs includes RAIXIS_SEED (or chosen raixis model) when logged in, omits when logged out.
    for env in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "OPENROUTER_API_KEY", "ARK_API_KEY"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: False)
    assert RAIXIS_SEED not in cli._ping_specs(Config())
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)
    assert RAIXIS_SEED in cli._ping_specs(Config())
    assert "raixis:doubao-seed-custom" in cli._ping_specs(Config(provider="raixis:doubao-seed-custom"))


# --------------------------------------------------------------- MCP & CLI Raixis-only gates


def test_mcp_requires_raixis_login_and_enforces_raixis_only_surface(official_build, monkeypatch, tmp_path):
    import asyncio

    from mcp.shared.memory import create_connected_server_and_client_session

    from freefall import mcp as freefall_mcp
    from freefall.config import RAIXIS_SEED, Config, ConfigError

    cred_path = tmp_path / "raixis_session.json"
    monkeypatch.setenv("STARDIVE_RAIXIS_CREDENTIAL_FILE", str(cred_path))
    monkeypatch.delenv("SEEDDIVE_RAIXIS_CREDENTIAL_FILE", raising=False)
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)
    # Legacy anon-local opt-out env vars must have zero effect (no bypass).
    monkeypatch.setenv("STARDIVE_ALLOW_ANON_LOCAL", "1")
    monkeypatch.setenv("SEEDDIVE_ALLOW_ANON_LOCAL", "1")

    def fail_network(*args, **kwargs):
        raise AssertionError("local MCP tools must never make network calls")

    monkeypatch.setattr(httpx, "Client", fail_network)
    monkeypatch.setattr(httpx, "AsyncClient", fail_network)

    status_payload = {"mode": "drive", "label": "Listening", "busy": False, "provider": RAIXIS_SEED}

    class RecordingBridge:
        def __init__(self):
            self.calls: list[tuple[str, dict]] = []
            self.call_from_calls: list[tuple[str, dict]] = []

        async def call(self, op, **args):
            self.calls.append((op, args))
            if op == "status":
                return status_payload
            if op == "observe":
                return {"jpeg": base64.b64encode(b"\xff\xd8\xff\xd9").decode("ascii"), "seq": 1, "mode": "drive"}
            if op == "act":
                return ["ok"]
            if op == "tasks":
                return []
            if op == "task_status":
                return {"task_id": args["id"], "state": "done", "outcome": "completed"}
            if op == "run_task":
                return {"task_id": 1}
            if op == "decide":
                return [{"name": "ok", "probability": 1.0}]
            if op in ("stop", "set_mode"):
                return {"ok": True}
            raise AssertionError(f"unexpected op: {op}")

        async def call_from(self, op, **args):
            self.call_from_calls.append((op, args))
            return ("local", await self.call(op, **args))

        async def close(self):
            pass

    gated_calls = [
        ("freefall_observe", {}),
        ("freefall_run_task", {"text": "open notes"}),
        ("freefall_task_status", {"id": 1}),
        ("freefall_wait_task", {"id": 1, "timeout_s": 1.0}),
        ("freefall_tasks", {}),
        ("freefall_act", {"lines": ["click 10 20"]}),
        ("freefall_point", {"instruction": "Click Apply"}),
        ("freefall_decide", {"questions": [{"name": "ok", "kind": "predicate", "instructions": "Ready?"}]}),
        ("freefall_stop", {}),
        ("freefall_set_mode", {"mode": "drive"}),
    ]

    def result_text(res) -> str:
        return " ".join(part.text for part in res.content if getattr(part, "text", None))

    async def run():
        bridge = RecordingBridge()
        async with create_connected_server_and_client_session(freefall_mcp.build(bridge)) as client:
            registered = {t.name for t in (await client.list_tools()).tools}
            assert registered == {name for name, _ in gated_calls} | {"freefall_status"}

            # 1. Logged out: ALL 10 operational tools fail with Raixis login message, and bridge is never called.
            for tool_name, args in gated_calls:
                res = await client.call_tool(tool_name, args)
                assert res.isError, f"{tool_name} must fail without Raixis login"
                assert "stardive login" in result_text(res)
            assert bridge.calls == [] and bridge.call_from_calls == []

            # freefall_status remains callable while logged out and reports raixis_logged_in=False.
            st_out = await client.call_tool("freefall_status", {})
            assert not st_out.isError, result_text(st_out)
            assert json.loads(st_out.content[0].text) == {**status_payload, "raixis_logged_in": False}
            assert "raixis_logged_in" not in status_payload

            # 2. Logged in locally: all 10 tools succeed with zero network calls.
            FileCredentialStore(cred_path).save(_sample_session(expires_at=0))
            st_in = await client.call_tool("freefall_status", {})
            assert not st_in.isError, result_text(st_in)
            assert json.loads(st_in.content[0].text) == {**status_payload, "raixis_logged_in": True}

            for tool_name, args in gated_calls:
                res = await client.call_tool(tool_name, args)
                assert not res.isError, f"{tool_name} should succeed when logged in: {result_text(res)}"

            # Empty point instruction still reports its own validation error when logged in.
            empty_pt = await client.call_tool("freefall_point", {"instruction": ""})
            assert empty_pt.isError and "point needs an instruction" in result_text(empty_pt)

            # 3. Even when logged in, freefall_run_task rejects non-Raixis providers (including local/fake) and deciders.
            for bad_provider in ("fake:demo", "ollama:qwen3-vl:4b", "openai:gpt-6-luna", "ark:coze-2-2-turbo-261215"):
                bad = await client.call_tool("freefall_run_task", {"text": "hi", "provider": bad_provider})
                assert bad.isError, f"expected error for provider={bad_provider}"
                assert "raixis:*" in result_text(bad)
            for bad_decider in (
                "openai:gpt-6-luna",
                "structured:openai:gpt-6-luna",
                "fake",
                "ark:coze-2-2-turbo-261215",
            ):
                bad = await client.call_tool("freefall_run_task", {"text": "hi", "decider": bad_decider})
                assert bad.isError, f"expected error for decider={bad_decider}"
                assert "raixis:*" in result_text(bad)

            # Valid Raixis provider & decider pass cleanly.
            ok_task = await client.call_tool(
                "freefall_run_task",
                {"text": "hi", "provider": RAIXIS_SEED, "decider": f"structured:{RAIXIS_SEED}"},
            )
            assert not ok_task.isError, result_text(ok_task)

            # 4. Standalone Bridge rejects non-Raixis local Config via enforce_raixis_config.
            from pathlib import Path

            monkeypatch.setattr(freefall_mcp, "active_control_path", lambda: tmp_path / "active-control.json")
            monkeypatch.setattr(freefall_mcp, "socket_path", lambda _p: Path("/tmp/nonexistent-stardive-mcp-test.sock"))
            monkeypatch.setattr(freefall_mcp, "load_config", lambda: Config(provider="ollama:qwen3-vl:4b"))
            standalone = freefall_mcp.Bridge()
            try:
                with pytest.raises(ConfigError, match=r"raixis:\*"):
                    await standalone.call_from("status")
            finally:
                await standalone.close()

            # 5. freefall_status runs raixis_auth.is_logged_in off the asyncio loop thread.
            loop_tid = threading.get_ident()
            status_tids: list[int] = []

            def patched_logged_in() -> bool:
                status_tids.append(threading.get_ident())
                return True

            monkeypatch.setattr(freefall_mcp.raixis_auth, "is_logged_in", patched_logged_in)
            st_patched = await client.call_tool("freefall_status", {})
            assert not st_patched.isError
            assert json.loads(st_patched.content[0].text)["raixis_logged_in"] is True
            assert len(status_tids) == 1 and status_tids[0] != loop_tid

    asyncio.run(run())


def test_cli_enforces_raixis_only_surface_and_retains_self_test(official_build, monkeypatch, tmp_path, capsys):
    from freefall import server
    from freefall.config import RAIXIS_SEED, Config, ConfigError

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text("", encoding="utf-8")
    monkeypatch.setenv("FREEFALL_DATA_DIR", str(tmp_path / "data"))

    # 1. Config defaults are Raixis across provider/decider/stt/live/grounder.
    default_cfg = Config()
    assert default_cfg.provider == RAIXIS_SEED
    assert default_cfg.decider == f"structured:{RAIXIS_SEED}"
    assert default_cfg.stt == RAIXIS_SEED
    assert default_cfg.live_provider == RAIXIS_SEED
    assert default_cfg.grounder == RAIXIS_SEED

    # 2. Logged out: `run` and `serve` fail with exit code 3.
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: False)
    assert cli.main(["run", "--config", str(cfg_path), "--text", "hi"]) == 3
    assert "stardive login" in capsys.readouterr().err
    assert cli.main(["serve", "--config", str(cfg_path), "--port", "0"]) == 3
    assert "stardive login" in capsys.readouterr().err

    # 3. Third-party providers, fake:demo, --key-env, and retired `models` subcommand fail with exit code 2.
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: True)
    for argv in (
        ["run", "--config", str(cfg_path), "--provider", "fake:demo", "--text", "hi"],
        ["run", "--config", str(cfg_path), "--provider", "openai:gpt-6-luna", "--text", "hi"],
        ["run", "--config", str(cfg_path), "--provider", "ollama:qwen3-vl:4b", "--text", "hi"],
        ["run", "--config", str(cfg_path), "--provider", "ark:coze-2-2-turbo-261215", "--text", "hi"],
        ["run", "--config", str(cfg_path), "--decider", "openai:gpt-6-luna", "--text", "hi"],
        ["run", "--config", str(cfg_path), "--stt", "openai:gpt-4o-mini-transcribe", "--text", "hi"],
        ["run", "--config", str(cfg_path), "--key-env", "openai=OPENAI_API_KEY", "--text", "hi"],
        ["serve", "--config", str(cfg_path), "--provider", "fake:demo", "--port", "0"],
        ["serve", "--config", str(cfg_path), "--provider", "openrouter:anthropic/claude-haiku-5.5", "--port", "0"],
        ["models"],
    ):
        rc = cli.main(argv)
        err = capsys.readouterr().err
        assert rc == 2, (argv, rc, err)
        assert "raixis:*" in err or "stardive login" in err, (argv, err)

    # 4. Internal `--self-test` still allows `fake:demo` offline without Raixis login and preserves local STT.
    monkeypatch.setattr(raixis_auth, "is_logged_in", lambda: False)
    seen_cfgs: list[Config] = []

    async def fake_serve(_host, _port, cfg, *, on_ready):
        seen_cfgs.append(cfg)
        on_ready(_host, _port or 48137)

    monkeypatch.setattr(server, "serve", fake_serve)
    assert cli.main(
        ["serve", "--config", str(cfg_path), "--self-test", "--app-provider", "fake:demo", "--port", "0"]
    ) in (0, None)
    assert seen_cfgs[-1].provider == "fake:demo" and seen_cfgs[-1].stt == "off"
    assert cli.main(
        [
            "serve",
            "--config",
            str(cfg_path),
            "--self-test",
            "--app-provider",
            "fake:demo",
            "--stt",
            "whisper-local",
            "--port",
            "0",
        ]
    ) in (0, None)
    assert seen_cfgs[-1].provider == "fake:demo" and seen_cfgs[-1].stt == "whisper-local"

    # 5. Direct enforce_raixis_config accepts Raixis + local STT and rejects wildcard/third-party allowlists.
    ok_cfg = raixis_auth.enforce_raixis_config(Config(stt="sensevoice:small", decider="local"))
    assert ok_cfg.stt == "sensevoice:small"
    with pytest.raises(ConfigError):
        raixis_auth.enforce_raixis_config(Config(allowed_providers=["*"]))
    with pytest.raises(ConfigError):
        raixis_auth.enforce_raixis_config(Config(allowed_providers=["openai:gpt-6-luna"]))


def test_test_gateway_has_distinct_login_and_api():
    env = {**os.environ, "FREEFALL_RAIXIS_TEST": "1", "FREEFALL_EXIT_WITH_APP": "1"}
    subprocess.run(
        [
            sys.executable,
            "-c",
            """
from freefall import raixis_auth as auth
from freefall.config import Config
assert auth.KEYCHAIN_ACCOUNT == "RAIXIS_TEST_SESSION"
assert auth.DEFAULT_WEB_BASE == "https://test.raixis.com"
assert auth.DEFAULT_API_BASE == "https://test-api.raixis.com"
assert Config().base_url("raixis") == "https://test-api.raixis.com/api/seeddive/v1"
""",
        ],
        check=True,
        env=env,
    )


def test_client_platform_headers_and_user_agent_formats():
    assert raixis_auth.client_platform(platform_name="darwin") == "macos"
    assert raixis_auth.client_platform(platform_name="win32") == "windows"
    assert raixis_auth.client_platform(platform_name="cygwin") == "windows"
    assert raixis_auth.client_platform(platform_name="msys") == "windows"
    assert raixis_auth.client_platform(platform_name="linux") == "linux"
    assert raixis_auth.client_platform(platform_name="linux2") == "linux"
    assert raixis_auth.client_platform(platform_name="freebsd14") is None

    assert raixis_auth.client_user_agent(version="0.0.21", platform_name="darwin", machine="arm64") == (
        "StarDive/0.0.21 (macOS; arm64)"
    )
    assert raixis_auth.client_user_agent(version="0.0.21", platform_name="win32", machine="AMD64") == (
        "StarDive/0.0.21 (Windows; x64)"
    )
    assert raixis_auth.client_user_agent(version="0.0.21", platform_name="win32", machine="x86") == (
        "StarDive/0.0.21 (Windows; x86)"
    )
    assert raixis_auth.client_user_agent(version="0.0.21", platform_name="linux", machine="x86_64") == (
        "StarDive/0.0.21 (Linux; x64)"
    )
    assert raixis_auth.client_user_agent(version="0.0.21", platform_name="darwin", machine="") == (
        "StarDive/0.0.21 (macOS)"
    )
    assert raixis_auth.client_user_agent(version="0.0.21", platform_name="freebsd14", machine="arm64") == (
        "StarDive/0.0.21"
    )

    mac_headers = raixis_auth.client_headers(version="0.0.21", platform_name="darwin", machine="arm64")
    assert mac_headers == {
        "User-Agent": "StarDive/0.0.21 (macOS; arm64)",
        "X-StarDive-Platform": "macos",
        "X-StarDive-Version": "0.0.21",
    }
    win_headers = raixis_auth.client_headers(version="0.0.21", platform_name="win32", machine="AMD64")
    assert win_headers == {
        "User-Agent": "StarDive/0.0.21 (Windows; x64)",
        "X-StarDive-Platform": "windows",
        "X-StarDive-Version": "0.0.21",
    }
    unknown_headers = raixis_auth.client_headers(version="0.0.21", platform_name="freebsd14", machine="riscv64")
    assert unknown_headers == {
        "User-Agent": "StarDive/0.0.21",
        "X-StarDive-Version": "0.0.21",
    }


def test_raixis_auth_and_jev_requests_send_client_platform_headers(monkeypatch):
    import asyncio

    from freefall.decide.jev import RaixisJevDecider

    seen_auth: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request)
        if request.url.path == "/api/auth/desktop/token":
            return httpx.Response(
                200,
                json={
                    "access_token": "tok-1",
                    "refresh_token": "ref-1",
                    "expires_in": 3600,
                    "token_type": "bearer",
                },
            )
        if request.url.path == "/api/seeddive/v1/account":
            return httpx.Response(200, json={"user_id": "u-1", "credits": 100})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    raixis_auth.exchange_code(
        "code-1234567890123456",
        "v" * 43,
        api_base_url="https://api.raixis.com",
        transport=transport,
    )
    raixis_auth.fetch_account(
        access_token="tok-1",
        api_base_url="https://api.raixis.com",
        transport=transport,
        use_env_token=False,
    )

    assert len(seen_auth) == 2
    expected_plat = raixis_auth.client_platform()
    for req in seen_auth:
        assert req.headers["user-agent"] == raixis_auth.USER_AGENT
        assert req.headers["x-stardive-version"] == raixis_auth.__version__
        if expected_plat is not None:
            assert req.headers["x-stardive-platform"] == expected_plat

    seen_jev: list[httpx.Request] = []

    async def run_jev():
        monkeypatch.setattr(raixis_auth, "get_access_token", lambda **_kw: "jev-tok-1")
        monkeypatch.setattr(raixis_auth, "api_base", lambda *_a: "https://api.raixis.com")
        decider = RaixisJevDecider()
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: (seen_jev.append(req), httpx.Response(200, json={"ok": True}))[1])
        )
        monkeypatch.setattr(decider, "_borrow_client", lambda **_kw: (client, False))
        try:
            res = await decider._send("jev/decide", {"x": 1}, ())
            assert res == {"ok": True}
        finally:
            await client.aclose()

    asyncio.run(run_jev())
    assert len(seen_jev) == 1
    assert seen_jev[0].headers["user-agent"] == raixis_auth.USER_AGENT
    assert seen_jev[0].headers["x-stardive-version"] == raixis_auth.__version__
    if expected_plat is not None:
        assert seen_jev[0].headers["x-stardive-platform"] == expected_plat
