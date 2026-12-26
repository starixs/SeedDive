"""Regression tests for PR #456, #462, and #458 P0/P1 audit findings (Lane C hardening)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw

import brain_host
from freefall.config import RAIXIS_SKYDIVE, Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import Session
from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter
from freefall.skydive.context import ColdMemoryStore
from freefall.skydive.dsl import ActionCommand
from freefall.skydive.fast_lane import match_fast_lane
from freefall.skydive.pointer_trail import HumanPointerTrail
from freefall.skydive.roi_guard import check_frame_roi_mutation
from freefall.skydive.vision import TILE_GRID_COLS, TILE_GRID_ROWS, rgb_grid_to_luma, scale_frame
from freefall.types import Frame


def _grid_rgb(img: Image.Image) -> bytes:
    rgb = img.convert("RGB")
    w, h = rgb.size
    px = rgb.tobytes()
    out = bytearray(TILE_GRID_COLS * TILE_GRID_ROWS * 3)
    for gy in range(TILE_GRID_ROWS):
        y0 = (gy * h) // TILE_GRID_ROWS
        y1 = max(y0 + 1, ((gy + 1) * h) // TILE_GRID_ROWS)
        for gx in range(TILE_GRID_COLS):
            x0 = (gx * w) // TILE_GRID_COLS
            x1 = max(x0 + 1, ((gx + 1) * w) // TILE_GRID_COLS)
            sr = sg = sb = 0
            c = (y1 - y0) * (x1 - x0)
            for py in range(y0, y1):
                ro = py * w * 3
                for px_x in range(x0, x1):
                    o = ro + px_x * 3
                    sr += px[o]
                    sg += px[o + 1]
                    sb += px[o + 2]
            idx = (gy * TILE_GRID_COLS + gx) * 3
            out[idx] = sr // c
            out[idx + 1] = sg // c
            out[idx + 2] = sb // c
    return bytes(out)


def _jpeg(img: Image.Image) -> bytes:
    buf = BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def _frame_with_grid(img: Image.Image, *, seq: int, t: float = 10.0, meta_received: bool = True) -> Frame:
    meta: dict = {"display": 1, "scale": 1, "meta_received": meta_received}
    if meta_received:
        g = _grid_rgb(img)
        meta["tile_grid_rgb"] = g
        meta["tile_grid_luma"] = rgb_grid_to_luma(g)
    return Frame(seq=seq, t=t, jpeg=_jpeg(img), width=img.width, height=img.height, meta=meta)


class _StubAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:lane-c"

    def __init__(self, replies: list[str] | None = None) -> None:
        super().__init__()
        self._replies = list(replies or ["done ok\n"])
        self.open_calls = 0
        self.stream_calls = 0

    async def open(self, system_prompt: str) -> None:
        self.open_calls += 1

    async def stream_turn(self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None):
        self.stream_calls += 1
        txt = self._replies.pop(0) if self._replies else "done ok\n"
        self.last_telemetry = TurnTelemetry(model=self.model, arch=self.arch, audio_mode="text", raw_text=txt)
        yield txt


class _AckWS:
    def __init__(self) -> None:
        self.messages: list[dict] = []
        self.session: Session | None = None

    async def send(self, raw) -> None:
        msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
        self.messages.append(msg)
        if msg.get("type") == "computer.commands" and self.session is not None:
            for item in (msg.get("data") or {}).get("cmds") or []:
                now = self.session.clock.now()
                self.session.resolve(item["cmd_id"], {"ok": True, "at": now})


# ---------------------------------------------------------------------------
# A. PR #456 ROI Guard hardening
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("size", [(400, 600), (640, 480)])
def test_roi_small_app_window_caret_zero_false_positive_and_icon_swap_caught(size):
    w, h = size
    cx = (12 * w) // 32 + 5
    cy = (20 * h) // 32 + 4
    xn, yn = round(cx * 1000 / w), round(cy * 1000 / h)
    before = Image.new("RGB", (w, h), (255, 255, 255))

    # 1. Both black and accent-blue 2x21 blinking carets stay 0% false positive!
    for caret_color in ((0, 0, 0), (0, 122, 255)):
        after = before.copy()
        ImageDraw.Draw(after).rectangle((cx, cy - 10, cx + 1, cy + 10), fill=caret_color)
        fb = _frame_with_grid(before, seq=1)
        fa = _frame_with_grid(after, seq=2)
        res = check_frame_roi_mutation(fb, fa, xn, yn)
        assert res.mutated is False, f"caret false positive at {size} {caret_color}: {res}"

    # 2. A real 20x20 blue-send -> red-delete swap on the same small window is 100% caught!
    icon_before = before.copy()
    icon_after = before.copy()
    ImageDraw.Draw(icon_before).rectangle((cx - 10, cy - 10, cx + 9, cy + 9), fill=(30, 120, 240))
    ImageDraw.Draw(icon_after).rectangle((cx - 10, cy - 10, cx + 9, cy + 9), fill=(230, 50, 50))
    res_swap = check_frame_roi_mutation(
        _frame_with_grid(icon_before, seq=1), _frame_with_grid(icon_after, seq=2), xn, yn
    )
    assert res_swap.mutated is True


@pytest.mark.parametrize("size", [(2880, 1800), (3840, 2160)])
def test_roi_hidpi_2k_4k_20x20_icon_swap_intercepted(size):
    w, h = size
    cx = int((16.5 / 32.0) * w)
    cy = int((16.5 / 32.0) * h)
    xn, yn = round(cx * 1000 / w), round(cy * 1000 / h)

    before = Image.new("RGB", (w, h), (245, 246, 248))
    after = before.copy()
    # 60% glyph 20x20 blue -> red icon swap
    for im, col in ((before, (30, 120, 240)), (after, (230, 50, 50))):
        d = ImageDraw.Draw(im)
        d.polygon([(cx - 9, cy - 8), (cx + 9, cy - 8), (cx + 7, cy + 9), (cx - 7, cy + 9)], fill=col)
        d.rectangle((cx - 3, cy - 3, cx + 2, cy + 5), fill=(245, 246, 248))

    res = check_frame_roi_mutation(_frame_with_grid(before, seq=1), _frame_with_grid(after, seq=2), xn, yn)
    assert res.mutated is True and res.used_tile_grid is True


def test_roi_post_click_1080p_focus_caret_detected():
    w, h = 1920, 1080
    cx, cy = w // 2, h // 2
    before = Image.new("RGB", (w, h), (255, 255, 255))
    after = before.copy()
    ImageDraw.Draw(after).rectangle((cx, cy - 10, cx + 1, cy + 10), fill=(10, 10, 10))
    res = check_frame_roi_mutation(
        _frame_with_grid(before, seq=1), _frame_with_grid(after, seq=2), 500, 500, mode="post_click"
    )
    assert res.mutated is True and res.used_tile_grid is True


def test_qwen_direct_pre_click_roi_prefers_meta_received_frame_zero_decode(monkeypatch):
    """When a raw binary frame arrives microseconds before its `media.frame.meta`,
    pre-click ROI guard picks the newest `meta_received` grid frame and stays zero-decode."""
    brain_host.as_brain_host(monkeypatch, "macos")
    w, h = 1280, 800
    base = Image.new("RGB", (w, h), (240, 242, 245))
    swapped = base.copy()
    bx, by = int(w * 0.5), int(h * 0.5)
    ImageDraw.Draw(swapped).rectangle((bx - 20, by - 20, bx + 20, by + 20), fill=(230, 40, 40))

    f1 = _frame_with_grid(base, seq=1, meta_received=True)
    f2 = _frame_with_grid(swapped, seq=2, meta_received=True)
    # Newer binary frame 3 arrived without media.frame.meta yet!
    f3_no_meta = _frame_with_grid(swapped, seq=3, meta_received=False)

    async def run():
        ws = _AckWS()
        s = ws.session = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.mode = "drive"
        s.modes.add("drive")
        s.platform = "macos"
        s.owner = True
        s.capabilities.add("seed.direct")
        # Keep these pre-click frames on the same session clock as the later
        # animation and ACK. A late wake must not turn frame 3 into post-click evidence.
        for frame in (f1, f2, f3_no_meta):
            frame.t = s.clock.now()
            s.ring.push(frame)
        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter(), heartbeat_s=0.04, db_path=":memory:")

        def _forbid_open(*args, **kwargs):
            raise AssertionError("must not fall back to PIL.Image.open when a newer meta_received grid frame exists")

        monkeypatch.setattr(Image, "open", _forbid_open)
        try:
            cmd = ActionCommand(verb="click", args={"x": 500, "y": 500}, raw="click 500 500")
            receipt, control = await agent._dispatch_dsl(cmd, f1, frame_ts=time.monotonic())
            assert receipt.startswith("skipped_roi_mutated(")
            assert control == "observe"
            assert not any(m["type"] == "computer.commands" for m in ws.messages)
            # Continuing animation goes to the client's final review after one reobservation.
            source = f2
            for seq, image in ((4, base), (5, swapped)):
                newer = _frame_with_grid(image, seq=seq, t=s.clock.now())
                s.ring.push(newer)
                receipt, control = await agent._dispatch_dsl(cmd, source, frame_ts=time.monotonic())
                assert control == "observe" and receipt.startswith("dispatched_")
                source = newer
            commands = [c["line"] for m in ws.messages if m["type"] == "computer.commands" for c in m["data"]["cmds"]]
            assert commands == ["click 640 400"] * 2
        finally:
            await agent.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# B. PR #462 Memory / Context symmetry & sticky readonly fix
# ---------------------------------------------------------------------------


def test_mid_session_upgrade_rebases_logical_steps_and_clears_stale_disk_notes(tmp_path, monkeypatch):
    """Upgrading `:memory:` -> disk when disk already holds steps 1..3 + old notes must
    rebase RAM steps to 4..5 (zero logical_step collision) and prevent stale notes mixing."""
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "lane-c-p0-rebase-key-32bytes!!!!")

    async def run():
        # Session 1: persist steps 1..3 + old VFS notes on disk.
        ws1 = _AckWS()
        s1 = ws1.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws1)
        s1.owner = True
        s1.memory = "开启记忆"
        s1.platform = "macos"
        a1 = s1.live = QwenDirectLiveAgent(s1, adapter=_StubAdapter())
        await a1.start()
        try:
            img = _jpeg(Image.new("RGB", (640, 400), (80, 120, 160)))
            a1.context.queue_goal("昨日旧任务", "active")
            a1.context.queue_note("昨日旧笔记内容_OLD_STALE")
            for i in range(1, 4):
                sf = scale_frame(img, frame_ts=float(i), seq=i, tier="cruise")
                rec = a1.context.start_turn(user_text=f"旧步骤 {i}", frame=sf)
                a1.context.queue_turn(rec, f"click {100 * i} 200", "ok")
            await a1.context.writes.join()
        finally:
            await a1.close()

        # Session 2: starts memory OFF, accumulates 2 RAM steps with NEW goal and empty notes, then turns memory ON!
        ws2 = _AckWS()
        s2 = ws2.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws2)
        s2.owner = True
        s2.memory = ""
        s2.platform = "macos"
        a2 = s2.live = QwenDirectLiveAgent(s2, adapter=_StubAdapter())
        await a2.start()
        try:
            img2 = _jpeg(Image.new("RGB", (640, 400), (180, 90, 90)))
            a2.context.queue_goal("今日全新任务", "active")
            for i in range(1, 3):
                sf = scale_frame(img2, frame_ts=float(10 + i), seq=i, tier="cruise")
                rec = a2.context.start_turn(user_text=f"今日步骤 {i}", frame=sf)
                a2.context.queue_turn(rec, f"click {200 * i} 300", "ok")

            # Mid-session toggle ON!
            s2.set_memory("启用记忆")
            assert a2.context.step_count == 5  # rebased strictly above disk max_logical_step (3)!
            assert [t.step_id for t in a2.context._window_turns] == [4, 5]
            # Hot pending frame recall works immediately before drain finishes!
            assert 4 in a2.context._pending and 5 in a2.context._pending
            await a2.context.writes.join()
        finally:
            await a2.close()

        # Session 3 (restart): verify strictly monotonic steps 1..5, new goal, and ZERO stale old notes!
        ws3 = _AckWS()
        s3 = ws3.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws3)
        s3.owner = True
        s3.memory = "启用记忆"
        s3.platform = "macos"
        a3 = s3.live = QwenDirectLiveAgent(s3, adapter=_StubAdapter())
        try:
            assert a3.context.active_primary_goal_text == "今日全新任务"
            assert "昨日旧笔记内容_OLD_STALE" not in a3.context._live_notes
            rows = a3.context.store.list_history(prefix=a3.context._prefix)
            lsteps = [r["logical_step"] for r in rows]
            assert lsteps == [1, 2, 3, 4, 5], lsteps
        finally:
            await a3.close()

    asyncio.run(run())


def test_revoke_vacuum_error_propagates_and_same_session_reenable_restores_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("SKYDIVE_MEMORY_KEY", "lane-c-p0-revoke-key-32bytes!!!!")
    db_path = tmp_path / "fastbrain-memory.sqlite"
    store = ColdMemoryStore(db_path, encrypt=True)
    try:
        store.upsert_task("s/voice_goal", "敏感数据", "active")
        # Force VACUUM failure -> purge_scope(vacuum=True) MUST raise instead of swallowing!
        monkeypatch.setattr(
            store,
            "_checkpoint_and_vacuum",
            lambda **kw: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")),
        )
        with pytest.raises(sqlite3.OperationalError):
            store.purge_scope("", vacuum=True)
    finally:
        store.close()

    # Same-session revoke -> re-enable must restore adapter._recovery_allowed and NOT wipe new memory on close!
    async def run():
        ws = _AckWS()
        s = ws.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws)
        s.owner = True
        s.memory = "初始记忆"
        s.platform = "macos"
        s.voice_session_id = "hosted-sid"
        agent = s.live = QwenDirectLiveAgent(s, spec=RAIXIS_SKYDIVE)
        agent.adapter.open = AsyncMock(return_value=None)  # type: ignore[method-assign]
        agent.adapter.close = AsyncMock(return_value=None)  # type: ignore[method-assign]
        await agent.start()
        try:
            assert isinstance(agent.adapter, QwenRealtimeAdapter)
            s.set_memory("")
            assert agent.adapter._recovery_allowed is False
            await agent.context.writes.join()

            # Re-enable in same session -> recovery allowed restored, new goal survives close()!
            s.set_memory("恢复后记忆")
            assert agent.adapter._recovery_allowed is True
            assert agent.context._purge_on_exit_prefix is None
            agent.context.queue_goal("重开后的新任务", "active")
            await agent.context.writes.join()
        finally:
            await agent.close()

        # Re-open DB: new goal MUST still exist!
        ws2 = _AckWS()
        s2 = ws2.session = Session(Config(data_dir=str(tmp_path), stt="none"), ws2)
        s2.owner = True
        s2.memory = "恢复后记忆"
        s2.platform = "macos"
        s2.voice_session_id = "hosted-sid-2"
        agent2 = s2.live = QwenDirectLiveAgent(s2, spec=RAIXIS_SKYDIVE)
        try:
            assert agent2.context.active_primary_goal_text == "重开后的新任务"
        finally:
            await agent2.close()

    asyncio.run(run())


def test_readonly_click_then_inspect_delivers_step2_valid_done():
    """Step 1 blocked click + inspect under readonly=True clears blocked_by and delivers Step 2's valid explanation."""

    async def run():
        ws = _AckWS()
        s = ws.session = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.mode = "drive"
        s.modes.add("drive")
        s.platform = "macos"
        s.ring.push(_frame_with_grid(Image.new("RGB", (640, 400), (240, 240, 240)), seq=1))

        adapter = _StubAdapter(["click 500 500\ninspect\n", "done 这是当前界面的详细说明\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, max_steps=3)
        await agent.start()
        try:
            await agent._run_utterance(None, "只看不要点，帮我解释一下界面", text_input=True)
            say_texts = [m["data"]["text"] for m in ws.messages if m.get("type") == "say"]
            assert say_texts == ["这是当前界面的详细说明"]
            assert agent.stats["readonly_blocks"] == 1
        finally:
            await agent.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# C. PR #458 Pointer trail & Fast-Lane hardening
# ---------------------------------------------------------------------------


def test_pointer_trail_stationary_1hz_heartbeat_genuinely_expires_after_6s():
    trail = HumanPointerTrail(window_s=6.0)
    # Human moves cursor to (300, 300) at t=100.0
    assert trail.record_pointer(300.0, 300.0, ts=100.0, from_client_state=True) is True
    # macOS 1Hz stationary heartbeats repeat (300, 300) every second for 8 seconds!
    for dt in range(1, 9):
        trail.record_pointer(300.0, 300.0, ts=100.0 + dt, from_client_state=True)
        if dt <= 6:
            sample = trail.latest_human_pointer(now=100.0 + dt)
            assert sample is not None and sample.ts == pytest.approx(100.0)
        else:
            # Past 6.0s since last genuine human motion -> EXPIRED!
            assert trail.latest_human_pointer(now=100.0 + dt) is None

    # Moving >= 1pt immediately restores verified human pointer!
    assert trail.record_pointer(305.0, 300.0, ts=109.0, from_client_state=True) is True
    sample = trail.latest_human_pointer(now=109.2)
    assert sample is not None and (sample.x_pt, sample.y_pt) == (305.0, 300.0)


def test_pointer_trail_in_flight_barrier_and_delayed_pre_click_packet_isolation():
    trail = HumanPointerTrail()
    # Human rests at A=(200, 200)
    assert trail.record_pointer(200.0, 200.0, ts=10.0, from_client_state=True) is True
    # AI starts a foreground drag/click from (200, 200) -> B=(900, 400)
    trail.begin_ai_pointer_action(200.0, 200.0, end_pt=(900.0, 400.0), ts=10.05)
    # 1. Mid-flight cursor reports MUST be rejected while AI action is in progress!
    assert trail.record_pointer(550.0, 300.0, ts=10.06, from_client_state=True) is False
    assert trail.latest_human_pointer(now=10.06) is None

    # 2. Action finishes at B=(900, 400).
    trail.finish_ai_pointer_action(200.0, 200.0, end_pt=(900.0, 400.0), ts=10.10, sent=True)
    # 3. Delayed pre-click packet at old pos A=(200, 200) arrives 10ms later -> MUST NOT clear AI pin!
    assert trail.record_pointer(200.0, 200.0, ts=10.11, from_client_state=True) is False
    # 4. Subsequent OS report at AI resting spot B=(900, 400) MUST STILL be rejected!
    assert trail.record_pointer(900.0, 400.0, ts=10.20, from_client_state=True) is False
    assert trail.latest_human_pointer(now=10.25) is None

    # 5. Human genuinely moves cursor to a brand-new spot C=(400, 600) -> accepted immediately!
    assert trail.record_pointer(400.0, 600.0, ts=10.30, from_client_state=True) is True
    cur = trail.latest_human_pointer(now=10.35)
    assert cur is not None and (cur.x_pt, cur.y_pt) == (400.0, 600.0)


def test_normalized_pointer_never_leaks_expired_cursor_pt():
    ws = _AckWS()
    s = ws.session = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
    s.capture_mode = "screen"
    s.displays = {1: {"id": 1, "origin": [0, 0], "width_pt": 1280, "height_pt": 800, "scale": 1}}
    f = _frame_with_grid(Image.new("RGB", (1280, 800), (240, 240, 240)), seq=1)
    agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter())

    agent.update_pointer(320.0, 200.0)
    assert agent._normalized_pointer(f) is not None
    # Expire the recorded sample past the 6s window without raising an AI barrier
    s.pointer_trail._samples[-1] = type(s.pointer_trail._samples[-1])(
        ts=s.pointer_trail._samples[-1].ts - 10.0,
        x_pt=320.0,
        y_pt=200.0,
    )
    assert agent._normalized_pointer(f) is None


def test_fast_lane_rejects_url_open_ambiguous_recall_and_non_browser_next_page():
    now = time.monotonic()
    for text, app in [
        ("open https://example.com", "Safari"),
        ("打开 example.com", "Safari"),
        ("open ~/Downloads", "Finder"),
        ("撤回", "微信"),
        ("撤回", "飞书"),
        ("下一页", "Keynote"),
        ("上一页", "Microsoft PowerPoint"),
    ]:
        intent, _ = match_fast_lane(
            text, mode="drive", capture_mode="screen", platform="macos", app=app, last_scroll=None, now=now
        )
        assert intent is None, f"should fall back to cloud model: {text!r} in {app!r}"

    # "下一页" inside a browser stays fast-lane!
    intent_ok, _ = match_fast_lane(
        "下一页", mode="drive", capture_mode="screen", platform="macos", app="Safari", last_scroll=None, now=now
    )
    assert intent_ok is not None


def test_fast_lane_denial_feedback_context_sync_roi_guard_and_zero_double_dial(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        ws = _AckWS()
        s = ws.session = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner = True
        s.mode = "drive"
        s.modes.add("drive")
        s.platform = "macos"
        s.displays = {1: {"id": 1, "origin": [0, 0], "width_pt": 1280, "height_pt": 800, "scale": 1}}
        s.state["frontmost_app"] = "Safari"
        base_img = Image.new("RGB", (1280, 800), (240, 240, 240))
        s.ring.push(_frame_with_grid(base_img, seq=1, t=10.0))

        adapter = _StubAdapter(["done cloud_fallback\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter)
        try:
            # 1. Denied command: does NOT increment local_fast_lane_hits and emits honest refusal feedback!
            await agent.run_text_once('type "sudo rm -rf /"')
            assert agent.stats["local_fast_lane_hits"] == 0
            assert agent.stats["commands_dispatched"] == 0
            assert any("安全规则拦截" in m["data"]["text"] for m in ws.messages if m.get("type") == "say")

            # 2. Prior `_opened` must NOT force cloud WS dial on `run_text_once("打开飞书")`!
            agent._opened = ("Notes", "com.apple.Notes")
            s.state["frontmost_bundle"] = "com.apple.Safari"
            await agent.run_text_once("打开飞书")
            assert adapter.open_calls == 0
            assert agent.stats["local_fast_lane_hits"] == 1
            # Recorded into ContextManager so subsequent cloud turns remain coherent!
            assert any("open" in a for a in agent.context._live_actions)

            # 3. Pre-click ROI guard aborts fast-lane click when popup mutated target pixels!
            s.pointer_trail.record_pointer(640.0, 400.0, ts=time.monotonic(), from_client_state=True)
            popup_img = base_img.copy()
            ImageDraw.Draw(popup_img).rectangle((600, 360, 680, 440), fill=(230, 40, 40))
            s.ring.push(_frame_with_grid(base_img, seq=2, t=11.0))
            s.ring.push(_frame_with_grid(popup_img, seq=3, t=11.1))
            # Force raw_frame=seq 2 via newest check? Wait: ring.newest() is seq 3; simulate raw_frame=seq 2 via _try_local_fast_lane ROI test:
            # Even when seq 2 is raw_frame and seq 3 mutated, `_newest_roi_frame` catches it!
            agent._latest_frame = s.ring.latest(2)[0]
            orig_newest = s.ring.newest
            # First two `ring.newest()` calls (cursor capture + raw_frame) grab seq 2; `_newest_roi_frame` sees seq 3!
            calls = {"n": 0}

            def _raced_newest():
                calls["n"] += 1
                return s.ring.latest(2)[0] if calls["n"] <= 2 else orig_newest()

            monkeypatch.setattr(s.ring, "newest", _raced_newest)
            await agent.run_text_once("点一下")
            assert agent.stats["roi_blocks"] >= 1
            assert adapter.stream_calls == 1  # fell back cleanly to cloud on fresh frame!
        finally:
            await agent.close()

    asyncio.run(run())
