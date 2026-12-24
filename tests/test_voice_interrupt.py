import asyncio

from freefall.live.base import LiveEvent
from test_hosted_tasks import hosted


def test_interrupt_inside_output_drops_remaining_packets_and_caption(monkeypatch):
    async def run():
        async with hosted(monkeypatch) as (s, _, events):
            agent = s.live
            agent.speak = True
            old = s.job = asyncio.create_task(asyncio.Event().wait())
            sent = []

            async def media(kind, data):
                sent.append(len(data))
                await agent._on_event(LiveEvent("playback_interrupted"))

            monkeypatch.setattr(s, "emit_media", media)
            agent.hosted.buffer_audio(bytes(48000))
            agent.agent_text = "old"
            await agent._on_event(LiveEvent("turn_complete"))
            assert len(sent) == 1 and sent[0] <= 4800
            assert not old.done()
            assert not any(k == "live.transcript" and d["text"] == "old" for k, d in events)

    asyncio.run(run())
