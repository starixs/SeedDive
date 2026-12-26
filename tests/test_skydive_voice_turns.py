"""Exercise cancellation between a streamed action and its local receipt."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from freefall.audio import local_speech
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.skydive.adapters import qwen_realtime
from test_qwen_direct_session import _pcm24k_tone
from test_qwen_live_control import Client, speech_gate
from test_skydive_wire_observer import CREATED, UPDATED, Socket


@pytest.mark.parametrize("observe", [True, False])
def test_correction_during_receipt_does_not_wait_for_old_websocket_close(monkeypatch, observe):
    async def run():
        blocked, answered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        old = Socket(
            CREATED,
            UPDATED,
            '{"type":"input_audio_buffer.committed","item_id":"first"}',
            '{"type":"conversation.item.input_audio_transcription.completed","item_id":"first","transcript":"点击这里"}',
            '{"type":"response.text.delta","delta":"click 500 500\\n"}',
            '{"type":"response.text.delta","delta":"click 100 100\\n"}',
        )
        new = Socket(
            CREATED,
            UPDATED,
            '{"type":"response.text.delta","delta":"done corrected\\n"}',
            '{"type":"response.done","response":{"status":"completed"}}',
        )

        async def slow_close():
            blocked.set()
            await release.wait()

        class Desktop(Client):
            async def send(self, raw):
                await super().send(raw)
                if "corrected" in self.answers:
                    answered.set()

        # The old response stays open while its first command waits for a
        # receipt. A finite iterator raises StopIteration as soon as the new
        # independent reader drains both deltas, simulating a failed response.
        incoming = asyncio.Queue()
        for message in old.incoming:
            incoming.put_nowait(message)
        old.recv = incoming.get
        old.close.side_effect = slow_close
        connect = AsyncMock(side_effect=[old, new])
        monkeypatch.setattr(qwen_realtime, "ws_connect", connect)
        monkeypatch.setattr(local_speech, "is_bundled", lambda _: False)
        client = Desktop("takeover")  # Keep first input awaiting a receipt.
        adapter = qwen_realtime.QwenRealtimeAdapter("offline")
        if observe:
            adapter.wire_observer = lambda *_: None
        agent = client.session.live = QwenDirectLiveAgent(
            client.session, adapter=adapter, db_path=":memory:", audio_gate=speech_gate()
        )
        await agent.start()
        client.frame(1)
        waits = [asyncio.create_task(event.wait()) for event in (blocked, answered)]
        try:
            async with asyncio.timeout(3):
                agent.feed_audio(_pcm24k_tone(360) + bytes(48000))
                await client.sent.wait()
                agent.feed_audio(_pcm24k_tone(400) + bytes(48000))
                await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                assert not blocked.is_set(), "the cancelled socket waited for the peer"
                assert answered.is_set()
            assert client.commands == ["click 320 200"]
            assert client.answers == ["corrected"]
            assert connect.await_count == 2
            old.transport.abort.assert_called_once()
            assert sum(json.loads(x)["type"] == "response.create" for k, x in new.wire if k == "send") == 1
        finally:
            release.set()
            for task in waits:
                task.cancel()
            await asyncio.gather(*waits, return_exceptions=True)
            await agent.close()
        new.transport.abort.assert_not_called()
        new.close.assert_awaited_once()

    asyncio.run(run())
