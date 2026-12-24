import asyncio

import pytest
from brain_host import as_brain_host
from test_hosted_tasks import hosted, until, ASR


@pytest.mark.parametrize(
    "text,match",
    [("允许本次。", True), ("对", False), ("不要允许本次", False), ("允许本次吗", False), ("允许本次", False)],
)
def test_card_needs_live_mic_and_client_decision(monkeypatch, text, match):
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with hosted(monkeypatch, mode="drive") as (s, peer, messages):
            s.platform = None
            s.capabilities = set(s.capabilities) | {"ax.controls"}
            s.current = 3
            s.user_tasks.add(3)
            s.consent = True
            a = s.live
            card = asyncio.create_task(
                s.request("id", "confirm.request", 2, confirm_id="id", cmd_id="step", summary="发送", countdown_s=10)
            )
            await until(lambda: any(k == "confirm.request" for k, _ in messages))
            assert next(d for k, d in messages if k == "confirm.request").get("voice")
            a.note_microphone(78, b"\xff" * 640)
            peer.push(ASR + "started", item_id="fresh")
            peer.push(ASR + "completed", item_id="old" if text == "允许本次" else "fresh", text=text)
            await until(lambda: getattr(a, "_answered_control", False))
            replies = [d for k, d in messages if k == "live.transcript" and d.get("confirm_id")]
            assert bool(replies) == match
            if match:
                assert replies[0]["audio_seq"] == 78
            assert not card.done()
            s.resolve("id", False)
            assert not await card
            assert a.confirmation is None

    asyncio.run(run())
