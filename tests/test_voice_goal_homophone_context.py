"""Tests for voice-ASR homophone context tagging vs typed-text goals."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

from websockets.exceptions import ConnectionClosed
from websockets.frames import Close

from freefall.skydive.adapters import qwen_realtime
from freefall.skydive.context import CompactionPolicy, ContextManager

from tests.test_skydive_ws_window import _Peer, _Turn, _created, _step


def test_live_snapshot_tags_voice_goal_as_asr_homophone_hint_but_not_text_goal():
    voice_ctx = ContextManager("sys")
    try:
        voice_ctx.record_user_intent("帮我找一下红波", step_id=1, source="voice")
        voice_snap = voice_ctx.live_snapshot(include_goal=True)
        assert "Primary goal (step 1, voice ASR; spoken names may be homophones): 帮我找一下红波" in voice_snap
        assert (
            "Primary goal (step 1, voice ASR; spoken names may be homophones): 帮我找一下红波"
            in voice_ctx.build_recovery_packet()
        )
        # Ensure _snapshot_memory_key still treats Primary goal as durable.
        assert qwen_realtime._snapshot_memory_key(voice_snap)
    finally:
        voice_ctx.store.close()

    text_ctx = ContextManager("sys")
    try:
        text_ctx.record_user_intent("帮我找一下洪波", step_id=1, source="text")
        text_snap = text_ctx.live_snapshot(include_goal=True)
        assert "Primary goal (step 1): 帮我找一下洪波" in text_snap
        assert "voice ASR" not in text_snap
        assert "homophones" not in text_snap
    finally:
        text_ctx.store.close()


def test_qwen_realtime_pins_text_goal_distinct_from_voice_goal_and_preserves_pruning(monkeypatch):
    peer = _Peer([_Turn() for _ in range(8)])
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))

    async def run():
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=2)
        ctx = ContextManager("sys", policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=10))
        try:
            # Typed-text goal: must pin as [Active text goal], never [Active voice goal].
            ctx.record_user_intent("帮我找一下洪波", step_id=1, source="text")
            adapter._active_voice_goal = ctx.active_primary_goal_text
            for step in range(1, 5):
                turn, _ = await _step(adapter, ctx, step, audio=False, receipt="ok")
                ctx.finish_turn(turn, "click 500 500", "ok")

            created = _created(peer)
            assert created.count("[Active text goal]: 帮我找一下洪波") == 1
            assert not any(t.startswith("[Active voice goal]:") for t in created)
            # Pinned text goal item must remain live across pruning (not deleted).
            assert any("[Active text goal]: 帮我找一下洪波" in str(v.get("content", "")) for v in peer.live.values())
            assert not peer.bad_deletes

            # Switching from text goal to voice goal with identical text must re-pin as [Active voice goal].
            ctx.record_user_intent("帮我找一下洪波", step_id=5, source="voice", force_new_goal=True)
            adapter._active_voice_goal = ctx.active_primary_goal_text
            adapter._active_voice_source_in_window = False
            turn5, _ = await _step(adapter, ctx, 5, audio=False, receipt="ok")
            ctx.finish_turn(turn5, "click 500 500", "ok")

            created_after = _created(peer)
            assert "[Active voice goal]: 帮我找一下洪波" in created_after
            assert any("[Active voice goal]: 帮我找一下洪波" in str(v.get("content", "")) for v in peer.live.values())
            assert not any(
                "[Active text goal]: 帮我找一下洪波" in str(v.get("content", "")) for v in peer.live.values()
            )
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


def test_voice_reconnect_recovery_packet_carries_asr_homophone_hint(monkeypatch):
    sock1 = _Peer(
        [
            _Turn(transcript="帮我在飞书找一下红波"),
            _Turn(drop=ConnectionClosed(Close(1011, "drop"), None)),
        ]
    )
    sock2 = _Peer([_Turn(reply="done 已打开洪波的聊天")])
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[sock1, sock2]))

    async def run():
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=2)
        ctx = ContextManager("sys", policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=10))
        try:
            ctx.record_user_intent("帮我在飞书找一下红波", step_id=1, source="voice")
            adapter._active_voice_goal = ctx.active_primary_goal_text
            t1, _ = await _step(adapter, ctx, 1, audio=False)
            ctx.finish_turn(t1, "click 200 100", "dispatched_check_new_frame")
            try:
                await _step(adapter, ctx, 2, audio=False)
            except ConnectionClosed:
                pass

            t3, reply = await _step(adapter, ctx, 3, audio=False, receipt="error:drop")
            assert reply == "done 已打开洪波的聊天"
            s2_text = "\n".join(_created(sock2))
            assert "[Active voice goal]: 帮我在飞书找一下红波" in s2_text
            assert "Primary goal (step 1, voice ASR; spoken names may be homophones): 帮我在飞书找一下红波" in s2_text
            assert t3.step_id == 3
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())
