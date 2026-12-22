"""Routing regressions at the session boundary, before app-name shortening."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from brain_host import as_brain_host
from freefall.types import Frame
from test_completion_feedback import listing
from test_typed_element_receipt import session


@pytest.mark.parametrize("mode", ["guide", "dry-run", "drive", "background"])
@pytest.mark.parametrize(
    "task,rows,planned",
    [
        ("打开蚯蚓 APP", ["蚯蚓APP", "蚯蚓APP.txt"], True),
        ("打开蚯蚓APP", ["蚯蚓APP"], True),
        ("打开Star Dive", ["Star Dive"], True),
        ("打开蚯蚓 APP", ["蚯蚓APP", "蚯蚓App"], True),
        ("打开Safari应用", ["Safari"], False),
        ("打开Safari", ["Safari.txt"], False),
        ("open https://example.com", ["https://example.com"], False),
        ("打开蚯蚓 APP", ["蚯蚓APP.txt"], False),
    ],
)
def test_open_route_uses_the_original_request(monkeypatch, mode, task, rows, planned):
    as_brain_host(monkeypatch, "macos")

    async def run():
        s = await session()
        try:
            s.mode = mode
            s.modes = {mode}
            s.platform = "macos"
            s.consent = True
            frame = s.ring.push(Frame(b"finder", 1280, 831, s.clock.now()))
            s.elements.put(listing(frame.seq, "Home", rows))
            s.start_instant = Mock()
            s.plan = AsyncMock()
            monkeypatch.setattr("freefall.server.session.scripted", lambda _: False)
            await s.start(task)
            if planned:
                s.start_instant.assert_not_called()
                await s.job
                assert s.plan.await_args.args[1].title == task
            else:
                s.start_instant.assert_called_once()
                s.plan.assert_not_called()
        finally:
            await s.close()

    asyncio.run(run())
