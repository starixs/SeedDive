"""Regression tests for queue multi-step fighting and action-vs-write conflicts."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from collections import deque
from contextlib import closing
from types import SimpleNamespace

import pytest

from freefall.config import RAIXIS_SKYDIVE, Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server import windows_ui
from freefall.server.session import HEADER, Session
from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter
from freefall.skydive.context import ColdMemoryStore
from brain_host import as_brain_host
from test_qwen_direct_session import _FakeWS, _StubAdapter, _jpeg
from test_seed_control import desktop
from test_seed_stream import control, until
from test_server import frame


def test_seed_multistep_batch_does_not_emit_listening_between_lines(monkeypatch):
    """P0 #1: Multi-line LiveAgent.tool_act must not emit Listening between lines of one batch."""
    as_brain_host(monkeypatch, "macos")

    async def run():
        async with desktop(monkeypatch, "background") as d:
            d.ack = False
            # Simulate a real macOS ClientSession: click binds a one-shot clickedField,
            # and any Listening label triggers halt(nack: nil) -> releaseAll() -> clickedField = nil.
            clicked_field: list[str | None] = [None]
            orig_receive = d.receive

            async def mac_like_receive(raw):
                await orig_receive(raw)
                if isinstance(raw, bytes):
                    return
                ev = json.loads(raw)
                if ev["type"] == "computer.label.updated" and ev["data"]["label"] == "Listening":
                    clicked_field[0] = None

            d.s.ws = SimpleNamespace(send=mac_like_receive)
            d.call("input", view=1, lines=["click 30 40", 'type "synthetic-text"', "press tab"])
            await until(lambda: len(d.commands) == 1)
            click_id = d.commands[0]["cmd_id"]
            clicked_field[0] = click_id
            d.s.resolve(click_id, {"ok": True, "at": 0.4, "observed": {"text_target": "bound"}})
            await until(lambda: d.s.live._click)

            # Frame arrives after click -> SeedRealtimeAgent dispatches line 2 with after_click.
            d.s.media(frame(2, "blue"))
            await d.s.receive(control("media.frame.meta", seq=2, display=0, scale=1.0, captured=0.5))
            await until(lambda: len(d.commands) == 2)
            assert d.commands[1]["after_click"] == click_id
            # Before the fix, Listening was emitted right after line 1 and wiped clicked_field[0]!
            assert clicked_field[0] == click_id, "Listening was emitted between click and type in the same batch"

            d.ack = True
            d.s.resolve(d.commands[1]["cmd_id"], {"ok": True})
            result = await d.result("input")
            assert result["ok"] is True
            # After the entire batch finishes, Listening IS emitted once so leftover bindings clear.
            assert clicked_field[0] is None

    asyncio.run(run())


def test_qwen_inter_step_window_blocks_concurrent_session_work():
    """P0 #2: Session.turn_busy() must stay True between Step 1 and Step 2 of QwenDirectLiveAgent."""

    class TwoStepAdapter:
        arch = "realtime_ws"
        max_hot_ws_turns = 4

        def __init__(self):
            self.step1_done = asyncio.Event()
            self.allow_step2 = asyncio.Event()
            self.calls = 0
            self.last_telemetry = SimpleNamespace(
                error="",
                cancelled=False,
                transcript="",
                input_tokens=10,
                output_tokens=5,
                audio_tokens=0,
                image_tokens=10,
                cached_tokens=0,
                ttft_ms=10.0,
                extra={},
            )

        async def open(self, system_prompt: str):
            return None

        async def close(self, *, abort: bool = False):
            return None

        async def retire_socket(self, *, abort: bool = False, preserve_goal: bool = True):
            return None

        async def stream_turn(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                yield "click 500 500\n"
                return
            self.step1_done.set()
            await self.allow_step2.wait()
            yield "done finished\n"

    async def run():
        messages: list[dict] = []

        class AckWS:
            def __init__(self):
                self.session: Session | None = None
                self.seq = 1

            async def send(self, raw):
                if isinstance(raw, bytes):
                    return
                ev = json.loads(raw)
                messages.append(ev)
                if ev["type"] == "computer.commands" and self.session is not None:
                    s_ref = self.session
                    for cmd in ev["data"]["cmds"]:
                        t_post = s_ref.clock.now()
                        s_ref.resolve(cmd["cmd_id"], {"ok": True, "at": t_post})
                    self.seq += 1
                    t_cap = s_ref.clock.now() + 0.05
                    s_ref.media(HEADER.pack(1, t_cap, self.seq) + _jpeg(640, 400, (10, 200, 30)))
                    await s_ref.receive(control("media.frame.meta", seq=self.seq, display=0, scale=1.0, captured=t_cap))

        ws = AckWS()
        s = ws.session = Session(Config(stt="none", provider="fake:scripted", decider="local"), ws)
        s.owner = True
        s.mode = "drive"
        s.modes.add("drive")
        adapter = TwoStepAdapter()
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=adapter, max_steps=4, heartbeat_s=0.3, idle_disconnect_s=None, db_path=":memory:"
        )
        await agent.start()
        try:
            s.media(HEADER.pack(1, 0.01, 1) + _jpeg(640, 400))
            await s.receive(control("media.frame.meta", seq=1, display=0, scale=1.0, captured=0.01))
            assert agent.submit_text("执行两步任务")
            await asyncio.wait_for(adapter.step1_done.wait(), timeout=2.0)

            # We are now in the inter-step gap: Step 1 live_act finished (s.acting is False),
            # Step 2 is awaiting LLM inference, and s.job is None.
            assert s.acting is False
            assert s.job is None
            assert s.turn_busy() is True
            with pytest.raises(ValueError, match="busy"):
                await s.call("act", lines=["wait 0"])
            with pytest.raises(ValueError, match="busy"):
                await s.insert_answer("conflict")
            with pytest.raises(ValueError, match="busy"):
                await s.start("competing task", user=False)

            adapter.allow_step2.set()
            await until(lambda: not agent.is_running_task())
            assert s.turn_busy() is False
        finally:
            await agent.close()

    asyncio.run(run())


def test_start_qwen_text_rechecks_idle_after_closing_previous_agent():
    """P1 #3: Concurrent task arriving during _close_qwen_text_agent await must not be overwritten."""

    async def run():
        holder: list[Session | None] = [None]
        s = holder[0] = Session(Config(stt="none", provider="fake:scripted", decider="local"), _FakeWS(holder))
        s.owner = True
        s.mode = "background"
        s.modes.add("background")

        closing_entered = asyncio.Event()
        release_close = asyncio.Event()

        class DummyAgent:
            async def stop_stream(self, writes):
                closing_entered.set()
                await release_close.wait()

        s._qwen_text_agent = DummyAgent()
        s._qwen_text_scope = ("old", "scope")

        first = asyncio.create_task(s.start_qwen_text("task A", "qwen-direct:qwen3.8-omni-flash-realtime"))
        await asyncio.wait_for(closing_entered.wait(), timeout=1.0)

        # Meanwhile another caller legitimately claims s.job while start_qwen_text is awaiting close.
        blocker_done = asyncio.Event()
        existing_job = asyncio.create_task(blocker_done.wait())
        s.job = existing_job
        release_close.set()

        with pytest.raises(ValueError, match="busy"):
            await first
        assert s.job is existing_job
        blocker_done.set()
        await existing_job

    asyncio.run(run())


def test_mid_session_memory_upgrade_preserves_in_flight_writes_without_errors(tmp_path, monkeypatch):
    """P0 #6: Upgrading `:memory:` -> managed disk while writes are queued must not fail on closed DB."""
    monkeypatch.setattr("freefall.skydive.context.load_or_create_local_key", lambda: b"U" * 32)

    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        s = holder[0] = Session(
            Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), ws
        )
        s.owner = True
        s.mode = "background"
        s.modes.add("background")

        agent = s.live = QwenDirectLiveAgent(
            s, adapter=_StubAdapter(["done first\n", "done second\n"]), idle_disconnect_s=None
        )
        await agent.start()
        try:
            assert agent.context.store.path == ":memory:"
            entered, release = threading.Event(), threading.Event()
            old_store = agent.context.store
            orig_archive = old_store._archive_turn

            def slow_archive(*args):
                entered.set()
                assert release.wait(5)
                return orig_archive(*args)

            old_store._archive_turn = slow_archive
            s.media(HEADER.pack(1, 1.0, 1) + _jpeg(320, 200))
            await agent._run_utterance(None, "第一句", text_input=True)
            # Queue one more old_store write while the first is blocked/pending.
            agent.context.queue_note("旧内存笔记")

            # Upgrade from :memory: to disk while old_store writes are still queued/in-flight.
            s.set_memory("开启持久化记忆")
            assert agent.context.store.path == str(tmp_path / "fastbrain-memory.sqlite")
            release.set()
            await agent._write_queue.join()

            assert agent.stats["write_failures"] == 0, f"unexpected write error: {agent.stats['last_error']}"
            errors = [
                m["data"]["text"]
                for m in ws.messages
                if m["type"] == "live.transcript" and "未能完整保存" in m["data"].get("text", "")
            ]
            assert errors == []

            # Subsequent turn writes cleanly to the upgraded disk store.
            s.media(HEADER.pack(1, 2.0, 2) + _jpeg(320, 200, (0, 180, 90)))
            await agent._run_utterance(None, "第二句落盘", text_input=True)
            await agent._write_queue.join()
            assert agent.stats["write_failures"] == 0
            with closing(
                ColdMemoryStore(tmp_path / "fastbrain-memory.sqlite", encrypt=True, encryption_key=b"U" * 32)
            ) as chk:
                assert chk.table_counts()["history_items"] >= 1
        finally:
            release.set()
            await agent.close()

    asyncio.run(run())


def test_recall_handles_sqlite_lock_gracefully_and_disk_store_sets_busy_timeout(tmp_path, monkeypatch):
    """P1 #7: Disk store configures busy_timeout, and recall() degrades cleanly under EXCLUSIVE lock."""
    monkeypatch.setattr("freefall.skydive.context.load_or_create_local_key", lambda: b"B" * 32)
    db_path = tmp_path / "locked.sqlite"

    async def run():
        holder: list[Session | None] = [None]
        s = holder[0] = Session(Config(stt="none", provider="fake:scripted", decider="local"), _FakeWS(holder))
        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), db_path=db_path, idle_disconnect_s=None)
        await agent.start()
        try:
            busy_ms = agent.context.store.db.execute("PRAGMA busy_timeout;").fetchone()[0]
            assert busy_ms >= 5000

            # Force load_scope_frame / recall_frame to hit sqlite3.OperationalError (as during VACUUM).
            monkeypatch.setattr(
                agent.context.store,
                "load_committed_frame",
                lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")),
            )
            monkeypatch.setattr(
                agent.context.store,
                "load_step_frame",
                lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")),
            )
            agent.context._archive_ids[1] = -1
            assert await agent.context.recall(1) is None
            agent.context._archive_ids.clear()
            assert await agent.context.recall(1) is None
        finally:
            await agent.close()

    asyncio.run(run())


def test_revoke_memory_cancels_active_turn_and_never_closes_replacement_socket(tmp_path, monkeypatch):
    """P1 #8: revoke_memory cancels in-flight turn cleanly and detaches only the old WS."""
    monkeypatch.setattr("freefall.skydive.context.load_or_create_local_key", lambda: b"R" * 32)

    class FakeWS:
        def __init__(self, name: str):
            self.name = name
            self.closed = False
            self.closing = asyncio.Event()
            self.finish = asyncio.Event()
            self.transport = None

        async def close(self):
            self.closing.set()
            if self.name == "old":
                await self.finish.wait()
            self.closed = True

    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        s = holder[0] = Session(
            Config(stt="none", provider="fake:scripted", decider="local", data_dir=str(tmp_path)), ws
        )
        s.owner = True
        s.mode = "background"
        s.modes.add("background")
        s.set_memory("旧偏好")

        in_stream = asyncio.Event()
        adapter = QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        old_ws = FakeWS("old")
        adapter._ws = old_ws

        async def blocked_stream(**kwargs):
            in_stream.set()
            await asyncio.Future()
            yield ""

        monkeypatch.setattr(adapter, "stream_turn", blocked_stream)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, idle_disconnect_s=None)
        await agent.start()
        try:
            s.media(HEADER.pack(1, 1.0, 1) + _jpeg(320, 200))
            assert agent.submit_text("进行中的长任务")
            await asyncio.wait_for(in_stream.wait(), timeout=2.0)

            active = agent._active_turn
            assert active is not None and not active.done()
            s.set_memory("")
            assert active.cancelling() and adapter._ws is None
            # Immediately attach a brand-new WS as if a fresh turn opened one.
            new_ws = FakeWS("new")
            adapter._ws = new_ws
            async with asyncio.timeout(0.06):
                await old_ws.closing.wait()
                assert not old_ws.closed and adapter._ws is new_ws
                old_ws.finish.set()
                assert agent._revoke_close_task is not None
                await agent._revoke_close_task
                # Do not schedule another loop turn for an already completed
                # task. Waiting must not itself cancel a still-active turn.
                if not active.done():
                    await asyncio.wait((active,))

            assert active.done() and adapter._ws is new_ws
            assert old_ws.closed is True
            assert new_ws.closed is False, "stale revoke close task must not close replacement socket"
            assert agent._active_turn is None or agent._active_turn.done()
            err_replies = [
                m["data"]["text"]
                for m in ws.messages
                if m["type"] in ("say", "live.transcript") and "操作中断" in m["data"].get("text", "")
            ]
            assert err_replies == []
        finally:
            old_ws.finish.set()
            await agent.close()

    asyncio.run(run())


def test_revoked_socket_that_never_closes_cannot_strand_shutdown():
    async def run():
        session = Session(Config(stt="none", provider="fake:scripted", decider="local"))
        adapter = QwenRealtimeAdapter("offline", max_hot_ws_turns=4, close_timeout_s=0.01)
        agent = QwenDirectLiveAgent(session, adapter=adapter, db_path=":memory:", idle_disconnect_s=None)
        events = []

        async def blocked():
            events.append("closing")
            try:
                await asyncio.Future()
            finally:
                events.append("drained")

        async def replaced():
            events.append("replacement closed")

        # With a transport the adapter can abort immediately. Exercise the
        # fallback case in which only the asynchronous close is available.
        adapter._ws = SimpleNamespace(close=blocked, transport=None)
        agent.revoke_memory()
        closing = agent._revoke_close_task
        assert closing is not None
        replacement = SimpleNamespace(close=replaced, transport=None)
        adapter._ws = replacement
        try:
            async with asyncio.timeout(0.5):
                await closing
            assert events == ["closing", "drained"]
            assert adapter._ws is replacement and "replacement closed" not in events
        finally:
            await agent.close()

    asyncio.run(run())


def test_windows_ui_filter_packets_exits_when_audio_paused_and_serializes_live_text(monkeypatch):
    """P1 #4: Audio pause aborts in-flight packet backpressure; live_text serializes with live_audio."""

    async def run():
        # Part A: _filter_packets must not trigger _stop_backlog when agent becomes audio_paused.
        s = Session(Config(stt="none", provider="fake:scripted", decider="local"))
        s.owner = True
        s.platform = "windows"
        stop_calls: list[str] = []

        async def fake_live_stop(**kwargs):
            stop_calls.append("stopped")

        s.live_stop = fake_live_stop
        filter_entered = threading.Event()
        release_filter = threading.Event()

        class SlowFilter:
            def push(self, packet: bytes) -> bytes:
                filter_entered.set()
                assert release_filter.wait(2)
                return packet

        agent = SimpleNamespace(
            windows_input=SlowFilter(),
            mic_packets=deque([(time.monotonic() - 0.92, b"\x00" * 2048, 1)]),
            mic_overflow=False,
            _generation=1,
            audio_paused=False,
            audio_backpressured=lambda _n: True,
            feed_audio=lambda _pcm: stop_calls.append("fed"),
        )
        s.live = agent
        monkeypatch.setattr(windows_ui, "send", lambda *a, **k: None)

        task = asyncio.create_task(windows_ui._filter_packets(s, agent))
        assert await asyncio.to_thread(filter_entered.wait, 2)
        await asyncio.sleep(0.12)  # packet is now > 1.0s old while paused
        agent.audio_paused = True
        release_filter.set()
        await asyncio.wait_for(task, timeout=2.0)
        assert stop_calls == [], f"paused audio packet must not feed or kill session: {stop_calls}"

        # Part B: live_audio(true) followed immediately by live_text runs strictly in order.
        order: list[str] = []
        s2 = Session(Config(stt="none", provider="fake:scripted", decider="local"))
        s2.owner = True
        s2.platform = "windows"
        monkeypatch.setenv("STARDIVE_LIVE", "1")
        monkeypatch.setattr(windows_ui, "_enabled", True)
        windows_ui.attach(s2)
        monkeypatch.setattr(windows_ui, "send", lambda *a, **k: None)
        windows_ui._paused_live_spec = RAIXIS_SKYDIVE
        windows_ui._windows_muted_with_task = True

        resume_started = asyncio.Event()
        release_resume = asyncio.Event()

        async def slow_live_start(spec, speak=False):
            order.append("live_start_begin")
            resume_started.set()
            await release_resume.wait()
            s2.live = SimpleNamespace(submit_text=lambda txt: (order.append(f"submit:{txt}"), True)[1])
            order.append("live_start_end")

        async def fail_qwen_text(*args, **kwargs):
            order.append("raced_start_qwen_text")
            raise AssertionError("live_text raced live_start instead of serializing behind it")

        s2.live_start = slow_live_start
        s2.start_qwen_text = fail_qwen_text

        windows_ui._receive({"live_audio": True})
        await asyncio.wait_for(resume_started.wait(), timeout=1.0)
        windows_ui._receive({"live_text": "选项一"})
        await asyncio.sleep(0.02)
        release_resume.set()
        worker = windows_ui._live_audio_worker
        if worker is not None:
            await asyncio.wait_for(worker, timeout=2.0)
        assert order == ["live_start_begin", "live_start_end", "submit:选项一"]

    asyncio.run(run())


def test_discard_queued_turns_keeps_shutdown_in_order():
    """P2 #5: _discard_queued_turns must not move items queued after shutdown ahead of it."""
    holder: list[Session | None] = [None]
    s = holder[0] = Session(Config(stt="none", provider="fake:scripted", decider="local"), _FakeWS(holder))
    agent = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), db_path=":memory:", idle_disconnect_s=None)
    agent._queue.put_nowait(("text", ("first", None, None)))
    agent._queue.put_nowait(("shutdown", None))
    agent._queue.put_nowait(("text", ("after_shutdown", None, None)))

    agent._discard_queued_turns("cancelled", keep_text=True)
    drained = []
    while not agent._queue.empty():
        drained.append(agent._queue.get_nowait()[0])
    assert drained == ["text", "shutdown"]


def test_windows_bridge_history_concurrent_writes_never_collide(tmp_path, monkeypatch):
    """P2 #9: bridge.py history save uses unique temp files and a lock across concurrent writers."""
    import importlib.util
    import sys
    from pathlib import Path

    fake_native = SimpleNamespace(
        apps=lambda: [],
        dismissible_dialog=lambda *a, **k: None,
        focus_bound_app=lambda *a, **k: "target_ready",
        prepare_bound_app=lambda *a, **k: "target_restored",
        screens=lambda: [],
        u=SimpleNamespace(),
    )
    monkeypatch.setitem(sys.modules, "native", fake_native)
    bridge_path = Path(__file__).resolve().parents[1] / "clients" / "windows-app" / "bridge.py"
    spec = importlib.util.spec_from_file_location("stardive_test_bridge", bridge_path)
    bridge = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(bridge)
    monkeypatch.setattr(bridge, "_history_path", lambda: tmp_path / "task-history.json")

    errors: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            for n in range(10):
                bridge.record_history_entry(
                    {"text": f"task-{idx}-{n}", "mode": "drive", "provider": "raixis"},
                    status="done",
                    result="ok",
                    started=time.time(),
                )
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert errors == []
    items = bridge.handle_history({"action": "list"})["items"]
    assert len(items) == 40
    assert list(tmp_path.glob(".task-history-*.tmp")) == []


def test_qwen_paused_queued_turn_skips_intermediate_listening_and_emits_explicit_retirement():
    """Scheme A: Audio-paused Qwen with queued Turn 2 omits inter-turn Listening and emits task_active=False on finish."""

    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        s = holder[0] = Session(Config(stt="none", provider="fake:scripted", decider="local"), ws)
        s.owner = True
        s.mode = "background"
        s.modes.add("background")

        t1_entered = asyncio.Event()
        t1_release = asyncio.Event()

        class TwoTurnAdapter:
            arch = "realtime_ws"
            max_hot_ws_turns = 4

            def __init__(self):
                self.n = 0
                self.last_telemetry = SimpleNamespace(
                    error="",
                    cancelled=False,
                    transcript="",
                    input_tokens=1,
                    output_tokens=1,
                    audio_tokens=0,
                    image_tokens=1,
                    cached_tokens=0,
                    ttft_ms=1.0,
                    extra={},
                )

            async def open(self, system_prompt: str):
                return None

            async def close(self, *, abort: bool = False):
                return None

            async def retire_socket(self, *, abort: bool = False, preserve_goal: bool = True):
                return None

            async def stream_turn(self, **kwargs):
                self.n += 1
                if self.n == 1:
                    t1_entered.set()
                    await t1_release.wait()
                    yield "done first\n"
                else:
                    yield "done second\n"

        agent = s.live = QwenDirectLiveAgent(
            s, adapter=TwoTurnAdapter(), max_steps=1, heartbeat_s=0.1, idle_disconnect_s=None, db_path=":memory:"
        )
        await agent.start()
        try:
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg(320, 200))
            agent._queue.put_nowait(("utterance", (bytes(640), False, 1, None, None, agent._capture_authority())))
            await asyncio.wait_for(t1_entered.wait(), timeout=2.0)
            agent._queue.put_nowait(("text", ("second turn", None, agent._capture_authority())))
            await s.live_stop(keep_task=True, explicit=True)
            t1_release.set()
            async with asyncio.timeout(2.0):
                while s.live is not None:
                    await asyncio.sleep(0.01)

            labels = [m["data"]["label"] for m in ws.messages if m["type"] == "computer.label.updated"]
            assert labels.count("Listening") == 1, f"unexpected intermediate Listening: {labels}"
            states = [m["data"] for m in ws.messages if m["type"] == "live.state"]
            assert states == [
                {"on": False, "audio_on": False, "task_active": True, "provider": agent.backend.name},
                {"on": False, "audio_on": False, "task_active": False, "provider": agent.backend.name},
            ]
        finally:
            await s.close()

    asyncio.run(run())


def test_qwen_set_mode_dynamically_enables_open_and_refreshes_system_prompt(monkeypatch):
    """Scheme A: QwenDirectLiveAgent computes open capability dynamically on mode changes."""
    import brain_host

    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        s = holder[0] = Session(Config(stt="none", provider="fake:scripted", decider="local"), ws)
        s.owner = True
        s.platform = "macos"
        s.capture_mode = "app"
        s.target_app = "Notes"
        s.modes.update({"drive", "background"})
        s.mode = "background"
        prompts: list[str] = []

        class PromptTrackingAdapter(_StubAdapter):
            async def open(self, system_prompt: str):
                prompts.append(system_prompt)
                await super().open(system_prompt)

            async def update_system_prompt(self, system_prompt: str):
                prompts.append(system_prompt)

        adapter = PromptTrackingAdapter(['open "Safari"\n', "done ok\n"])
        agent = s.live = QwenDirectLiveAgent(
            s, adapter=adapter, max_steps=2, heartbeat_s=0.1, idle_disconnect_s=None, db_path=":memory:"
        )
        await agent.start()
        try:
            assert agent._can_open() is False
            s.capture_mode = "screen"
            s.target_app = None
            await s.call("set_mode", mode="drive")
            assert s.mode == "drive"
            assert agent._can_open() is True
            s.media(HEADER.pack(1, 0.1, 1) + _jpeg(320, 200))
            await agent._run_utterance(None, "打开 Safari", text_input=True)
            assert agent.stats["last_error"] != "open_unavailable"
            assert agent.stats["commands_dispatched"] >= 1
            assert len(prompts) >= 2 and prompts[-1] != prompts[0]
            assert "- open APP_NAME" in prompts[-1]
        finally:
            await agent.close()

    asyncio.run(run())


def test_qwen_blocks_actions_for_readonly_reference_display_text_and_voice(monkeypatch):
    """Scheme A: QwenDirectLiveAgent respects DisplayInbox read-only screen routing for text and provider ASR."""
    import brain_host
    from freefall.server.display_stream import DisplayInbox
    from freefall.types import Frame

    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        s = holder[0] = Session(Config(stt="none", provider="fake:scripted", decider="local"), ws)
        s.owner = True
        s.platform = "macos"
        s.modes.update({"drive"})
        s.mode = "drive"
        s.display_inbox = DisplayInbox(
            [
                {"id": 1, "width_pt": 1440, "height_pt": 900, "scale": 1.0, "origin": [0, 0]},
                {"id": 2, "width_pt": 1440, "height_pt": 900, "scale": 1.0, "origin": [1440, 0]},
            ]
        )

        # Case 1: Text instruction targeting read-only Screen 2.
        agent = s.live = QwenDirectLiveAgent(
            s,
            adapter=_StubAdapter(["click 500 500\n"]),
            max_steps=1,
            heartbeat_s=0.1,
            idle_disconnect_s=None,
            db_path=":memory:",
        )
        await agent.start()
        try:
            s.ring.push(
                Frame(_jpeg(320, 200), 320, 200, 0.1, changed=True, meta={"display": 1, "meta_received": True}),
                seq=1,
            )
            await agent._run_utterance(None, "点2号屏上的按钮", text_input=True)
            assert [m for m in ws.messages if m["type"] == "computer.commands"] == []
            assert any(
                "只读参考屏" in m["data"].get("text", "")
                for m in ws.messages
                if m["type"] in ("say", "live.transcript")
            )
        finally:
            await agent.close()

        # Case 2: Voice utterance with local fastbrain transcript targeting read-only Screen 2.
        ws.messages.clear()

        agent2 = s.live = QwenDirectLiveAgent(
            s,
            adapter=_StubAdapter(["click 500 500\n"]),
            max_steps=1,
            heartbeat_s=0.1,
            idle_disconnect_s=None,
            db_path=":memory:",
        )
        await agent2.start()
        try:
            await agent2._run_utterance(bytes(640), "", text_input=False, local_transcript="帮我点一下2号屏的确定")
            assert [m for m in ws.messages if m["type"] == "computer.commands"] == []
            assert not [m for m in ws.messages if m["type"] == "live.transcript" and m["data"].get("role") == "user"]
            assert any(
                "只读参考屏" in m["data"].get("text", "")
                for m in ws.messages
                if m["type"] in ("say", "live.transcript")
            )
        finally:
            await agent2.close()

    asyncio.run(run())


def test_ark_detached_voice_job_emits_explicit_states_and_cancels_on_hard_live_stop(monkeypatch):
    """Scheme A: Detached Ark voice job emits task_active=True -> False and obeys subsequent hard live.stop."""
    from freefall.config import ARK_SEED
    from freefall.live.ark import ArkConversation

    async def run():
        monkeypatch.setenv("ARK_API_KEY", "offline")
        # Part A: hard live.stop(keep_task=False) cancels detached job and emits task_active=False.
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        s = holder[0] = Session(Config(stt="none", provider=ARK_SEED, decider="local"), ws)
        s.owner = True
        gate = asyncio.Event()
        job = asyncio.create_task(gate.wait())
        s.job = job
        s.current = 1
        ark = ArkConversation(s, ARK_SEED, speak=False)
        ark.job = job
        ark.task_id = 1
        s.live = ark
        try:
            await s.live_stop(keep_task=True, explicit=True)
            assert s.live is None
            assert not job.done()
            assert [m["data"] for m in ws.messages if m["type"] == "live.state"] == [
                {"on": False, "audio_on": False, "task_active": True, "provider": ark.backend.name}
            ]

            await s.live_stop(keep_task=False, explicit=True)
            assert job.cancelled() or job.done()
            assert [m["data"] for m in ws.messages if m["type"] == "live.state"][-1] == {
                "on": False,
                "audio_on": False,
                "task_active": False,
                "provider": ark.backend.name,
            }
        finally:
            await s.close()

        # Part B: natural completion of detached job emits task_active=False.
        holder2: list[Session | None] = [None]
        ws2 = _FakeWS(holder2)
        s2 = holder2[0] = Session(Config(stt="none", provider=ARK_SEED, decider="local"), ws2)
        s2.owner = True
        gate2 = asyncio.Event()
        job2 = asyncio.create_task(gate2.wait())
        s2.job = job2
        s2.current = 2
        ark2 = ArkConversation(s2, ARK_SEED, speak=False)
        ark2.job = job2
        ark2.task_id = 2
        s2.live = ark2
        try:
            await s2.live_stop(keep_task=True, explicit=True)
            gate2.set()
            await job2
            await asyncio.sleep(0.02)
            assert [m["data"] for m in ws2.messages if m["type"] == "live.state"] == [
                {"on": False, "audio_on": False, "task_active": True, "provider": ark2.backend.name},
                {"on": False, "audio_on": False, "task_active": False, "provider": ark2.backend.name},
            ]
        finally:
            await s2.close()

    asyncio.run(run())


def test_windows_bridge_state_on_false_task_active_true_does_not_close_stdin(monkeypatch):
    """Scheme A: bridge.py treats live state(on=False, task_active=True) as audio pause without closing client.stdin."""
    import importlib.util
    import io
    import sys
    from pathlib import Path

    fake_native = SimpleNamespace(
        apps=lambda: [],
        dismissible_dialog=lambda *a, **k: None,
        focus_bound_app=lambda *a, **k: "target_ready",
        prepare_bound_app=lambda *a, **k: "target_restored",
        screens=lambda: [],
        u=SimpleNamespace(),
    )
    monkeypatch.setitem(sys.modules, "native", fake_native)
    bridge_path = Path(__file__).resolve().parents[1] / "clients" / "windows-app" / "bridge.py"
    spec = importlib.util.spec_from_file_location("stardive_test_bridge_state", bridge_path)
    bridge = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(bridge)

    emitted: list[dict] = []
    monkeypatch.setattr(bridge, "emit", lambda event_name, **kw: emitted.append({"event": event_name, **kw}))

    fake_stdin = io.BytesIO()
    stream = io.BytesIO(
        b"SDUI "
        + json.dumps(
            {
                "event": "live",
                "kind": "state",
                "on": False,
                "audio_on": False,
                "task_active": True,
                "provider": RAIXIS_SKYDIVE,
            }
        ).encode("utf-8")
        + b"\n"
    )
    task_obj = bridge.Task.__new__(bridge.Task)
    task_obj.live_id = 7
    task_obj.provider = "raixis"
    task_obj.live_ready = True
    task_obj.awaiting_live = False
    task_obj.live_error = ""
    task_obj.startup_lock = threading.Lock()
    task_obj.cancelled = threading.Event()
    task_obj.timeline = None
    task_obj.service = SimpleNamespace(stdout=stream)
    task_obj.client = SimpleNamespace(stdin=fake_stdin)
    task_obj.records = []
    task_obj.record = lambda name: task_obj.records.append(name)

    task_obj.read_events()
    assert fake_stdin.closed is False, "task_active=True must not close client.stdin"
    assert task_obj.live_ready is True
    assert "live_audio_paused" in task_obj.records
    assert any(e.get("kind") == "audio_paused" and e.get("paused") is True for e in emitted)
