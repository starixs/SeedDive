"""Lane C Step 3 (G12 · P1): 1ms local grammar fast-lane & 6s AI-isolated pointer trail tests.

Covers:
- Deterministic local grammar fast-lane (<2 ms, 0 cloud WS opens / 0 cloud tokens)
  at fast-brain text & local-transcript entry points.
- SafetyGate / mode / readonly / pending-ask-option / guide-selection boundaries.
- 6s human pointer rolling buffer (4.5s still fresh, 6.5s expired).
- Strict isolation from AI-injected foreground cursor moves (0 AI contamination in
  both cloud spatial disambiguation and local fast-lane pointer clicks; background
  mode preserves untouched human cursor).
"""

from __future__ import annotations

import asyncio
import json
import time
from io import BytesIO
from pathlib import Path

import jsonschema
import pytest
from PIL import Image

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import Session
from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.skydive.audio import VADUtterance
from freefall.skydive.fast_lane import FastLanePlan, match_fast_lane, plan_fast_lane
from freefall.skydive.pointer_trail import (
    AI_POINTER_SUPPRESS_RADIUS_PT,
    HUMAN_POINTER_WINDOW_S,
    HumanPointerTrail,
)
from freefall.types import Frame

SPEC = json.loads(
    (Path(__file__).resolve().parents[1] / "protocol" / "freefall-protocol.v1.json").read_text(encoding="utf-8")
)
VALIDATOR = jsonschema.Draft202012Validator(SPEC)


def _jpeg(w: int = 1280, h: int = 800, color=(230, 235, 240)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (w, h), color).save(buf, format="JPEG", quality=80)
    return buf.getvalue()


def _frame(seq: int = 1, t: float = 10.0, w: int = 1280, h: int = 800, display: int = 1) -> Frame:
    return Frame(
        seq=seq,
        t=t,
        jpeg=_jpeg(w, h),
        width=w,
        height=h,
        meta={"display": display, "scale": 1, "meta_received": True, "client_ts": seq / 10},
    )


class _CountingAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:counting"

    def __init__(self, replies: list[str] | None = None) -> None:
        super().__init__()
        self._replies = list(replies or ["done ok\n"])
        self.open_calls = 0
        self.stream_calls = 0
        self.seen_user_texts: list[str] = []

    async def open(self, system_prompt: str) -> None:
        self.open_calls += 1

    async def stream_turn(self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None):
        self.stream_calls += 1
        self.seen_user_texts.append(user_text)
        txt = self._replies.pop(0) if self._replies else "done ok\n"
        self.last_telemetry = TurnTelemetry(model=self.model, arch=self.arch, audio_mode="text", raw_text=txt)
        yield txt


class _AckWS:
    def __init__(self, *, frame_size: tuple[int, int] = (1280, 800), display: int = 1) -> None:
        self.messages: list[dict] = []
        self.session: Session | None = None
        self._size = frame_size
        self._display = display

    async def send(self, raw) -> None:
        msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
        self.messages.append(msg)
        if msg.get("type") == "computer.commands" and self.session is not None:
            for item in (msg.get("data") or {}).get("cmds") or []:
                now = self.session.clock.now()
                self.session.resolve(item["cmd_id"], {"ok": True, "at": now})
                seq = self.session.ring.seq + 1
                next_frame = Frame(
                    seq=seq,
                    t=now + 0.05,
                    jpeg=_jpeg(*self._size, color=((seq * 41) % 255, 110, 170)),
                    width=self._size[0],
                    height=self._size[1],
                    meta={"display": self._display, "scale": 1, "meta_received": True, "client_ts": seq / 10},
                )
                self.session.ring.push(next_frame)


# ---------------------------------------------------------------------------
# 1. HumanPointerTrail: 6s rolling window + strict AI-move isolation
# ---------------------------------------------------------------------------


def test_pointer_trail_6s_rolling_window_and_expiry():
    assert HUMAN_POINTER_WINDOW_S == pytest.approx(6.0)
    trail = HumanPointerTrail()

    assert trail.record_pointer(400.0, 300.0, ts=100.0) is True
    # At 4.5s (past old 2s window, inside new 6s window) -> STILL VALID!
    sample = trail.latest_human_pointer(now=104.5)
    assert sample is not None
    assert (sample.x_pt, sample.y_pt) == (400.0, 300.0)

    # At 6.5s (past 6s window) -> EXPIRED!
    assert trail.latest_human_pointer(now=106.5) is None
    assert trail.recent_samples(now=106.5) == []


def test_pointer_trail_rejects_ai_injected_and_resting_ai_cursor_with_zero_contamination():
    trail = HumanPointerTrail()

    # 1. Explicit AI / injected tag is rejected outright.
    assert trail.record_pointer(100.0, 200.0, ts=10.0, source="ai") is False
    assert trail.record_pointer(100.0, 200.0, ts=10.1, injected=True) is False
    assert trail.latest_human_pointer(now=10.2) is None
    assert trail.ai_samples_rejected == 2

    # 2. Human points at A=(200, 200), then AI clicks B=(800, 500).
    assert trail.record_pointer(200.0, 200.0, ts=11.0) is True
    assert trail.latest_human_pointer(now=11.5) is not None
    trail.mark_ai_pointer_action(800.0, 500.0, ts=12.0)

    # OS reports resting cursor at B (and with minor sub-radius jitter) -> MUST be rejected!
    assert trail.record_pointer(800.0, 500.0, ts=12.2) is False
    assert trail.record_pointer(800.0 + AI_POINTER_SUPPRESS_RADIUS_PT * 0.5, 496.0, ts=13.0) is False
    # Neither AI's B nor pre-AI A should leak as current human pointer.
    assert trail.latest_human_pointer(now=13.2) is None
    assert trail.recent_samples(now=13.2) == []

    # 3. Once human physically moves cursor away from B (> suppress radius), accept immediately!
    assert trail.record_pointer(350.0, 260.0, ts=14.0) is True
    cur = trail.latest_human_pointer(now=18.5)  # 4.5s later, still inside 6s window!
    assert cur is not None
    assert (cur.x_pt, cur.y_pt) == (350.0, 260.0)


def test_pointer_trail_rejects_intermediate_drag_trajectory_samples():
    trail = HumanPointerTrail()
    trail.mark_ai_pointer_action(200.0, 200.0, end_pt=(600.0, 200.0), ts=50.0)
    # Midpoint on AI drag segment during grace window must be rejected!
    assert trail.record_pointer(400.0, 202.0, ts=50.15) is False
    assert trail.record_pointer(600.0, 200.0, ts=50.30) is False
    assert trail.latest_human_pointer(now=50.40) is None
    # Human moves perpendicularly away from drag segment -> accepted.
    assert trail.record_pointer(400.0, 380.0, ts=50.50) is True
    assert trail.latest_human_pointer(now=50.60) is not None


def test_qwen_direct_foreground_click_isolates_ai_cursor_from_next_disambiguation_while_background_preserves_human(
    monkeypatch,
):
    """End-to-end: AI foreground click must not poison next utterance's cursor=(x,y); background click preserves human."""
    import brain_host

    brain_host.as_brain_host(monkeypatch, "macos")

    async def run(mode: str):
        ws = _AckWS(frame_size=(1280, 800), display=7)
        s = ws.session = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.mode = mode
        s.modes.add(mode)
        s.platform = "macos"
        s.displays = {7: {"id": 7, "origin": [0, 0], "width_pt": 1280, "height_pt": 800, "scale": 1}}
        f1 = _frame(seq=1, t=10.0, w=1280, h=800, display=7)
        s.ring.push(f1)

        adapter = _CountingAdapter(["click 750 500\n", "done ok\n", "done second\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, max_steps=3)
        await agent.start()
        try:
            # Human hovers at (256, 400) -> norm (200, 500).
            await s.receive(json.dumps({"type": "client.state", "data": {"pointer": {"x": 256, "y": 400}}}))
            # Shift clock forward by 4.0s (inside 6s window, outside legacy 2s window!).
            s.state_t -= 4.0
            for sample in list(s.pointer_trail._samples):
                s.pointer_trail._samples[-1] = type(sample)(
                    ts=sample.ts - 4.0,
                    x_pt=sample.x_pt,
                    y_pt=sample.y_pt,
                    vx=sample.vx,
                    vy=sample.vy,
                    source=sample.source,
                )

            # Turn 1: AI receives verified human cursor (200, 500) and clicks (750, 500) -> logical (960, 400).
            await agent._run_utterance(
                None,
                user_note="点击右边的确认项",
                speech_cursor=agent._cursor_from_pointer(),
                text_input=True,
            )
            assert "cursor=(200,500)" in adapter.seen_user_texts[0]
            assert agent.stats["commands_dispatched"] == 1

            # Client reports OS cursor where AI clicked (drive) or where human remained (background).
            if mode == "drive":
                await s.receive(json.dumps({"type": "client.state", "data": {"pointer": {"x": 960, "y": 400}}}))
            else:
                await s.receive(json.dumps({"type": "client.state", "data": {"pointer": {"x": 256, "y": 400}}}))

            # Turn 2: next utterance enqueued -> in drive mode AI's (750,500) MUST NOT contaminate cursor!
            agent._enqueue_utterance(VADUtterance(bytes(640), 0, 20, 20), 2)
            # Drain queued utterance
            async with asyncio.timeout(3):
                while len(adapter.seen_user_texts) < 3:
                    await asyncio.sleep(0.01)
            return adapter.seen_user_texts[-1]
        finally:
            await agent.close()

    drive_text = asyncio.run(run("drive"))
    assert "cursor=(750,500)" not in drive_text
    assert "cursor=" not in drive_text

    bg_text = asyncio.run(run("background"))
    assert "cursor=(200,500)" in bg_text


# ---------------------------------------------------------------------------
# 2. 1ms deterministic local grammar fast-lane at fast-brain entry
# ---------------------------------------------------------------------------


def test_fast_lane_match_latency_under_2ms_and_boundaries():
    now = time.monotonic()
    samples = [
        ("往下滑", "Safari"),
        ("下一页", "Safari"),
        ("撤销", "Notes"),
        ("放大", "Chrome"),
        ("刷新页面", "Google Chrome"),
        ("scroll down", "Safari"),
        ("next tab", "Arc"),
        ("press cmd+l", "Safari"),
        ("打开飞书", "Finder"),
    ]
    # Warm up
    for txt, app in samples:
        match_fast_lane(txt, mode="drive", capture_mode="screen", platform="macos", app=app, last_scroll=None, now=now)

    t0 = time.perf_counter()
    for txt, app in samples:
        intent, elapsed_ms = match_fast_lane(
            txt, mode="drive", capture_mode="screen", platform="macos", app=app, last_scroll=None, now=now
        )
        assert intent is not None, f"expected fast-lane match for {txt!r}"
        assert elapsed_ms < 2.0, f"fast-lane match took {elapsed_ms:.3f} ms"
    avg_ms = (time.perf_counter() - t0) * 1000.0 / len(samples)
    assert avg_ms < 2.0

    # Browser-only shortcut ("刷新页面") must NOT match outside a browser.
    intent_non_browser, _ = match_fast_lane(
        "刷新页面", mode="drive", capture_mode="screen", platform="macos", app="Notes", last_scroll=None, now=now
    )
    assert intent_non_browser is None

    # Readonly intent, pending ask option, and complex tasks must fall through!
    for kw in [
        dict(text="往下滑", readonly=True),
        dict(text="只看不要点", mode="drive"),
        dict(text="微信", pending_ask_options=["微信", "飞书"]),
        dict(text="打开飞书给张三发周报", mode="drive"),
        dict(text="打开飞书", capture_mode="app", allow_open=False),
    ]:
        intent, _ = match_fast_lane(
            kw.pop("text"),
            mode=kw.pop("mode", "drive"),
            capture_mode=kw.pop("capture_mode", "screen"),
            platform="macos",
            app="Safari",
            last_scroll=None,
            now=now,
            **kw,
        )
        assert intent is None

    # `plan_fast_lane` refuses bare click when no verified human pointer is present.
    click_intent, _ = match_fast_lane(
        "点一下", mode="drive", capture_mode="screen", platform="macos", app="Safari", last_scroll=None, now=now
    )
    assert click_intent is not None
    f = _frame(seq=1)
    assert plan_fast_lane(click_intent, frame=f, pointer_px=None) is None
    planned = plan_fast_lane(click_intent, frame=f, pointer_px=(320, 200))
    assert isinstance(planned, FastLanePlan)
    assert planned.lines == ["click 320 200"]


def test_qwen_direct_fast_lane_runs_typed_and_voice_local_commands_with_zero_cloud_calls(monkeypatch):
    """High-frequency commands execute via SafetyGate in <2ms with 0 cloud WS opens and 0 cloud tokens."""
    import brain_host

    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        ws = _AckWS(frame_size=(1280, 800), display=1)
        s = ws.session = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner = True
        s.mode = "drive"
        s.modes.add("drive")
        s.platform = "macos"
        s.displays = {1: {"id": 1, "origin": [0, 0], "width_pt": 1280, "height_pt": 800, "scale": 1}}
        s.state["frontmost_app"] = "Safari"
        s.ring.push(_frame(seq=1, t=10.0, display=1))

        adapter = _CountingAdapter(["done should-not-run\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter)
        try:
            # 1. Mic-off `run_text_once`: must NOT even open the cloud adapter!
            await agent.run_text_once("往下滑")
            assert adapter.open_calls == 0
            assert adapter.stream_calls == 0
            assert agent.stats["local_fast_lane_hits"] == 1

            # 2. Repeat scroll ("再滑一下") via local_transcript on voice turn -> 0 cloud calls!
            await agent._run_utterance(bytes(640), local_transcript="再滑一下")
            assert adapter.open_calls == 0
            assert adapter.stream_calls == 0
            assert agent.stats["local_fast_lane_hits"] == 2

            # 3. Browser shortcut ("刷新页面") -> press cmd+r, 0 cloud calls!
            await agent.run_text_once("刷新页面")
            assert adapter.open_calls == 0
            assert adapter.stream_calls == 0
            assert agent.stats["local_fast_lane_hits"] == 3

            # Verify every dispatched wire command is schema-valid & carries frame_ts/epoch.
            cmd_msgs = [m for m in ws.messages if m.get("type") == "computer.commands"]
            assert len(cmd_msgs) == 3
            for env in cmd_msgs:
                VALIDATOR.validate(env)
                wire = env["data"]["cmds"][0]
                assert wire["frame_ts"] == pytest.approx(wire["frame_seq"] / 10)
                assert "epoch" in wire
            assert cmd_msgs[0]["data"]["cmds"][0]["line"].startswith("scroll ")
            assert cmd_msgs[1]["data"]["cmds"][0]["line"].startswith("scroll ")
            assert cmd_msgs[2]["data"]["cmds"][0]["line"] == "press cmd+r"

            # 4. Complex natural language task still routes to the cloud model cleanly.
            await agent.run_text_once("帮我总结当前页面的三点结论")
            assert adapter.open_calls == 1
            assert adapter.stream_calls == 1
            assert agent.stats["local_fast_lane_hits"] == 3
        finally:
            await agent.close()

    asyncio.run(run())


def test_fast_lane_click_never_uses_ai_contaminated_pointer(monkeypatch):
    """After an AI foreground click, saying '点一下' must not click AI's resting spot via fast-lane."""
    import brain_host

    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        ws = _AckWS(frame_size=(1280, 800), display=1)
        s = ws.session = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner = True
        s.mode = "drive"
        s.modes.add("drive")
        s.platform = "macos"
        s.displays = {1: {"id": 1, "origin": [0, 0], "width_pt": 1280, "height_pt": 800, "scale": 1}}
        s.ring.push(_frame(seq=1, t=10.0, display=1))

        # AI clicked at (900, 500) -> OS cursor rests at (900, 500)
        s.pointer_trail.mark_ai_pointer_action(900.0, 500.0, ts=time.monotonic())
        await s.receive(json.dumps({"type": "client.state", "data": {"pointer": {"x": 900, "y": 500}}}))

        adapter = _CountingAdapter(["done asked_model\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter)
        try:
            # Because pointer is AI-contaminated, fast-lane MUST NOT click (900, 500)!
            await agent.run_text_once("点一下")
            assert agent.stats["local_fast_lane_hits"] == 0
            assert not [m for m in ws.messages if m.get("type") == "computer.commands"]
            assert adapter.stream_calls == 1

            # Now human moves mouse to (200, 300) -> fast-lane clicks verified human spot with 0 cloud calls!
            await s.receive(json.dumps({"type": "client.state", "data": {"pointer": {"x": 200, "y": 300}}}))
            await agent.run_text_once("点一下")
            assert agent.stats["local_fast_lane_hits"] == 1
            assert adapter.stream_calls == 1
            cmd_msgs = [m for m in ws.messages if m.get("type") == "computer.commands"]
            assert len(cmd_msgs) == 1
            assert cmd_msgs[0]["data"]["cmds"][0]["line"] == "click 200 300"
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("at", ["audio", "label"])
@pytest.mark.parametrize("next_turn", ["往上滑", "再滑一下"])
@pytest.mark.parametrize("newer", [False, True])
def test_interrupted_fast_lane_does_not_leave_a_scroll_for_the_planner(monkeypatch, at, next_turn, newer):
    import brain_host

    from freefall import instant

    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        ws = _AckWS()
        s = ws.session = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner, s.mode, s.platform = True, "drive", "macos"
        s.modes.add("drive")
        s.ring.push(_frame())
        agent = s.live = QwenDirectLiveAgent(s, adapter=_CountingAdapter())
        entered = asyncio.Event()

        async def block(*args, **kwargs):
            if entered.is_set():
                return
            entered.set()
            await asyncio.Event().wait()

        try:
            await agent.run_text_once("往下滑")
            first = s.last_scroll
            assert first is not None
            before = len(ws.messages)
            if at == "audio":
                monkeypatch.setattr(agent, "_retire_prestreamed_audio", block)
            else:
                monkeypatch.setattr(s, "label", block)
            task = asyncio.create_task(agent._try_local_fast_lane(next_turn, prestreamed_audio=at == "audio"))
            try:
                async with asyncio.timeout(2):
                    await entered.wait()
                replacement = tuple(list(first)) if newer else None
                if newer:
                    s.last_scroll = replacement
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            assert not any(m.get("type") == "computer.commands" for m in ws.messages[before:])
            assert agent._last_fast_lane_scroll is None
            assert s.last_scroll is replacement
            assert bool(instant.match("again", last_scroll=s.last_scroll, now=s.clock.now())) == newer
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("error", "observed", "expected", "unknown"),
    [
        ("skipped:readonly_mode", None, "readonly_mode", False),
        ("readonly_mode", {"via": "none"}, "readonly_mode", False),
        ("stale_context", {"via": "none"}, "stale_context", False),
        ("stale_context", None, "stale_context", False),
        ("local_ax_guard_cancelled", {"via": "none"}, "local_ax_guard_cancelled", False),
        ("local_ax_guard_timeout", {"via": "none"}, "local_ax_guard_timeout", False),
        ("stale_context", {"via": "none", "posted": "1"}, "stale_context", True),
        ("stale_context", {}, "stale_context", True),
        ("stale_context", {"via": "hid-events"}, "stale_context", True),
    ],
)
def test_fast_lane_never_remembers_a_refused_scroll(monkeypatch, error, observed, expected, unknown):
    from unittest.mock import AsyncMock

    import brain_host

    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        ws = _AckWS()
        s = ws.session = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner, s.mode, s.platform = True, "drive", "macos"
        s.modes.add("drive")
        s.ring.push(_frame())
        s.request = AsyncMock(return_value={"ok": False, "error": error, "observed": observed})
        adapter = _CountingAdapter()
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter)
        try:
            await agent.run_text_once("往下滑")
            s.request.assert_awaited_once()
            assert not adapter.stream_calls
            assert agent.stats["last_error"] == expected
            assert not agent.stats["local_fast_lane_hits"]
            assert agent._last_fast_lane_scroll is None
            assert bool(agent._unknown_lines) == unknown
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "case",
    [
        "key",
        "refused",
        "partial",
        "unknown",
        "batch",
        "cancel",
        "same_tick",
        "repeat",
        "age",
        "expired",
        "reset",
        "reply",
    ],
)
def test_repeat_only_uses_the_latest_acknowledged_fast_scroll(monkeypatch, case):
    from unittest.mock import AsyncMock

    import brain_host

    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        ws = _AckWS()
        s = ws.session = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner, s.mode, s.platform = True, "drive", "macos"
        s.modes.add("drive")
        now = 20.0
        monkeypatch.setattr(s.clock, "now", lambda: now)
        s.ring.push(_frame(t=now))
        agent = s.live = QwenDirectLiveAgent(s, adapter=_CountingAdapter())
        try:
            await agent.run_text_once("往下滑")
            first = s.last_scroll
            assert first is not None
            if case == "key":
                await s.live_act(["press tab"])
            elif case in ("refused", "partial", "unknown"):
                observed = {"via": "none"} if case == "refused" else {"via": "hid-events", "posted": "1"}
                reply = {"ok": False, "error": "stale_context", "observed": {} if case == "unknown" else observed}
                with monkeypatch.context() as m:
                    m.setattr(s, "request", AsyncMock(return_value=reply))
                    await agent.run_text_once("往上滑")
                assert bool(agent._unknown_lines) == (case != "refused")
            elif case == "batch":
                reply = {"ok": False, "error": "readonly_mode", "observed": {"via": "none"}}
                with monkeypatch.context() as m:
                    m.setattr(s, "request", AsyncMock(return_value=reply))
                    await s.live_act(["scroll 640 400 0 -360", "press tab"])
                    s.request.assert_awaited_once()
            elif case == "cancel":
                agent.cancel_tools()
            elif case in ("same_tick", "repeat"):
                if case == "same_tick":
                    await s.live_act(["scroll 640 400 0 360"])
                else:
                    await agent.run_text_once("往下滑")
                assert s.last_scroll == first and s.last_scroll is not first
            elif case == "reply":
                await agent._run_utterance(bytes(640), local_transcript="请简述这个界面")
            else:
                now += {"age": 15, "expired": 16, "reset": -1}[case]
                s.ring.push(_frame(seq=s.ring.seq + 1, t=now))
            sent = len(ws.messages)
            await agent.run_text_once("再滑一下")
            lines = [
                c["line"]
                for msg in ws.messages[sent:]
                if msg.get("type") == "computer.commands"
                for c in msg["data"]["cmds"]
            ]
            expected = case in ("repeat", "age", "reply")
            assert lines == (["scroll 640 400 0 360"] if expected else [])
        finally:
            await agent.close()

    asyncio.run(run())


def test_fast_lane_routes_strictly_through_safety_gate_and_denies_dangerous_commands(monkeypatch):
    """Even matched local fast-lane commands MUST route through SafetyGate (never bypass)."""
    import brain_host

    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        ws = _AckWS(frame_size=(1280, 800), display=1)
        s = ws.session = Session(Config(provider="fake:scripted", decider="local", stt="none"), ws)
        s.owner = True
        s.mode = "drive"
        s.modes.add("drive")
        s.platform = "macos"
        s.ring.push(_frame(seq=1, t=10.0, display=1))

        adapter = _CountingAdapter(["done should-not-run\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter)
        try:
            # Dangerous destructive command matched by instant grammar is DENIED by SafetyGate!
            await agent.run_text_once('type "sudo rm -rf /"')
            assert adapter.open_calls == 0
            assert adapter.stream_calls == 0
            assert not [m for m in ws.messages if m.get("type") == "computer.commands"]
            assert agent.stats["commands_dispatched"] == 0
        finally:
            await agent.close()

    asyncio.run(run())
