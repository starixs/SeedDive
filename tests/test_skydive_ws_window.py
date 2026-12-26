"""Offline raw-WebSocket verification for QwenRealtimeAdapter hot-window, ASR, and storage bounds."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from websockets.exceptions import ConnectionClosed
from websockets.frames import Close

from freefall import raixis_auth
from freefall.skydive.adapters import qwen_realtime
from freefall.skydive.audio import CHUNK_BYTES
from freefall.skydive.context import (
    MAX_BLOB_BYTES,
    ColdMemoryStore,
    CompactionPolicy,
    ContextManager,
    open_local_bytes,
    seal_local_bytes,
)
from freefall.skydive.vision import ScaledFrame

_AUDIO = b"\x01\x00" * (CHUNK_BYTES // 2)


def _frame(seq: int, jpeg: bytes | None = None) -> ScaledFrame:
    data = jpeg if jpeg is not None else f"frame-{seq}".encode("ascii")
    return ScaledFrame(data, 64, 64, 64, 64, float(seq), seq, 4, "cruise")


def _asr(item_id: str, text: str) -> dict[str, Any]:
    return {"type": "conversation.item.input_audio_transcription.completed", "item_id": item_id, "transcript": text}


@dataclass
class _Turn:
    reply: str = "click 500 500"
    transcript: str | None = None
    delay: int = 0
    transcript_id: str | None = None
    before_commit: bool = False
    delta_before_commit: str = ""
    omit_committed: bool = False
    status: str = "completed"
    drop: BaseException | None = None
    drop_after_delta: bool = False
    extra: list[dict[str, Any]] = field(default_factory=list)


class _Peer:
    """Offline peer speaking raw Qwen Realtime JSON and tracking server-side items."""

    def __init__(
        self,
        turns: list[_Turn] | None = None,
        *,
        emit_created_for_committed: bool = False,
        emit_created_for_output: bool = False,
        omit_created_content: bool = False,
    ) -> None:
        self._turns = list(turns or [])
        self._emit_committed_created = emit_created_for_committed
        self._emit_output_created = emit_created_for_output
        self._omit_content = omit_created_content
        self.transport = Mock()
        self.closed = 0
        self.sent_raw: list[str] = []
        self.sent: list[dict[str, Any]] = []
        self.live: dict[str, dict[str, Any]] = {}
        self.max_live = 0
        self.deleted: list[str] = []
        self.bad_deletes: list[str] = []
        self._in: list[str | BaseException] = [json.dumps({"type": "session.created"})]
        self._delayed: list[tuple[int, dict[str, Any]]] = []
        self._seq = 0
        self._turn = 0

    def _id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}_{self._seq}"

    def _put(self, ev: dict[str, Any]) -> None:
        self._in.append(json.dumps(ev))

    def _track(self, iid: str, payload: dict[str, Any]) -> None:
        self.live[iid] = payload
        self.max_live = max(self.max_live, len(self.live))

    async def send(self, raw: str | bytes) -> None:
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        self.sent_raw.append(text)
        ev = json.loads(text)
        self.sent.append(ev)
        et = ev.get("type")

        if et == "session.update":
            self._put({"type": "session.updated"})
        elif et == "conversation.item.create":
            iid = self._id("txt")
            item = {**(ev.get("item") or {}), "id": iid}
            self._track(iid, item)
            wire = {k: v for k, v in item.items() if k != "content"} if self._omit_content else item
            self._put({"type": "conversation.item.created", "item": wire})
        elif et == "conversation.item.delete":
            iid = str(ev.get("item_id") or "")
            self.deleted.append(iid)
            if self.live.pop(iid, None) is None:
                self.bad_deletes.append(iid)
        elif et == "response.create":
            t = self._turns.pop(0) if self._turns else _Turn()
            self._turn += 1
            aud = self._id("aud")
            self._track(aud, {"id": aud, "role": "user"})

            due = [e for at, e in self._delayed if at <= self._turn]
            self._delayed = [(at, e) for at, e in self._delayed if at > self._turn]
            for e in due:
                self._put(e)

            tr = None
            if t.transcript is not None:
                tr = _asr(aud if t.transcript_id is None else t.transcript_id, t.transcript)
                if t.delay > 0:
                    self._delayed.append((self._turn + t.delay, tr))
                    tr = None

            if tr and t.before_commit:
                self._put(tr)
            if t.delta_before_commit:
                self._put({"type": "response.text.delta", "delta": t.delta_before_commit})
            if not t.omit_committed:
                self._put({"type": "input_audio_buffer.committed", "item_id": aud})
            if self._emit_committed_created:
                self._put({"type": "conversation.item.created", "item": {"id": aud, "role": "user"}})
            if tr and not t.before_commit:
                self._put(tr)
            for extra in t.extra:
                self._put(extra)

            out_id = self._id("out")
            out_item = {"id": out_id, "type": "message", "role": "assistant"}
            self._track(out_id, out_item)
            if self._emit_output_created:
                self._put({"type": "conversation.item.created", "item": out_item})
            self._put({"type": "response.output_item.added", "item": out_item})

            if t.drop is not None and not t.drop_after_delta:
                self._in.append(t.drop)
                return
            if t.reply:
                self._put({"type": "response.text.delta", "delta": t.reply})
            if t.drop is not None and t.drop_after_delta:
                self._in.append(t.drop)
                return
            self._put({"type": "response.output_item.done", "item": out_item})
            self._put(
                {
                    "type": "response.done",
                    "response": {
                        "status": t.status,
                        "output": [{"id": out_id}],
                        "usage": {"input_tokens": 200 + len(self.live) * 20, "output_tokens": 8},
                    },
                }
            )

    async def recv(self) -> str:
        item = self._in.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    async def close(self) -> None:
        self.closed += 1


def _created(peer: _Peer, start: int = 0) -> list[str]:
    return [
        p["text"]
        for ev in peer.sent[start:]
        if ev.get("type") == "conversation.item.create"
        for p in (ev.get("item") or {}).get("content", [])
        if isinstance(p, dict) and isinstance(p.get("text"), str)
    ]


async def _step(
    adapter: qwen_realtime.QwenRealtimeAdapter,
    ctx: ContextManager,
    seq: int,
    *,
    text: str = "",
    audio: bool = False,
    receipt: str = "",
    cancel: asyncio.Event | None = None,
) -> tuple[Any, str]:
    frame = _frame(seq)
    turn = ctx.start_turn(user_text=text, frame=frame, receipt=receipt)
    parts = [
        d
        async for d in adapter.stream_turn(
            context=ctx, frame=frame, user_text=text, audio_pcm=_AUDIO if audio else None, cancel_event=cancel
        )
    ]
    return turn, "".join(parts)


def test_long_session_320_steps_bounded_items_single_socket_and_compaction(monkeypatch):
    """320 steps on 1 WS: committed audio/image & output items stay bounded with zero leaks."""
    peer = _Peer([_Turn() for _ in range(320)])
    connect = AsyncMock(return_value=peer)
    monkeypatch.setattr(qwen_realtime, "ws_connect", connect)

    async def run():
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        ctx = ContextManager("sys", policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=12))
        ctx.record_user_intent("整理全部报价表", step_id=1, source="text")
        adapter._active_voice_goal = ctx.active_primary_goal_text
        ctx.set_task("t1", "整理报价")
        ctx.add_note("预算上限=4280")
        try:
            for step in range(320):
                turn, reply = await _step(adapter, ctx, step + 1, audio=False, receipt=f"ok_{step}")
                assert reply == "click 500 500"
                ctx.remember_action("click 500 500", "ok")
                ctx.finish_turn(turn, "click 500 500", "ok")

            assert connect.await_count == 1 and peer.closed == 0
            assert ctx.compactions >= 25
            assert not peer.bad_deletes
            assert peer.max_live <= 1 + (4 + 1) * 3
            assert adapter._ws_pruned_items == len(peer.deleted)
            assert any(i.startswith("aud_") for i in peer.deleted) and any(i.startswith("out_") for i in peer.deleted)

            created = _created(peer)
            assert created.count("[Active text goal]: 整理全部报价表") == 1
            assert any("[Active text goal]: 整理全部报价表" in str(v.get("content", "")) for v in peer.live.values())
            snapshots = [t for t in created if "[MEMORY SNAPSHOT]" in t]
            assert 55 <= len(snapshots) <= 70 and all("预算上限=4280" in s for s in snapshots)
        finally:
            await adapter.close()
            ctx.store.close()
        assert peer.closed == 1

    asyncio.run(run())


def test_unsolicited_upstream_asr_events_are_ignored(monkeypatch):
    """Native Qwen Realtime disables upstream ASR and ignores any unsolicited transcription events."""
    turns = [
        _Turn(transcript="帮我导出月报", before_commit=True, delta_before_commit="wait 0\n"),
        _Turn(extra=[_asr("aud_2", "静音幻觉"), _asr("", "无ID噪声")]),
        _Turn(),
        _Turn(),
    ]
    peer = _Peer(turns, emit_created_for_committed=True)
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))

    async def run():
        adapter, ctx = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=2), ContextManager("sys")
        try:
            for step in range(len(turns)):
                await _step(adapter, ctx, step + 1, audio=(step == 0))
                assert adapter.last_telemetry.transcript == ""
                assert not adapter.last_telemetry.extra.get("transcript_received")
            updates = [ev["session"] for ev in peer.sent if ev.get("type") == "session.update"]
            assert len(updates) == 1 and "input_audio_transcription" not in updates[0]
            assert not peer.bad_deletes
            assert not any(t.startswith("[Active voice goal]:") for t in _created(peer))
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


def test_multistep_voice_task_pins_original_audio_across_pruning_until_new_voice_turn(monkeypatch):
    """Without upstream ASR, the original voice audio item stays pinned across pruning and steering until replaced."""
    peer = _Peer([_Turn() for _ in range(14)])
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))

    async def run():
        adapter, ctx = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=2), ContextManager("sys")
        try:
            steer_aud = ""
            for step in range(8):
                is_steer = step == 2
                if is_steer:
                    ctx.steering = True
                    ctx.record_user_intent("点上面那个", step_id=step + 1, source="voice", force_steering=True)
                before_ids = set(peer.live)
                turn, _ = await _step(adapter, ctx, step + 1, audio=(step == 0 or is_steer), receipt=f"ok_{step}")
                if is_steer:
                    steer_aud = next(k for k in set(peer.live) - before_ids if k.startswith("aud_"))
                ctx.steering = False
                ctx.finish_turn(turn, "click 500 500", "ok")
            # Step 1 audio ("aud_1") remains pinned; steering audio and old outputs were pruned.
            assert "aud_1" in peer.live
            assert "aud_1" not in peer.deleted
            assert steer_aud and steer_aud in peer.deleted and steer_aud not in peer.live
            assert "out_2" in peer.deleted
            assert not peer.bad_deletes

            # A fresh non-steering voice turn replaces and deletes the old pinned audio item with zero leaks.
            turn9, _ = await _step(adapter, ctx, 9, audio=True, receipt="ok_8")
            ctx.finish_turn(turn9, "click 500 500", "ok")
            assert "aud_1" in peer.deleted and "aud_1" not in peer.live
            assert not peer.bad_deletes
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


def test_voice_task_to_text_task_retires_pinned_audio_and_pins_new_text_goal(monkeypatch):
    """Switching from a long voice task to a text task deletes the old pinned audio and pins the text goal."""
    from freefall.live.qwen_direct import QwenDirectLiveAgent
    from test_qwen_live_control import Client

    steps = ["wait 0", "inspect"] * 2 + ["wait 0"]
    replies = steps + ["done 好"] + steps + ["ask 选哪个？ | 甲 | 乙"]
    peer = _Peer([_Turn(reply=r) for r in replies])
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))

    async def run():
        client = Client("success")
        s = client.session
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.1, idle_disconnect_s=None)
        await agent.start()
        client.frame(1)
        try:
            await agent._run_utterance(bytes(640))
            await agent._run_utterance(None, "整理年度报表", text_input=True)
            assert agent.context.active_primary_goal_text == "整理年度报表"
            assert "aud_1" in peer.deleted and "aud_1" not in peer.live
            assert any("[Active text goal]: 整理年度报表" in str(v.get("content", "")) for v in peer.live.values())
            assert not peer.bad_deletes
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("hosted", [False, True])
@pytest.mark.parametrize(
    "code, matched", [("InternalError", True), ("item_not_found", False), ("item_not_found", True)]
)
def test_failed_voice_goal_eviction_retires_the_socket(monkeypatch, hosted, code, matched):
    async def run():
        peer, fresh = _Peer(), _Peer()
        dial = AsyncMock(side_effect=[peer, fresh])
        adapter = qwen_realtime.QwenRealtimeAdapter(
            "", hosted_session="offline" if hosted else None, max_hot_ws_turns=2, prune_high_water=10
        )
        monkeypatch.setattr(adapter, "_dial", dial)
        ctx = ContextManager("sys", policy=CompactionPolicy(max_hot_images=2, max_turns_before_compact=10))
        try:
            await _step(adapter, ctx, 1, audio=True)
            original = next(i for i in peer.live if i.startswith("aud_"))
            for n in range(2, 11):
                await _step(adapter, ctx, n)
            send = peer.send
            missing = code == "item_not_found" and matched

            async def reject(raw):
                event = json.loads(raw)
                if event["type"] == "conversation.item.delete" and event["item_id"] == original:
                    if missing:
                        peer.live.pop(original)
                    error = {"code": code, "item_id": original if matched else "unrelated"}
                    peer._put({"type": "error", "error": error})
                    return
                await send(raw)

            monkeypatch.setattr(peer, "send", reject)
            _, reply = await _step(adapter, ctx, 11)
            assert dial.await_count == 1
            if missing:
                assert reply and not adapter.last_telemetry.error and not peer.closed
                assert original not in peer.live
            else:
                assert not reply and adapter.last_telemetry.error == code
                assert peer.closed and original in peer.live
                await _step(adapter, ctx, 12)
                assert dial.await_count == 2
                assert any("WS重连恢复" in text for text in _created(fresh))
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


def test_vfs_note_update_refreshes_snapshot_without_spam(monkeypatch):
    """Writing a newer VFS note refreshes snapshot immediately while avoiding redundant repeats."""
    peer = _Peer([_Turn() for _ in range(9)])
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))

    async def run():
        adapter, ctx = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=2), ContextManager("sys")
        ctx.set_task("t1", "核对合同")
        ctx.add_note("旧笔记=100")
        try:
            snaps: list[tuple[int, str]] = []
            for step in range(9):
                if step == 4:
                    ctx.add_note("新笔记=ALPHA-9")
                before = len(peer.sent)
                await _step(adapter, ctx, step + 1, receipt=f"r_{step}")
                ctx.remember_action("click 500 500", "ok")
                snaps.extend((step, t) for t in _created(peer, before) if "[MEMORY SNAPSHOT]" in t)
            assert [s for s, _ in snaps] == [3, 4, 7]
            assert "旧笔记=100" in snaps[0][1] and "新笔记=ALPHA-9" not in snaps[0][1]
            assert "新笔记=ALPHA-9" in snaps[1][1] and "旧笔记=100" in snaps[1][1]
            assert "新笔记=ALPHA-9" in snaps[2][1]
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


def test_connection_failure_and_drop_no_retry_no_resend_and_goal_recovery(monkeypatch):
    """Connect/drop failures never retry or resend; reconnect restores confirmed goal+VFS, never unconfirmed goal."""
    direct_fail = AsyncMock(side_effect=OSError("unreachable"))
    hosted_fail = AsyncMock(side_effect=ConnectionClosed(Close(4402, "private quota detail"), None))
    monkeypatch.setattr(qwen_realtime, "ws_connect", direct_fail)
    monkeypatch.setattr(qwen_realtime, "hosted_connect", hosted_fail)
    monkeypatch.setattr(raixis_auth, "get_access_token", lambda **_: "secret-bearer-token")
    monkeypatch.setattr(raixis_auth, "fetch_account", lambda **_: {"realtime_models": ["qwen3.8-omni-flash-realtime"]})

    drop = ConnectionClosed(Close(1006, "dropped"), None)
    sock1 = _Peer([_Turn(transcript="导出季度汇总", delay=1), _Turn(reply="p", drop=drop, drop_after_delta=True)])
    sock2 = _Peer([_Turn(reply="done ok"), _Turn(reply="p", transcript="未完成目标", drop=drop, drop_after_delta=True)])
    sock3 = _Peer([_Turn(reply="done clean")])

    async def run():
        ctx = ContextManager("sys")
        try:
            with pytest.raises(OSError):
                await _step(qwen_realtime.QwenRealtimeAdapter("offline"), ctx, 1, text="unsent")
            assert direct_fail.await_count == 1
            with pytest.raises(qwen_realtime.HostedError) as err:
                await _step(qwen_realtime.QwenRealtimeAdapter("", hosted_session="s1"), ctx, 1, text="unsent")
            assert hosted_fail.await_count == 1 and "积分不足" in str(err.value)
            assert "private quota detail" not in str(err.value) and "secret-bearer-token" not in str(err.value)
        finally:
            ctx.store.close()

        connect = AsyncMock(side_effect=[sock1, sock2, sock3])
        monkeypatch.setattr(qwen_realtime, "ws_connect", connect)
        adapter, ctx2 = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=2), ContextManager("sys")
        observed: list[tuple[int, str, str | bytes]] = []
        adapter.wire_observer = lambda o, d, raw: observed.append((o, d, raw))
        try:
            ctx2.record_user_intent("导出季度汇总", step_id=1, source="text")
            adapter._active_voice_goal = ctx2.active_primary_goal_text
            await _step(adapter, ctx2, 1, audio=False)
            ctx2.add_note("sheet=Q4-final")
            with pytest.raises(ConnectionClosed):
                await _step(adapter, ctx2, 2, text="dropped-step-2")
            assert sock1.closed == 1 and connect.await_count == 1

            _, reply = await _step(adapter, ctx2, 3, text="step-3")
            assert reply == "done ok"
            s2 = _created(sock2)
            assert [t for t in s2 if t.startswith("[Active text goal]:")] == ["[Active text goal]: 导出季度汇总"]
            assert any("[MEMORY SNAPSHOT]" in t and "sheet=Q4-final" in t for t in s2)
            assert all("dropped-step-2" not in t for t in s2)

            with pytest.raises(ConnectionClosed):
                await _step(adapter, ctx2, 4, audio=True)
            assert sock2.closed == 1

            _, reply = await _step(adapter, ctx2, 5, text="step-5")
            assert reply == "done clean"
            assert all("未完成目标" not in text for text in _created(sock3))
            assert sum(ev.get("type") == "response.create" for ev in sock3.sent) == 1
            assert [raw for o, d, raw in observed if o == 3 and d == "send"] == sock3.sent_raw
        finally:
            await adapter.close()
            ctx2.store.close()
        assert sock3.closed == 1

    asyncio.run(run())


@pytest.mark.parametrize("hosted", [False, True])
@pytest.mark.parametrize("cancelled", [False, True])
def test_failed_reopen_does_not_carry_an_old_goal_into_a_later_request(monkeypatch, hosted, cancelled):
    old = _Peer([_Turn(transcript="旧任务"), _Turn(drop=ConnectionClosed(Close(1006, "drop"), None))])
    fresh = _Peer([_Turn(reply="done fresh")])
    failure = asyncio.CancelledError() if cancelled else OSError()
    if hosted:
        monkeypatch.setenv("RAIXIS_ACCESS_TOKEN", "fake-token")
        monkeypatch.setattr(qwen_realtime, "_authorize", Mock(side_effect=["fake", failure, "fake"]))
        monkeypatch.setattr(qwen_realtime, "hosted_connect", AsyncMock(side_effect=[old, fresh]))
    else:
        monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[old, failure, fresh]))

    async def run():
        adapter = qwen_realtime.QwenRealtimeAdapter(
            "offline", hosted_session="fixture" if hosted else None, max_hot_ws_turns=2
        )
        ctx = ContextManager("sys")
        try:
            await _step(adapter, ctx, 1, audio=True)
            with pytest.raises(ConnectionClosed):
                await _step(adapter, ctx, 2, text="interrupted")
            error = qwen_realtime.HostedError if hosted else OSError
            with pytest.raises(asyncio.CancelledError if cancelled else error):
                await _step(adapter, ctx, 3, audio=not cancelled)
            await _step(adapter, ctx, 4, text="fresh")
            assert _created(fresh)
            assert all("旧任务" not in text for text in _created(fresh))
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "mode",
    [
        "cancel_event",
        "cancelled_error",
        "status_cancelled",
        "abandoned",
        "explicit_close",
        "reset_session",
        "new_context",
    ],
)
def test_interrupted_or_closed_goal_is_never_reinjected(monkeypatch, mode):
    """Cancelled, abandoned, closed, reset, or cross-context sessions never re-inject an earlier voice goal."""
    drop = (
        ConnectionClosed(Close(1006, "drop"), None)
        if mode == "new_context"
        else (asyncio.CancelledError() if mode == "cancelled_error" else None)
    )
    first = _Peer(
        [
            _Turn(transcript="敏感旧任务"),
            _Turn(reply="click 20 20", status="cancelled" if mode == "status_cancelled" else "completed", drop=drop),
        ]
    )
    second = _Peer([_Turn(reply="done fresh")])
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[first, second]))

    async def run():
        adapter = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=2)
        ctx, other_ctx = ContextManager("sys"), ContextManager("sys")
        try:
            await _step(adapter, ctx, 1, audio=True)
            if mode == "explicit_close":
                await adapter.close()
            elif mode == "reset_session":
                await adapter.reset_session(ctx.system_prompt)
            elif mode == "cancel_event":
                ev = asyncio.Event()
                ev.set()
                await _step(adapter, ctx, 2, text="step-2", cancel=ev)
            elif mode == "cancelled_error":
                with pytest.raises(asyncio.CancelledError):
                    await _step(adapter, ctx, 2, text="step-2")
                first.transport.abort.assert_called_once_with()
            elif mode == "status_cancelled":
                await _step(adapter, ctx, 2, text="step-2")
            elif mode == "abandoned":
                ctx.start_turn(user_text="step-2", frame=_frame(2))
                stream = adapter.stream_turn(context=ctx, frame=_frame(2), user_text="step-2")
                assert await anext(stream) == "click 20 20"
                await stream.aclose()
            elif mode == "new_context":
                with pytest.raises(ConnectionClosed):
                    await _step(adapter, ctx, 2, text="step-2")

            target = other_ctx if mode == "new_context" else ctx
            if mode == "new_context":
                target.start_turn(user_text="prime", frame=_frame(3))
            _, reply = await _step(adapter, target, 4, text="fresh-turn")
            assert reply == "done fresh"
            assert all("敏感旧任务" not in text for text in _created(second))
        finally:
            await adapter.close()
            ctx.store.close()
            other_ctx.store.close()

    asyncio.run(run())


def test_dedup_deletes_omitted_pin_content_and_none_window(monkeypatch):
    """Duplicate event IDs, content-omitted pin created events, and max_hot_ws_turns=None memory bound."""
    peer = _Peer(
        [_Turn(transcript="保留任务" if i == 0 else None) for i in range(6)],
        emit_created_for_committed=True,
        emit_created_for_output=True,
        omit_created_content=True,
    )
    peer2 = _Peer([_Turn() for _ in range(20)], emit_created_for_committed=True)

    async def run():
        for p, window, steps, voice_steps in ((peer, 1, 6, {0, 4}), (peer2, None, 20, set())):
            monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=p))
            adapter, ctx = qwen_realtime.QwenRealtimeAdapter("offline", max_hot_ws_turns=window), ContextManager("sys")
            try:
                for step in range(steps):
                    await _step(adapter, ctx, step + 1, audio=step in voice_steps)
                if window is not None:
                    assert not p.bad_deletes
                    assert not any("[Active voice goal]:" in str(v.get("content", "")) for v in p.live.values())
                else:
                    assert len(adapter._ws_turn_items) == 0
            finally:
                await adapter.close()
                ctx.store.close()

    asyncio.run(run())


def test_key_isolation_and_encrypted_storage_limits(monkeypatch, tmp_path):
    """API key stays in handshake headers only; SQLite encrypts VFS/blobs with SDENC1 and enforces 8 MiB limit."""
    secret_key = "sk-synthetic-secret-never-on-wire"
    peer = _Peer([_Turn(reply="done ok", transcript="查密文")])
    connect = AsyncMock(return_value=peer)
    monkeypatch.setattr(qwen_realtime, "ws_connect", connect)

    db_path = tmp_path / "cold.db"
    mem_key = b"K" * 32
    store = ColdMemoryStore(db_path, encrypt=True, encryption_key=mem_key)
    ctx = ContextManager("sys", store=store)
    observed: list[str] = []

    async def run():
        adapter = qwen_realtime.QwenRealtimeAdapter(secret_key, max_hot_ws_turns=2)
        adapter.wire_observer = lambda _o, _d, raw: observed.append(
            raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
        )
        try:
            ctx.add_note("机密预算=8848")
            jpeg = b"\xff\xd8SYNTHETIC_FRAME_PAYLOAD\xff\xd9"
            turn = ctx.start_turn(user_text="", frame=_frame(1, jpeg=jpeg))
            async for _ in adapter.stream_turn(context=ctx, frame=turn.frame, user_text="", audio_pcm=_AUDIO):
                pass
            ctx.finish_turn(turn, "done ok", "ok")

            assert connect.call_args.kwargs["additional_headers"]["Authorization"] == f"Bearer {secret_key}"
            assert all(secret_key not in msg for msg in peer.sent_raw + observed)

            with pytest.raises(ValueError, match="exceeds"):
                store.put_blob("too_big", "frame", "image/jpeg", b"x" * (MAX_BLOB_BYTES + 1))
            assert store.get_blob("too_big") is None

            recalled = ctx.recall_frame(1)
            assert recalled is not None and recalled.jpeg == jpeg
            sealed = bytearray(seal_local_bytes(b"payload", mem_key))
            sealed[-1] ^= 0xFF
            with pytest.raises(ValueError, match="MAC"):
                open_local_bytes(bytes(sealed), mem_key)
        finally:
            await adapter.close()
            store.close()

    asyncio.run(run())
    raw_db = db_path.read_bytes()
    assert b"8848" not in raw_db and b"SYNTHETIC_FRAME_PAYLOAD" not in raw_db
    assert secret_key.encode("ascii") not in raw_db and b"SDENC1" in raw_db
