import asyncio

from test_hosted_tasks import hosted


def test_memory_clear_blocks_local_fallback_and_late_task_summary(monkeypatch):
    async def run():
        async with hosted(monkeypatch) as (s, _, _):
            ctx = s.voice_context
            ctx.restore("fixture", False)
            s.set_memory("old-value")
            ctx.remember("assistant", "old-value")
            s._conversation_tasks[71] = ctx.owner
            s.set_memory("")
            assert "old-value" not in ctx.restore("fixture", False)
            assert 71 not in s._conversation_tasks
            ctx.remember("user", "new-value")
            assert "new-value" in ctx.restore("fixture", False)

    asyncio.run(run())


def test_long_history_keeps_latest_correction_and_excludes_old_calls():
    from freefall.live.local_wake import VoiceContext

    ctx = VoiceContext()
    ctx.restore("A", False)
    ctx.remember("user", "old-request")
    for n in range(1000):
        ctx.remember("assistant", f"fixture-response-{n:04d}")
    ctx.remember("typed", "latest-constraint")
    ctx.remember("user", "latest-correction")
    for i in range(100):
        warm = i % 2 == 0
        recent = ctx.restore("A", warm)
        assert "old-request" not in recent
        assert "latest-constraint" in recent
        assert ("latest-correction" in recent) is not warm
    assert not ctx.restore("B", False)
    assert not ctx.restore("A", False)
