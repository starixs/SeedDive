import asyncio

from freefall.live.seed_trace import EVENTS, safe_fields
from test_hosted_tasks import hosted, request, result
from test_seed_stream import until


def test_voice_diagnostic_schema():
    assert {"local_standby", "voice_reply_timeout", "voice_context_reset", "voice_wake", "voice_task"} <= EVENTS
    assert safe_fields(dict(task_id=3, phase="dispatch", cause="sensitive/path", text="secret")) == dict(
        task_id=3, phase="dispatch", cause="other"
    )


def test_stop_before_frame_has_one_terminal_record(monkeypatch):
    from unittest.mock import AsyncMock
    from freefall.providers.fake import FakeProvider

    async def run():
        async with hosted(monkeypatch) as (s, peer, _):
            monkeypatch.setattr("freefall.server.session.get_provider", lambda *args: FakeProvider(script=[]))
            monkeypatch.setattr(s, "_require_key_async", AsyncMock())
            waiting = asyncio.Event()

            async def fresh(**kw):
                waiting.set()
                await asyncio.Event().wait()

            monkeypatch.setattr(s, "fresh", fresh)
            request(peer, "打开测试文件夹")
            assert (await result(peer))["ok"]
            await until(waiting.is_set)
            await s.stop()
            await asyncio.sleep(0)
            rows = [r for r in s.live.diagnostics()["flow"] if r["event"] == "voice_task"]
            assert [r["phase"] for r in rows] == ["created", "frames", "terminal"]
            assert rows[-1]["cause"] == "stop"
            assert len({r["task_id"] for r in rows}) == 1
            assert "测试" not in str(rows)
            assert s.live.diagnostics()["client_seconds"]["wake_to_ready"]["n"] == 1

    asyncio.run(run())


def test_instant_stop_still_records_one_terminal(monkeypatch):
    async def run():
        async with hosted(monkeypatch) as (s, peer, _):
            s.platform = "macos"
            waiting = asyncio.Event()

            async def fresh(**kw):
                waiting.set()
                await asyncio.Event().wait()

            monkeypatch.setattr(s, "fresh", fresh)
            request(peer, "向下滚动")
            assert (await result(peer))["ok"]
            await until(waiting.is_set)
            await s.stop()
            await asyncio.sleep(0)
            phases = [r["phase"] for r in s.live.diagnostics()["flow"] if r["event"] == "voice_task"]
            assert phases == ["created", "frames", "terminal"]

    asyncio.run(run())
