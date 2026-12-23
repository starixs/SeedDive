import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from freefall.config import RAIXIS_SEED, Config
from freefall.server.session import Session


@pytest.mark.parametrize(
    "provider, message",
    [
        (RAIXIS_SEED, "Task exceeded its time limit"),
        (
            "ollama:fixture",
            "Task exceeded its time limit The model on this computer is too slow: pick a smaller model.",
        ),
    ],
)
def test_session_timeout_reports_a_stopped_task_with_a_timeout_reason(monkeypatch, provider, message):
    monkeypatch.setenv("FREEFALL_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")

    async def run():
        session = Session(Config(max_seconds=0, provider=provider))
        session.platform = "macos"
        session.emit = AsyncMock()
        task = session.tasks.add("offline test", activate=True)
        session.current = task.id

        async def wait_for_model(_):
            await asyncio.Event().wait()

        try:
            await session.plan(SimpleNamespace(run=wait_for_model), task)
            session.emit.assert_any_await("error", code="timeout", message=message)
            assert session.describe(session.tasks.get(task.id))["state"] == "stopped"
            assert session.tasks.notes(task.id) == [message]
            assert session.current is None
            assert session.status == "Listening"
        finally:
            await session.close()

    asyncio.run(run())
