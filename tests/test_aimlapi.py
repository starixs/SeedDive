"""AI/ML API provider: key host pinning, chat round trip and model catalog.

Every network peer here is a fake HTTP server on 127.0.0.1; any other
connection fails the test (`offline`). The round trip lets the loopback fake
stand in for api.aimlapi.com by patching the key host check only."""

from __future__ import annotations

import json

import pytest
import test_providers_plus as plus
from test_providers_plus import FRAME, FakeServer, collect, sse, tool_call_events

from freefall import catalog
from freefall.cli import APP_PROVIDERS, KEY_ENV_FOR, main
from freefall.config import Config, _service
from freefall.providers import aimlapi, get_provider
from freefall.providers.base import ProviderError
from freefall.server.dispatch import VENDOR_NAMES

AIML_KEY = "aiml-test0000secret0000value0000"
# Same loopback-only fixtures as the Vercel tests.
offline = plus.offline
server = plus.server


def aiml_cfg(monkeypatch, server) -> Config:
    monkeypatch.setenv("AIMLAPI_API_KEY", AIML_KEY)
    monkeypatch.setenv("FREEFALL_AIMLAPI_BASE_URL", server.url + "/v1")
    return Config()


def trust_loopback(monkeypatch, server) -> None:
    """Let the fake server stand in for api.aimlapi.com."""
    real = aimlapi.key_host_ok
    monkeypatch.setattr(aimlapi, "key_host_ok", lambda url: url.startswith(server.url) or real(url))


def test_defaults_point_at_api_aimlapi_com(monkeypatch):
    monkeypatch.delenv("AIMLAPI_API_KEY", raising=False)
    monkeypatch.delenv("FREEFALL_AIMLAPI_BASE_URL", raising=False)
    with pytest.raises(ValueError, match="needs a model"):
        get_provider("aimlapi:", Config())
    p = get_provider("aimlapi:google/gemini-3.1-flash-lite", Config())
    assert p.base_url == "https://api.aimlapi.com/v1" and p.name == "aimlapi:google/gemini-3.1-flash-lite"
    with pytest.raises(ProviderError, match="AIMLAPI_API_KEY"):
        collect(p)
    assert KEY_ENV_FOR["aimlapi"] == "AIMLAPI_API_KEY"
    assert APP_PROVIDERS["ai/ml api"] == "aimlapi" and VENDOR_NAMES["aimlapi"] == "AI/ML API"


def test_chat_with_image_round_trip(offline, server, monkeypatch):
    """Command lines come back as text, the same way as through OpenRouter."""
    trust_loopback(monkeypatch, server)
    server.routes[("POST", "/v1/chat/completions")] = lambda body: sse(
        {"choices": [{"delta": {"role": "assistant", "content": "Clicking Apply.\nclick 120 340\n"}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 900, "completion_tokens": 12}},
    )
    p = get_provider("aimlapi:google/gemini-3.1-flash-lite", aiml_cfg(monkeypatch, server))
    out = collect(p, images=[FRAME])
    assert out.splitlines() == ["Clicking Apply.", "click 120 340"]
    (req,) = server.requests
    assert req["headers"]["authorization"] == f"Bearer {AIML_KEY}"
    assert not any(k.lower().startswith("x-aimlapi") for k in req["headers"])
    body = req["body"]
    assert body["model"] == "google/gemini-3.1-flash-lite" and body["stream"] is True
    parts = body["messages"][-1]["content"]
    assert parts[0]["type"] == "image_url" and parts[0]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert "reasoning_effort" not in body
    assert p.timing.input_tokens == 900 and p.timing.output_tokens == 12 and not p.timing.truncated
    assert offline == []


@pytest.mark.parametrize(
    "url",
    [
        "https://api.aimlapi.com/v1",
        "https://API.AIMLAPI.COM/v1",
        "https://api.aimlapi.com:443/v1",
    ],
)
def test_key_host_accepts_only_api_aimlapi_com(url):
    assert aimlapi.key_host_ok(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://api.aimlapi.com/v1",
        "https://api.aimlapi.com.evil.example/v1",
        "https://evil.example/api.aimlapi.com/v1",
        "https://aimlapi.com/v1",
        "https://tools.aimlapi.com/v1",
        "https://xapi.aimlapi.com/v1",
        "https://api.aimlapi.com:8443/v1",
        "https://openrouter.ai/api/v1",
        "http://127.0.0.1:8000/v1",
        "not a url",
    ],
)
def test_key_host_refuses_every_other_host(url):
    assert not aimlapi.key_host_ok(url)


def test_key_is_never_sent_to_another_host(offline, server, monkeypatch):
    """A base URL override to any other host fails before a request is made."""
    server.routes[("POST", "/v1/chat/completions")] = lambda body: sse(*tool_call_events())
    p = get_provider("aimlapi:a/b", aiml_cfg(monkeypatch, server))
    with pytest.raises(ProviderError, match="only to https://api.aimlapi.com") as exc:
        collect(p)
    assert server.url not in str(exc.value) and AIML_KEY not in str(exc.value)
    assert server.requests == [] and offline == []


def test_key_does_not_follow_a_redirect_to_another_host(offline, server, monkeypatch):
    """A 307 from the API host to another host is not followed with the key."""
    other = FakeServer()
    try:
        other.routes[("POST", "/v1/chat/completions")] = lambda body: sse(*tool_call_events())
        moved = f"{other.url}/v1/chat/completions"
        handler = server.httpd.RequestHandlerClass

        def serve(self, method):
            self.rfile.read(int(self.headers.get("content-length") or 0))
            server.requests.append({"method": method, "path": self.path, "headers": dict(self.headers)})
            self.send_response(307)
            self.send_header("location", moved)
            self.send_header("content-length", "0")
            self.end_headers()

        monkeypatch.setattr(handler, "_serve", serve)
        trust_loopback(monkeypatch, server)
        p = get_provider("aimlapi:a/b", aiml_cfg(monkeypatch, server))
        with pytest.raises(ProviderError) as exc:
            collect(p)
        assert AIML_KEY not in str(exc.value)
        assert len(server.requests) == 1 and other.requests == []
        assert offline == []
    finally:
        other.close()


def test_errors_never_carry_the_key(offline, server, monkeypatch, caplog):
    trust_loopback(monkeypatch, server)
    echo = {"error": {"message": f"invalid key {AIML_KEY} (Authorization: Bearer {AIML_KEY})"}}
    server.routes[("POST", "/v1/chat/completions")] = lambda body: (401, "application/json", json.dumps(echo).encode())
    p = get_provider("aimlapi:a/b", aiml_cfg(monkeypatch, server))
    with pytest.raises(ProviderError) as exc:
        collect(p)
    assert AIML_KEY not in str(exc.value) and "401" in str(exc.value)
    assert AIML_KEY not in caplog.text


def test_routed_models_are_the_models_company():
    """Like OpenRouter: the company that gets the screen is the model's prefix."""
    assert _service("aimlapi:google/gemini-3.1-flash-lite") == ("aimlapi", "google")
    assert _service("aimlapi:google/x") != _service("aimlapi:openai/x")


def test_official_rejects_aimlapi_before_capture(official_build, offline, server, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda *_: pytest.fail("unexpected capture"))
    aiml_cfg(monkeypatch, server)
    monkeypatch.delenv("FREEFALL_DATA_DIR", raising=False)
    monkeypatch.delenv("FREEFALL_RUNS_DIR", raising=False)
    conf = tmp_path / "c.toml"
    conf.write_text(f'data_dir = "{tmp_path.as_posix()}"\nruns_dir = "{(tmp_path / "runs").as_posix()}"\n')
    args = ["run", "--config", str(conf), "--provider", "aimlapi:google/gemini-3.1-flash-lite"]
    code = main([*args, "--decider", "local", "--no-tap", "--text", "click Apply"])
    err = capsys.readouterr().err
    assert code == 2 and "raixis:*" in err and AIML_KEY not in err
    assert server.requests == [] and offline == []


AIML_BODY = {
    "data": [
        {
            "id": "google/gemini-3.1-flash-lite",
            "type": "openai/chat-completions",
            "info": {"name": "Gemini 3.1 Flash Lite", "contextLength": 1048576},
            "modalities": {"input": ["image", "text"], "output": ["text"]},
            "capabilities": ["streaming", "tools", "vision"],
        },
        {
            "id": "text/only",
            "type": "openai/chat-completions",
            "modalities": {"input": ["text"], "output": ["text"]},
            "capabilities": ["streaming", "tools"],
        },
        {"id": "image/maker", "type": "image", "capabilities": ["vision", "tools"]},
        {"id": "embed/one", "type": "openai/embeddings", "capabilities": ["tools", "vision"]},
    ]
}


def test_catalog_lists_chat_models_that_take_images_and_call_tools(offline, server, monkeypatch, tmp_path):
    monkeypatch.setenv("AIMLAPI_API_KEY", AIML_KEY)
    monkeypatch.setenv("FREEFALL_AIMLAPI_BASE_URL", server.url + "/v1")
    body = json.dumps(AIML_BODY).encode()
    server.routes[("GET", "/v1/models?include=all")] = lambda _: (200, "application/json", body)
    cat = catalog.load("aimlapi", Config(data_dir=str(tmp_path)))
    assert [m.id for m in cat.models] == ["google/gemini-3.1-flash-lite", "text/only"]
    (m,) = cat.filtered(vision=True, tools=True)
    assert m.name == "Gemini 3.1 Flash Lite" and m.context == 1048576
    (req,) = server.requests
    assert req["method"] == "GET" and "authorization" not in {k.lower() for k in req["headers"]}
    assert AIML_KEY not in json.dumps(req) and offline == []


def test_models_command_accepts_aimlapi(offline, server, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("FREEFALL_AIMLAPI_BASE_URL", server.url + "/v1")
    body = json.dumps(AIML_BODY).encode()
    server.routes[("GET", "/v1/models?include=all")] = lambda _: (200, "application/json", body)
    monkeypatch.delenv("FREEFALL_DATA_DIR", raising=False)
    monkeypatch.delenv("FREEFALL_RUNS_DIR", raising=False)
    conf = tmp_path / "c.toml"
    conf.write_text(f'data_dir = "{tmp_path.as_posix()}"\n')
    assert main(["models", "--config", str(conf), "--provider", "aimlapi", "--vision", "--tools"]) == 0
    out = capsys.readouterr().out
    assert "aimlapi:google/gemini-3.1-flash-lite" in out and "text/only" not in out and "1 of 2" in out
