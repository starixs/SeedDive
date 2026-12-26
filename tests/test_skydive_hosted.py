"""Exercise the actual live.start path without credentials, models or desktop input."""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.frames import Close

from freefall import raixis_auth as auth
from freefall.config import RAIXIS_SEED, Config
from freefall.server.session import LiveStartError
from freefall.skydive.adapters import qwen_realtime as wire
from test_qwen_live_control import Client

MODEL = "qwen3.8-omni-flash-realtime"
SPEC = "raixis-realtime:" + MODEL
DIRECT = "qwen-direct:" + MODEL


class Socket:
    def __init__(self):
        self.events = ["session.created", "session.updated"]
        self.sent = []
        self.closed = False

    async def recv(self):
        event = self.events.pop(0)
        if isinstance(event, Exception):
            raise event
        return json.dumps({"type": event})

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    async def close(self):
        self.closed = True


@pytest.fixture
def gateway(monkeypatch, tmp_path):
    g = SimpleNamespace(token="test-bearer", models=[MODEL], calls=[], accounts=[], error=None, official=True)
    monkeypatch.setattr(auth, "is_official_build", lambda: g.official)
    monkeypatch.setattr(auth, "api_base", lambda *a: "https://gateway.invalid")
    monkeypatch.setattr(auth, "get_access_token", lambda **kw: g.token)
    monkeypatch.setattr(auth, "default_store", lambda: pytest.fail("credential store"))
    monkeypatch.setattr(Config, "api_key", lambda *a: pytest.fail("BYOK lookup"))
    monkeypatch.setenv("STARDIVE_FLYWHEEL_DIR", str(tmp_path / "private"))
    monkeypatch.delenv("STARDIVE_FILTER_MIC", raising=False)

    def account(request):
        assert str(request.url) == "https://gateway.invalid/api/seeddive/v1/account"
        g.accounts.append(request.headers["authorization"].removeprefix("Bearer "))
        return httpx.Response(200, json={"realtime_models": g.models})

    async def connect(url, **kw):
        ws = Socket()
        g.calls.append((url, kw["additional_headers"], ws))
        if isinstance(g.error, InvalidStatus):
            raise g.error
        if g.error:
            ws.events = [g.error]
        return ws

    monkeypatch.setattr(auth, "_http_client", lambda *a, **kw: httpx.Client(transport=httpx.MockTransport(account)))
    monkeypatch.setattr(wire, "hosted_connect", connect, raising=False)
    monkeypatch.setattr(wire, "ws_connect", lambda *a, **kw: pytest.fail("direct socket"))
    g.connect = connect
    g.client = Client("success")
    g.s = g.client.session
    g.s.owner = True
    g.s.cfg.provider = RAIXIS_SEED
    return g


@pytest.mark.parametrize("official", [True, False])
def test_hosted_matches_direct_and_reauthorizes(gateway, monkeypatch, tmp_path, official):
    g = gateway
    g.official = official
    s = g.s
    monkeypatch.setenv("STARDIVE_SKYDIVE_DB", str(tmp_path / "developer.sqlite"))
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-hosted-store-fixture")

    async def turn(agent, socket):
        socket.events.append("response.done")
        async for _ in agent.adapter.stream_turn(
            context=agent.context, frame=SimpleNamespace(b64=lambda: "YWJj"), user_text="test", audio_pcm=bytes(640)
        ):
            pytest.fail("unexpected output")

    async def run():
        assert auth.is_raixis_live_provider(SPEC)
        await s.live_start(SPEC, speak=True)
        agent = s.live
        assert agent.backend.name == SPEC and agent.flywheel is agent.replay is None
        assert g.client.states[-1]["provider"] == SPEC
        # These adapter contract checks need a socket. live.start no longer dials.
        assert not g.calls and not g.accounts
        await agent.adapter.open(agent.context.system_prompt)
        url, headers, ws = g.calls[0]
        assert url == "wss://gateway.invalid/api/seeddive/v1/realtime?model=" + MODEL
        assert headers == {
            **auth.client_headers(),
            "Authorization": "Bearer test-bearer",
            "X-SeedDive-Session-Id": s.voice_session_id,
        }
        assert ws.sent[0]["session"]["modalities"] == ["text"]
        await turn(agent, ws)
        await agent.adapter.close()
        g.token = "new-bearer"
        await agent.adapter.open(agent.context.system_prompt)
        assert ws.closed and g.calls[1][1]["Authorization"] == "Bearer new-bearer"
        assert g.accounts == ["test-bearer", "new-bearer"]
        await s.live_stop()
        assert g.calls[1][2].closed and not (tmp_path / "private").exists()
        assert agent.context.store.path == ":memory:"
        assert not (tmp_path / "developer.sqlite").exists()
        g.models = []
        await s.live_start(SPEC)
        with pytest.raises(wire.HostedError, match="开通"):
            await s.live.adapter.open(s.live.context.system_prompt)
        await s.live_stop()
        assert len(g.calls) == 2
        g.official = False
        monkeypatch.delenv("STARDIVE_FLYWHEEL_DIR")
        monkeypatch.setattr(Config, "api_key", lambda *a: "byok")
        monkeypatch.setattr(wire, "ws_connect", g.connect)
        await s.live_start(DIRECT)
        assert type(s.live) is type(agent)
        assert s.live.context.store.path == str(tmp_path / "developer.sqlite")
        await s.live.adapter.open(s.live.context.system_prompt)
        assert g.calls[-1][1] == {"Authorization": "Bearer byok"}
        await turn(s.live, g.calls[-1][2])
        assert g.calls[-1][2].sent == ws.sent
        await s.live_stop()

    asyncio.run(run())


@pytest.mark.parametrize(
    "case", ["guest", "planner", "logout", "direct", "local", "record", "unknown", "mixed", "str", "missing_id"]
)
def test_denied_before_socket(gateway, case):
    g = gateway
    s = g.s
    s.owner = case != "guest"
    if case == "planner":
        s.cfg.provider = "ark:doubao-seed-2-2-turbo"
    if case == "logout":
        g.token = None
    if case == "missing_id":
        s.voice_session_id = None
    if case == "local":
        s.cfg.stt = "whisper-local:small"
    if case == "mixed":
        g.models = [MODEL, 1]
    if case == "str":
        g.models = MODEL
    spec = {"direct": DIRECT, "unknown": SPEC + "-other"}.get(case, SPEC)
    if case in ("logout", "mixed", "str"):
        # Credential and entitlement checks now run at the first dial.
        asyncio.run(first_request_denied(gateway, "登录" if case == "logout" else "开通"))
        assert not g.calls
        return
    with pytest.raises(LiveStartError) as failure:
        asyncio.run(s.live_start(spec, record_replay=case == "record"))
    assert not g.calls and s.live is None and not g.client.states[-1]["on"]
    for message in (str(failure.value), g.client.states[-1]["error"]):
        assert message and "skydive" not in message.lower() and "seeddive" not in message.lower()


@pytest.mark.parametrize(
    "code,hint",
    [(403, "开通"), (4401, "登录"), (4402, "积分"), (4403, "开通"), (4429, "连接"), (4503, "稍后"), (4510, "拒绝")],
)
def test_gateway_rejection(gateway, capsys, code, hint):
    g = gateway
    g.error = (
        InvalidStatus(SimpleNamespace(status_code=403))
        if code == 403
        else ConnectionClosedError(Close(code, g.token), None, None)
    )
    asyncio.run(first_request_denied(g, hint))
    assert len(g.calls) == 1
    assert g.token not in capsys.readouterr().err + str(g.client.states) + str(g.client.answers)


async def first_request_denied(g, hint):
    await g.s.live_start(SPEC)
    assert not g.calls and not g.accounts
    g.client.frame(1)
    agent = g.s.live
    await agent._run_utterance(bytes(640))
    assert not g.client.commands and agent.adapter._ws is None
    reason = g.client.answers[-1]
    assert hint in reason and "HostedError" not in reason
    assert "skydive" not in reason.lower() and "seeddive" not in reason.lower()
    await asyncio.wait_for(agent.duplex.disconnect, 2)
    assert g.s.live is None and not g.client.states[-1]["on"]
    assert hint in g.client.states[-1]["error"]


def test_windows_filtered_input(gateway, monkeypatch):
    import base64
    import sys

    from freefall.server import windows_ui

    # Exercise routing and cancellation without the optional Windows speech runtime.
    mic = object()

    def live_input(source, *, speaker, notify):
        assert source is mic and speaker == "saved" and notify is windows_ui.send
        return SimpleNamespace(speaker=speaker, push=lambda packet: b"filtered" if packet == bytes(2048) else b"")

    speaker_module = SimpleNamespace(Speaker=lambda saved: "saved" if saved else "session")
    monkeypatch.setitem(sys.modules, "freefall.audio.windows_speaker", speaker_module)
    monkeypatch.setitem(sys.modules, "freefall.audio.windows_frontend", SimpleNamespace(LiveInput=live_input))

    s = gateway.s
    s.desktop = windows_ui
    s.platform = "windows"
    monkeypatch.setenv("STARDIVE_LIVE", "1")
    monkeypatch.setenv("STARDIVE_FILTER_MIC", "1")
    monkeypatch.setenv("STARDIVE_SPEAKER", "saved")
    monkeypatch.setattr(windows_ui, "_session", s)
    monkeypatch.setattr(windows_ui, "take_microphone", lambda: mic)

    async def run():
        await s.live_start(SPEC)
        agent = s.live
        assert agent.windows_input.speaker == "saved"
        received = []
        monkeypatch.setattr(agent, "feed_audio", received.append)
        windows_ui._receive({"pcm": base64.b64encode(bytes(2048)).decode()})
        await agent.mic_task
        assert received == [b"filtered"]
        await s.live_stop()

    asyncio.run(run())


def test_stop_during_upgrade(gateway, monkeypatch):
    s = gateway.s

    async def run():
        started = asyncio.Event()
        release = asyncio.Event()

        async def connect(*args, **kwargs):
            started.set()
            await release.wait()
            return await gateway.connect(*args, **kwargs)

        monkeypatch.setattr(wire, "hosted_connect", connect)
        await s.live_start(SPEC)
        assert not started.is_set()
        gateway.client.frame(1)
        s.live.submit_text("test")
        await asyncio.wait_for(started.wait(), 2)
        await s.live_stop()
        release.set()
        assert not gateway.calls
        assert s.live is None
        assert all(ws.closed for _, _, ws in gateway.calls)

    asyncio.run(run())


def test_active_rejection_has_no_resend(gateway):
    g = gateway

    async def run():
        await g.s.live_start(SPEC)
        assert not g.calls
        await g.s.live.adapter.open(g.s.live.context.system_prompt)
        ws = g.calls[0][2]
        ws.events.append(ConnectionClosedError(Close(4402, g.token), None, None))
        g.client.frame(1)
        await g.s.live._run_utterance(bytes(640))
        assert ws.closed and len(g.calls) == 1
        assert sum(event["type"] == "response.create" for event in ws.sent) == 1
        assert not g.client.commands
        assert "积分" in g.client.answers[-1] and g.token not in str(g.client.answers)
        await g.s.live_stop()

    asyncio.run(run())


def test_prestream_rejection_does_not_reupload(gateway, monkeypatch):
    g = gateway

    async def run():
        g.s.capabilities = {"seed.direct"}
        await g.s.live_start(SPEC)
        assert not g.calls
        await g.s.live.adapter.open(g.s.live.context.system_prompt)
        ws = g.calls[0][2]

        async def reject(raw):
            raise ConnectionClosedError(Close(4403, g.token), None, None)

        monkeypatch.setattr(ws, "send", reject)
        g.client.frame(1)
        agent = g.s.live
        # The lazy pump owns prestreaming, including rejection before commit.
        from test_qwen_direct_session import _pcm24k_tone
        from freefall.audio.silero import SileroDetector

        agent.duplex.gate.detector = SileroDetector(probability=lambda _: 1)
        agent.feed_audio(_pcm24k_tone(200))
        agent.flush_audio()
        async with asyncio.timeout(2):
            while not g.client.answers:
                await asyncio.sleep(0)
        assert ws.closed and len(g.calls) == 1 and "开通" in g.client.answers[-1]
        await g.s.live_stop()

    asyncio.run(run())


@pytest.mark.parametrize(
    "base,expected", [("http://127.0.0.1:8888", None), ("http://[::1]:8888", None), ("https://gateway.invalid", True)]
)
def test_hosted_proxy_policy(gateway, monkeypatch, base, expected):
    opts = {}

    async def connect(url, **kwargs):
        opts.update(kwargs)
        return Socket()

    monkeypatch.setattr(auth, "api_base", lambda: base)
    monkeypatch.setattr(wire, "_authorize", lambda *args: gateway.token)
    monkeypatch.setattr(wire, "hosted_connect", connect)

    async def run():
        adapter = wire.QwenRealtimeAdapter("", hosted_session="test")
        try:
            await adapter.open("test")
            assert opts["proxy"] is expected
        finally:
            await adapter.close()

    asyncio.run(run())
