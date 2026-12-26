"""Lane C Step 2 (G7 · P1): readonly dual-defense & hosted 4-table memory symmetry tests.

Covers:
- Eliminating `readonly_mode` dead code while preserving server-side pre-block on
  MUTATING commands + active `readonly_mode=True` client hard-lock propagation.
- Official hosted (`hosted=True`) 4-table encrypted SQLite memory symmetry across:
  startup-on, mid-session toggle-on (`False -> True`), restart resume, full
  revocation (including revoking stale disk DB while running in `:memory:` mode),
  and re-enabling after revocation.
- Safe `:memory:` -> disk store upgrade with zero race against `_drain_writes`.
- 25-frame encrypted async write event-loop jitter < 2 ms.
"""

from __future__ import annotations

import asyncio
import gc
import json
import sqlite3
import time
from io import BytesIO
from pathlib import Path

import jsonschema
import pytest
from PIL import Image

from freefall.config import RAIXIS_SKYDIVE, Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.dispatch import LiveStep
from freefall.server.session import Session
from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.skydive.dsl import ActionCommand, parse_dsl_line
from freefall.skydive.memory_policy import ManagedMemoryPolicy, resolve_managed_memory_policy
from freefall.skydive.readonly_guard import ReadonlyDecision, evaluate_readonly_dispatch
from freefall.skydive.vision import scale_frame
from freefall.types import Frame

SPEC = json.loads(
    (Path(__file__).resolve().parents[1] / "protocol" / "freefall-protocol.v1.json").read_text(encoding="utf-8")
)
VALIDATOR = jsonschema.Draft202012Validator(SPEC)


def _jpeg(w: int = 1088, h: int = 704, color=(90, 130, 170)) -> bytes:
    buf = BytesIO()
    im = Image.new("RGB", (w, h), color)
    # Add non-uniform pixels so JPEG is realistic (~20-40KB) for encryption jitter testing.
    px = im.load()
    for y in range(0, h, 8):
        for x in range(0, w, 8):
            px[x, y] = ((x * 7 + color[0]) % 256, (y * 11 + color[1]) % 256, ((x + y) * 5 + color[2]) % 256)
    im.save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def _frame(seq: int = 1, t: float = 10.0, w: int = 1088, h: int = 704, color=(90, 130, 170)) -> Frame:
    return Frame(
        seq=seq,
        t=t,
        jpeg=_jpeg(w, h, color=color),
        width=w,
        height=h,
        meta={"display": 1, "scale": 1, "meta_received": True},
    )


class _StubAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:fastbrain"

    def __init__(self, replies: list[str] | None = None) -> None:
        super().__init__()
        self._replies = list(replies or ["done ok\n"])

    async def stream_turn(self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None):
        txt = self._replies.pop(0) if self._replies else "done ok\n"
        self.last_telemetry = TurnTelemetry(model=self.model, arch=self.arch, audio_mode="text", raw_text=txt)
        yield txt


class _RecordingWS:
    def __init__(self, *, reject_readonly: bool = True) -> None:
        self.messages: list[dict] = []
        self.session: Session | None = None
        self.reject_readonly = reject_readonly

    async def send(self, raw) -> None:
        msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
        self.messages.append(msg)
        if msg.get("type") == "computer.commands" and self.session is not None:
            for item in (msg.get("data") or {}).get("cmds") or []:
                is_mut = str(item.get("line", "")).split(" ", 1)[0] in {
                    "click",
                    "double",
                    "drag",
                    "scroll",
                    "type",
                    "press",
                    "hotkey",
                    "open",
                }
                if self.reject_readonly and item.get("readonly_mode") is True and is_mut:
                    self.session.resolve(item["cmd_id"], {"ok": False, "error": "readonly_mode"})
                else:
                    self.session.resolve(item["cmd_id"], {"ok": True, "at": 12.0})


def _table_counts(db_path: Path) -> dict[str, int]:
    conn = sqlite3.connect(str(db_path))
    try:
        out: dict[str, int] = {}
        for table in ("tasks", "files", "history_items", "history_blobs"):
            out[table] = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        return out
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. Read-only dual defense (server pre-block + client hard-lock propagation)
# ---------------------------------------------------------------------------


def test_readonly_dispatch_policy_blocks_mutating_and_propagates_wire_flag_for_non_mutating():
    d_mut = evaluate_readonly_dispatch("click", readonly=True)
    assert isinstance(d_mut, ReadonlyDecision)
    assert d_mut.blocked is True
    assert d_mut.receipt == "blocked_readonly"
    assert d_mut.control == "blocked"
    assert d_mut.wire_readonly_mode is True

    for verb in ("move", "release"):
        d_input = evaluate_readonly_dispatch(verb, readonly=True)
        assert d_input.blocked is True
        assert d_input.receipt == "blocked_readonly"
        assert d_input.control == "blocked"
        assert d_input.wire_readonly_mode is True

    d_non_mut = evaluate_readonly_dispatch("wait", readonly=True)
    assert d_non_mut.blocked is False
    assert d_non_mut.wire_readonly_mode is True

    d_normal = evaluate_readonly_dispatch("click", readonly=False)
    assert d_normal.blocked is False
    assert d_normal.wire_readonly_mode is None


@pytest.mark.parametrize("bypass_gate", [False, True])
def test_qwen_direct_readonly_blocks_all_mutating_verbs_and_counts_blocks(bypass_gate):
    async def run():
        ws = _RecordingWS()
        s = ws.session = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.mode = "drive"
        s.modes.add("drive")
        s.platform = "macos"
        f = _frame(seq=1, t=10.0)
        s.ring.push(f)
        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter(), bypass_gate=bypass_gate)
        try:
            for raw in [
                "click 500 500",
                "move 400 400",
                'type "hello"',
                "key Return",
                "scroll 500 500 0 200",
            ]:
                cmd = parse_dsl_line(raw)
                assert cmd is not None
                receipt, ctrl = await agent._dispatch_dsl(cmd, f, frame_ts=time.monotonic(), readonly=True)
                assert receipt == "blocked_readonly", (raw, receipt)
                assert ctrl == "blocked", (raw, ctrl)
            assert agent.stats["readonly_blocks"] == 5
            assert not [m for m in ws.messages if m.get("type") == "computer.commands"]

            # Non-mutating overlay draw stays allowed during readonly turns.
            draw_cmd = ActionCommand(
                verb="draw_circle", args={"x": 500, "y": 500, "r": 40}, raw="draw_circle 500 500 40"
            )
            receipt, ctrl = await agent._dispatch_dsl(draw_cmd, f, frame_ts=time.monotonic(), readonly=True)
            assert receipt == "ok" and ctrl == "continue"
        finally:
            await agent.close()

    asyncio.run(run())


def test_readonly_dual_defense_wire_flag_active_and_client_veto_blocks_mutating(monkeypatch):
    """Defense-in-depth: wire `readonly_mode=True` is actively stamped and honored by client veto."""
    import brain_host

    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        ws = _RecordingWS(reject_readonly=True)
        s = ws.session = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.mode = "drive"
        s.modes.add("drive")
        s.platform = "macos"
        f = _frame(seq=1, t=10.0)
        s.ring.push(f)

        # Non-mutating wire command under readonly_mode=True passes wire & schema validation.
        step_ok = LiveStep(f, "drive", frame_ts=10.0, epoch=1, readonly_mode=True)
        await s.live_act(["wait 100"], step=step_ok)
        assert step_ok.acknowledged_at is not None

        # Even if a mutating command ever reached LiveStep with readonly_mode=True,
        # wire carries readonly_mode=True and client FinalReviewGate Gate 2 vetoes it.
        step_mut = LiveStep(f, "drive", frame_ts=10.0, epoch=1, readonly_mode=True)
        await s.live_act(["click 500 400"], step=step_mut)
        assert step_mut.acknowledged_at is None
        assert step_mut.error == "readonly_mode"

        cmd_msgs = [m for m in ws.messages if m.get("type") == "computer.commands"]
        assert len(cmd_msgs) == 2
        for env in cmd_msgs:
            VALIDATOR.validate(env)
            assert env["data"]["cmds"][0]["readonly_mode"] is True

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 2. Hosted 4-table memory full symmetry (startup / mid-session / restart / revoke)
# ---------------------------------------------------------------------------


def test_managed_memory_policy_is_symmetric_for_hosted_and_oss(tmp_path):
    ws = _RecordingWS()
    s = Session(Config(data_dir=str(tmp_path), stt="none"), ws)
    s.owner = True
    s.memory = "prefer dark mode"

    hosted_pol = resolve_managed_memory_policy(s, explicit_db=None)
    assert isinstance(hosted_pol, ManagedMemoryPolicy)
    assert hosted_pol.use_disk is True
    assert hosted_pol.encrypt is True
    assert hosted_pol.db_path == tmp_path / "fastbrain-memory.sqlite"

    s.memory = ""
    off_pol = resolve_managed_memory_policy(s, explicit_db=None)
    assert off_pol.use_disk is False
    assert off_pol.db_path == ":memory:"


def _new_hosted_agent(session: Session) -> QwenDirectLiveAgent:
    session.voice_session_id = "offline-hosted-session"
    agent = QwenDirectLiveAgent(session, spec=RAIXIS_SKYDIVE)

    # Keep hosted=True semantics intact while avoiding real network WS dial in offline tests.
    async def _noop_open(_prompt: str) -> None:
        return None

    async def _noop_close(*, abort: bool = False) -> None:
        return None

    agent.adapter.open = _noop_open  # type: ignore[method-assign]
    agent.adapter.close = _noop_close  # type: ignore[method-assign]
    return agent


def test_hosted_mid_session_memory_toggle_upgrades_to_encrypted_disk_and_resumes_after_restart(tmp_path, monkeypatch):
    """Official hosted edition toggling memory ON mid-session must match startup-on persistence & restart resume."""
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "lane-c-hosted-test-secret-key-32b!")

    async def run():
        ws1 = _RecordingWS()
        s1 = ws1.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws1)
        s1.owner = True
        s1.memory = ""  # Start with memory OFF!
        s1.mode = "drive"
        s1.platform = "macos"
        f1 = _frame(seq=1, t=10.0)
        s1.ring.push(f1)

        agent1 = s1.live = _new_hosted_agent(s1)
        assert agent1._hosted is True
        assert agent1.context.store.path == ":memory:"
        assert agent1._managed_disk_db is False
        await agent1.start()
        try:
            # Turn memory ON mid-session (via Session.set_memory, just like `memory.set` wire event).
            s1.set_memory("我偏好中文界面")
            disk_path = tmp_path / "fastbrain-memory.sqlite"
            assert agent1._managed_disk_db is True
            assert Path(agent1.context.store.path) == disk_path
            assert agent1.context.store._enc_key is not None

            # Queue a goal, note, and turn with frame -> all 4 tables must persist asynchronously.
            scaled = scale_frame(f1.jpeg, frame_ts=10.0, seq=1, tier="cruise")
            agent1.context.queue_goal("整理季度财报给财务部", "active", source="voice")
            agent1.context.queue_note("已定位到财务共享文件夹")
            rec = agent1.context.start_turn(user_text="整理季度财报给财务部", frame=scaled)
            agent1.context.queue_turn(rec, "click 400 300", "click->ok")
            await agent1.context.writes.join()
        finally:
            await agent1.close()

        counts = _table_counts(tmp_path / "fastbrain-memory.sqlite")
        assert counts["tasks"] >= 1
        assert counts["files"] >= 1
        assert counts["history_items"] >= 1
        assert counts["history_blobs"] >= 1

        # Verify ciphertext on disk (zero plaintext leak in raw SQLite bytes).
        raw_db = (tmp_path / "fastbrain-memory.sqlite").read_bytes()
        assert b"SDENC1" in raw_db
        assert "整理季度财报给财务部".encode() not in raw_db
        assert "已定位到财务共享文件夹".encode() not in raw_db

        # Simulate process restart: a fresh hosted agent with memory ON hydrates the exact goal & frame!
        ws2 = _RecordingWS()
        s2 = ws2.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws2)
        s2.owner = True
        s2.memory = "我偏好中文界面"
        s2.mode = "drive"
        s2.platform = "macos"
        agent2 = s2.live = _new_hosted_agent(s2)
        try:
            assert agent2.context.hydrated is True
            assert agent2.context.active_primary_goal_text == "整理季度财报给财务部"
            recalled = await agent2.context.recall(1)
            assert recalled is not None and len(recalled.jpeg) > 0
        finally:
            await agent2.close()

    asyncio.run(run())


def test_hosted_mid_session_upgrade_carries_active_ram_goal_and_has_zero_write_worker_race(tmp_path, monkeypatch):
    """Upgrading `:memory:` -> disk while `_drain_writes` is running must flush active RAM goal with 0 DB errors."""
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "lane-c-hosted-race-key-32bytes!!")

    async def run():
        ws = _RecordingWS()
        s = ws.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws)
        s.owner = True
        s.memory = ""
        s.platform = "macos"
        f = _frame(seq=1, t=10.0)
        s.ring.push(f)

        agent = s.live = _new_hosted_agent(s)
        await agent.start()
        try:
            # Accumulate in-RAM goal + queued `:memory:` writes BEFORE turning memory on.
            scaled = scale_frame(f.jpeg, frame_ts=10.0, seq=1, tier="cruise")
            agent.context.queue_goal("核对本月报销单", "active", source="text")
            agent.context.queue_note("草稿箱有 3 条待核对")
            rec = agent.context.start_turn(user_text="核对本月报销单", frame=scaled)
            agent.context.queue_turn(rec, "click 300 300", "click->ok")

            # Immediately toggle memory ON while writes may still be queued on old `:memory:` store.
            s.set_memory("启用跨会话记忆")
            await agent.context.writes.join()
            assert agent.stats["write_failures"] == 0
        finally:
            await agent.close()

        # Restart and confirm the pre-toggle RAM goal + note survived to disk!
        ws2 = _RecordingWS()
        s2 = ws2.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws2)
        s2.owner = True
        s2.memory = "启用跨会话记忆"
        s2.platform = "macos"
        agent2 = s2.live = _new_hosted_agent(s2)
        try:
            assert agent2.context.hydrated is True
            assert agent2.context.active_primary_goal_text == "核对本月报销单"
            assert "草稿箱有 3 条待核对" in agent2.context._live_notes
        finally:
            await agent2.close()

    asyncio.run(run())


def test_hosted_revocation_purges_all_four_tables_even_when_session_started_with_memory_off_and_reenable_works(
    tmp_path, monkeypatch
):
    """Revocation must wipe disk 4 tables symmetrically (even from `:memory:` session), and re-enabling resumes cleanly."""
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "lane-c-hosted-revoke-key-32byte!")
    disk_path = tmp_path / "fastbrain-memory.sqlite"

    async def run():
        # Session 1: persist encrypted data to all 4 tables.
        ws1 = _RecordingWS()
        s1 = ws1.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws1)
        s1.owner = True
        s1.memory = "old memory"
        s1.platform = "macos"
        f1 = _frame(seq=1, t=10.0)
        agent1 = s1.live = _new_hosted_agent(s1)
        await agent1.start()
        try:
            scaled = scale_frame(f1.jpeg, frame_ts=10.0, seq=1, tier="cruise")
            agent1.context.queue_goal("旧会话任务", "active")
            agent1.context.queue_note("旧会话笔记")
            rec = agent1.context.start_turn(user_text="旧会话任务", frame=scaled)
            agent1.context.queue_turn(rec, "click 100 100", "ok")
            await agent1.context.writes.join()
        finally:
            await agent1.close()

        assert all(v >= 1 for v in _table_counts(disk_path).values())

        # Session 2: starts with memory OFF (`:memory:` store), then user triggers Clear Memory (`memory.set("")`).
        ws2 = _RecordingWS()
        s2 = ws2.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws2)
        s2.owner = True
        s2.memory = ""
        s2.platform = "macos"
        agent2 = s2.live = _new_hosted_agent(s2)
        await agent2.start()
        try:
            assert agent2._managed_disk_db is False
            s2.set_memory("")
            # Disk 4 tables MUST be completely empty after revocation!
            assert _table_counts(disk_path) == {"tasks": 0, "files": 0, "history_items": 0, "history_blobs": 0}

            # Re-enable memory mid-session -> must resume encrypted disk persistence cleanly.
            s2.set_memory("新记忆偏好")
            assert agent2._managed_disk_db is True
            scaled2 = scale_frame(f1.jpeg, frame_ts=20.0, seq=2, tier="cruise")
            agent2.context.queue_goal("新会话任务", "active")
            rec2 = agent2.context.start_turn(user_text="新会话任务", frame=scaled2)
            agent2.context.queue_turn(rec2, "click 200 200", "ok")
            await agent2.context.writes.join()
            assert agent2.stats["write_failures"] == 0
        finally:
            await agent2.close()

        counts_after = _table_counts(disk_path)
        assert counts_after["tasks"] >= 1
        assert counts_after["history_items"] >= 1
        assert counts_after["history_blobs"] >= 1

        # Restart -> only the NEW goal exists, zero remnant of the revoked goal.
        ws3 = _RecordingWS()
        s3 = ws3.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws3)
        s3.owner = True
        s3.memory = "新记忆偏好"
        s3.platform = "macos"
        agent3 = s3.live = _new_hosted_agent(s3)
        try:
            assert agent3.context.active_primary_goal_text == "新会话任务"
        finally:
            await agent3.close()

    asyncio.run(run())


def test_hosted_start_on_revoke_vacuums_and_same_session_reenable_persists(tmp_path, monkeypatch):
    """Starting with memory ON, revoking mid-session must VACUUM disk & same-session re-enable must resume writing."""
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "lane-c-hosted-vac-key-32bytes!!")
    disk_path = tmp_path / "fastbrain-memory.sqlite"

    async def run():
        ws = _RecordingWS()
        s = ws.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws)
        s.owner = True
        s.memory = "初始记忆"
        s.platform = "macos"
        f1 = _frame(seq=1, t=10.0)
        agent = s.live = _new_hosted_agent(s)
        await agent.start()
        try:
            scaled1 = scale_frame(f1.jpeg, frame_ts=10.0, seq=1, tier="cruise")
            agent.context.queue_goal("敏感旧任务", "active")
            rec1 = agent.context.start_turn(user_text="敏感旧任务", frame=scaled1)
            agent.context.queue_turn(rec1, "click 100 100", "ok")
            await agent.context.writes.join()
            wal_path = disk_path.with_name(disk_path.name + "-wal")
            on_disk_before = disk_path.read_bytes() + (wal_path.read_bytes() if wal_path.exists() else b"")
            assert b"SDENC1" in on_disk_before

            # Revoke mid-session -> async purge + VACUUM removes rows and reclaims encrypted blob bytes.
            s.set_memory("")
            await agent.context.writes.join()
            assert _table_counts(disk_path) == {"tasks": 0, "files": 0, "history_items": 0, "history_blobs": 0}
            on_disk_after = disk_path.read_bytes() + (wal_path.read_bytes() if wal_path.exists() else b"")
            assert b"SDENC1" not in on_disk_after

            # Re-enable in the SAME session -> persistence resumes immediately!
            s.set_memory("恢复记忆")
            scaled2 = scale_frame(f1.jpeg, frame_ts=20.0, seq=2, tier="cruise")
            agent.context.queue_goal("同会话恢复后任务", "active")
            rec2 = agent.context.start_turn(user_text="同会话恢复后任务", frame=scaled2)
            agent.context.queue_turn(rec2, "click 220 220", "ok")
            await agent.context.writes.join()
            assert agent.stats["write_failures"] == 0
        finally:
            await agent.close()

        ws2 = _RecordingWS()
        s2 = ws2.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws2)
        s2.owner = True
        s2.memory = "恢复记忆"
        s2.platform = "macos"
        agent2 = s2.live = _new_hosted_agent(s2)
        try:
            assert agent2.context.active_primary_goal_text == "同会话恢复后任务"
        finally:
            await agent2.close()

    asyncio.run(run())


@pytest.mark.parametrize("cancel", [False, True])
def test_retiring_disk_writer_keeps_the_loop_available_until_close_finishes(tmp_path, monkeypatch, cancel):
    import threading

    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "q" * 32)

    async def run():
        ws = _RecordingWS()
        s = ws.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws)
        s.owner, s.memory, s.platform = True, "synthetic", "macos"
        agent = s._qwen_text_agent = _new_hosted_agent(s)
        await agent.start()
        store = agent.context.store
        assert store.path != ":memory:"
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        entered = asyncio.Event()
        release = threading.Event()
        calls = []
        close = store.close

        def close_store():
            calls.append(threading.get_ident())
            loop.call_soon_threadsafe(entered.set)
            # An inline close cannot wait for an event on its own thread.
            if calls[-1] != loop_thread:
                assert release.wait(5)
            close()

        monkeypatch.setattr(store, "close", close_store)
        agent.context.queue_goal("synthetic task", "active")
        writer = agent._write_worker
        try:
            await s._close_qwen_text_agent()
            await asyncio.wait_for(entered.wait(), 5)
            assert calls[0] != loop_thread
            assert writer in s._live_writes and not writer.done()
            assert agent._writer_closing_store
            await agent.stop_stream(s._live_writes)
            assert agent.context.writes.empty()
            if cancel:
                for _ in range(2):
                    writer.cancel()
                    resumed = asyncio.Event()
                    loop.call_soon(resumed.set)
                    await resumed.wait()
                    assert not writer.done()
        finally:
            release.set()
            await s.close()
        assert writer.done() and not s._live_writes
        assert writer.cancelled() is cancel
        assert len(calls) == 1
        assert _table_counts(tmp_path / "fastbrain-memory.sqlite")["tasks"] == 1

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 3. 25-frame encrypted async write event-loop jitter < 2ms
# ---------------------------------------------------------------------------


def test_25_frame_encrypted_async_write_event_loop_jitter_under_2ms(tmp_path, monkeypatch):
    """Queuing and encrypting 25 full frames to disk WAL SQLite must keep event-loop jitter < 2 ms."""
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "lane-c-jitter-bench-key-32bytes!")
    frames = [
        scale_frame(
            _jpeg(1088, 704, color=((i * 17) % 255, (i * 31) % 255, 140)), frame_ts=float(i), seq=i, tier="cruise"
        )
        for i in range(1, 26)
    ]

    async def run():
        ws = _RecordingWS()
        s = ws.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws)
        s.owner = True
        s.memory = "性能基准记忆"
        s.platform = "macos"
        agent = s.live = _new_hosted_agent(s)
        await agent.start()

        loop = asyncio.get_running_loop()
        max_callback_jitter_ms = 0.0
        enqueue_max_ms = 0.0

        callbacks = 0

        def probe(scheduled: float) -> None:
            # Record every scheduled callback at entry, before the awaiter
            # resumes. Never drop an outlier or retry a slow measurement.
            nonlocal max_callback_jitter_ms, callbacks
            now = time.perf_counter()
            max_callback_jitter_ms = max(max_callback_jitter_ms, (now - scheduled) * 1000.0)
            callbacks += 1

        # Cover the producer and both sides of every real write handoff.
        # Continuously re-queuing an idle callback spins at 100% CPU and
        # competes with the very worker this benchmark is measuring.
        persist = agent.context.persist

        async def measured_persist(*args):
            loop.call_soon(probe, time.perf_counter())
            try:
                return await persist(*args)
            finally:
                loop.call_soon(probe, time.perf_counter())

        try:
            agent.context.queue_goal("连续 25 帧加密写入稳定性压测", "active")
            # Complete initial store setup before measuring the 25 frames.
            # Leave garbage collection enabled throughout the measured work.
            await agent.context.writes.join()
            gc.collect()
            writes_before = agent.stats["async_writes_completed"]
            monkeypatch.setattr(agent.context, "persist", measured_persist)
            for idx, sf in enumerate(frames, 1):
                t0 = time.perf_counter()
                loop.call_soon(probe, t0)
                rec = agent.context.start_turn(user_text=f"步骤 {idx}", frame=sf, cursor_norm=(500, 500))
                agent.context.queue_turn(rec, f"click {400 + idx} 500", "click->ok")
                agent.context.queue_note(f"第 {idx} 步状态摘要")
                dt_ms = (time.perf_counter() - t0) * 1000.0
                if dt_ms > enqueue_max_ms:
                    enqueue_max_ms = dt_ms
                await asyncio.sleep(0)

            await agent.context.writes.join()
            await asyncio.sleep(0)  # drain the final scheduled callback
            writes = agent.stats["async_writes_completed"] - writes_before
        finally:
            await agent.close()

        assert callbacks == len(frames) + 2 * writes
        assert agent.stats["write_failures"] == 0
        assert writes >= len(frames)
        counts = _table_counts(tmp_path / "fastbrain-memory.sqlite")
        assert counts["history_items"] >= 25
        assert counts["history_blobs"] >= 25
        assert enqueue_max_ms < 2.0, f"synchronous enqueue step blocked event loop: {enqueue_max_ms:.3f} ms"
        assert max_callback_jitter_ms < 2.0, (
            f"event-loop callback jitter exceeded 2 ms: {max_callback_jitter_ms:.3f} ms"
        )

    asyncio.run(run())
