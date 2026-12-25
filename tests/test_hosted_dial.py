import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from websockets.asyncio.server import serve
from websockets.exceptions import InvalidStatus

from freefall import raixis_auth as auth
from freefall.skydive.adapters import qwen_realtime as wire
from test_skydive_hosted import MODEL, Socket


@pytest.fixture
def dial(monkeypatch):
    monkeypatch.delenv("RAIXIS_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(auth, "api_base", lambda *args: "https://gateway.invalid")
    monkeypatch.setattr(auth, "get_access_token", lambda **kw: "saved")
    refresh = Mock(return_value=SimpleNamespace(access_token="new"))
    monkeypatch.setattr(auth, "refresh_saved_session", refresh)
    d = SimpleNamespace(
        adapter=wire.QwenRealtimeAdapter("", hosted_session="test"),
        refresh=refresh,
        accounts=[],
        upgrades=[],
        get=[],
        ws=[],
    )
    d.adapter._active_voice_goal = "goal"

    def account(req):
        d.accounts.append(req.headers["authorization"])
        return httpx.Response(
            d.get.pop(0) if d.get else 200, headers={"Retry-After": "9"}, json={"realtime_models": [MODEL]}
        )

    async def connect(url, **kw):
        d.upgrades.append(kw["additional_headers"]["Authorization"])
        if d.ws:
            raise InvalidStatus(SimpleNamespace(status_code=d.ws.pop(0), headers={"Retry-After": "9"}))
        return Socket()

    monkeypatch.setattr(auth, "_http_client", lambda *a, **kw: httpx.Client(transport=httpx.MockTransport(account)))
    monkeypatch.setattr(wire, "hosted_connect", connect)
    return d


@pytest.mark.parametrize("stage", ["get", "ws"])
def test_early_expiry(dial, stage):
    getattr(dial, stage).append(401)
    asyncio.run(dial.adapter.open("prompt"))
    assert dial.accounts == ["Bearer saved", "Bearer new"]
    assert dial.upgrades == (["Bearer saved"] if stage == "ws" else []) + ["Bearer new"]
    dial.refresh.assert_called_once_with(api_base_url="https://gateway.invalid", failed_access_token="saved")


@pytest.mark.parametrize("env", [True, False])
def test_shared_budget(dial, env, monkeypatch):
    if env:
        monkeypatch.setenv("RAIXIS_ACCESS_TOKEN", "external")
    dial.get = [401]
    dial.ws = [401]
    with pytest.raises(wire.HostedError, match="登录"):
        asyncio.run(dial.adapter.open("prompt"))
    assert dial.refresh.call_count == int(not env)
    assert dial.accounts == (["Bearer external"] if env else ["Bearer saved", "Bearer new"])
    assert len(dial.upgrades) == int(not env)


@pytest.mark.parametrize("stage", ["get", "ws"])
@pytest.mark.parametrize("status", [402, 429])
def test_no_retry(dial, status, stage):
    getattr(dial, stage).append(status)
    with pytest.raises(wire.GatewayRefusal) as err:
        asyncio.run(dial.adapter.open("prompt"))
    refusal = err.value
    assert refusal.stage == ("account" if stage == "get" else "upgrade")
    assert refusal.status_code == status and refusal.retry_after_s == 9
    assert refusal.recoverable_goal and not refusal.sent and dial.adapter._active_voice_goal == "goal"
    assert len(dial.accounts) == 1 and len(dial.upgrades) == int(stage == "ws")
    dial.refresh.assert_not_called()


@pytest.mark.parametrize("same_origin", [True, False])
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect(same_origin, status):
    requests = []

    async def run():
        async def handler(ws):
            await ws.close()

        def redirect(conn, req):
            requests.append(req.path)
            if req.path == "/first":
                response = conn.respond(status, "redirect")
                response.headers["Location"] = target
                return response

        async with (
            serve(handler, "127.0.0.1", 0, process_request=redirect) as first,
            serve(handler, "127.0.0.1", 0, process_request=redirect) as second,
        ):

            def url(server):
                return f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"

            target = url(first if same_origin else second) + "/second"
            with pytest.raises(InvalidStatus):
                await wire.ws_connect(
                    url(first) + "/first", additional_headers={"Authorization": "Bearer test"}, proxy=None
                )

    asyncio.run(run())
    assert requests == ["/first"]


def test_direct_401_does_not_refresh(dial, monkeypatch):
    async def connect(url, **kw):
        assert url.startswith("wss://custom.invalid/")
        raise InvalidStatus(SimpleNamespace(status_code=401))

    monkeypatch.setattr(wire, "ws_connect", connect)
    with pytest.raises(wire.ProviderError, match="密钥"):
        asyncio.run(wire.QwenRealtimeAdapter("test", host="custom.invalid").open("prompt"))
    assert not dial.accounts
    dial.refresh.assert_not_called()


@pytest.mark.parametrize("stage", ["handshake", "turn"])
def test_event_refusal(dial, monkeypatch, stage):
    from freefall.skydive.context import ContextManager

    class Rejected(Socket):
        async def recv(self):
            if stage == "turn" and self.events:
                return await super().recv()
            return '{"type":"error","error":{"code":429,"retry_after_s":4}}'

    ws = Rejected()

    async def connect(*args, **kwargs):
        return ws

    monkeypatch.setattr(wire, "hosted_connect", connect)

    async def run():
        await dial.adapter.open("prompt")
        context = ContextManager()
        try:
            async for _ in dial.adapter.stream_turn(context=context, frame=None, user_text="", audio_pcm=bytes(640)):
                pytest.fail("unexpected response")
        finally:
            context.store.close()

    with pytest.raises(wire.GatewayRefusal) as failure:
        asyncio.run(run())
    assert failure.value.stage == stage and failure.value.sent == (stage == "turn")
    assert failure.value.retry_after_s == 4 and ws.closed
    assert len(dial.accounts) == 1
    assert sum(e["type"] == "input_audio_buffer.commit" for e in ws.sent) == int(stage == "turn")
    dial.refresh.assert_not_called()
