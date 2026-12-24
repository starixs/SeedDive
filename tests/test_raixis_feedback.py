"""Offline tests for Raixis feedback submission (`POST /api/feedback/bug`) and `stardive feedback` CLI."""

from __future__ import annotations

import io
import json
import time
from email.parser import BytesParser
from email.policy import default as email_policy

import httpx
import pytest

from freefall import cli, raixis_auth
from freefall.raixis_auth import (
    FileCredentialStore,
    RaixisAuthError,
    RaixisFeedbackValidationError,
    RaixisSession,
    submit_feedback,
)

# Minimal valid PNG header + body bytes for image-format detection
_PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
_JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 32
_WEBP_BYTES = b"RIFF\x24\x00\x00\x00WEBP" + b"\x00" * 24


def _parse_multipart(request: httpx.Request) -> dict[str, list[tuple[str | None, str, bytes]]]:
    raw = b"Content-Type: " + request.headers["content-type"].encode("latin-1") + b"\r\n\r\n" + request.read()
    msg = BytesParser(policy=email_policy).parsebytes(raw)
    parts: dict[str, list[tuple[str | None, str, bytes]]] = {}
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        ctype = part.get_content_type()
        payload = part.get_payload(decode=True) or b""
        parts.setdefault(str(name), []).append((filename, ctype, payload))
    return parts


def _saved_store(tmp_path, *, access_token: str = "tok_live_secret_1", refresh_token: str = "ref_live_secret_1"):
    store = FileCredentialStore(tmp_path / "raixis-session.json")
    store.save(
        RaixisSession(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=time.time() + 3600,
        )
    )
    return store


def test_submit_feedback_sends_multipart_payload_and_images(tmp_path):
    store = _saved_store(tmp_path)
    png = tmp_path / "shot.png"
    png.write_bytes(_PNG_BYTES)
    webp = tmp_path / "clip.webp"
    webp.write_bytes(_WEBP_BYTES)

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.method == "POST"
        assert str(request.url) == "https://api.raixis.com/api/feedback/bug"
        assert request.headers["authorization"] == "Bearer tok_live_secret_1"
        assert request.headers["accept-language"] == "zh-CN"
        parts = _parse_multipart(request)
        payload_part = parts["payload"][0][2]
        body = json.loads(payload_part.decode("utf-8"))
        assert body["category"] == "functional"
        assert body["title"] == "点击按钮无响应"
        assert body["description"] == "在测试应用中点击未生效"
        assert body["email"] == "dev@example.com"
        assert body["actual_result"] == "StarDive report\nApp: 0.7.0"
        assert body["page_url"] == "stardive://macos/0.7.0/problem"
        assert body["locale"] == "zh"
        assert len(parts["images"]) == 2
        assert parts["images"][0][0] == "shot.png"
        assert parts["images"][0][1] == "image/png"
        assert parts["images"][1][0] == "clip.webp"
        assert parts["images"][1][1] == "image/webp"
        return httpx.Response(200, json={"id": "fb-42", "message": "已收到，我们会尽快处理"})

    res = submit_feedback(
        category="functional",
        title="点击按钮无响应",
        description="在测试应用中点击未生效",
        email="dev@example.com",
        actual_result="StarDive report\nApp: 0.7.0",
        page_url="stardive://macos/0.7.0/problem",
        locale="zh",
        image_paths=[png, webp],
        store=store,
        api_base_url="https://api.raixis.com",
        transport=httpx.MockTransport(handler),
        use_env_token=False,
    )
    assert res == {"id": "fb-42", "message": "已收到，我们会尽快处理"}
    assert len(seen) == 1


def test_submit_feedback_auto_fills_email_and_refreshes_on_401(tmp_path):
    store = _saved_store(tmp_path, access_token="tok_expired", refresh_token="ref_valid")
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/seeddive/v1/account":
            return httpx.Response(200, json={"email": "acct@example.com", "credits": 50})
        if request.url.path == "/api/feedback/bug" and request.headers["authorization"] == "Bearer tok_expired":
            return httpx.Response(401, json={"detail": "token expired"})
        if request.url.path == "/api/auth/refresh":
            return httpx.Response(
                200,
                json={"access_token": "tok_fresh", "refresh_token": "ref_fresh", "expires_in": 3600},
            )
        if request.url.path == "/api/feedback/bug" and request.headers["authorization"] == "Bearer tok_fresh":
            parts = _parse_multipart(request)
            body = json.loads(parts["payload"][0][2].decode("utf-8"))
            assert body["email"] == "acct@example.com"
            return httpx.Response(200, json={"id": "fb-99", "message": "ok"})
        return httpx.Response(500)

    res = submit_feedback(
        title="自动补齐邮箱",
        description="测试 401 刷新重试",
        email=None,
        store=store,
        api_base_url="https://api.raixis.com",
        transport=httpx.MockTransport(handler),
        use_env_token=False,
    )
    assert res == {"id": "fb-99", "message": "ok"}
    assert calls == [
        ("GET", "/api/seeddive/v1/account"),
        ("POST", "/api/feedback/bug"),
        ("POST", "/api/auth/refresh"),
        ("POST", "/api/feedback/bug"),
    ]


def test_submit_feedback_scrubs_bearer_and_refuses_redirects(tmp_path):
    store = _saved_store(tmp_path, access_token="tok_super_secret_xyz")

    def redirect_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://evil.example/steal"})

    with pytest.raises(RaixisAuthError) as exc_info:
        submit_feedback(
            title="t",
            description="d",
            email="a@example.com",
            store=store,
            api_base_url="https://api.raixis.com",
            transport=httpx.MockTransport(redirect_handler),
            use_env_token=False,
        )
    assert exc_info.value.status_code == 302
    assert "tok_super_secret_xyz" not in str(exc_info.value)

    def echo_secret_422(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"detail": "bad request tok_super_secret_xyz"})

    with pytest.raises(RaixisAuthError) as exc_info2:
        submit_feedback(
            title="t",
            description="d",
            email="a@example.com",
            store=store,
            api_base_url="https://api.raixis.com",
            transport=httpx.MockTransport(echo_secret_422),
            use_env_token=False,
        )
    assert exc_info2.value.status_code == 422
    assert "tok_super_secret_xyz" not in str(exc_info2.value)


def test_submit_feedback_validates_fields_and_images(tmp_path):
    store = _saved_store(tmp_path)
    bad_file = tmp_path / "notes.txt"
    bad_file.write_text("not an image", encoding="utf-8")

    with pytest.raises(RaixisFeedbackValidationError):
        submit_feedback(title="", description="d", email="a@example.com", store=store, use_env_token=False)

    with pytest.raises(RaixisFeedbackValidationError):
        submit_feedback(title="t", description="   ", email="a@example.com", store=store, use_env_token=False)

    with pytest.raises(RaixisFeedbackValidationError):
        submit_feedback(title="t", description="d", email="bad-email", store=store, use_env_token=False)

    with pytest.raises(RaixisFeedbackValidationError):
        submit_feedback(
            title="t",
            description="d",
            email="a@example.com",
            category="unknown",
            store=store,
            use_env_token=False,
        )

    with pytest.raises(RaixisFeedbackValidationError):
        submit_feedback(
            title="t",
            description="d",
            email="a@example.com",
            image_paths=[bad_file],
            store=store,
            use_env_token=False,
        )

    imgs = []
    for i in range(6):
        p = tmp_path / f"img{i}.jpg"
        p.write_bytes(_JPEG_BYTES)
        imgs.append(p)
    with pytest.raises(RaixisFeedbackValidationError):
        submit_feedback(
            title="t",
            description="d",
            email="a@example.com",
            image_paths=imgs,
            store=store,
            use_env_token=False,
        )


def test_cli_feedback_stdin_json_success_validation_and_auth_error(monkeypatch, capsys):
    captured: dict = {}

    def fake_submit(**kwargs):
        captured.update(kwargs)
        return {"id": "cli-001", "message": "已收到"}

    monkeypatch.setattr(raixis_auth, "submit_feedback", fake_submit)
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(
            json.dumps(
                {
                    "category": "billing",
                    "title": "积分扣费疑问",
                    "description": "请核查最近一笔扣费",
                    "email": "user@example.com",
                    "page_url": "stardive://macos/0.7.0/menu",
                    "locale": "zh",
                    "images": [],
                }
            )
        ),
    )
    code = cli.main(["feedback", "--stdin", "--json"])
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"ok": True, "id": "cli-001", "message": "已收到"}
    assert captured["category"] == "billing"
    assert captured["email"] == "user@example.com"

    # Malformed stdin -> exit 2
    monkeypatch.setattr("sys.stdin", io.StringIO("{not json"))
    code_bad = cli.main(["feedback", "--stdin", "--json"])
    assert code_bad == 2
    out_bad = json.loads(capsys.readouterr().out)
    assert out_bad["ok"] is False

    # 401 -> exit 3 with auth_required=True
    def fake_unauth(**kwargs):
        raise RaixisAuthError("not signed in to Raixis", status_code=401)

    monkeypatch.setattr(raixis_auth, "submit_feedback", fake_unauth)
    monkeypatch.setattr(
        "sys.stdin", io.StringIO(json.dumps({"title": "t", "description": "d", "email": "a@example.com"}))
    )
    code_auth = cli.main(["feedback", "--stdin", "--json"])
    assert code_auth == 3
    out_auth = json.loads(capsys.readouterr().out)
    assert out_auth["ok"] is False
    assert out_auth["auth_required"] is True
    assert out_auth["status_code"] == 401
