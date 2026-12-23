import base64
import asyncio
from types import SimpleNamespace

from freefall.server import windows_ui


def test_windows_tools_use_upstream_view_lifetime(monkeypatch):
    from test_seed_control import desktop
    from freefall.live.seed_agent import MAX_AGE_S

    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct"}) as d:
            a = d.s.live
            events = []
            d.s.desktop = SimpleNamespace(send=lambda event, **data: events.append(data))
            d.s.platform = "windows"
            a._views[-1].frame.t -= MAX_AGE_S + 1
            for tool in ("inspect",):
                d.call(tool, tool)
                assert (await d.result(tool))["error"] == "stale_view"
            assert not d.commands
            await d.picture(2, "blue")
            d.call("fresh", "inspect")
            assert (await d.result("fresh"))["ok"]
            assert [e["status"] for e in events if e.get("kind") == "view"] == ["stale", "ready"]
            assert not d.commands
            d.s.desktop = None

    asyncio.run(run())


def test_windows_new_observation_never_rebases_old_click(monkeypatch):
    from test_seed_control import desktop
    from freefall.live.seed_agent import MAX_AGE_S

    async def run():
        async with desktop(monkeypatch, "drive", capabilities={"seed.direct"}) as d:
            a = d.s.live
            d.s.platform = "windows"
            d.s.desktop = SimpleNamespace(send=lambda *args, **kw: None)
            a._views[-1].frame.t -= MAX_AGE_S + 1
            await d.picture(2, "blue")
            d.call("expired", "cua_run_code", view=1, code="cua.click(60,250);")
            assert (await d.result("expired"))["error"] == "stale_view"
            assert not d.commands
            d.s.desktop = None

    asyncio.run(run())


def test_burst_recovery_stale_packet_and_overflow(monkeypatch):
    from collections import deque
    from unittest.mock import AsyncMock

    async def run():
        events, received = [], []
        agent = SimpleNamespace(
            mic_packets=deque(),
            mic_task=None,
            mic_overflow=False,
            windows_input=SimpleNamespace(push=lambda packet: packet),
            feed_audio=received.append,
        )
        s = SimpleNamespace(live=agent, owner=True, _closed=False, live_stop=AsyncMock())
        monkeypatch.setattr(windows_ui, "_session", s)
        monkeypatch.setattr(windows_ui, "send", lambda event, **kw: events.append(event))
        causes = []

        def record(stage, **kw):
            events.append(stage)
            if stage == "mic_overflow":
                causes.append(kw["reason"])
                assert kw["clocks"]["queue_age"] >= 0

        monkeypatch.setattr(windows_ui, "timeline_mark", record)
        monkeypatch.setenv("STARDIVE_LIVE", "1")

        def push(n):
            windows_ui._receive({"pcm": base64.b64encode(bytes([n]) * 2048).decode()})

        for n in range(12):
            push(n)
        await agent.mic_task
        assert [p[0] for p in received] == list(range(12))
        assert "mic_delayed" in events and "mic_recovered" in events
        s.live_stop.assert_not_awaited()

        agent._generation = 1
        agent.audio_backpressured = lambda size: True
        push(14)
        async with asyncio.timeout(1):
            while "seed_send_wait" not in events:
                await asyncio.sleep(0.001)
        agent.audio_backpressured = None
        agent._generation += 1
        await asyncio.wait_for(agent.mic_task, 1)
        assert len(received) == 12  # takeover invalidates queued speech
        waits = iter([True, True, False])
        agent.audio_backpressured = lambda size: next(waits)
        push(15)
        await asyncio.wait_for(agent.mic_task, 1)
        assert received.pop()[0] == 15 and "seed_send_resume" in events
        agent.mic_packets.append((0, bytes(2048), agent._generation))
        await windows_ui._filter_packets(s, agent)
        await asyncio.sleep(0)
        s.live_stop.assert_awaited_once()
        assert agent.mic_overflow and len(received) == 12

        agent.mic_overflow = False
        for n in range(windows_ui._MIC_LIMIT + 2):
            push(n)
        await asyncio.sleep(0)
        assert s.live_stop.await_count == 2 and not agent.mic_packets and len(received) == 12
        assert events.count("mic_overflow") == 2
        assert causes == ["queue_expired", "queue_full"]

    asyncio.run(run())


def test_windows_audio_pipe_is_bound_to_current_owner(monkeypatch):
    chunks = []
    session = SimpleNamespace(_closed=False, owner=True, live=SimpleNamespace(feed_audio=chunks.append))
    monkeypatch.setattr(windows_ui, "_session", session)
    sample = {"pcm": base64.b64encode(bytes(2048)).decode()}
    monkeypatch.delenv("STARDIVE_LIVE", raising=False)
    windows_ui._receive(sample)
    monkeypatch.setenv("STARDIVE_LIVE", "1")
    session.owner = False
    windows_ui._receive(sample)
    session.owner = True
    windows_ui._receive({"pcm": "!" * 2732})
    windows_ui._receive({"pcm": base64.b64encode(bytes(2049)).decode()})
    windows_ui._receive(sample)
    session._closed = True
    windows_ui._receive(sample)
    assert chunks == [bytes(2048)]


def test_unrelated_receipts_do_not_grant_pending_confirmations(monkeypatch):
    import asyncio

    async def run():
        session = object()
        monkeypatch.setattr(windows_ui, "_session", session)

        def answer(event, id):
            windows_ui._receive({"id": id, "outcome": "verified", "ok": False})

        monkeypatch.setattr(windows_ui, "send", answer)
        assert await windows_ui.ask_ui(session, "other", 1) is False

    asyncio.run(run())


def test_prepare_planner_only_builds_pool(monkeypatch):
    from freefall.providers import _http

    async def run():
        url = "https://example.invalid"
        stages = []
        monkeypatch.setattr(windows_ui, "timeline_mark", stages.append)
        cfg = SimpleNamespace(base_url=lambda vendor: url)
        try:
            await windows_ui.prepare_planner(cfg)
            pool = _http.client(url)._pool
            assert pool and pool.users == 0
            await windows_ui.prepare_planner(cfg)
            assert _http.client(url)._pool is pool
            assert stages == ["planner_pool_start", "planner_pool_ready"] * 2
        finally:
            await _http.aclose_all()

    asyncio.run(run())
