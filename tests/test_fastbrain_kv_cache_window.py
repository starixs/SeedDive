"""Offline checks of the fast-brain conversation visible to the realtime peer."""

import asyncio
import base64
from unittest.mock import AsyncMock

import pytest

from freefall.app_notes import AppNotes
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.skydive.adapters import qwen_realtime
from freefall.skydive.context import CompactionPolicy, ContextManager
from test_qwen_live_control import Client
from test_skydive_ws_window import _AUDIO, _Peer, _Turn, _created, _frame, _step


def _audio(events):
    return b"".join(base64.b64decode(e["audio"]) for e in events if e["type"] == "input_audio_buffer.append")


def test_fastbrain_batches_deletes_then_appends_again(monkeypatch):
    peer = _Peer()
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))
    monkeypatch.setenv("QWEN_API_KEY", "offline")

    async def run():
        agent = QwenDirectLiveAgent(Client("success").session, db_path=":memory:")
        ctx = agent.context
        ctx.add_note("sheet=Q4")
        try:
            for step in range(1, 21):
                before = len(peer.sent)
                old = list(peer.live)
                turn, _ = await _step(agent.adapter, ctx, step, receipt=f"ok_{step}")
                ctx.finish_turn(turn, "click 500 500", "ok")
                deleted = [e["item_id"] for e in peer.sent[before:] if e["type"] == "conversation.item.delete"]
                snapshots = [t for t in _created(peer, before) if "[MEMORY SNAPSHOT]" in t]
                if step in (11, 19):
                    # Each historical turn owns text, committed audio/image, and output.
                    assert deleted == old[:-6]
                    assert len(peer.live) == 9
                    assert len(snapshots) == 1 and "sheet=Q4" in snapshots[0]
                    assert snapshots[0].count(f"prev_receipt: ok_{step}") == 1
                else:
                    assert not deleted and not snapshots
            assert not peer.bad_deletes
        finally:
            await agent.close()

    asyncio.run(run())


def test_only_new_failures_and_steering_are_sent_between_snapshots(monkeypatch):
    peer = _Peer()
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))

    async def run():
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=2, prune_high_water=10)
        ctx = ContextManager("sys", policy=CompactionPolicy(max_turns_before_compact=5))
        ctx.record_user_intent("整理表格", source="text")
        ctx.add_note("sheet=Q4")
        try:
            messages = []
            for step in range(1, 10):
                if step in (2, 3, 4, 7):
                    x = 300 if step < 4 else 400
                    ctx.remember_failure("click", f"click {x} 500", "miss", x_norm=x, y_norm=500)
                if step == 5:
                    ctx.record_user_intent("只看左侧", force_steering=True)
                before = len(peer.sent)
                turn, _ = await _step(adapter, ctx, step, receipt=f"r_{step}")
                ctx.remember_action("wait 100", f"r_{step}")
                ctx.finish_turn(turn, "wait 100", "ok")
                messages.append("\n".join(_created(peer, before)))
            assert "avoid=(300,500)" in messages[1] and "avoid=" not in messages[2]
            assert "avoid=(400,500)" in messages[3] and "avoid=(300,500)" not in messages[3]
            assert "只看左侧" in messages[4]
            assert [i for i, m in enumerate(messages, 1) if "[MEMORY SNAPSHOT]" in m] == [6]
            assert messages[5].count("avoid=(300,500)") == messages[5].count("avoid=(400,500)") == 1
            assert all("sheet=Q4" not in m and "avoid=" not in m for m in messages[6:])
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


def test_voice_goal_outlives_first_image_and_reconnect(monkeypatch):
    peer, fresh = _Peer(), _Peer()
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[peer, fresh]))

    async def run():
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=2, prune_high_water=6)
        ctx = ContextManager("sys")
        try:
            for step in range(1, 12):
                before = len(peer.sent)
                await _step(adapter, ctx, step, audio=step == 1)
                if step == 1:
                    original = next(i for i in peer.live if i.startswith("aud_"))
                if step in (7, 11):
                    assert original not in peer.live
                    assert sum(i.startswith("aud_") for i in peer.live) == 3
                    assert _audio(peer.sent[before:]) == _AUDIO
                elif step > 1:
                    assert not any(_audio(peer.sent[before:]))
            await adapter.disconnect_idle()
            await _step(adapter, ctx, 12)
            assert _audio(fresh.sent) == _AUDIO
            assert "WS重连恢复" in "\n".join(_created(fresh))
            assert not peer.bad_deletes
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


@pytest.mark.parametrize("steering_step", [10, 11])
def test_spoken_correction_keeps_order_and_prefix_at_prune(monkeypatch, steering_step):
    peer = _Peer()
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))

    async def run():
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=2, prune_high_water=10)
        ctx = ContextManager("sys", policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=10))
        try:
            await _step(adapter, ctx, 1, audio=True)
            original = next(i for i in peer.live if i.startswith("aud_"))
            for step in range(2, steering_step):
                await _step(adapter, ctx, step)
            before = len(peer.sent)
            ctx.steering = True
            frame = _frame(steering_step)
            ctx.start_turn(user_text="", frame=frame)
            correction = b"\x02\x00" * len(_AUDIO)
            assert await adapter.push_live_audio(correction)
            async for _ in adapter.stream_turn(
                context=ctx, frame=frame, user_text="", audio_pcm=correction, required_prefix_bytes=len(correction)
            ):
                pass
            ctx.steering = False
            sent = peer.sent[before:]
            assert _audio(sent) == correction
            assert sum(e["type"] == "input_audio_buffer.commit" for e in sent) == 1
            if steering_step == 10:
                await _step(adapter, ctx, 11)
            assert original in peer.live
            await _step(adapter, ctx, 12, audio=True)
            assert original in peer.deleted and not peer.bad_deletes
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


def test_long_voice_keeps_full_source_instead_of_replaying_truncated_pcm(monkeypatch):
    peer = _Peer()
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))

    async def run():
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=2, prune_high_water=6)
        ctx = ContextManager("sys")
        try:
            frame = _frame(1)
            ctx.start_turn(user_text="", frame=frame)
            pcm = _AUDIO * 1050  # 21 s exceeds the 20 s recovery buffer.
            async for _ in adapter.stream_turn(context=ctx, frame=frame, user_text="", audio_pcm=pcm):
                pass
            assert _audio(peer.sent) == pcm
            original = next(i for i in peer.live if i.startswith("aud_"))
            before = len(peer.sent)
            for step in range(2, 12):
                await _step(adapter, ctx, step)
            assert not any(_audio(peer.sent[before:]))
            assert original in peer.live
            assert sum(i.startswith("aud_") for i in peer.live) == 4
            await _step(adapter, ctx, 12, audio=True)
            assert original in peer.deleted and not peer.bad_deletes
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


def test_app_notes_follow_current_step_without_system_update(monkeypatch, tmp_path):
    peer, fresh = _Peer([_Turn("done ok") for _ in range(7)]), _Peer([_Turn("done ok")])
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[peer, fresh]))

    async def run():
        client = Client("success")
        session = client.session
        session.cfg.data_dir = str(tmp_path)
        notes = AppNotes.in_data_dir(tmp_path)
        notes.add("Mail", "use signature A")
        notes.add("Notes", "use heading B")
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=2, prune_high_water=6)
        session.state["frontmost_app"] = "Mail"
        agent = session.live = QwenDirectLiveAgent(session, adapter=adapter, db_path=":memory:")
        await agent.start()
        client.frame(1)
        try:
            for app in ("Mail", "Mail", "Notes"):
                session.state["frontmost_app"] = app
                await agent._run_utterance(None, "检查当前画面", text_input=True)
            updates = [e["session"] for e in peer.sent if e["type"] == "session.update"]
            assert len(updates) == 1 and "signature A" not in updates[0]["instructions"]
            texts = _created(peer)
            assert sum("signature A" in t for t in texts) == 1
            assert texts[-1].endswith("use heading B") and "signature A" not in texts[-1]
            assert "heading B" not in agent.context.latest_turn_text()
            session.state["frontmost_app"] = "Finder"
            await agent._run_utterance(None, "检查当前画面", text_input=True)
            assert _created(peer)[-1].endswith("(none)")
            session.state["frontmost_app"] = "Notes"
            for _ in range(3):
                await agent._run_utterance(None, "检查当前画面", text_input=True)
            assert sum(e["type"] == "session.update" for e in peer.sent) == 1
            assert sum("heading B" in t for t in _created(peer)) == 2
            await adapter.disconnect_idle()
            await agent._run_utterance(None, "检查当前画面", text_input=True)
            assert _created(fresh)[-1].endswith("use heading B")
        finally:
            await agent.close()

    asyncio.run(run())
