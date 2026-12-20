"""OpenRouter models whose reasoning cannot be turned off.

gemini-3.5-flash-lite, gemini-3.8-flash and the Gemini 4 models answer HTTP 400
"Reasoning is mandatory for this endpoint and cannot be disabled" to the
default `reasoning: {enabled: false}`. The provider retries once at effort
"low" with the reasoning text excluded and room for it in max_tokens, and
keeps that for later turns. No real provider call: a MockTransport answers.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import httpx
import pytest

from freefall.providers.base import Message, ProviderError
from freefall.providers.openrouter import REASONING_HEADROOM, OpenRouterProvider

MANDATORY = {"error": {"message": "Reasoning is mandatory for this endpoint and cannot be disabled.", "code": 400}}


def sse(text: str) -> httpx.Response:
    events = [
        {"choices": [{"delta": {"content": text}}]},
        {"choices": [], "usage": {"prompt_tokens": 1100, "completion_tokens": 140}},
    ]
    body = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


def run(provider, replies, max_tokens=600):
    seen: list[dict] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return replies.pop(0)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))

    async def go():
        out = ""
        async for chunk in provider.stream([Message("user", "go")], max_tokens=max_tokens):
            out += chunk
        return out

    with patch("freefall.providers._http.client", return_value=client):
        return asyncio.run(go()), seen


def provider(model="google/gemini-3.8-flash"):
    return OpenRouterProvider(model, "sk-or-test", "https://openrouter.ai/api/v1")


@pytest.mark.parametrize("change", ["session", "model", "endpoint", "key"])
def test_next_task_skips_a_known_reasoning_refusal_in_this_session(monkeypatch, change):
    from freefall.config import Config
    from freefall.providers.base import Frame
    from freefall.server.session import Session

    cfg = Config(provider="openrouter:example", decider="fake", app_notes=False)
    monkeypatch.setattr(cfg, "api_key", lambda _: "test")
    monkeypatch.setattr(cfg, "base_url", lambda _: "https://model.invalid/v1")
    requests = []

    def respond(request):
        body = json.loads(request.content)
        requests.append((body["reasoning"], body["max_tokens"]))
        if body["reasoning"].get("enabled") is False:
            return httpx.Response(400, json=MANDATORY)
        return sse('done "ok"')

    async def task(session):
        session.ring.push(Frame(b"fixture", 80, 60, session.clock.now()))
        item = await session.start("Describe the picture")
        await session.job
        assert session.describe(session.tasks.get(item["task_id"]))["state"] == "done"

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False) as client:
            monkeypatch.setattr("freefall.providers._http.client", lambda *_: client)
            session = Session(cfg)
            try:
                await task(session)
                cfg.max_tokens = 400
                await task(session)
                if change == "session":
                    await session.close()
                    session = Session(cfg)
                elif change == "model":
                    cfg.provider = "openrouter:other"
                elif change == "endpoint":
                    monkeypatch.setattr(cfg, "base_url", lambda _: "https://other.invalid/v1")
                else:
                    monkeypatch.setattr(cfg, "api_key", lambda _: "other")
                await task(session)
            finally:
                await session.close()

    asyncio.run(exercise())
    off = {"enabled": False}
    low = {"effort": "low", "exclude": True}
    assert requests == [
        (off, 600),
        (low, 600 + REASONING_HEADROOM),
        (low, 400 + REASONING_HEADROOM),
        (off, 400),
        (low, 400 + REASONING_HEADROOM),
    ]


def test_a_failed_retry_does_not_change_the_next_planner():
    from freefall.providers.openrouter import ReasoningHint

    hint = ReasoningHint()
    first = provider()
    first.use_session_hint(hint)
    with pytest.raises(ProviderError):
        run(first, [httpx.Response(400, json=MANDATORY), httpx.Response(400, json=MANDATORY)])

    second = provider()
    second.use_session_hint(hint)
    _, (request,) = run(second, [sse("done ok")])
    assert request["reasoning"] == {"enabled": False}


def test_reasoning_off_by_default():
    text, (body,) = run(provider("google/gemini-3.1-flash-lite"), [sse("click 1 2")])
    assert text == "click 1 2"
    assert body["reasoning"] == {"enabled": False}
    assert body["max_tokens"] == 600


def test_mandatory_reasoning_retries_once_at_low_effort_with_headroom():
    p = provider()
    text, (first, second) = run(p, [httpx.Response(400, json=MANDATORY), sse("click 745 560")])
    assert text == "click 745 560"
    assert first["reasoning"] == {"enabled": False}
    assert second["reasoning"] == {"effort": "low", "exclude": True}
    assert second["max_tokens"] == 600 + REASONING_HEADROOM
    assert p.timing.output_tokens == 140
    # Later turns go straight to the working request.
    _, (third,) = run(p, [sse("done ok")])
    assert third["reasoning"] == {"effort": "low", "exclude": True}


def test_other_400s_are_not_retried():
    other = {"error": {"message": "max_tokens is too large", "code": 400}}
    with pytest.raises(ProviderError):
        run(provider(), [httpx.Response(400, json=other)])


def test_a_second_refusal_is_raised_not_looped():
    p = provider()
    with pytest.raises(ProviderError):
        run(p, [httpx.Response(400, json=MANDATORY), httpx.Response(400, json=MANDATORY)])
    assert p.reasoning_required


def test_a_500_mentioning_reasoning_is_not_retried():
    with pytest.raises(ProviderError):
        run(provider(), [httpx.Response(500, json=MANDATORY)])
