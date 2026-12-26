"""Cross the enqueue/SQLite boundary with synthetic settings and a paused writer."""

import asyncio
import hashlib
import hmac
import json
import threading
import urllib.request

import pytest

from freefall.config import Config
from freefall.server.session import Session
from freefall.skydive.context import CHECKPOINT_VFS_PATH
from test_lane_c_readonly_and_memory import _new_hosted_agent, _RecordingWS
from test_live_write_latency import _agent


@pytest.mark.parametrize("size", [0, 1, 31, 32, 33, 95, 96, 127, 128, 129, 255, 256, 257, 4095, 65536, 183872])
def test_disk_format_compatible_with_existing_records(size, monkeypatch):
    from freefall.skydive import context

    # The original SDENC1 implementation is the independent byte-for-byte
    # oracle. No key derivation, authentication or format change is allowed.
    key, nonce = bytes(range(32)), bytes(range(16))
    content = (bytes(range(256)) * (size // 256 + 1))[:size]
    blocks = (size + 31) // 32
    stream = b"".join(hmac.digest(key, nonce + i.to_bytes(4, "big"), "sha256") for i in range(blocks))
    ciphertext = bytes(a ^ b for a, b in zip(content, stream[:size], strict=True))
    header = b"SDENC1" + nonce
    previous = header + hmac.digest(key, header + ciphertext, "sha256") + ciphertext
    with monkeypatch.context() as fixed:
        fixed.setattr(context.os, "urandom", lambda n: nonce if n == 16 else pytest.fail("unexpected nonce size"))
        assert context.seal_local_bytes(content, key) == previous
    assert context.open_local_bytes(previous, key) == content
    damaged = bytearray(previous)
    damaged[-1] ^= 1
    with pytest.raises(ValueError, match="MAC verification failed"):
        context.open_local_bytes(bytes(damaged), key)


def test_large_write_uses_one_native_batch_for_the_existing_record_format(monkeypatch):
    from freefall.skydive import context

    bulk = hashlib.pbkdf2_hmac
    sizes = []

    def record(*args, **kwargs):
        result = bulk(*args, **kwargs)
        sizes.append(len(result))
        return result

    monkeypatch.setattr(hashlib, "pbkdf2_hmac", record)
    payload = bytes(128 * 1024)
    key = bytes(range(32))
    sealed = context.seal_local_bytes(payload, key)
    assert sizes == [len(payload) - 32]
    monkeypatch.delattr(hashlib, "pbkdf2_hmac")
    assert context.open_local_bytes(sealed, key) == payload


def test_out_of_order_proxy_discovery_cannot_replace_a_newer_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-write-probe")

    async def run():
        agent = _agent(tmp_path)
        await agent.start()
        loop = asyncio.get_running_loop()
        entered, release = asyncio.Event(), threading.Event()
        calls = []
        secret = "synthetic-current-proxy"

        def discover():
            calls.append(1)
            if len(calls) == 1:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(3)
                return {"http": "http://test:retired-credential@localhost"}
            return {"http": "http://test:" + secret + "@localhost"}

        monkeypatch.setattr(urllib.request, "getproxies", discover)
        older = asyncio.create_task(agent._prepare_memory_redaction())
        try:
            async with asyncio.timeout(3):
                await entered.wait()
                await agent._prepare_memory_redaction()
                release.set()
                await older
                agent.context.queue_note("note " + secret)
                assert secret not in agent.context._live_notes
                await agent.context.writes.join()
                assert agent.stats["write_failures"] == 0
        finally:
            release.set()
            await older
            await agent.close()

    asyncio.run(run())


def test_memory_only_writer_never_calls_system_proxy_discovery(tmp_path, monkeypatch):
    loop_thread = threading.get_ident()
    calls = []
    password = "synthetic-mac-proxy"

    def discover():
        calls.append(threading.get_ident() == loop_thread)
        return {"http": "http://demo:" + password + "@localhost"}

    async def run():
        ws = _RecordingWS()
        session = ws.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws)
        session.owner, session.platform = True, "macos"
        agent = session.live = _new_hosted_agent(session)
        monkeypatch.setattr(urllib.request, "getproxies", discover)
        await agent.start()
        ctx = agent.context
        try:
            assert ctx.store.path == ":memory:"
            assert calls and not any(calls)
            calls.clear()
            ctx.queue_goal("find " + password, "active")
            for i in range(25):
                rec = ctx.start_turn(user_text=f"item {i} " + password, frame=None)
                ctx.queue_turn(rec, "click 42 60", "ok")
                ctx.queue_note("note " + password)
                await asyncio.sleep(0)
            await ctx.writes.join()
            assert agent.stats["write_failures"] == 0
            assert ctx.store.table_counts()["history_items"] == 25
            assert all(password not in field for field in [ctx._live_notes, ctx.active_primary_goal_text])
            assert password not in str(ctx.store.list_history(prefix=ctx._prefix))
            assert not any(calls), f"{sum(calls)} OS proxy queries on the live thread"
            assert ctx._disk_executor is None
        finally:
            await agent.close()
        assert ctx._disk_executor is None

    asyncio.run(run())


def test_queued_checkpoint_uses_fresh_settings_and_a_stable_snapshot(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-write-probe")
    secret = 'fixture-value-"two"'
    owner = threading.get_ident()

    async def run():
        agent = _agent(tmp_path)
        await agent.start()
        ctx = agent.context
        producer_json = []
        serialize = json.dumps

        def observe(value, *args, **kwargs):
            if isinstance(value, dict) and "live_actions" in value and "step_counter" in value:
                producer_json.append(threading.get_ident() == owner)
            return serialize(value, *args, **kwargs)

        monkeypatch.setattr(json, "dumps", observe)
        try:
            ctx.queue_goal("look for " + secret, "active")
            ctx.remember_action("click 300 300", "observed " + secret)
            ctx.queue_failure("click", "click 100 160", "missing " + secret)
            ctx._queue_checkpoint()
            # Rotate before the writer ever runs. A later in-memory edit
            # belongs to a different checkpoint and must not slip into this one.
            monkeypatch.setenv("TEST_CHECKPOINT_KEY", secret)
            ctx.remember_action("click 700 700", "later")
            await ctx.writes.join()
            assert not agent.stats["write_failures"]
            raw = ctx.store.read_file(ctx._prefix + CHECKPOINT_VFS_PATH)
            doc = json.loads(raw)
            assert "later" not in str(doc)
            assert doc["primary_goal"]["text"].startswith("look for ")
            assert secret not in str(doc)
            assert "[redacted]" in doc["primary_goal"]["text"]
            assert doc["failures"] and doc["live_actions"]
            assert producer_json and not any(producer_json)
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("memory_only", [False, True])
def test_shutdown_does_not_reenter_proxy_discovery_on_the_live_loop(tmp_path, monkeypatch, memory_only):
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "offline-write-probe")
    owner = threading.get_ident()
    calls = []
    password = "synthetic-last-reply"

    def settings():
        calls.append(threading.get_ident() == owner)
        return {"https": "http://demo:" + password + "@localhost"}

    async def run():
        if memory_only:
            ws = _RecordingWS()
            s = ws.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws)
            s.owner, s.platform = True, "macos"
            agent = s.live = _new_hosted_agent(s)
        else:
            agent = _agent(tmp_path)
        monkeypatch.setattr(urllib.request, "getproxies", settings)
        await agent.start()
        ctx = agent.context
        assert calls and not any(calls)
        calls.clear()
        # Last turn cleanup and the backlog run after stop_stream marks
        # the agent closed. The writer can still have many pending records.
        started = asyncio.Event()

        async def last_turn():
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                ctx.queue_goal("last task " + password, "active")

        agent._active_turn = asyncio.create_task(last_turn())
        await started.wait()
        for i in range(25):
            turn = ctx.start_turn(user_text=f"step {i} {password}", frame=None)
            ctx.queue_turn(turn, "click 20 20", "ok")
            ctx.queue_note(f"status {i}")
        await agent.close()
        assert agent._active_turn.cancelled()
        assert not any(calls), f"{sum(calls)} OS lookups on shutdown"
        assert not agent.stats["write_failures"] and ctx.writes.empty()
        assert ctx._proxy_snapshot is None
        assert password not in ctx.active_primary_goal_text and "[redacted]" in ctx.active_primary_goal_text

    asyncio.run(run())


@pytest.mark.parametrize("shared", [True, False])
def test_native_names_snapshot_handles_large_and_replaced_backings(monkeypatch, shared):
    import weakref
    from types import SimpleNamespace

    import freefall.redact as redaction

    # Model CPython's two views. Use a separate dict in the fallback
    # case so reading a private map unconditionally would miss a key.
    backing = {f"TEST_SETTING_{i}".encode(): b"unused" for i in range(1000)}
    name = "TEST_ROOM_API_KEY"
    backing[name.encode()] = b"first-test-value"
    raw_iters = []

    class Text:
        _data = backing

        def get(self, key, default):
            return backing.get(key.encode(), default.encode()).decode()

    class Binary:
        _data = backing if shared else {}

        def __iter__(self):
            raw_iters.append(True)
            yield from backing

    env, binary = Text(), Binary()
    monkeypatch.setattr(
        redaction, "os", SimpleNamespace(environ=env, environb=binary, name="posix", fsdecode=bytes.decode)
    )
    monkeypatch.setattr(redaction, "_native_views", (weakref.ref(env), weakref.ref(binary)))

    def scrub():
        return redaction.batch_redactor(proxy_snapshot=())("first-test-value next-test-value later-test-value")

    assert scrub() == "[redacted] next-test-value later-test-value"
    backing[name.encode()] = b"next-test-value"
    assert scrub() == "first-test-value [redacted] later-test-value"
    del backing[name.encode()]
    backing[b"DIFFERENT_TOKEN"] = b"later-test-value"
    assert scrub() == "first-test-value next-test-value [redacted]"
    assert len(raw_iters) == (0 if shared else 3)


@pytest.mark.parametrize("with_bytes", [False, True])
def test_missing_or_non_weakref_environment_uses_current_text_mapping(monkeypatch, with_bytes):
    from types import SimpleNamespace

    import freefall.redact as redaction

    text = {"ROOM_TOKEN": "sample-one"}
    platform = SimpleNamespace(name="nt", environ=text)
    if with_bytes:
        platform.environb = {b"UNRELATED": b""}
    monkeypatch.setattr(redaction, "os", platform)
    monkeypatch.setattr(redaction, "_native_views", redaction._native_environment_views())
    assert redaction._native_views is None
    assert redaction.batch_redactor(proxy_snapshot=())("sample-one") == "[redacted]"
    text["ROOM_TOKEN"] = "sample-two"
    assert redaction.batch_redactor(proxy_snapshot=())("sample-one sample-two") == "sample-one [redacted]"


def test_uncredentialed_proxy_lists_do_not_need_url_parsing(monkeypatch):
    import urllib.parse

    import freefall.redact as redaction

    calls = []
    original = urllib.parse.urlsplit

    def tracked(url):
        calls.append(url)
        return original(url)

    monkeypatch.setattr(urllib.parse, "urlsplit", tracked)
    bypass = ",".join(f"node-{i}.example.test" for i in range(500))
    address = "proxy:synthetic%40credential@localhost:1080"
    secrets = redaction._proxy_passwords_from([bypass, "http://localhost:9080", address])
    assert secrets == {"synthetic@credential", "synthetic%40credential"}
    assert calls == ["//" + address]
