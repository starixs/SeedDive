"""Task submission and publication metrics with an in-memory client."""

import asyncio
import time
from types import SimpleNamespace

import pytest

from brain_host import as_brain_host
from freefall.live.seed_trace import safe_fields
from test_hosted_tasks import hosted, request, result
from test_seed_stream import until


@pytest.mark.parametrize("publish_ok", [True, False])
def test_voice_submission_needs_publication_for_a_successful_terminal(monkeypatch, publish_ok):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with hosted(monkeypatch, "dry-run") as (s, peer, events):
            s.platform = "macos"
            now = time.monotonic()
            clock = SimpleNamespace(monotonic=lambda: now)
            monkeypatch.setattr("freefall.server.session.time", clock)
            monkeypatch.setattr("freefall.live.seed_agent.time", clock)

            async def receipt(*args, cmds):
                nonlocal now
                now += 2.0
                return dict(ok=True, observed={"via": "dry-run"}, at=1.0)

            publish = s.publish_tasks

            async def publish_tasks(*args, **kw):
                nonlocal now
                if s.current is None:
                    now += 0.125
                    if not publish_ok:
                        raise OSError("test transport")
                await publish(*args, **kw)

            monkeypatch.setattr(s, "request", receipt)
            monkeypatch.setattr(s, "publish_tasks", publish_tasks)
            request(peer, "向下滚动")
            assert (await result(peer))["ok"]
            if publish_ok:
                await s.job
            else:
                with pytest.raises(OSError):
                    await s.job

            def terminal():
                return [r["cause"] for r in s.live.diagnostics()["flow"] if r.get("phase") == "terminal"]

            await until(terminal)
            assert terminal() == ["done" if publish_ok else "error"]
            data = s.live.diagnostics()
            states = [d["state"] for k, d in events if k == "task.updated"]
            if publish_ok:
                assert states[-1] == "done"
                assert data["client_seconds"]["task_to_feedback"]["p50"] == pytest.approx(0.125)
            else:
                assert "done" not in states
                assert "task_to_feedback" not in data["client_seconds"]
            assert data["recent_tools"][-1] == {"tool": "submit_task", "outcome": "ok"}

    asyncio.run(run())


def test_only_known_voice_labels_are_preserved():
    for cause in ("incomplete", "no_change", "unchecked", "stuck", "max_turns"):
        assert safe_fields({"cause": cause, "tool": "submit_task"}) == {"cause": cause, "tool": "submit_task"}
    assert safe_fields({"cause": "unlisted", "tool": "unlisted", "text": "private"}) == {
        "cause": "other",
        "tool": "other",
    }
