import asyncio
from unittest.mock import AsyncMock

import pytest

from test_hosted_tasks import hosted, request, result


@pytest.mark.parametrize(
    "words,op,expected",
    [
        ("帮我打开另一个项目", "replace", "busy"),
        ("现在做到哪了？", "start", "progress"),
        ("不是这个，是旁边那个。", "start", "clarify_target"),
        ("打开刚才那个文件夹。", "start", "clarify_target"),
    ],
)
def test_reject_misrouted_tool_without_cancelling_job(monkeypatch, words, op, expected):
    async def run():
        async with hosted(monkeypatch) as (s, peer, events):
            s.current = s.tasks.add("原始任务", activate=True).id
            old = s.job = asyncio.create_task(asyncio.Event().wait())
            monkeypatch.setattr(s, "start", AsyncMock(return_value={"task_id": 7}))
            request(peer, words, op=op)
            response = await result(peer)
            assert response.get("error") == expected
            assert not old.done()
            s.start.assert_not_called()
            assert any(k in ("say", "error") for k, _ in events)
            assert not s.live.holding_input()

    asyncio.run(run())


def test_newer_final_invalidates_inflight_submission(monkeypatch):
    async def run():
        async with hosted(monkeypatch) as (s, peer, events):
            h = s.live.hosted
            h.heard("打开文档")
            h.begin(True)
            monkeypatch.setattr(s, "start", AsyncMock(return_value={"task_id": 7}))

            async def overlap():
                h.heard("等等，先别打开")

            monkeypatch.setattr(s, "wait_finishing_job", overlap)
            assert not (await h.submit("start"))["ok"]
            s.start.assert_not_called()

    asyncio.run(run())


def test_500_interleavings_do_not_transfer_authority(monkeypatch):
    async def run():
        async with hosted(monkeypatch) as (s, _, _):
            h = s.live.hosted
            start = AsyncMock(return_value={"task_id": 7})
            monkeypatch.setattr(s, "start", start)
            for i in range(500):
                h.clear()
                h.heard(f"打开项目{i}文件夹")
                h.begin(True)
                before = start.await_count

                async def overlap(i=i):
                    if i % 5 == 0:
                        h.clear()
                    elif i % 5 == 1:
                        s._frame_generation += 1
                    elif i % 5 == 2:
                        h.heard("先别执行")
                    elif i % 5 == 3:
                        s.job = asyncio.create_task(asyncio.sleep(0))
                        await s.job
                    else:
                        await asyncio.sleep(0)

                monkeypatch.setattr(s, "wait_finishing_job", overlap)
                reply = await h.submit("start")
                assert reply["ok"] == (i % 5 == 4)
                assert not (await h.submit("start"))["ok"]
                assert start.await_count == before + int(i % 5 == 4)
                if i % 5 == 3:
                    assert reply["error"] == "task_changed"

    asyncio.run(run())
