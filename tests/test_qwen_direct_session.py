"""Offline integration tests for QwenDirectLiveAgent inside real StarDive Session."""

from __future__ import annotations

import asyncio
import io
import math
import sqlite3
import struct
from typing import AsyncIterator

from PIL import Image

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent, dsl_to_stardive_line
from freefall.server.session import HEADER, Session
from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.skydive.context import ColdMemoryStore
from freefall.skydive.dsl import ActionCommand
from freefall.types import Frame


def _jpeg(w: int = 1280, h: int = 800, color=(240, 240, 240)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def _pcm24k_tone(ms: int = 400, amp: int = 5000) -> bytes:
    n = int(24000 * ms / 1000)
    return struct.pack(f"<{n}h", *[int(amp * math.sin(2 * math.pi * 440 * i / 24000)) for i in range(n)])


class _StubAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:qwen-direct"

    def __init__(self, replies: list[str], delay_s: float = 0.0) -> None:
        super().__init__()
        self._replies = list(replies)
        self._delay_s = delay_s
        self.turn_texts: list[str] = []

    async def stream_turn(
        self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None
    ) -> AsyncIterator[str]:
        self.turn_texts.append(user_text or context.latest_turn_text())
        txt = self._replies.pop(0) if self._replies else "done ok\n"
        self.last_telemetry = TurnTelemetry(
            model=self.model, arch=self.arch, audio_mode="pcm_stream", ttft_ms=12.0, raw_text=txt
        )
        for ch in txt:
            if cancel_event is not None and cancel_event.is_set():
                self.last_telemetry.cancelled = True
                return
            if self._delay_s:
                await asyncio.sleep(self._delay_s)
            yield ch


class _FakeWS:
    def __init__(self, session_holder: list[Session | None]) -> None:
        self.messages: list[dict] = []
        self._session_holder = session_holder

    async def send(self, raw) -> None:
        import json

        msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
        self.messages.append(msg)
        if msg.get("type") == "computer.commands":
            s = self._session_holder[0]
            if s is not None:
                for item in (msg.get("data") or {}).get("cmds") or []:
                    s.resolve(item["cmd_id"], {"ok": True})
                    seq = s.ring.seq + 1
                    image = _jpeg(color=(seq * 20, 20, 20))
                    asyncio.get_running_loop().call_soon(s.media, HEADER.pack(1, float(seq), seq) + image)


def test_dsl_to_stardive_line_translation():
    assert dsl_to_stardive_line(ActionCommand("click", {"x": 500, "y": 500}), 1280, 800) == "click 640 400"
    assert dsl_to_stardive_line(ActionCommand("double_click", {"x": 250, "y": 500}), 1000, 1000) == "double 250 500"
    assert dsl_to_stardive_line(ActionCommand("key", {"combo": "ArrowRight"}), 1280, 800) == "press right"
    assert dsl_to_stardive_line(ActionCommand("type", {"text": "湖心厅"}), 1280, 800) == 'type "湖心厅"'
    assert (
        dsl_to_stardive_line(
            ActionCommand("draw_box", {"x": 100, "y": 200, "w": 50, "h": 40, "label": "保存"}), 1000, 1000
        )
        == 'box 100 200 50 40 "保存"'
    )


def test_qwen_direct_inside_real_stardive_session_drive_guide_and_takeover():
    async def _run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        cfg = Config(stt="none", live_silence_ms=650)
        s = Session(cfg, ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        s.consent = True
        cfg.provider = "fake:scripted"
        cfg.decider = "local"

        # 1. Drive mode: binary frame + binary 24kHz audio -> click + press right + ink.draw + done
        adapter = _StubAdapter(["click 500 500\n", "key ArrowRight\n", "draw_box 100 200 100 50 按钮\ndone 完成\n"])
        agent = QwenDirectLiveAgent(s, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter, max_steps=3)
        s.live = agent
        await agent.start()

        s.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
        pcm = _pcm24k_tone(400) + bytes(24000 * 2)  # 400ms tone + 1s silence -> triggers 650ms VAD
        step = 960  # 20ms @ 24kHz
        for i in range(0, len(pcm), step):
            s.media(HEADER.pack(2, 0.2 + i / 48000.0, i // step + 1) + pcm[i : i + step])

        for _ in range(50):
            if agent.stats["commands_dispatched"] >= 2 and agent.stats["draws_emitted"] >= 1:
                break
            await asyncio.sleep(0.02)

        cmd_lines = [
            c["line"]
            for m in ws.messages
            if m.get("type") == "computer.commands"
            for c in (m.get("data") or {}).get("cmds", [])
        ]
        draw_msgs = [m.get("data") or {} for m in ws.messages if m.get("type") == "ink.draw"]
        assert cmd_lines == ["click 640 400", "press right"]
        assert "Use one `click X Y`" in agent.context.system_prompt
        assert "draw_circle X Y R LABEL" in agent.context.system_prompt.split("Operating rules:")[1]
        first, after_click, after_key = adapter.turn_texts
        assert "prev_receipt: click->dispatched_check_new_frame" in after_click
        assert "只写该字段的值" in after_click
        assert "消息草稿" in after_click and "原文" in after_click
        assert "只写该字段的值" not in first + after_key
        assert "prev_receipt: key->" in after_key
        assert any(d.get("shape") == "rect" for d in draw_msgs)
        assert any(
            m.get("type") == "live.transcript" and (m.get("data") or {}).get("role") == "agent" for m in ws.messages
        )
        await agent.close()

        # 2. Guide mode: MUST block mutating clicks while STILL allowing ink.draw overlays!
        ws2 = _FakeWS(holder)
        s2 = Session(cfg, ws2)
        holder[0] = s2
        s2.mode = "guide"
        adapter2 = _StubAdapter(["click 500 500\ndraw_label 300 400 点这里\ndone 仅标注\n"])
        agent2 = QwenDirectLiveAgent(s2, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter2, max_steps=2)
        s2.live = agent2
        await agent2.start()
        s2.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
        for i in range(0, len(pcm), step):
            s2.media(HEADER.pack(2, 0.2 + i / 48000.0, i // step + 1) + pcm[i : i + step])
        for _ in range(50):
            if agent2.stats["draws_emitted"] >= 1:
                break
            await asyncio.sleep(0.02)
        assert not [m for m in ws2.messages if m.get("type") == "computer.commands"]
        assert any(m.get("type") == "ink.draw" and (m.get("data") or {}).get("shape") == "text" for m in ws2.messages)
        await agent2.close()

        # 3. Takeover NACK aborts mid-stream without posting commands
        ws3 = _FakeWS(holder)
        s3 = Session(cfg, ws3)
        holder[0] = s3
        s3.mode = "drive"
        adapter3 = _StubAdapter(["click 500 500\nclick 600 600\n"], delay_s=0.01)
        agent3 = QwenDirectLiveAgent(s3, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter3, max_steps=2)
        s3.live = agent3
        await agent3.start()
        s3.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
        for i in range(0, len(pcm), step):
            s3.media(HEADER.pack(2, 0.2 + i / 48000.0, i // step + 1) + pcm[i : i + step])
        await asyncio.sleep(0.03)
        await agent3.takeover("escape")
        assert agent3.stats["takeovers"] == 1
        assert not [m for m in ws3.messages if m.get("type") == "computer.commands"]
        await agent3.close()

    asyncio.run(_run())


def test_streamed_ink_never_draws_partial_coordinates_or_replays_finished_segments():
    async def run(origin, streaming):
        holder = [None]
        ws = _FakeWS(holder)
        s = holder[0] = Session(Config(stt="none"), ws)
        s.mode = "guide"

        def shapes(kind):
            return [m["data"]["params"] for m in ws.messages if m["type"] == "ink.draw" and m["data"]["shape"] == kind]

        progress = []

        class Stroke(_StubAdapter):
            async def stream_turn(self, **kwargs):
                self.last_telemetry = TurnTelemetry(model=self.model, arch=self.arch, audio_mode="pcm_stream")
                for part in ("draw_ink 100 200 300 4", "00 ", "500 600 900 80", "0\n"):
                    yield part
                    progress.append(len(shapes("line")))
                yield "draw_label 500 500 海"
                yield "岛"
                yield "\ndraw_arrow 100 200 900 200\ndraw_circle 500 500 100\n"
                yield "draw_box 200 200 600 600\ndone ok\n"

        agent = s.live = QwenDirectLiveAgent(s, adapter=Stroke([]), stream_dsl_deltas=streaming)
        await agent.start()
        try:
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg(640, 400))
            agent.update_pointer(0, 0, display_origin=origin, display_size=(320, 200))
            await agent._run_utterance(bytes(640))
            assert not agent.stats["last_error"]
            assert progress == ([0, 1, 2, 3] if streaming else [0, 0, 0, 3])
            assert shapes("line") == [
                dict(x1=64, y1=80, x2=192, y2=160),
                dict(x1=192, y1=160, x2=320, y2=240),
                dict(x1=320, y1=240, x2=576, y2=320),
            ]
            assert [m["text"] for m in shapes("text")] == (["海", "海岛"] if streaming else ["海岛"])
            assert shapes("text")[-1]["x"] == 320
            assert shapes("arrow") == [dict(x1=64, y1=80, x2=576, y2=80)]
            assert shapes("circle")[0]["x"] == 320 and shapes("circle")[0]["y"] == 200
            assert shapes("rect")[0]["x"] == 128 and shapes("rect")[0]["y"] == 80
            assert {m["data"].get("frame_seq") for m in ws.messages if m["type"] == "ink.draw"} == {1}
            assert not any(m["type"] == "computer.commands" for m in ws.messages)
        finally:
            await agent.close()

    for streaming in (True, False):
        for origin in ((0, 0), (-320, 50)):
            asyncio.run(run(origin, streaming))


def test_direct_delivers_text_only_answers_once_without_replaying_input():
    async def run():
        holder = [None]
        ws = _FakeWS(holder)
        session = holder[0] = Session(Config(stt="none"), ws)
        session.mode = "guide"
        adapter = _StubAdapter(
            ["invoice", "答案\n是蓝色。", "click 450", "1. 双击 52", " \n", "done 好了\n", "ask 哪个？"]
        )
        agent = session.live = QwenDirectLiveAgent(session, adapter=adapter)
        await agent.start()
        try:
            session.media(HEADER.pack(1, 0.1, 1) + _jpeg(640, 400))
            for _ in range(7):
                await agent._run_utterance(bytes(640))
            answers = [
                m["data"]["text"]
                for m in ws.messages
                if m.get("type") == "live.transcript" and m["data"]["role"] == "agent"
            ]
            assert answers == ["invoice", "答案\n是蓝色。", "好了", "哪个？"]
            assert len(adapter.turn_texts) == 7
            assert not any(m.get("type") == "computer.commands" for m in ws.messages)
        finally:
            await agent.close()

    asyncio.run(run())


def test_direct_voice_goal_follows_task_outcome():
    class Speech(_StubAdapter):
        async def stream_turn(self, **kwargs):
            async for delta in super().stream_turn(**kwargs):
                yield delta
            if kwargs["audio_pcm"]:
                self.last_telemetry.transcript = "read the field"

    async def run():
        for reply, outcome in [("done invoice", "done"), ("ask which?", "asked"), ("inspect", "max_steps")]:
            holder = [None]
            session = holder[0] = Session(Config(stt="none"), _FakeWS(holder))
            agent = session.live = QwenDirectLiveAgent(session, adapter=Speech([reply]), max_steps=1)
            await agent.start()
            try:
                session.media(HEADER.pack(1, 0.1, 1) + _jpeg(640, 400))
                await agent._run_utterance(bytes(640))
                async with asyncio.timeout(1):
                    while not agent._write_queue.empty():
                        await asyncio.sleep(0)
                (task,) = agent.context.store.list_tasks()
                assert task["title"] == "read the field" and task["status"] == outcome
                agent.context.compactions = 1
                assert "read the field" not in agent.context.live_snapshot()
            finally:
                await agent.close()

    asyncio.run(run())


def test_direct_snapshot_retains_only_observed_actions_across_two_compactions():
    async def run():
        holder = [None]
        session = holder[0] = Session(Config(stt="none"), _FakeWS(holder))
        session.mode = "guide"
        replies = (
            ["key Enter\ndraw_label 10 20 LABEL_R73\nwait 0\nkey unsent\n"] + ["wait 0\n"] * 18 + ["done checked\n"]
        )
        agent = session.live = QwenDirectLiveAgent(
            session, adapter=_StubAdapter(replies), max_steps=20, stall_limit=0.0
        )
        await agent.start()
        try:
            session.media(HEADER.pack(1, 0.1, 1) + _jpeg(640, 400))
            await agent._run_utterance(bytes(640))
            assert agent.context.compactions == 2
            snapshot = agent.context.live_snapshot()
            assert "LABEL_R73" in snapshot and "unsent" not in snapshot
            assert "wait 0" not in snapshot and "key Enter" not in snapshot
        finally:
            await agent.close()

    asyncio.run(run())


def test_live_rollover_keeps_explicit_tasks_and_notes(tmp_path, monkeypatch):
    monkeypatch.setattr("freefall.skydive.context.load_or_create_local_key", lambda: bytes(32))

    async def run(path):
        holder = [None]
        session = holder[0] = Session(Config(stt="none"), _FakeWS(holder))
        agent = session.live = QwenDirectLiveAgent(session, adapter=_StubAdapter([]), db_path=path)
        await agent.start()
        try:
            ctx = agent.context
            ctx.set_task("manual", "read the field")
            ctx.add_note("read only")
            ctx.policy.max_hot_images = 1
            ctx.policy.max_turns_before_compact = 2
            for _ in range(3):
                turn = ctx.start_turn(user_text="look", frame=None)
                ctx.finish_turn(turn, "inspect", "ok")
            assert "manual:active:read the field" in ctx._window_header
            assert "read only" in ctx._window_header and "step 1: act=inspect" in ctx._window_header
        finally:
            await agent.close()

    for path in (":memory:", tmp_path / "memory.db"):
        asyncio.run(run(path))


def test_direct_persistent_writer_yields_during_sqlite_contention(tmp_path, monkeypatch):
    key = bytes(32)
    monkeypatch.setattr("freefall.skydive.context.load_or_create_local_key", lambda: key)
    path = tmp_path / "memory.db"

    class Speech(_StubAdapter):
        async def stream_turn(self, **kwargs):
            async for delta in super().stream_turn(**kwargs):
                yield delta
            self.last_telemetry.transcript = "read the field"

    async def run():
        holder = [None]
        session = holder[0] = Session(Config(stt="none"), _FakeWS(holder))
        adapter = Speech(["note first\ndone ok\n", "done next\n", "load_history 1\n", "done ok\n"])
        agent = session.live = QwenDirectLiveAgent(session, adapter=adapter, db_path=path, max_steps=2)
        ctx = agent.context
        ctx.policy.max_hot_images = 1
        ctx.policy.max_turns_before_compact = 2
        loop = asyncio.get_running_loop()
        attempted = asyncio.Event()

        def trace(sql):
            if sql.lstrip().startswith("INSERT"):
                loop.call_soon_threadsafe(attempted.set)

        ctx.store.db.execute("PRAGMA busy_timeout=1000")
        ctx.store.db.set_trace_callback(trace)
        blocker = sqlite3.connect(path)
        await agent.start()
        try:
            blocker.execute("BEGIN IMMEDIATE")
            session.media(HEADER.pack(1, 0.1, 1) + _jpeg(640, 400))
            await agent._run_utterance(bytes(640))
            # Only this event loop can release the competing transaction. A
            # synchronous writer must hit SQLITE_BUSY before we can resume.
            await asyncio.wait_for(attempted.wait(), 2)
            assert not agent.stats["last_error"]
            first = ctx._window_turns[0].frame
            session.media(HEADER.pack(2, 0.2, 1) + bytes(960))
            assert agent.vad.preroll[-1] == bytes(640)
            session.media(HEADER.pack(1, 0.3, 2) + _jpeg(640, 400, (10, 20, 30)))
            await agent._run_utterance(bytes(640))
            assert ctx._window_turns[-1].frame.seq == 2
            await agent._run_utterance(bytes(640))
            assert ctx.compactions and ctx._window_turns[0].step_id > 1
            assert "load_history->recalled(1)" in adapter.turn_texts[-1]
            assert ctx.recall_frame(1).jpeg == first.jpeg
            assert "[step 1] first" in ctx._window_header
            assert "voice_goal:done:read the field" in adapter.turn_texts[2]
            assert "voice_goal:active:read the field" in adapter.turn_texts[3]
            await agent.takeover()
            assert agent._cancel_event.is_set()
            assert not agent.stats["last_error"]
        finally:
            blocker.close()
            await agent.close()

        assert not agent.stats["last_error"]
        store = ColdMemoryStore(path, encryption_key=key)
        try:
            (task,) = store.list_tasks(prefix=ctx._prefix)
            assert (task["title"], task["status"]) == ("read the field", "done")
            files = store.list_files(prefix=ctx._prefix)
            assert files["vfs/notes.md"] == "[step 1] first"
            assert "step 1: act=note first" in files["vfs/compacted.md"]
            assert sorted(ctx._archive_ids) == [1, 2, 3, 4]
            assert store.load_step_frame(ctx._archive_ids[1]).jpeg == first.jpeg
        finally:
            store.close()

    asyncio.run(run())


def test_direct_note_does_not_promise_durable_save_while_sqlite_is_locked(tmp_path, monkeypatch):
    monkeypatch.setattr("freefall.skydive.context.load_or_create_local_key", lambda: bytes(32))
    path = tmp_path / "notes.sqlite"

    async def run():
        holder = [None]
        ws = _FakeWS(holder)
        s = holder[0] = Session(Config(stt="none"), ws)
        adapter = _StubAdapter(["note alpha\nwait 0\n", "done ok\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, db_path=path)
        ctx = agent.context
        ctx.store.db.execute("PRAGMA busy_timeout=0")
        blocker = sqlite3.connect(path)
        await agent.start()
        try:
            blocker.execute("BEGIN IMMEDIATE")
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg(640, 400))
            await agent._run_utterance(bytes(640))
            await agent._write_queue.join()
            assert "note->note_in_session" in adapter.turn_texts[1]
            assert "alpha" in ctx._live_notes
            assert ctx.store.list_files(prefix=ctx._prefix) == {}
            assert not ctx.store.db.in_transaction
            assert agent.stats["write_failures"] > 1
            assert agent.stats["last_error"] == "write_err:OperationalError"
            texts = [m["data"]["text"] for m in ws.messages if m["type"] == "live.transcript"]
            assert texts.count("本次会话的历史记录未能完整保存。") == 1
            blocker.rollback()
            ctx.queue_note("beta")
            await agent._write_queue.join()
            assert ctx.store.list_files(prefix=ctx._prefix)["vfs/notes.md"] == "[step 2] beta"
        finally:
            blocker.close()
            await agent.close()

    asyncio.run(run())


def test_direct_cold_recall_during_unrelated_write(tmp_path, monkeypatch):
    from freefall.skydive.vision import scale_frame

    monkeypatch.setattr("freefall.skydive.context.load_or_create_local_key", lambda: bytes(32))
    path = tmp_path / "history #1.sqlite"

    async def run():
        holder = [None]
        s = holder[0] = Session(Config(stt="none"), _FakeWS(holder))
        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), db_path=path)
        ctx = agent.context
        ctx.policy.max_hot_images = 1
        ctx.policy.max_turns_before_compact = 2
        blocker = sqlite3.connect(path)
        await agent.start()
        try:
            first = scale_frame(_jpeg(640, 400), frame_ts=12.5, seq=42)
            for frame in (first, None, None):
                ctx.queue_turn(ctx.start_turn(user_text="", frame=frame), "wait 0", "ok")
            await ctx.writes.join()
            assert ctx._window_turns[0].step_id > 1 and 1 in ctx._archive_ids
            attempted = asyncio.Event()
            loop = asyncio.get_running_loop()

            def trace(sql):
                if sql.lstrip().startswith("INSERT"):
                    loop.call_soon_threadsafe(attempted.set)

            ctx.store.db.set_trace_callback(trace)
            blocker.execute("BEGIN IMMEDIATE")
            ctx.queue_note("pending")
            # Only this coroutine can release the later write. The committed
            # frame must be readable from the WAL while it is still pending.
            async with asyncio.timeout(2):
                await attempted.wait()
                image = await ctx.recall(1)
            assert image is not None and image.jpeg == first.jpeg
            assert (image.seq, image.frame_ts, image.tier) == (1, 12.5, "recalled")
            assert await ctx.recall(2) is None
            assert await ctx.recall(99) is None
            assert ctx.store.load_committed_frame(ctx._archive_ids[1], "session/another/") is None
            assert not agent.stats["write_failures"]
            blocker.rollback()
            await ctx.writes.join()
            assert ctx.store.read_file(ctx._prefix + "vfs/notes.md") == "[step 3] pending"
        finally:
            blocker.close()
            await agent.close()

    asyncio.run(run())


def test_direct_archive_reuses_only_identical_images_without_losing_steps(tmp_path, monkeypatch):
    from dataclasses import replace

    from freefall.skydive.vision import scale_frame

    monkeypatch.setattr("freefall.skydive.context.load_or_create_local_key", lambda: bytes(32))

    async def run(path):
        holder = [None]
        s = holder[0] = Session(Config(stt="none"), _FakeWS(holder))
        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), db_path=path)
        ctx = agent.context
        await agent.start()
        try:
            original = scale_frame(_jpeg(640, 400), frame_ts=0, seq=1)
            alternate = scale_frame(_jpeg(640, 400, (0, 0, 0)), frame_ts=0, seq=2)
            frames = [original, alternate, replace(original, src_width=1280)] * 6
            for i, frame in enumerate(frames, 1):
                turn = ctx.start_turn(user_text="", frame=replace(frame, seq=i, frame_ts=float(i)))
                ctx.queue_turn(turn, "wait 0", f"step-{i}")
            await agent._write_queue.join()
            assert not agent.stats["last_error"] and ctx.compactions
            rows = ctx.store.db.execute(
                "SELECT step_id, receipt, frame_blob_id FROM history_items ORDER BY ts"
            ).fetchall()
            assert len(rows) == len(frames) and len({row[2] for row in rows}) == 3
            assert ctx.store.db.execute("SELECT count(*) FROM history_blobs").fetchone() == (3,)
            for i, ((key, receipt, _), expected) in enumerate(zip(rows, frames), 1):
                image = ctx.store.load_step_frame(key)
                assert image is not None and image.jpeg == expected.jpeg
                assert image.src_width == expected.src_width and image.frame_ts == i
                assert receipt == f"step-{i}"
            assert (await ctx.recall(1)).seq == 1
        finally:
            await agent.close()

    asyncio.run(run(":memory:"))
    asyncio.run(run(tmp_path / "archive.sqlite"))


def test_direct_history_miss_is_not_reported_as_recalled():
    async def run():
        holder = [None]
        session = Session(Config(stt="none"), _FakeWS(holder))
        holder[0] = session
        session.mode = "guide"
        adapter = _StubAdapter(["load_history 999\n", "done ok\n"])
        agent = session.live = QwenDirectLiveAgent(session, adapter=adapter, max_steps=2)
        await agent.start()
        try:
            session.media(HEADER.pack(1, 0.1, 1) + _jpeg(640, 400))
            await agent._run_utterance(bytes(640))
            assert "load_history->history_unavailable(999)" in adapter.turn_texts[1]
            assert "recalled(" not in adapter.turn_texts[1]
        finally:
            await agent.close()

    asyncio.run(run())


def test_scale_frame_zero_copy_and_qwen_ws_pruning():
    from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter
    from freefall.skydive.context import ContextManager
    from freefall.skydive.vision import scale_frame

    # 1. Zero-copy JPEG pass-through when already 32x32-aligned within budget
    raw_jpg = _jpeg(384, 448)
    sf = scale_frame(raw_jpg, frame_ts=1.0, seq=1, tier="cruise", budget_tokens=168)
    assert sf.width == 384 and sf.height == 448 and sf.tiles == 168
    assert sf.jpeg == raw_jpg

    # 2. In-place WS pruning deletes older turn items while preserving pinned voice goal
    class _FakeRTWS:
        def __init__(self) -> None:
            self.sent: list[dict] = []
            self._queue: list[str] = []
            self._seq = 0

        async def send(self, raw: str) -> None:
            import json

            ev = json.loads(raw)
            self.sent.append(ev)
            et = ev.get("type")
            if et == "conversation.item.create":
                self._seq += 1
                item = dict(ev.get("item") or {})
                item["id"] = f"item_{self._seq}"
                self._queue.append(json.dumps({"type": "conversation.item.created", "item": item}))
            elif et == "response.create":
                self._seq += 1
                self._queue.append(
                    json.dumps({"type": "conversation.item.created", "item": {"id": f"resp_{self._seq}"}})
                )
                if self._seq == 1:
                    self._queue.append(
                        json.dumps(
                            {
                                "type": "conversation.item.input_audio_transcription.completed",
                                "transcript": "帮我玩到2048",
                            }
                        )
                    )
                self._queue.append(json.dumps({"type": "response.text.delta", "delta": "key right"}))
                self._queue.append(json.dumps({"type": "response.done", "response": {"usage": {"input_tokens": 200}}}))

        async def recv(self) -> str:
            return self._queue.pop(0)

        async def close(self) -> None:
            return None

    async def _run_prune():
        ad = QwenRealtimeAdapter("sk-test-only", max_hot_ws_turns=2)
        fake_ws = _FakeRTWS()
        ad._ws = fake_ws
        ctx = ContextManager(system_prompt="test")
        for i in range(4):
            ctx.start_turn(user_text=f"step {i}", frame=sf)
            chunks = []
            async for d in ad.stream_turn(
                context=ctx,
                frame=sf,
                user_text="" if i == 0 else f"step {i}",
                audio_pcm=(b"\x01\x00" * 640) if i == 0 else None,
            ):
                chunks.append(d)
            assert "".join(chunks) == "key right"

        deletes = [m["item_id"] for m in fake_ws.sent if m.get("type") == "conversation.item.delete"]
        pinned = [
            m
            for m in fake_ws.sent
            if m.get("type") == "conversation.item.create"
            and any(
                "[Active voice goal]: 帮我玩到2048" in str(c.get("text", ""))
                for c in (m.get("item") or {}).get("content", [])
            )
        ]
        assert len(deletes) >= 1
        assert len(pinned) == 1
        assert ad._ws_pruned_items == len(deletes)

    async def _run_new_voice(previous_steps):
        ad = QwenRealtimeAdapter("offline", max_hot_ws_turns=1)
        socket = ad._ws = _FakeRTWS()
        ctx = ContextManager(system_prompt="test")
        try:
            for i in range(previous_steps + 4):
                ctx.start_turn(user_text="", frame=sf)
                audio = bytes(1280) if i in (0, previous_steps) else None
                async for _ in ad.stream_turn(context=ctx, frame=sf, user_text="", audio_pcm=audio):
                    pass
                if i == previous_steps - 1:
                    boundary = len(socket.sent)
            before, after = socket.sent[:boundary], socket.sent[boundary:]
            assert sum("Active voice goal" in str(e) for e in before) == int(previous_steps > 2)
            assert not any("帮我玩到2048" in str(e) for e in after)
            if previous_steps > 2:
                # The first pin is the third user/response pair's text item.
                pin = next(i for i, e in enumerate(before) if "Active voice goal" in str(e))
                n = 1 + sum(e["type"] in ("conversation.item.create", "response.create") for e in before[:pin])
                assert {"type": "conversation.item.delete", "item_id": f"item_{n}"} in after
        finally:
            await ad.close()
            ctx.store.close()

    async def _run_snapshot():
        ad = QwenRealtimeAdapter("sk-test-only", max_hot_ws_turns=2)
        socket = ad._ws = _FakeRTWS()
        ctx = ContextManager(system_prompt="test")
        # Simulate an existing archive reused by another session.
        ctx.store.upsert_task("prior", "prior-session", "active")
        ctx.store.append_note("vfs/notes.md", "prior-session")
        ctx.set_task("current", "choose a button")
        ctx.add_note("blue button")
        for i in range(16):
            ctx.start_turn(user_text="", frame=sf, receipt=f"observed_{i}")
            audio = bytes(1280) if i == 12 else None
            hint = ctx.latest_turn_text() + "\nfield value only" if i == 15 else ""
            async for _ in ad.stream_turn(context=ctx, frame=sf, user_text=hint, audio_pcm=audio):
                pass
        assert ctx.compactions == 1
        texts = [
            event["item"]["content"][0]["text"] for event in socket.sent if event["type"] == "conversation.item.create"
        ]
        assert all("prior-session" not in text for text in texts)
        snapshots = [text for text in texts if "[MEMORY SNAPSHOT]" in text]
        # The first remote eviction is earlier than local compaction.
        # Repeat only when the text carrying the previous snapshot is pruned.
        assert len(snapshots) == 5
        for text, step in zip(snapshots, [3, 6, 9, 12, 15]):
            assert "choose a button" in text and "blue button" in text
            assert text.count(f"prev_receipt: observed_{step}") == 1
            assert ("field value only" in text) == (step == 15)
        await ad.close()
        ctx.store.close()

    asyncio.run(_run_snapshot())
    asyncio.run(_run_prune())
    asyncio.run(_run_new_voice(1))
    asyncio.run(_run_new_voice(4))


def test_p0_p1_p2_encrypted_memory_spectral_vad_roi_load_history_streaming_ink_sei_flywheel(tmp_path):
    import json
    import pytest
    from freefall.skydive.audio import SpectralSileroVAD
    from freefall.skydive.context import ColdMemoryStore, open_local_bytes, seal_local_bytes
    from freefall.skydive.dsl import parse_dsl_line

    # 1. Authenticated local encryption-at-rest + tamper detection
    key = b"k" * 32
    db_file = tmp_path / "mem.db"
    store = ColdMemoryStore(db_file, encrypt=True, encryption_key=key)
    store.write_file("vfs/secret.md", "机密采购预算 4280")
    store.put_blob("b1", "frame", "image/jpeg", b"\xff\xd8RAW_JPEG_DATA\xff\xd9")
    # Raw SQLite row MUST NOT contain plaintext
    raw_row = store.db.execute("SELECT content FROM files WHERE path='vfs/secret.md'").fetchone()[0]
    assert raw_row.startswith("ENC:") and "4280" not in raw_row
    assert store.read_file("vfs/secret.md") == "机密采购预算 4280"
    assert store.get_blob("b1")["data"] == b"\xff\xd8RAW_JPEG_DATA\xff\xd9"
    # Tampered ciphertext must fail MAC verification
    sealed = bytearray(seal_local_bytes(b"hello", key))
    sealed[-1] ^= 0xFF
    with pytest.raises(ValueError):
        open_local_bytes(bytes(sealed), key)
    store.close()

    # 2. SpectralSileroVAD rejects single 20ms broadband click impulse, accepts real sustained speech tone
    vad = SpectralSileroVAD(silence_ms=100)
    click_impulse = struct.pack("<320h", *[18000 if i % 2 == 0 else -18000 for i in range(320)])
    assert vad.feed(click_impulse) is None
    assert not vad.is_speaking
    speech_chunk = struct.pack("<320h", *[int(5000 * math.sin(2 * math.pi * 440 * i / 16000)) for i in range(320)])
    silent_chunk = bytes(640)
    utt = None
    for _ in range(10):
        vad.feed(speech_chunk)
    assert vad.is_speaking
    for _ in range(8):
        res = vad.feed(silent_chunk)
        if res is not None:
            utt = res
    assert utt is not None and len(utt.pcm) > 0

    # 3. Full drawing primitives (circle, arrow, line, ink)
    assert parse_dsl_line("draw_circle 500 400 80 重点").verb == "draw_circle"
    assert parse_dsl_line("draw_arrow 100 100 400 400 这里").verb == "draw_arrow"
    assert parse_dsl_line("draw_line 10 20 300 400").verb == "draw_line"
    ink_cmd = parse_dsl_line("draw_ink 100 100 200 150 300 200")
    assert ink_cmd is not None and len(ink_cmd.args["points"]) == 3

    # 4. Full P0+P1+P2 integration inside real StarDive Session
    async def _run_full():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        cfg = Config(stt="none", live_silence_ms=650)
        s = Session(cfg, ws)
        holder[0] = s
        s.mode = "drive"

        fw_dir = tmp_path / "flywheel"
        adapter = _StubAdapter(
            [
                "draw_circle 500 500 60 提示\ndraw_arrow 100 100 300 300 点这\ndraw_ink 100 100 200 200 300 250\nload_history 1\ndone 完成\n",
            ]
        )
        agent = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=2,
            db_path=tmp_path / "session_mem.db",
            encrypt_memory=True,
            flywheel_dir=fw_dir,
            stream_dsl_deltas=True,
        )
        s.live = agent
        await agent.start()
        agent.update_pointer(320.0, 240.0, vx=12.0, vy=-4.0, display_origin=(0, 0), display_size=(1280, 800))
        s.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800, color=(20, 20, 20)))

        pcm = _pcm24k_tone(400) + bytes(24000 * 2)
        step = 960
        for i in range(0, len(pcm), step):
            s.media(HEADER.pack(2, 0.2 + i / 48000.0, i // step + 1) + pcm[i : i + step])

        for _ in range(60):
            if agent.stats["steps"] >= 1 and agent.stats["async_writes_completed"] >= 1:
                break
            await asyncio.sleep(0.02)

        draw_shapes = {(m.get("data") or {}).get("shape") for m in ws.messages if m.get("type") == "ink.draw"}
        assert {"circle", "arrow", "line"} <= draw_shapes
        circle = next(
            m["data"]["params"]
            for m in ws.messages
            if m.get("type") == "ink.draw" and m["data"].get("shape") == "circle"
        )
        assert (circle["x"], circle["y"], circle["r"]) == (640, 400, 48)
        assert agent.stats["history_recalls"] == 1
        assert agent.stats["async_writes_completed"] >= 1
        assert "cursor=(250,300)" in agent.context.latest_turn_text()
        assert "sei_cursor_pt" not in agent.context.latest_turn_text()
        assert "pt_per_px" not in agent.context.latest_turn_text()

        # Verify ROI mutation guard blocks stale click when bright popup appears on newer frame!
        s.media(HEADER.pack(1, 0.5, 2) + _jpeg(1280, 800, color=(240, 240, 240)))
        old_frame = Frame(t=0.1, jpeg=_jpeg(1280, 800, color=(20, 20, 20)), width=1280, height=800, seq=1)
        rcpt, _ = await agent._dispatch_dsl(ActionCommand("click", {"x": 500, "y": 500}), old_frame, 0.4)
        assert rcpt.startswith("skipped_roi_mutated")
        assert agent.stats["roi_blocks"] == 1

        await agent.close()
        # Verify FlywheelRecorder wrote synchronized manifest + trajectory + audio.wav + frames
        ep_dirs = list(fw_dir.iterdir())
        assert len(ep_dirs) == 1
        manifest = json.loads((ep_dirs[0] / "manifest.json").read_text(encoding="utf-8"))
        assert manifest["schema"] == "stardive-flywheel-v1"
        assert manifest["frames"] >= 1 and manifest["has_audio_wav"] and manifest["events"] >= 1

    asyncio.run(_run_full())


def test_live_audio_commit_matches_vad_even_after_partial_append_or_takeover():
    import base64
    import json

    from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter
    from freefall.skydive.context import ContextManager

    class Socket:
        def __init__(self):
            self.buffer = bytearray()
            self.commits = []

        async def send(self, raw):
            msg = json.loads(raw)
            if msg["type"] == "input_audio_buffer.append":
                self.buffer.extend(base64.b64decode(msg["audio"]))
            elif msg["type"] == "input_audio_buffer.clear":
                self.buffer.clear()
            elif msg["type"] == "input_audio_buffer.commit":
                self.commits.append(bytes(self.buffer))
                self.buffer.clear()

        async def recv(self):
            return '{"type":"response.done"}'

    async def run():
        adapter = QwenRealtimeAdapter("offline")
        socket = adapter._ws = Socket()
        context = ContextManager(system_prompt="offline")
        full = b"a" * 640 + b"b" * 640 + b"c" * 640
        for sent, active in [(full[:640], True), (full, True), (b"x" * 640, False), (full[640:], True)]:
            await adapter.push_live_audio(sent)
            async for _ in adapter.stream_turn(
                context=context, frame=None, user_text="", audio_pcm=full, prestreamed_audio=active
            ):
                pass
        assert socket.commits == [full] * 4

    asyncio.run(run())


def test_qwen_direct_inspect_requests_high_res_frame_and_reaches_2048_budget():
    import json

    class _InspectAdapter(ModelSessionAdapter):
        arch = "realtime_ws"
        model = "qwen3.8-omni-flash-realtime"
        name = "stub:inspect"

        def __init__(self, replies: list[str]) -> None:
            super().__init__()
            self._replies = list(replies)
            self.seen_frames: list[tuple[str, int, int, int]] = []

        async def stream_turn(
            self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None
        ) -> AsyncIterator[str]:
            if frame is not None:
                self.seen_frames.append((frame.tier, frame.src_width, frame.src_height, frame.tiles))
            txt = self._replies.pop(0) if self._replies else "done ok\n"
            self.last_telemetry = TurnTelemetry(
                model=self.model, arch=self.arch, audio_mode="text_only", ttft_ms=5.0, raw_text=txt
            )
            yield txt

    class _InspectWS:
        def __init__(self, holder: list[Session | None], *, send_hi_res: bool) -> None:
            self.messages: list[dict] = []
            self._holder = holder
            self._send_hi_res = send_hi_res

        async def send(self, raw) -> None:
            msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
            self.messages.append(msg)
            if msg.get("type") == "frame.request" and self._send_hi_res:
                s = self._holder[0]
                assert s is not None
                edge = msg["data"]["max_edge"]
                w, h = edge, int(edge * 800 / 1280)
                seq = s.ring.seq + 1
                img = _jpeg(w, h, color=(200, 210, 220))
                loop = asyncio.get_running_loop()
                loop.call_soon(s.media, HEADER.pack(1, float(seq), seq) + img)
                meta = json.dumps(
                    {
                        "type": "media.frame.meta",
                        "id": f"m_{seq}",
                        "session": s.id,
                        "ts": float(seq),
                        "data": {"seq": seq, "width": w, "height": h, "display": 1, "scale": 2},
                    }
                )
                loop.call_soon(lambda: asyncio.create_task(s.receive(meta)))

    async def _run(with_cap: bool):
        holder: list[Session | None] = [None]
        ws = _InspectWS(holder, send_hi_res=with_cap)
        cfg = Config(stt="none", live_silence_ms=650)
        s = Session(cfg, ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        s.consent = True
        if with_cap:
            s.capabilities.add("frame.inspect")
        adapter = _InspectAdapter(["inspect\n", "done 看清了\n"])
        agent = QwenDirectLiveAgent(s, "qwen-direct:qwen3.8-omni-flash-realtime", adapter=adapter, max_steps=3)
        s.live = agent
        await agent.start()

        s.media(HEADER.pack(1, 0.1, 1) + _jpeg(1280, 800))
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1280, "height": 800, "display": 1, "scale": 2},
                }
            )
        )
        await agent._run_utterance(None, "点右上角小图标")
        await agent.close()
        return ws.messages, adapter.seen_frames

    msgs, seen = asyncio.run(_run(with_cap=True))
    reqs = [m for m in msgs if m.get("type") == "frame.request"]
    assert len(reqs) == 1 and reqs[0]["data"] == {"max_edge": 2048}
    assert seen[0][0] == "cruise" and seen[0][1:3] == (1280, 800) and seen[0][3] <= 768
    assert seen[1][0] == "inspect" and seen[1][1:3] == (2048, 1280) and 1800 <= seen[1][3] <= 2048

    # Older client without frame.inspect never receives frame.request
    msgs_old, seen_old = asyncio.run(_run(with_cap=False))
    assert not any(m.get("type") == "frame.request" for m in msgs_old)
    assert seen_old[1][0] == "inspect" and seen_old[1][1:3] == (1280, 800)
