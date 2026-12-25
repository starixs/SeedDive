"""Behavior tests for WS reconnect/30s-idle/restart recovery, steering protection, snapshot keys, and load_history."""

from __future__ import annotations

import asyncio
from contextlib import closing
from unittest.mock import AsyncMock

from websockets.exceptions import ConnectionClosed
from websockets.frames import Close

from freefall.skydive.adapters import qwen_realtime
from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter, _snapshot_memory_key
from freefall.skydive.audio import CHUNK_BYTES
from freefall.skydive.context import ColdMemoryStore, CompactionPolicy, ContextManager, workspace_scope_key
from test_skydive_ws_window import _Peer, _Turn, _created, _frame, _step

_AUDIO = b"\x01\x00" * (CHUNK_BYTES // 2)


def test_session_update_omits_input_audio_transcription(monkeypatch):
    """QwenRealtimeAdapter uses native audio-in / text-out without upstream ASR transcription."""
    peer = _Peer([_Turn(reply="done ok")])
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))

    async def run():
        adapter = QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        ctx = ContextManager("sys")
        try:
            await _step(adapter, ctx, 1, audio=True)
            await adapter.update_system_prompt("sys v2")
            updates = [ev for ev in peer.sent if ev.get("type") == "session.update"]
            assert len(updates) == 2
            for upd in updates:
                session_cfg = upd["session"]
                assert session_cfg["modalities"] == ["text"]
                assert session_cfg["input_audio_format"] == "pcm16"
                assert session_cfg["turn_detection"] is None
                assert "input_audio_transcription" not in session_cfg
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


def test_ws_forced_drop_and_idle_disconnect_recover_full_context(monkeypatch):
    """Forced WS drop or 35s idle disconnect resumes primary goal, steering, compacted summary, actions, and failures."""
    drop = ConnectionClosed(Close(1006, "network drop"), None)
    sock1 = _Peer(
        [
            _Turn(),
            _Turn(reply="click 300 400"),
            _Turn(reply="click 300 320"),
            _Turn(reply="click 300 320", drop=drop, drop_after_delta=True),
        ]
    )
    sock2 = _Peer([_Turn(reply="click 420 500"), _Turn(reply="wait 100")])
    sock3 = _Peer([_Turn(reply="done 已导出")])
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[sock1, sock2, sock3]))

    async def run():
        adapter = QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        ctx = ContextManager("sys", policy=CompactionPolicy(max_hot_images=1, max_turns_before_compact=2))
        try:
            ctx.record_user_intent("帮我把飞书 Q4 报价表导出 PDF", step_id=1, source="text")
            adapter._active_voice_goal = ctx.active_primary_goal_text
            t1, _ = await _step(adapter, ctx, 1, audio=False)
            ctx.remember_action("click 500 500", "dispatched_check_new_frame")
            ctx.finish_turn(t1, "click 500 500", "dispatched_check_new_frame")

            t2, _ = await _step(adapter, ctx, 2, receipt="dispatched_check_new_frame")
            ctx.remember_failure("click", "click 300 400", "effect_unknown", x_norm=300, y_norm=400, x_px=192, y_px=160)
            ctx.finish_turn(t2, "click 300 400", "click->effect_unknown")

            # Mid-task steering must NOT overwrite the primary goal.
            ctx.steering = True
            ctx.record_user_intent("点上面那个", step_id=3, source="voice", force_steering=True)
            t3, _ = await _step(adapter, ctx, 3, audio=True, receipt="click->effect_unknown")
            ctx.steering = False
            ctx.finish_turn(t3, "click 300 320", "dispatched_check_new_frame")
            assert ctx.compactions >= 1

            # Step 4 drops unexpectedly mid-stream.
            try:
                await _step(adapter, ctx, 4, receipt="dispatched_check_new_frame")
            except ConnectionClosed:
                pass
            assert sock1.closed == 1

            # Reconnect on sock2: step 5 immediately gets primary goal + steering + compacted summary + failure avoid zone.
            t5, _ = await _step(adapter, ctx, 5, receipt="error:drop")
            ctx.finish_turn(t5, "click 420 500", "dispatched_check_new_frame")
            s2_texts = "\n".join(_created(sock2))
            assert "[Active text goal]: 帮我把飞书 Q4 报价表导出 PDF" in s2_texts
            assert "点上面那个" in s2_texts
            assert "Compacted summary" in s2_texts
            assert "Failed actions & avoid zones" in s2_texts and "avoid=(300,400)" in s2_texts
            assert "16px" not in s2_texts

            # Simulate 35s idle disconnect cleanly retiring socket while preserving context.
            await adapter.disconnect_idle()
            assert sock2.closed == 1 and adapter._ws is None

            # Resuming on sock3 restores full context immediately on first turn.
            _, reply = await _step(adapter, ctx, 6, receipt="dispatched_check_new_frame")
            assert reply == "done 已导出"
            s3_texts = "\n".join(_created(sock3))
            assert "[Active text goal]: 帮我把飞书 Q4 报价表导出 PDF" in s3_texts
            assert "点上面那个" in s3_texts
            assert "Compacted summary" in s3_texts
            assert "avoid=(300,400)" in s3_texts
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


def test_process_restart_hydrates_sqlite_and_reinjects_on_first_ws_turn(monkeypatch, tmp_path):
    """After process exit & restart, hydrated ContextManager injects full recovery packet on turn 1 of fresh WS."""
    db_path = tmp_path / "restart.sqlite"
    key = b"R" * 32
    scope = workspace_scope_key("restart-user")

    sock1 = _Peer([_Turn(), _Turn(reply="click 200 200")])
    sock2 = _Peer([_Turn(reply="done 续接完成")])
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[sock1, sock2]))

    async def run():
        # Process 1
        with closing(ColdMemoryStore(db_path, encrypt=True, encryption_key=key, reuse_frames=True)) as store1:
            ctx1 = ContextManager(
                "sys",
                policy=CompactionPolicy(max_hot_images=1, max_turns_before_compact=2),
                store=store1,
                scope_key=scope,
            )
            ad1 = QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
            try:
                ctx1.record_user_intent("整理周报并发送给研发群", step_id=1, source="text")
                ad1._active_voice_goal = ctx1.active_primary_goal_text
                t1, _ = await _step(ad1, ctx1, 1, audio=False)
                ctx1.add_note("目标群=研发周报群")
                ctx1.remember_action("click 100 100", "dispatched_check_new_frame")
                ctx1.finish_turn(t1, "click 100 100", "dispatched_check_new_frame")
                t2, _ = await _step(ad1, ctx1, 2, receipt="dispatched_check_new_frame")
                ctx1.remember_failure("click", "click 200 200", "stale_target", x_norm=200, y_norm=200)
                ctx1.finish_turn(t2, "click 200 200", "click->stale_target")
            finally:
                await ad1.close()

        # Process 2 (fresh store, fresh ContextManager, fresh QwenRealtimeAdapter)
        with closing(ColdMemoryStore(db_path, encrypt=True, encryption_key=key, reuse_frames=True)) as store2:
            ctx2 = ContextManager("sys", store=store2, scope_key=scope)
            ad2 = QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
            try:
                _, reply = await _step(ad2, ctx2, ctx2.step_count + 1, text="继续刚才的任务")
                assert reply == "done 续接完成"
                s2 = "\n".join(_created(sock2))
                assert "[Active text goal]: 整理周报并发送给研发群" in s2
                assert "目标群=研发周报群" in s2
                assert "stale_target" in s2 and "avoid=(200,200)" in s2
            finally:
                await ad2.close()

    asyncio.run(run())


def test_ten_step_ws_session_preserves_primary_goal_across_three_steering_utterances(monkeypatch):
    """10-step WS session with 3 steering voice phrases keeps step-1 PrimaryGoal intact at step 10."""
    steering = {3: "点上面那个", 6: "换左边", 8: "再往下滑一点"}
    turns = [_Turn() for _ in range(10)]
    peer = _Peer(turns)
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))

    async def run():
        adapter = QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        ctx = ContextManager("sys", policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=5))
        try:
            ctx.record_user_intent("打开报价表并导出十月汇总", step_id=1, source="text")
            adapter._active_voice_goal = ctx.active_primary_goal_text
            for i in range(10):
                is_steer = i in steering
                if is_steer:
                    ctx.steering = True
                    ctx.record_user_intent(steering[i], step_id=i + 1, source="voice", force_steering=True)
                t, _ = await _step(adapter, ctx, i + 1, audio=is_steer, receipt=f"ok_{i}")
                ctx.steering = False
                ctx.finish_turn(t, "click 500 500", "ok")
            assert ctx.primary_goal is not None
            assert ctx.primary_goal.text == "打开报价表并导出十月汇总"
            assert [n.text for n in ctx.steering_notes] == ["点上面那个", "换左边", "再往下滑一点"]
            assert adapter._active_voice_goal == "打开报价表并导出十月汇总"
            assert any("打开报价表并导出十月汇总" in str(v.get("content", "")) for v in peer.live.values())
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


def test_snapshot_key_never_locks_actions_and_handles_aba_transition(monkeypatch):
    """Actions-only snapshot key updates per action (no constant '[actions]' lock); A->B->A refreshes."""
    snap1 = "[MEMORY SNAPSHOT]\nPrior actions and receipts (reference only):\n[step 1] click 100 100 -> ok"
    snap2 = (
        "[MEMORY SNAPSHOT]\nPrior actions and receipts (reference only):\n"
        "[step 1] click 100 100 -> ok\n[step 2] click 200 200 -> ok"
    )
    assert _snapshot_memory_key(snap1) != "[actions]"
    assert _snapshot_memory_key(snap1) != _snapshot_memory_key(snap2)

    # A -> B -> A task transition inside a 4-turn WS window must refresh on step B AND when returning to A.
    peer = _Peer([_Turn() for _ in range(8)])
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))

    async def run():
        adapter = QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        ctx = ContextManager("sys")
        ctx.set_task("t1", "state-A")
        try:
            snaps: list[tuple[int, str]] = []
            for step in range(8):
                if step == 6:
                    ctx.set_task("t1", "state-B")
                elif step == 7:
                    ctx.set_task("t1", "state-A")
                before = len(peer.sent)
                await _step(adapter, ctx, step + 1)
                snaps.extend((step, txt) for txt in _created(peer, before) if "[MEMORY SNAPSHOT]" in txt)
            snap_steps = [s for s, _ in snaps]
            assert 5 in snap_steps  # first prune with state-A
            assert 6 in snap_steps  # immediate update to state-B
            assert 7 in snap_steps  # A -> B -> A MUST refresh back to state-A!
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


def test_ws_load_history_includes_text_anchor_and_step_index(monkeypatch):
    """WS load_history prepends [Recalled history frame step=N] text anchor alongside the recalled image."""
    peer = _Peer([_Turn(reply="click 100 100"), _Turn(reply="done recalled")])
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))

    async def run():
        adapter = QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        ctx = ContextManager("sys")
        try:
            f1 = _frame(1)
            t1 = ctx.start_turn(user_text="step 1", frame=f1)
            async for _ in adapter.stream_turn(context=ctx, frame=f1, user_text="step 1"):
                pass
            ctx.finish_turn(t1, "click 100 100", "ok")

            recalled = ctx.recall_frame(1)
            assert recalled is not None
            f2 = _frame(2)
            ctx.start_turn(user_text="", frame=f2, recalled_frame=recalled)
            before = len(peer.sent)
            async for _ in adapter.stream_turn(context=ctx, frame=f2, user_text="", recalled_frame=recalled):
                pass
            created_texts = "\n".join(_created(peer, before))
            assert "[Recalled history frame step=1]" in created_texts
            imgs = [ev["image"] for ev in peer.sent[before:] if ev.get("type") == "input_image_buffer.append"]
            assert len(imgs) == 2 and imgs[0] == recalled.b64() and imgs[1] == f2.b64()
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


def test_qwen_direct_recoverable_error_and_idle_disconnect_preserve_goal(monkeypatch):
    """QwenDirectLiveAgent preserves PrimaryGoal across recoverable WS errors, post-ASR drops, and automatic idle disconnect."""
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from test_qwen_live_control import Client

    class SignalingPeer(_Peer):
        def __init__(self, turns):
            super().__init__(turns)
            self.closed_event = asyncio.Event()

        async def close(self) -> None:
            await super().close()
            self.closed_event.set()

    drop = ConnectionClosed(Close(1006, "transient drop"), None)
    sock1 = SignalingPeer([_Turn(reply="click 500 500", transcript="导出财务明细"), _Turn(drop=drop)])
    sock2 = SignalingPeer([_Turn(reply="ask 请确认时间范围")])
    sock3 = SignalingPeer([_Turn(reply="done 闲置后续接")])
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[sock1, sock2, sock3]))

    async def run():
        client = Client("success")
        s = client.session
        adapter = QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        agent = s.live = QwenDirectLiveAgent(
            s,
            adapter=adapter,
            heartbeat_s=0.1,
            idle_disconnect_s=0.05,
            db_path=":memory:",
        )
        await agent.start()
        client.frame(1)
        try:
            # 1. Turn 1 sets primary goal "导出财务明细", then step 2 drops with ConnectionClosed.
            await agent._run_utterance(None, "导出财务明细", text_input=True)
            assert agent.stats["last_error"] == "ConnectionClosed"
            assert adapter._active_voice_goal == "导出财务明细"

            # 2. Next turn reconnects on sock2, gets PrimaryGoal + real usage, and finishes with `ask` (still active).
            #    Idle timer arms AUTOMATICALLY at end of turn (never manually triggered!).
            await agent._run_utterance(None, "继续刚才的导出", text_input=True)
            s2 = "\n".join(_created(sock2))
            assert "[Active text goal]: 导出财务明细" in s2
            assert agent.context._observed_usage is not None

            # Wait deterministically on sock2's close event instead of blind sleeping.
            await asyncio.wait_for(sock2.closed_event.wait(), timeout=1.0)
            assert adapter._ws is None and sock2.closed == 1

            # 3. Resuming after automatic idle disconnect restores PrimaryGoal on sock3.
            await agent._run_utterance(None, "继续检查导出结果", text_input=True)
            s3 = "\n".join(_created(sock3))
            assert "[Active text goal]: 导出财务明细" in s3
        finally:
            await agent.close()

    asyncio.run(run())


def test_barge_in_steering_preserves_primary_goal(monkeypatch):
    """Non-stop voice barge-in steering never erases an active PrimaryGoal."""
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from test_qwen_live_control import Client

    sock_b1 = _Peer([_Turn(reply="click 500 500"), _Turn(reply="wait 500")])
    sock_b2 = _Peer([_Turn(reply="done 已按微调完成")])
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[sock_b1, sock_b2]))

    async def run_barge():
        client = Client("success")
        s = client.session
        adapter = QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.1, idle_disconnect_s=None)
        await agent.start()
        client.frame(1)
        try:
            orig_stream = adapter.stream_turn
            step_n = 0

            async def interrupt_on_step2(**kw):
                nonlocal step_n
                step_n += 1
                if step_n == 2:
                    agent._interrupt_for_voice(stop=False)
                async for d in orig_stream(**kw):
                    yield d

            monkeypatch.setattr(adapter, "stream_turn", interrupt_on_step2)
            await agent._run_utterance(None, "帮我整理年度报表", text_input=True)
            assert agent.context.primary_goal is not None
            assert agent.context.primary_goal.text == "帮我整理年度报表"
            assert agent.context.primary_goal.status == "paused"

            # Next barge-in steering keeps PrimaryGoal intact across WS reconnect.
            agent._cancel_event.clear()
            agent.context.steering = True
            agent.context.record_user_intent("点上面那个", source="voice", force_steering=True, persist=False)
            await agent._run_utterance(
                bytes(640), "[语音纠正] 点上面那个", interrupted=True, local_transcript="点上面那个"
            )
            agent.context.steering = False
            assert agent.context.primary_goal.text == "帮我整理年度报表"
            assert [n.text for n in agent.context.steering_notes] == ["点上面那个"]
            assert "帮我整理年度报表" in "\n".join(_created(sock_b2))
        finally:
            await agent.close()

    asyncio.run(run_barge())


def test_new_voice_turn_clears_stale_text_goal_before_disambiguation_choice(monkeypatch):
    """Starting a fresh voice turn clears any prior text goal (even with pending options) so choices never resume it."""
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from test_qwen_live_control import Client

    peer = _Peer(
        [
            _Turn(reply="ask 要发送哪份财务表格？ | Q3 | Q4"),
            _Turn(reply="ask 要操作哪个窗口？ | 飞书 | 浏览器"),
            _Turn(reply="done 已打开飞书"),
        ]
    )
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))

    async def run():
        client = Client("success")
        s = client.session
        adapter = QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.1, idle_disconnect_s=None)
        await agent.start()
        client.frame(1)
        try:
            await agent._run_utterance(None, "整理旧的财务表格", text_input=True)
            assert agent.context.primary_goal is not None
            assert agent._pending_ask_options == ["Q3", "Q4"]
            await agent._run_utterance(bytes(640))
            assert agent.context.primary_goal is None
            assert agent._pending_ask_options == ["飞书", "浏览器"]
            before = len(peer.sent)
            await agent._run_utterance(None, "飞书", text_input=True)
            created_choice = "\n".join(_created(peer, before))
            assert "整理旧的财务表格" not in created_choice
            assert "[用户已选择目标: 飞书] 请直接继续完成刚才的请求。" in created_choice
        finally:
            await agent.close()

    asyncio.run(run())


def test_new_voice_turn_mentioning_old_option_in_new_request_clears_stale_goal(monkeypatch):
    """A new voice request mentioning an old option substring must not inherit the previous text goal."""
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from test_qwen_live_control import Client

    peer = _Peer(
        [
            _Turn(reply="ask 发给谁？ | 张三 | 李四"),
            _Turn(reply="ask 选哪个窗口？ | 飞书 | 浏览器"),
            _Turn(reply="done 好"),
        ]
    )
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))

    async def run():
        client = Client("success")
        s = client.session
        adapter = QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.1, idle_disconnect_s=None)
        await agent.start()
        client.frame(1)
        try:
            await agent._run_utterance(None, "发送年度报表", text_input=True)
            assert agent._pending_ask_options == ["张三", "李四"]
            await agent._run_utterance(bytes(640), local_transcript="取消发送，帮我查张三的资料")
            assert agent.context.primary_goal is None
            assert agent._pending_ask_options == ["飞书", "浏览器"]
            before = len(peer.sent)
            await agent._run_utterance(None, "浏览器", text_input=True)
            created_choice = "\n".join(_created(peer, before))
            assert "发送年度报表" not in created_choice
            assert "[用户已选择目标: 浏览器] 请直接继续完成刚才的请求。" in created_choice
        finally:
            await agent.close()

    asyncio.run(run())


def test_clear_primary_goal_deletes_persisted_voice_goal_before_rehydration():
    """Clearing primary_goal removes the SQLite voice_goal row so reload never resurrects the stale task."""
    from freefall.live.qwen_direct import _LiveContext
    from freefall.skydive.context import ColdMemoryStore

    store = ColdMemoryStore()
    store.path = "offline"
    try:
        ctx = _LiveContext(store=store, scope_key="demo")
        ctx.queue_goal("整理旧的财务表格", "active", source="text")
        ctx.queue_goal("整理旧的财务表格", "asked", source="text")
        ctx.clear_primary_goal()
        while not ctx.writes.empty():
            ctx.writes.get_nowait()[2]()
        assert ctx.primary_goal is None

        reloaded = _LiveContext(store=store, scope_key="demo")
        assert reloaded.primary_goal is None
        assert reloaded.active_primary_goal_text == ""
        assert "整理旧的财务表格" not in reloaded.build_recovery_packet()
    finally:
        store.close()
