"""The pooled httpx client must not cross event loops.

`_http.client()` reuses an AsyncClient within an event loop and proxy configuration.
The CLI runs several `asyncio.run()` blocks (doctor --ping, bench --provider),
so a client created in one loop used to be handed to the next loop, where
httpx fails with "Event loop is closed" before sending anything.
"""

import asyncio
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from freefall.providers import _http

from freefall.providers._http import _origin, aclose_all, client, post_json, sse_json
from freefall.providers.base import ProviderError


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length", 0)))
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def test_only_loopback_clients_ignore_environment():
    async def check():
        try:
            for host in ("localhost", "127.0.0.2", "[::1]"):
                origin = _origin(f"http://{host}:8080/v1/chat?model=test")
                assert origin == f"http://{host}:8080"
                assert not client(origin).trust_env
            assert client("https://localhost.example.com/v1").trust_env
        finally:
            await aclose_all()

    asyncio.run(check())


def test_loopback_skips_proxy_but_remote_still_uses_it(monkeypatch):
    class Handler(_Handler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length", 0)))
            # A proxy sees an absolute URL; the origin sees just the path.
            body = b'{"proxy":true}' if self.path.startswith("http://") else b'{"proxy":false}'
            if self.path.endswith("/stream"):
                body = b"data: " + body + b"\n\n"
            self.send_response(200)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        local = f"http://127.0.0.1:{server.server_port}"
        for key in ("NO_PROXY", "no_proxy"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("http_proxy", local)

        async def check():
            try:
                assert await post_json(local + "/chat", headers={}, payload={}) == {"proxy": False}
                remote = "http://model.invalid/chat"
                assert await post_json(remote, headers={}, payload={}) == {"proxy": True}
                events = sse_json(local + "/stream", headers={}, payload={}, base_url=local)
                assert [event async for event in events] == [{"proxy": False}]
            finally:
                await aclose_all()

        try:
            asyncio.run(check())
        finally:
            server.shutdown()


def test_new_proxy_takes_effect_without_replaying_or_cutting_off_a_stream(monkeypatch):
    seen = []
    finish = threading.Event()

    class Proxy(_Handler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length", 0)))
            port = self.server.server_port
            seen.append((port, self.path))
            self.send_response(200)
            self.send_header("Connection", "close")
            self.end_headers()
            if self.path.endswith("/stream"):
                self.wfile.write(f'data: {{"port":{port}}}\n\n'.encode())
                self.wfile.flush()
                if finish.wait(5):
                    self.wfile.write(b'data: {"end":true}\n\n')
            else:
                self.wfile.write(f'{{"port":{port}}}'.encode())

    for key in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(key, raising=False)
    with ThreadingHTTPServer(("127.0.0.1", 0), Proxy) as first, ThreadingHTTPServer(("127.0.0.1", 0), Proxy) as second:
        for server in (first, second):
            threading.Thread(target=server.serve_forever, daemon=True).start()
        origin = "http://model.invalid"
        local = f"http://127.0.0.1:{first.server_port}"

        async def exercise():
            monkeypatch.setenv("http_proxy", local)
            direct = client(local)
            active = client(origin)
            events = sse_json(origin + "/stream", headers={}, payload={})
            try:
                assert await anext(events) == {"port": first.server_port}
                assert client(origin) is active
                monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{second.server_port}")
                assert client(local) is direct
                result = await post_json(origin + "/chat", headers={}, payload={})
                assert result == {"port": second.server_port}
                finish.set()
                assert [event async for event in events] == [{"end": True}]
                assert seen == [(first.server_port, origin + "/stream"), (second.server_port, origin + "/chat")]
            finally:
                finish.set()
                await events.aclose()
                await aclose_all()

        try:
            asyncio.run(exercise())
        finally:
            finish.set()
            first.shutdown()
            second.shutdown()


@pytest.mark.parametrize("rotate", [False, True])
def test_cancelled_error_read_retires_only_its_own_pool(monkeypatch, rotate):
    closing, started, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    clients = []
    original = httpx.AsyncClient

    class ErrorBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"error":"unavailable"}'

        async def aclose(self):
            closing.set()
            await asyncio.Future()

    async def send(request):
        if request.method == "POST":
            return httpx.Response(502, stream=ErrorBody())
        if request.url.path == "/peer":
            started.set()
            await release.wait()
        return httpx.Response(200)

    def make(**kwargs):
        transport = httpx.MockTransport(send)
        clients.append(original(transport=transport, **kwargs))
        return clients[-1]

    monkeypatch.setattr(httpx, "AsyncClient", make)
    url = "http://127.0.0.1"

    async def run():
        pool = client(url)
        task = asyncio.create_task(anext(sse_json(url, headers={}, payload={})))
        await closing.wait()
        if rotate:
            await pool.aclose()
        peer = asyncio.create_task(pool.get(url + "/peer"))
        try:
            await started.wait()
            task.cancel("stop")
            with pytest.raises(asyncio.CancelledError, match="stop"):
                await task
            assert not clients[-1].is_closed
            assert (await pool.get(url + "/next")).status_code == 200
            assert len(clients) == 2  # the initial pool and exactly one replacement
        finally:
            release.set()
            await asyncio.gather(peer, return_exceptions=True)
            await aclose_all()
        assert peer.result().status_code == 200
        assert all(c.is_closed for c in clients)

    asyncio.run(asyncio.wait_for(run(), 2))


def test_pooled_client_is_not_reused_across_event_loops():
    with ThreadingHTTPServer(("127.0.0.1", 0), _Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}/v1/chat"

        async def call(previous=None):
            current = client(_origin(url))
            assert current is not previous
            assert await post_json(url, headers={}, payload={"q": 1}) == {"ok": True}
            return current

        try:
            with asyncio.Runner() as first, asyncio.Runner() as second:
                original = None
                try:
                    original = first.run(call())
                    second.run(call(original))
                finally:
                    # The second lookup replaces the cache entry. Keep the
                    # first loop alive until it can close its displaced client.
                    if original is not None:
                        first.run(original.aclose())
                    first.run(aclose_all())
                    second.run(aclose_all())
        finally:
            server.shutdown()


def test_loopback_forms_that_skip_the_proxy():
    from freefall.config import _is_loopback, ws_proxy

    # IPv4-mapped IPv6 and a fully qualified "localhost." are this Mac too.
    for host in (
        "localhost",
        "LOCALHOST.",
        "localhost.",
        "127.0.0.1",
        "127.9.9.9",
        "::1",
        "[::1]",
        "::ffff:127.0.0.1",
        "[::ffff:127.0.0.1]",
    ):
        assert _is_loopback(host), host
    for host in ("", None, "localhost.example.com", "10.0.0.1", "::ffff:10.0.0.1", "8.8.8.8", "example.com."):
        assert not _is_loopback(host), host
    assert ws_proxy("wss://[::ffff:127.0.0.1]:9/v1") is None
    assert ws_proxy("wss://localhost.:9/v1") is None
    assert ws_proxy("wss://api.example/v1") is True

    # httpx clients follow the same rule: no proxy for these hosts.
    async def check():
        try:
            assert not client("http://[::ffff:127.0.0.1]:8080").trust_env
            assert not client("http://localhost.:8080").trust_env
        finally:
            await aclose_all()

    asyncio.run(check())


def test_proxy_exclusions_rotate_only_remote_clients_and_close_retired_pools(monkeypatch):
    # Mock OS proxy changes without relying on the host platform.
    settings = {}
    clients = []
    real = httpx.AsyncClient
    started = asyncio.Event()
    retired = asyncio.Event()

    class ClosingTransport(httpx.MockTransport):
        async def aclose(self):
            retired.set()
            raise httpx.CloseError("failed to close a retired connection")

    async def reply(request):
        if request.url.path == "/hold":
            started.set()
            await asyncio.Event().wait()
        return httpx.Response(200)

    def make_client(**kwargs):
        transport = (ClosingTransport if len(clients) in (1, 2) else httpx.MockTransport)(reply)
        clients.append(real(transport=transport, **kwargs))
        return clients[-1]

    monkeypatch.setattr(_http, "getproxies", lambda: settings)
    monkeypatch.setattr(httpx, "AsyncClient", make_client)

    async def check():
        remote = "https://model.invalid"
        local = "http://127.0.0.1:1234"
        try:
            await client(local).get(local)
            await client(remote).post(remote)
            await client(remote).get(remote)
            assert len(clients) == 2
            assert clients[0].timeout.read == _http.LOCAL_TIMEOUT.read
            assert clients[1].timeout.read == _http.DEFAULT_TIMEOUT.read
            pending = asyncio.create_task(client(remote).post(remote + "/hold"))
            await asyncio.wait_for(started.wait(), 3)
            settings["no"] = "model.invalid"
            await client(local).get(local)
            await client(remote).post(remote)
            assert len(clients) == 3
            assert not any(c.is_closed for c in clients)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            await asyncio.wait_for(retired.wait(), 3)
            retired.clear()
            assert [c.is_closed for c in clients] == [False, True, False]
            settings.clear()
            await client(remote).get(remote)
            await asyncio.wait_for(retired.wait(), 3)
            assert [c.is_closed for c in clients] == [False, True, True, False]
        finally:
            await aclose_all()
        assert all(c.is_closed for c in clients)

    asyncio.run(check())


def test_last_cancelled_stream_does_not_interrupt_retired_pool_cleanup(monkeypatch):
    closing, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Response(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"unused"

        async def aclose(self):
            closing.set()
            await asyncio.Future()

    class Transport(httpx.MockTransport):
        async def aclose(self):
            await release.wait()  # Closing a second idle connection can take another turn.
            finished.set()

    original = httpx.AsyncClient
    transport = Transport(lambda _: httpx.Response(200, stream=Response()))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(transport=transport, **kw))
    url = "http://127.0.0.1"

    async def stream():
        async with client(url).stream("GET", url):
            pass

    async def run():
        task = asyncio.create_task(stream())
        try:
            await closing.wait()
            task.cancel("stop")
            with pytest.raises(asyncio.CancelledError, match="stop"):
                await task
        finally:
            release.set()
            await aclose_all()
        assert finished.is_set()

    asyncio.run(asyncio.wait_for(run(), 2))


def test_invalid_proxy_does_not_expose_its_value(monkeypatch):
    def invalid(**kwargs):
        raise ValueError("Unexpected proxy scheme for private-proxy.invalid")

    async def check():
        target = "https://model.invalid"
        monkeypatch.setattr(httpx, "AsyncClient", invalid)
        try:
            with pytest.raises(ProviderError, match="Invalid HTTP client configuration") as failure:
                await client(target).post(target)
            assert "private-proxy" not in str(failure.value)
        finally:
            await aclose_all()

    asyncio.run(check())


def test_cli_drains_voice_request_before_closing_the_http_pool(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from freefall import cli
    from freefall.types import DisplayGeometry

    from cli_input import record_cli_input

    record_cli_input(monkeypatch)
    entered = asyncio.Event()

    async def wait_for_audio(request):
        entered.set()
        await asyncio.Event().wait()

    async def start_voice(args, cfg, decider, brain, out):
        brain._voice_task = asyncio.create_task(client("https://voice.invalid").post("https://voice.invalid/asr"))
        await asyncio.wait_for(entered.wait(), 3)
        return ""

    # The CLI can exit with speech-to-text still in flight. Use an empty
    # utterance to exercise that exit path without touching a screen or mic.
    mock = httpx.AsyncClient(transport=httpx.MockTransport(wait_for_audio))
    from freefall.act.quartz import RecordingBackend

    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: mock)
    monkeypatch.setattr(cli, "_voice_start", start_voice)
    monkeypatch.setattr("freefall.act.backend.live_backend", lambda: RecordingBackend())
    monkeypatch.setattr("freefall.capture.backends.make_backend", lambda *a: SimpleNamespace(name="fake"))
    monkeypatch.setattr("freefall.capture.displays.pick_display", lambda *_: DisplayGeometry(1, 0, 0, 320, 200, 1))
    monkeypatch.setattr("freefall.capture.capturer.Capturer.start", lambda self: None)
    monkeypatch.setattr("freefall.capture.capturer.Capturer.stop", lambda self: None)
    cfg = cli.Config(provider="fake:scripted", decider="fake", data_dir=str(tmp_path), runs_dir=str(tmp_path / "runs"))
    args = cli.build_parser().parse_args(["run", "--voice-file", "unused.wav"])
    assert asyncio.run(cli._run_async(args, cfg)) == 2
    assert entered.is_set()
    assert mock.is_closed
