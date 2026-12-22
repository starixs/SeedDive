import pytest


@pytest.mark.parametrize(
    "received, resumed, status, expected",
    [
        (1.4, 1.6, "opened", True),
        (1.4, 1.6, "missing", None),
        (1.6, 1.6, "opened", False),
        (1.6, 1.6, "missing", False),
    ],
)
def test_directory_deadline_uses_receipt_not_request_resumption(received, resumed, status, expected):
    import asyncio
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from freefall.config import Config
    from freefall.server.screen_directory import ScreenDirectory
    from freefall.server.session import Session

    async def run():
        now = 0.0

        async def send(raw):
            nonlocal now
            query = json.loads(raw)["data"]
            now = received
            data = dict(
                query_id=query["query_id"],
                directory_token="dir_fixture",
                directory_status=status,
                frame=[10, 10],
                elements=[],
                _directory_received_at=0.0,
            )
            await session.receive(json.dumps({"type": "ax.result", "data": data}))
            now = resumed

        session = Session(Config(app_notes=False), ws=SimpleNamespace(send=send))
        session.clock = SimpleNamespace(now=lambda: now)
        frame = SimpleNamespace(width=10, height=10, seq=2)
        brain = SimpleNamespace(
            executor=SimpleNamespace(s=session),
            clock=session.clock,
            cfg=SimpleNamespace(app_response_timeout_s=1.5),
            ring=SimpleNamespace(newest=lambda: frame, wait_for=AsyncMock(return_value=None)),
            _stopping=lambda: False,
            _frames_held_now=lambda: False,
            _seq_at_mutation=1,
            _navigation_changed=lambda: True,
            _progress=lambda **kw: None,
        )
        route = ScreenDirectory(brain)
        route.token = "dir_fixture"
        try:
            assert await route.opened() is expected
            assert not session.pending
        finally:
            await session.close()

    asyncio.run(run())
