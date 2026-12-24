"""Offline tests for Windows single-app background private live clicks."""

import asyncio
import json
from functools import partial
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from PIL import Image
import pytest

from brain_host import as_brain_host

from freefall.config import RAIXIS_SKYDIVE, Config
from freefall.decide.base import Answer
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server import windows_click, windows_ui
from freefall.server.dispatch import LiveStep, WireGate
from freefall.server.session import HEADER, NoModel, Session


def _frame_jpeg(
    *,
    width: int = 640,
    height: int = 360,
    bg: tuple[int, int, int] = (245, 245, 245),
    badge: tuple[int, int, int] | None = None,
    patch: tuple[tuple[int, int, int, int], tuple[int, int, int]] | None = None,
) -> bytes:
    image = Image.new("RGB", (width, height), bg)
    # Static target input box around (150, 95)
    image.paste((255, 255, 255), (90, 75, 230, 115))
    image.paste((60, 60, 60), (90, 75, 230, 77))
    image.paste((60, 60, 60), (90, 113, 230, 115))
    if badge is not None:
        # 24x24 corner badge far from (150, 95)
        image.paste(badge, (600, 12, 624, 36))
    if patch is not None:
        box, color = patch
        image.paste(color, box)
    out = BytesIO()
    image.save(out, format="JPEG", quality=85)
    return out.getvalue()


class _FakeSocket:
    def __init__(self, session_ref, *, auto_ack=True):
        self._session_ref = session_ref
        self.auto_ack = auto_ack
        self.messages: list[dict] = []
        self.commands: list[dict] = []

    async def send(self, raw: str) -> None:
        msg = json.loads(raw)
        self.messages.append(msg)
        if msg["type"] != "computer.commands":
            return
        for item in msg["data"]["cmds"]:
            self.commands.append(item)
            if self.auto_ack:
                reply = {"cmd_id": item["cmd_id"], "ok": True, "observed": {"via": "pid-events"}}
                await self._session_ref().receive(
                    json.dumps({"type": "computer.command.results", "data": {"results": [reply]}})
                )


class _FakeClock:
    def __init__(self, start: float = 100.0):
        self.t = start

    def now(self) -> float:
        return self.t


async def _make_session(
    monkeypatch,
    *,
    mode: str = "background",
    capture: str | None = "app",
    target_app: str | None = "FixtureApp",
    capabilities: list[str] | None = None,
    owner: bool = True,
    desktop: bool = True,
    platform: str | None = "windows",
    provider: str = "raixis:doubao-seed",
    live_spec: str | None = RAIXIS_SKYDIVE,
    confirmations: bool = True,
    decider: str = "local",
    drive_consent: bool = False,
    ring_size: int = 8,
):
    as_brain_host(monkeypatch, platform or "windows")
    monkeypatch.setattr(windows_ui, "attach", lambda s: desktop)
    monkeypatch.setattr(windows_ui, "send", Mock())
    monkeypatch.setattr(
        windows_click,
        "foreground",
        lambda point=None: (_ for _ in ()).throw(AssertionError("win32 foreground must not be called")),
    )

    session = None
    ws = _FakeSocket(lambda: session)
    cfg = Config(provider=provider, decider=decider, stt="none", confirmations=confirmations, ring_size=ring_size)
    session = Session(cfg, ws)
    session.clock = _FakeClock()
    session.owner = owner
    session.voice_session_id = "offline-voice"
    session.brain = partial(session.brain, model=NoModel())

    caps = ["ax.elements", "input.private_click"] if capabilities is None else list(capabilities)
    create_data = {
        "client": "stardive-windows",
        "platform": platform,
        "mode": mode,
        "modes": ["dry-run", "background", "drive", "guide"],
        "drive_consent": drive_consent,
        "displays": [{"id": 1, "width_pt": 1920, "height_pt": 1080, "scale": 1, "origin": [0, 0]}],
        "capabilities": caps,
        "confirmations": confirmations,
    }
    if target_app is not None:
        create_data["target_app"] = target_app
    if capture is not None:
        create_data["capture"] = capture
    await session.create(create_data)
    if live_spec is not None:
        session.live = QwenDirectLiveAgent(session, live_spec, adapter=None if live_spec == RAIXIS_SKYDIVE else Mock())
    return session, ws


async def _push_frame(
    session: Session,
    seq: int,
    payload: bytes,
    *,
    t: float,
    meta: dict | None = None,
    send_meta: bool = True,
    elements: list[dict] | None = None,
    table: str = "t1",
    unchanged: bool = False,
    truncated: bool = False,
    send_elements: bool = True,
    width: int = 640,
    height: int = 360,
):
    session.clock.t = t
    session.media(HEADER.pack(1, t, seq) + payload)
    if send_meta:
        m = {
            "seq": seq,
            "display": 1,
            "scale": 1.0,
            "region": [100, 100, width, height],
            "windows": 1,
            "captured": t,
        }
        if meta is not None:
            m.update(meta)
        await session.receive(json.dumps({"type": "media.frame.meta", "data": m}))
    if send_elements:
        if unchanged:
            ev = {"table": table, "frame_seq": seq, "frame": [width, height], "unchanged": True}
        else:
            ev = {"table": table, "frame_seq": seq, "frame": [width, height], "elements": elements or []}
            if truncated:
                ev["truncated"] = True
        await session.receive(json.dumps({"type": "ax.elements", "data": ev}))
    return session.ring.newest()


def _validate_wire_command(item: dict) -> None:
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads(Path("protocol/freefall-protocol.v1.json").read_text(encoding="utf-8"))
    wire = {"$schema": schema["$schema"], "$defs": schema["$defs"], "$ref": "#/$defs/WireCommand"}
    jsonschema.validate(item, wire)


def test_stable_far_corner_badge_dispatches_private_click_across_many_frames(monkeypatch):
    async def run():
        s, ws = await _make_session(monkeypatch)
        # 16 frames at 229 ms cadence (~3.44 s): matches Rust core's 16-frame cap
        # without ClickHistory or win32 foreground.
        source = None
        for i in range(16):
            seq = i + 1
            badge = ((i * 29) % 256, (i * 53) % 256, (i * 97) % 256)
            f = await _push_frame(
                s,
                seq,
                _frame_jpeg(badge=badge),
                t=100.0 + i * 0.229,
                elements=[],
                table="t1",
                unchanged=(i > 0),
            )
            if seq == 1:
                source = f
        assert s.click_history is None
        s.clock.t = 100.0 + 15 * 0.229 + 0.05
        step = LiveStep(source, "background")
        result = await s.live_act(["click 150 95"], step=step)

        assert step.sent is True
        assert step.error == ""
        assert result and result[0].endswith("(ok)")
        assert len(ws.commands) == 1
        cmd = ws.commands[0]
        assert cmd["line"] == "click 150 95"
        assert cmd["seq"] == 1
        assert cmd["frame_seq"] == 1
        assert cmd["private_click_seq"] == 16
        assert cmd["mode"] == "background"
        for forbidden in ("target", "element", "image", "open_folder", "after_click", "ax_only", "single_window"):
            assert forbidden not in cmd
        _validate_wire_command(cmd)

    asyncio.run(run())


@pytest.mark.parametrize("boundary", ["start", "Listening", "Paused", "click", "plain", "key"])
def test_private_span_starts_after_live_and_resets_at_input_boundaries(monkeypatch, boundary):
    async def run():
        s, ws = await _make_session(monkeypatch, live_spec=None if boundary == "start" else RAIXIS_SKYDIVE)
        img = _frame_jpeg(badge=(10, 20, 30))

        async def push(seq):
            return await _push_frame(s, seq, img, t=100.0 + seq * 0.2, unchanged=seq > 1)

        first = await push(1)
        second = await push(2)
        if boundary == "start":
            s.live = QwenDirectLiveAgent(s, RAIXIS_SKYDIVE)
        elif boundary in ("Listening", "Paused"):
            await s.label("Working")
            await s.label(boundary)
        else:
            line = "press tab" if boundary == "key" else "click 150 95"
            await s.live_act([line], step=LiveStep(first if boundary == "click" else second, "background"))
            assert len(ws.commands) == 1
            assert ("private_click_seq" in ws.commands[0]) == (boundary == "click")
        assert s.private_table_span is None
        before = len(ws.commands)
        third = await push(3)
        old = LiveStep(second, "background")
        await s.live_act(["click 150 95"], step=old)
        assert not old.sent and len(ws.commands) == before
        await push(4)
        await s.live_act(["click 150 95"], step=LiveStep(third, "background"))
        assert len(ws.commands) == before + 1 and ws.commands[-1]["private_click_seq"] == 4

    asyncio.run(run())


def test_frame_arriving_before_input_ack_cannot_start_the_next_proof(monkeypatch):
    async def run():
        s, ws = await _make_session(monkeypatch)
        img = _frame_jpeg(badge=(10, 20, 30))
        first = await _push_frame(s, 1, img, t=100.0)
        send = ws.send

        async def in_flight(raw):
            if json.loads(raw)["type"] == "computer.commands":
                assert s.private_table_span is None
                await _push_frame(s, 2, img, t=100.2, unchanged=True)
            await send(raw)

        monkeypatch.setattr(ws, "send", in_flight)
        await s.live_act(["press tab"], step=LiveStep(first, "background"))
        assert len(ws.commands) == 1 and s.private_table_span is None
        await _push_frame(s, 3, img, t=100.4, unchanged=True)
        assert s.private_table_span[1:] == (3, 3)

    asyncio.run(run())


@pytest.mark.parametrize("line", ["click 0150 95", "click 150 095", "click 150 95 left", "click 150 95 x1"])
def test_noncanonical_click_cannot_downgrade_cross_frame_proof(monkeypatch, line):
    async def run():
        s, ws = await _make_session(monkeypatch)
        img = _frame_jpeg(badge=(10, 20, 30))
        source = await _push_frame(s, 1, img, t=100.0)
        await _push_frame(s, 2, img, t=100.229, unchanged=True)
        step = LiveStep(source, "background")
        await s.live_act([line], step=step)
        assert not step.sent and not ws.commands

    asyncio.run(run())


def test_same_frame_never_attaches_private_click_seq(monkeypatch):
    async def run():
        s, ws = await _make_session(monkeypatch)
        img = _frame_jpeg(badge=(10, 20, 30))
        source = await _push_frame(s, 1, img, t=100.0, elements=[], table="t1")
        step = LiveStep(source, "background")
        await s.live_act(["click 150 95"], step=step)

        assert step.sent is True
        assert len(ws.commands) == 1
        cmd = ws.commands[0]
        assert "private_click_seq" not in cmd
        assert cmd["seq"] == 1 and cmd["frame_seq"] == 1
        assert cmd["target"] == {"x": 150, "y": 95, "display": 1}

    asyncio.run(run())


def test_identical_jpegs_25_to_29_require_private_click_seq_for_native_hwnd_proof(monkeypatch):
    """WGC keeps identical JPEGs across physical occlusion (25..29): latest>source must carry private_click_seq."""

    async def run():
        s, ws = await _make_session(monkeypatch)
        img = _frame_jpeg(badge=(10, 20, 30))
        source = await _push_frame(s, 25, img, t=100.0, elements=[], table="t1")
        for seq, t in ((26, 100.229), (27, 100.458), (28, 100.687), (29, 100.916)):
            await _push_frame(s, seq, img, t=t, table="t1", unchanged=True)
        step = LiveStep(source, "background")
        result = await s.live_act(["click 150 95"], step=step)

        assert step.sent is True
        assert result and result[0].endswith("(ok)")
        assert len(ws.commands) == 1
        cmd = ws.commands[0]
        assert cmd["line"] == "click 150 95"
        assert cmd["seq"] == 25 and cmd["frame_seq"] == 25
        assert cmd["private_click_seq"] == 29
        assert cmd["mode"] == "background"
        assert "target" not in cmd
        _validate_wire_command(cmd)

    asyncio.run(run())


@pytest.mark.parametrize(
    "refusal",
    [
        "missing_all_tables",
        "missing_middle_table",
        "missing_latest_table",
        "send_button_confirmed",
        "send_button_confirmations_off",
        "high_risk_decider_confirmed",
        "seq_gap",
        "live_cancelled",
        "live_stopped",
    ],
)
def test_identical_jpegs_25_to_29_never_fall_back_on_missing_table_confirmation_or_invalid_state(monkeypatch, refusal):
    async def run():
        confirmations = refusal != "send_button_confirmations_off"
        s, ws = await _make_session(monkeypatch, confirmations=confirmations)
        ask_ui = AsyncMock(return_value=True)
        monkeypatch.setattr(windows_ui, "ask_ui", ask_ui)
        img = _frame_jpeg(badge=(10, 20, 30))
        els = (
            [{"n": 1, "role": "AXButton", "title": "Send", "x": 90, "y": 75, "w": 140, "h": 40}]
            if refusal.startswith("send_button")
            else []
        )
        if refusal == "high_risk_decider_confirmed":

            class HighRiskDecider:
                name = "stub-high-risk"

                async def decide(self, questions, **kwargs):
                    return [Answer(q.name, q.kind, choice=4, backend=self.name) for q in questions]

            orig_brain = s.brain

            def make_brain(*args, **kwargs):
                b = orig_brain(*args, **kwargs)
                b.gate.decider = HighRiskDecider()
                return b

            s.brain = make_brain

        source = await _push_frame(
            s, 25, img, t=100.0, elements=els, table="t1", send_elements=(refusal != "missing_all_tables")
        )
        for seq, t in ((26, 100.229), (27, 100.458), (28, 100.687), (29, 100.916)):
            if refusal == "seq_gap" and seq == 27:
                continue
            send_el = refusal != "missing_all_tables"
            if refusal == "missing_middle_table" and seq == 27:
                send_el = False
            if refusal == "missing_latest_table" and seq == 29:
                send_el = False
            await _push_frame(s, seq, img, t=t, table="t1", unchanged=True, send_elements=send_el)
        if refusal == "live_cancelled":
            s.live._cancel_event.set()
        elif refusal == "live_stopped":
            s.live = None

        step = LiveStep(source, "background")
        await s.live_act(["click 150 95"], step=step)
        if refusal in ("send_button_confirmed", "high_risk_decider_confirmed"):
            ask_ui.assert_awaited_once()
        assert step.sent is False
        assert ws.commands == []

    asyncio.run(run())


@pytest.mark.parametrize(
    "case",
    [
        "roi_center_changed",
        "roi_64_edge_changed",
        "transient_roi_obstruction_reverted",
        "transient_roi_obstruction_reverted_identical_latest",
        "transient_scene_switch_reverted",
        "scene_switch_outside_roi",
    ],
)
def test_roi_change_transient_obstruction_and_scene_switch_are_rejected(monkeypatch, case):
    async def run():
        s, ws = await _make_session(monkeypatch)
        base = _frame_jpeg(badge=(10, 10, 10))
        far = _frame_jpeg(badge=(200, 10, 10))
        # (176, 95) is 26 px right of (150, 95): outside 17x17, inside 64x64 ROI.
        roi_center = _frame_jpeg(badge=(20, 20, 20), patch=((148, 93, 152, 97), (0, 0, 0)))
        roi_edge = _frame_jpeg(badge=(20, 20, 20), patch=((176, 93, 180, 97), (0, 0, 0)))
        scene_switch = _frame_jpeg(bg=(20, 40, 80), badge=(20, 20, 20))

        source = await _push_frame(s, 1, base, t=100.0, elements=[], table="t1")
        if case == "roi_center_changed":
            frames = [roi_center]
        elif case == "roi_64_edge_changed":
            frames = [roi_edge]
        elif case == "transient_roi_obstruction_reverted":
            frames = [roi_edge, far]
        elif case == "transient_roi_obstruction_reverted_identical_latest":
            frames = [roi_edge, base]
        elif case == "transient_scene_switch_reverted":
            frames = [scene_switch, far]
        else:
            frames = [scene_switch]

        for idx, payload in enumerate(frames, start=2):
            await _push_frame(s, idx, payload, t=100.0 + (idx - 1) * 0.229, table="t1", unchanged=True)

        step = LiveStep(source, "background")
        await s.live_act(["click 150 95"], step=step)
        assert step.sent is False
        assert ws.commands == []

    asyncio.run(run())


def test_legacy_client_without_capability_is_rejected(monkeypatch):
    async def run():
        s, ws = await _make_session(monkeypatch, capabilities=["ax.elements"])
        source = await _push_frame(s, 1, _frame_jpeg(badge=(10, 10, 10)), t=100.0, elements=[], table="t1")
        await _push_frame(s, 2, _frame_jpeg(badge=(220, 20, 20)), t=100.229, table="t1", unchanged=True)
        step = LiveStep(source, "background")
        res = await s.live_act(["click 150 95"], step=step)
        assert res == ["denied: stale_view"]
        assert step.sent is False
        assert ws.commands == []

    asyncio.run(run())


@pytest.mark.parametrize(
    "overrides",
    [
        {"mode": "drive", "drive_consent": True},
        {"mode": "dry-run"},
        {"mode": "guide"},
        {"capture": "screen", "target_app": None},
        {"capture": None, "target_app": "FixtureApp"},
        {"owner": False},
        {"desktop": False},
        {"platform": "macos"},
        {"live_spec": None},
        {"live_spec": "qwen-direct:qwen3.8-omni-flash-realtime"},
        {"provider": "openai:gpt-4o"},
    ],
)
def test_ineligible_mode_scope_owner_or_provider_is_rejected(monkeypatch, overrides):
    async def run():
        s, ws = await _make_session(monkeypatch, **overrides)
        has_target = bool(s.target_app)
        source = await _push_frame(
            s,
            1,
            _frame_jpeg(badge=(10, 10, 10)),
            t=100.0,
            elements=[],
            table="t1",
            send_elements=has_target,
        )
        await _push_frame(
            s,
            2,
            _frame_jpeg(badge=(220, 20, 20)),
            t=100.229,
            table="t1",
            unchanged=True,
            send_elements=has_target,
        )
        step = LiveStep(source, s.mode)
        await s.live_act(["click 150 95"], step=step)
        assert step.sent is False
        assert ws.commands == []

    asyncio.run(run())


@pytest.mark.parametrize(
    "line",
    [
        "double 150 95",
        "click 150 95 right",
        "click 150 95 middle",
        "click 150 95 x2",
        'type "hello"',
        "press enter",
        "drag 150 95 200 120",
        "click #1",
    ],
)
def test_non_single_left_click_is_rejected(monkeypatch, line):
    async def run():
        s, ws = await _make_session(monkeypatch)
        els = [{"n": 1, "role": "field", "title": "Note", "x": 90, "y": 75, "w": 140, "h": 40}]
        source = await _push_frame(s, 1, _frame_jpeg(badge=(10, 10, 10)), t=100.0, elements=els, table="t1")
        await _push_frame(s, 2, _frame_jpeg(badge=(220, 20, 20)), t=100.229, table="t1", unchanged=True)
        step = LiveStep(source, "background")
        await s.live_act([line], step=step)
        assert step.sent is False
        assert ws.commands == []

    asyncio.run(run())


@pytest.mark.parametrize(
    "table_case",
    [
        "missing_all",
        "missing_middle",
        "missing_latest",
        "changed_middle",
        "changed_and_reverted",
        "truncated",
        "duplicate_frame_table",
    ],
)
def test_uia_table_missing_or_changed_is_rejected(monkeypatch, table_case):
    async def run():
        s, ws = await _make_session(monkeypatch)
        b1, b2, b3 = _frame_jpeg(badge=(10, 10, 10)), _frame_jpeg(badge=(90, 90, 90)), _frame_jpeg(badge=(200, 10, 10))
        if table_case == "missing_all":
            source = await _push_frame(s, 1, b1, t=100.0, send_elements=False)
            await _push_frame(s, 2, b2, t=100.229, send_elements=False)
        elif table_case == "missing_middle":
            source = await _push_frame(s, 1, b1, t=100.0, elements=[], table="t1")
            await _push_frame(s, 2, b2, t=100.229, send_elements=False)
            await _push_frame(s, 3, b3, t=100.458, table="t1", unchanged=True)
        elif table_case == "missing_latest":
            source = await _push_frame(s, 1, b1, t=100.0, elements=[], table="t1")
            await _push_frame(s, 2, b2, t=100.229, table="t1", unchanged=True)
            await _push_frame(s, 3, b3, t=100.458, send_elements=False)
        elif table_case == "changed_middle":
            source = await _push_frame(s, 1, b1, t=100.0, elements=[], table="t1")
            els = [{"n": 1, "role": "field", "title": "Box", "x": 90, "y": 75, "w": 140, "h": 40}]
            await _push_frame(s, 2, b2, t=100.229, elements=els, table="t2")
            await _push_frame(s, 3, b3, t=100.458, table="t2", unchanged=True)
        elif table_case == "changed_and_reverted":
            source = await _push_frame(s, 1, b1, t=100.0, elements=[], table="t1")
            els = [{"n": 1, "role": "field", "title": "Box", "x": 90, "y": 75, "w": 140, "h": 40}]
            await _push_frame(s, 2, b2, t=100.229, elements=els, table="t2")
            await _push_frame(s, 3, b3, t=100.458, elements=[], table="t3")
        elif table_case == "truncated":
            source = await _push_frame(s, 1, b1, t=100.0, elements=[], table="t1", truncated=True)
            await _push_frame(s, 2, b2, t=100.229, table="t1", unchanged=True)
        elif table_case == "duplicate_frame_table":
            source = await _push_frame(s, 1, b1, t=100.0, elements=[], table="t1")
            await _push_frame(s, 2, b2, t=100.229, table="t1", unchanged=True)
            await s.receive(
                json.dumps(
                    {
                        "type": "ax.elements",
                        "data": {"table": "t2", "frame_seq": 2, "frame": [640, 360], "elements": []},
                    }
                )
            )
        step = LiveStep(source, "background")
        await s.live_act(["click 150 95"], step=step)
        assert step.sent is False
        assert ws.commands == []

    asyncio.run(run())


@pytest.mark.parametrize(
    "risk_case",
    [
        "send_button_confirmed",
        "send_button_confirmations_off",
        "high_risk_decider_confirmed",
        "held_modifier",
        "held_mouse",
    ],
)
def test_high_risk_confirmed_or_held_click_is_rejected(monkeypatch, risk_case):
    async def run():
        confirmations = risk_case != "send_button_confirmations_off"
        s, ws = await _make_session(monkeypatch, confirmations=confirmations)
        monkeypatch.setattr(windows_ui, "ask_ui", AsyncMock(return_value=True))
        if risk_case.startswith("send_button"):
            els = [{"n": 1, "role": "AXButton", "title": "Send", "x": 90, "y": 75, "w": 140, "h": 40}]
        else:
            els = []
        if risk_case == "high_risk_decider_confirmed":

            class HighRiskDecider:
                name = "stub-high-risk"

                async def decide(self, questions, **kwargs):
                    return [Answer(q.name, q.kind, choice=4, backend=self.name) for q in questions]

            s.brain = partial(s.brain, decider=None)
            orig_brain = s.brain

            def make_brain(*args, **kwargs):
                b = orig_brain(*args, **kwargs)
                b.gate.decider = HighRiskDecider()
                return b

            s.brain = make_brain

        source = await _push_frame(s, 1, _frame_jpeg(badge=(10, 10, 10)), t=100.0, elements=els, table="t1")
        await _push_frame(s, 2, _frame_jpeg(badge=(220, 20, 20)), t=100.229, table="t1", unchanged=True)
        if risk_case == "held_modifier":
            await s.receive(json.dumps({"type": "client.state", "data": {"held": ["ctrl"]}}))
        elif risk_case == "held_mouse":
            await s.receive(json.dumps({"type": "client.state", "data": {"held": ["mouse_left"]}}))

        step = LiveStep(source, "background")
        await s.live_act(["click 150 95"], step=step)
        assert step.sent is False
        assert ws.commands == []

    asyncio.run(run())


@pytest.mark.parametrize(
    "bad_case",
    [
        "multi_window",
        "zero_window",
        "missing_meta",
        "missing_region",
        "missing_scale",
        "region_changed_and_reverted",
        "scale_changed",
        "seq_gap",
        "source_expired_5s",
        "latest_expired",
        "evicted_over_16_frames",
        "over_16_frames_even_with_larger_ring",
        "frames_held_generation",
        "takeover_nack",
        "bytes_over_32mib",
        "live_cancelled",
    ],
)
def test_geometry_window_age_gap_hold_limit_and_cancel_are_rejected(monkeypatch, bad_case):
    async def run():
        s, ws = await _make_session(
            monkeypatch,
            ring_size=24 if bad_case == "over_16_frames_even_with_larger_ring" else 8,
        )
        b1, b2, b3 = _frame_jpeg(badge=(10, 10, 10)), _frame_jpeg(badge=(90, 90, 90)), _frame_jpeg(badge=(200, 10, 10))
        if bad_case == "multi_window":
            source = await _push_frame(s, 1, b1, t=100.0, meta={"windows": 2}, elements=[], table="t1")
            await _push_frame(s, 2, b2, t=100.229, meta={"windows": 2}, table="t1", unchanged=True)
        elif bad_case == "zero_window":
            source = await _push_frame(s, 1, b1, t=100.0, meta={"windows": 0}, elements=[], table="t1")
            await _push_frame(s, 2, b2, t=100.229, meta={"windows": 0}, table="t1", unchanged=True)
        elif bad_case == "missing_meta":
            source = await _push_frame(s, 1, b1, t=100.0, elements=[], table="t1")
            await _push_frame(s, 2, b2, t=100.229, send_meta=False, table="t1", unchanged=True)
        elif bad_case == "missing_region":
            source = await _push_frame(s, 1, b1, t=100.0, elements=[], table="t1")
            source.meta.pop("region", None)
            f2 = await _push_frame(s, 2, b2, t=100.229, table="t1", unchanged=True)
            f2.meta.pop("region", None)
        elif bad_case == "missing_scale":
            source = await _push_frame(s, 1, b1, t=100.0, elements=[], table="t1")
            source.meta.pop("scale", None)
            f2 = await _push_frame(s, 2, b2, t=100.229, table="t1", unchanged=True)
            f2.meta.pop("scale", None)
        elif bad_case == "region_changed_and_reverted":
            source = await _push_frame(s, 1, b1, t=100.0, elements=[], table="t1")
            await _push_frame(s, 2, b2, t=100.229, meta={"region": [120, 100, 640, 360]}, table="t1", unchanged=True)
            await _push_frame(s, 3, b3, t=100.458, table="t1", unchanged=True)
        elif bad_case == "scale_changed":
            source = await _push_frame(s, 1, b1, t=100.0, elements=[], table="t1")
            await _push_frame(s, 2, b2, t=100.229, meta={"scale": 1.25}, table="t1", unchanged=True)
        elif bad_case == "seq_gap":
            source = await _push_frame(s, 1, b1, t=100.0, elements=[], table="t1")
            await _push_frame(s, 3, b2, t=100.229, table="t1", unchanged=True)
        elif bad_case == "source_expired_5s":
            source = await _push_frame(s, 1, b1, t=100.0, elements=[], table="t1")
            await _push_frame(s, 2, b2, t=104.5, table="t1", unchanged=True)
            s.clock.t = 105.05
        elif bad_case == "latest_expired":
            source = await _push_frame(s, 1, b1, t=100.0, elements=[], table="t1")
            await _push_frame(s, 2, b2, t=100.5, table="t1", unchanged=True)
            s.clock.t = 103.1
        elif bad_case in ("evicted_over_16_frames", "over_16_frames_even_with_larger_ring"):
            source = await _push_frame(s, 1, b1, t=100.0, elements=[], table="t1")
            for seq in range(2, 18):
                await _push_frame(
                    s,
                    seq,
                    _frame_jpeg(badge=(seq * 7 % 256, 10, 10)),
                    t=100.0 + (seq - 1) * 0.1,
                    table="t1",
                    unchanged=True,
                )
        elif bad_case == "frames_held_generation":
            source = await _push_frame(s, 1, b1, t=100.0, elements=[], table="t1")
            s.note_frames_held("password")
            s.note_frames_held(None)
            await _push_frame(s, 2, b2, t=100.229, table="t1", unchanged=True)
        elif bad_case == "takeover_nack":
            source = await _push_frame(s, 1, b1, t=100.0, elements=[], table="t1")
            await _push_frame(s, 2, b2, t=100.229, table="t1", unchanged=True)
            await s.receive(json.dumps({"type": "computer.input.nack", "data": {"scope": "input"}}))
            await _push_frame(s, 3, b3, t=100.458, table="t1", unchanged=True)
        elif bad_case == "bytes_over_32mib":
            monkeypatch.setattr(windows_click, "PRIVATE_CLICK_MAX_BYTES", 1024)
            source = await _push_frame(s, 1, b1, t=100.0, elements=[], table="t1")
            await _push_frame(s, 2, b2, t=100.229, table="t1", unchanged=True)
        elif bad_case == "live_cancelled":
            source = await _push_frame(s, 1, b1, t=100.0, elements=[], table="t1")
            await _push_frame(s, 2, b2, t=100.229, table="t1", unchanged=True)
            s.live._cancel_event.set()

        step = LiveStep(source, "background")
        await s.live_act(["click 150 95"], step=step)
        assert step.sent is False
        assert ws.commands == []

    asyncio.run(run())


@pytest.mark.parametrize("race", ["new_frame_arrived", "new_table_arrived", "cancelled_during_verify"])
def test_async_verify_rechecks_latest_frame_table_and_authority(monkeypatch, race):
    async def run():
        s, ws = await _make_session(monkeypatch)
        source = await _push_frame(s, 1, _frame_jpeg(badge=(10, 10, 10)), t=100.0, elements=[], table="t1")
        await _push_frame(s, 2, _frame_jpeg(badge=(120, 20, 20)), t=100.229, table="t1", unchanged=True)

        orig_to_thread = asyncio.to_thread

        async def intercept_to_thread(fn, *args, **kwargs):
            ok = await orig_to_thread(fn, *args, **kwargs)
            if race == "new_frame_arrived":
                await _push_frame(s, 3, _frame_jpeg(badge=(220, 40, 40)), t=100.458, table="t1", unchanged=True)
            elif race == "new_table_arrived":
                await s.receive(
                    json.dumps(
                        {
                            "type": "ax.elements",
                            "data": {"table": "t2", "frame_seq": 2, "frame": [640, 360], "elements": []},
                        }
                    )
                )
            elif race == "cancelled_during_verify":
                s.live._cancel_event.set()
            return ok

        monkeypatch.setattr(asyncio, "to_thread", intercept_to_thread)
        step = LiveStep(source, "background")
        await s.live_act(["click 150 95"], step=step)
        assert step.sent is False
        assert ws.commands == []

    asyncio.run(run())


def test_ordinary_uia_field_with_unchanged_table_dispatches_private_click(monkeypatch):
    async def run():
        s, ws = await _make_session(monkeypatch)
        els = [{"n": 1, "role": "field", "title": "Note", "x": 90, "y": 75, "w": 140, "h": 40}]
        source = await _push_frame(s, 1, _frame_jpeg(badge=(10, 10, 10)), t=100.0, elements=els, table="t1")
        await _push_frame(s, 2, _frame_jpeg(badge=(200, 30, 30)), t=100.229, table="t1", unchanged=True)
        step = LiveStep(source, "background")
        result = await s.live_act(["click 150 95"], step=step)
        assert step.sent is True
        assert result and result[0].endswith("(ok)")
        assert len(ws.commands) == 1
        cmd = ws.commands[0]
        assert cmd["seq"] == 1 and cmd["frame_seq"] == 1 and cmd["private_click_seq"] == 2
        assert "target" not in cmd
        _validate_wire_command(cmd)

    asyncio.run(run())


@pytest.mark.parametrize("gate_b_case", ["legacy_client", "missing_latest_table", "drive_mode", "roi_changed"])
def test_gate_b_independently_rejects_even_if_gate_a_is_bypassed(monkeypatch, gate_b_case):
    async def run():
        kwargs = {}
        if gate_b_case == "legacy_client":
            kwargs["capabilities"] = ["ax.elements"]
        elif gate_b_case == "drive_mode":
            kwargs["mode"] = "drive"
            kwargs["drive_consent"] = True
        s, ws = await _make_session(monkeypatch, **kwargs)
        source = await _push_frame(s, 1, _frame_jpeg(badge=(10, 10, 10)), t=100.0, elements=[], table="t1")
        second = (
            _frame_jpeg(badge=(20, 20, 20), patch=((176, 93, 180, 97), (0, 0, 0)))
            if gate_b_case == "roi_changed"
            else _frame_jpeg(badge=(220, 20, 20))
        )
        await _push_frame(
            s,
            2,
            second,
            t=100.229,
            table="t1",
            unchanged=True,
            send_elements=(gate_b_case != "missing_latest_table"),
        )
        step = LiveStep(source, s.mode)
        brain = s.brain(direct=True, live_step=step)
        brain.executor.live_step = step
        res = await brain.raw(["click 150 95"], frame=source)
        assert step.sent is False
        assert ws.commands == []
        assert any("stale_target" in line for line in res)

    asyncio.run(run())


def test_latest_unchanged_table_arriving_during_wait_dispatches_private_click(monkeypatch):
    async def run():
        s, ws = await _make_session(monkeypatch)
        source = await _push_frame(s, 1, _frame_jpeg(badge=(10, 10, 10)), t=100.0, elements=[], table="t1")
        await _push_frame(s, 2, _frame_jpeg(badge=(200, 30, 30)), t=100.229, send_elements=False)

        async def deliver_table():
            await asyncio.sleep(0.01)
            await s.receive(
                json.dumps(
                    {
                        "type": "ax.elements",
                        "data": {"table": "t1", "frame_seq": 2, "frame": [640, 360], "unchanged": True},
                    }
                )
            )

        task = asyncio.create_task(deliver_table())
        step = LiveStep(source, "background")
        result = await s.live_act(["click 150 95"], step=step)
        await task
        assert step.sent is True
        assert result and result[0].endswith("(ok)")
        assert len(ws.commands) == 1
        cmd = ws.commands[0]
        assert cmd["seq"] == 1 and cmd["frame_seq"] == 1 and cmd["private_click_seq"] == 2
        assert "target" not in cmd
        _validate_wire_command(cmd)

    asyncio.run(run())


def test_physical_repro_frame27_center_obstruction_reverted_on_frame28_rejects_click(monkeypatch):
    """25==26, 27 has 24px target-center obstruction, 28==25: click must be rejected."""

    async def run():
        s, ws = await _make_session(monkeypatch)
        base = _frame_jpeg(badge=(10, 10, 10))
        occluded = _frame_jpeg(badge=(10, 10, 10), patch=((138, 83, 162, 107), (15, 15, 15)))
        source = await _push_frame(s, 25, base, t=100.0, elements=[], table="t1")
        await _push_frame(s, 26, base, t=100.229, table="t1", unchanged=True)
        await _push_frame(s, 27, occluded, t=100.458, table="t1", unchanged=True)
        await _push_frame(s, 28, base, t=100.687, table="t1", unchanged=True)

        step = LiveStep(source, "background")
        await s.live_act(["click 150 95"], step=step)
        assert step.sent is False
        assert ws.commands == []

    asyncio.run(run())


def test_legacy_client_keeps_baseline_on_identical_jpegs(monkeypatch):
    async def run():
        s, ws = await _make_session(monkeypatch, capabilities=["ax.elements"])
        base = _frame_jpeg(badge=(10, 10, 10))
        source = await _push_frame(s, 25, base, t=100.0, elements=[], table="t1")
        await _push_frame(s, 26, base, t=100.229, table="t1", unchanged=True)
        step = LiveStep(source, "background")
        await s.live_act(["click 150 95"], step=step)
        assert step.sent is True
        assert len(ws.commands) == 1
        assert "private_click_seq" not in ws.commands[0]
        assert ws.commands[0]["seq"] == ws.commands[0]["frame_seq"] == 25

    asyncio.run(run())


def test_single_pixel_small_delta_inside_64x64_roi_is_rejected(monkeypatch):
    """Strict 64x64 RGB equality rejects a 1px small delta (< 12) that tolerances would miss."""

    async def run():
        s, ws = await _make_session(monkeypatch)
        base_img = Image.new("RGB", (640, 360), (245, 245, 245))
        base_img.paste((255, 255, 255), (90, 75, 230, 115))
        buf1 = BytesIO()
        base_img.save(buf1, format="JPEG", quality=100, subsampling=0)
        base_bytes = buf1.getvalue()

        nudged_img = base_img.copy()
        # Single pixel inside 64x64 around (150, 95) changed by delta 6 (<< old tolerance 12)
        nudged_img.putpixel((160, 95), (249, 249, 249))
        nudged_img.paste((200, 10, 10), (600, 12, 624, 36))
        buf2 = BytesIO()
        nudged_img.save(buf2, format="JPEG", quality=100, subsampling=0)
        nudged_bytes = buf2.getvalue()

        # Verify the decoded 64x64 ROI has a real small delta (1..12) after JPEG encoding.
        box = (118, 63, 182, 127)
        with Image.open(BytesIO(base_bytes)) as a, Image.open(BytesIO(nudged_bytes)) as b:
            ra, rb = a.crop(box).convert("RGB").tobytes(), b.crop(box).convert("RGB").tobytes()
        max_delta = max(abs(x - y) for x, y in zip(ra, rb))
        assert 1 <= max_delta <= 12

        source = await _push_frame(s, 1, base_bytes, t=100.0, elements=[], table="t1")
        await _push_frame(s, 2, nudged_bytes, t=100.229, table="t1", unchanged=True)
        step = LiveStep(source, "background")
        await s.live_act(["click 150 95"], step=step)
        assert step.sent is False
        assert ws.commands == []

    asyncio.run(run())


def test_ordinary_session_records_no_private_table_state_and_larger_ring_preserved(monkeypatch):
    async def run():
        legacy, _ = await _make_session(monkeypatch, capabilities=["ax.elements"])
        await _push_frame(legacy, 1, _frame_jpeg(badge=(10, 10, 10)), t=100.0, elements=[], table="t1")
        assert legacy.private_click_negotiated is False
        assert legacy.private_table_span is None
        assert legacy.ring._frames.maxlen == 8

        large, _ = await _make_session(monkeypatch, ring_size=20)
        assert large.private_click_negotiated is True
        assert large.ring._frames.maxlen == 20

    asyncio.run(run())


def test_corner_blink_reverted_on_frame28_attaches_private_click_seq_and_other_verbs_untouched(monkeypatch):
    async def run():
        s, ws = await _make_session(monkeypatch)
        base = _frame_jpeg(badge=(10, 10, 10))
        corner = _frame_jpeg(badge=(220, 30, 30))
        source = await _push_frame(s, 25, base, t=100.0, elements=[], table="t1")
        await _push_frame(s, 26, base, t=100.229, table="t1", unchanged=True)
        await _push_frame(s, 27, corner, t=100.458, table="t1", unchanged=True)
        await _push_frame(s, 28, base, t=100.687, table="t1", unchanged=True)

        step_click = LiveStep(source, "background")
        result = await s.live_act(["click 150 95"], step=step_click)
        assert step_click.sent is True
        assert result and result[0].endswith("(ok)")
        assert len(ws.commands) == 1
        cmd = ws.commands[0]
        assert cmd["seq"] == cmd["frame_seq"] == 25 and cmd["private_click_seq"] == 28
        assert "target" not in cmd
        _validate_wire_command(cmd)

        # Other verbs never receive private_click_seq.
        step_type = LiveStep(source, "background")
        await s.live_act(['type "hello"'], step=step_type)
        assert all("private_click_seq" not in c for c in ws.commands[1:])

    asyncio.run(run())


def _watch_table_wait(monkeypatch, session: Session, target_seq: int) -> asyncio.Event:
    entered = asyncio.Event()
    orig_wait_for = session.elements.wait_for

    async def spy_wait_for(seq, *args, **kwargs):
        if seq == target_seq:
            entered.set()
        return await orig_wait_for(seq, *args, **kwargs)

    monkeypatch.setattr(session.elements, "wait_for", spy_wait_for)
    return entered


def test_rollover_risk_same_frame_waits_for_next_complete_table_and_sends_proof(monkeypatch):
    """Real-machine race: frame 25 at 9534ms, dispatch at 9880ms (346ms age), frame 26 at 9902ms / table 9907ms."""

    async def run():
        s, ws = await _make_session(monkeypatch)
        base = _frame_jpeg(badge=(10, 10, 10))
        next_img = _frame_jpeg(badge=(200, 30, 30))
        source = await _push_frame(s, 25, base, t=109.534, elements=[], table="t1")
        s.clock.t = 109.880
        entered = _watch_table_wait(monkeypatch, s, 26)

        async def deliver_frame_26():
            await entered.wait()
            await _push_frame(s, 26, next_img, t=109.902, send_elements=False)
            s.clock.t = 109.907
            await s.receive(
                json.dumps(
                    {
                        "type": "ax.elements",
                        "data": {"table": "t1", "frame_seq": 26, "frame": [640, 360], "unchanged": True},
                    }
                )
            )

        task = asyncio.create_task(deliver_frame_26())
        step = LiveStep(source, "background")
        result = await s.live_act(["click 150 95"], step=step)
        assert entered.is_set()
        await task

        assert step.sent is True
        assert step.error == ""
        assert result and result[0].endswith("(ok)")
        assert len(ws.commands) == 1
        cmd = ws.commands[0]
        assert cmd["line"] == "click 150 95"
        assert cmd["seq"] == 25 and cmd["frame_seq"] == 25
        assert cmd["private_click_seq"] == 26
        assert "target" not in cmd
        _validate_wire_command(cmd)

    asyncio.run(run())


def test_new_frame_arriving_during_gate_waits_for_its_unchanged_table(monkeypatch):
    """Frame 26 + meta arrive after brain.raw() read table 25, while table 26 arrives a few ms later."""

    async def run():
        s, ws = await _make_session(monkeypatch)
        base = _frame_jpeg(badge=(10, 10, 10))
        next_img = _frame_jpeg(badge=(210, 40, 40))
        source = await _push_frame(s, 25, base, t=109.534, elements=[], table="t1")
        entered = _watch_table_wait(monkeypatch, s, 26)

        orig_label = s.label
        delivered = []

        async def push_during_working(value, *, nack_id=None):
            await orig_label(value, nack_id=nack_id)
            if value == "Working" and not delivered:
                delivered.append(True)
                await _push_frame(s, 26, next_img, t=109.902, send_elements=False)

                async def deliver_table():
                    await entered.wait()
                    s.clock.t = 109.907
                    await s.receive(
                        json.dumps(
                            {
                                "type": "ax.elements",
                                "data": {"table": "t1", "frame_seq": 26, "frame": [640, 360], "unchanged": True},
                            }
                        )
                    )

                delivered.append(asyncio.create_task(deliver_table()))

        monkeypatch.setattr(s, "label", push_during_working)
        step = LiveStep(source, "background")
        result = await s.live_act(["click 150 95"], step=step)
        assert entered.is_set()
        if len(delivered) > 1:
            await delivered[1]

        assert step.sent is True
        assert result and result[0].endswith("(ok)")
        assert len(ws.commands) == 1
        cmd = ws.commands[0]
        assert cmd["seq"] == 25 and cmd["frame_seq"] == 25 and cmd["private_click_seq"] == 26
        assert "target" not in cmd
        _validate_wire_command(cmd)

    asyncio.run(run())


def test_gate_a_still_rejects_non_pixels_mismatch_pending_meta(monkeypatch):
    """Gate A must keep rejecting non-pixels mismatches such as a newer frame without meta."""

    async def run():
        s, ws = await _make_session(monkeypatch)
        base = _frame_jpeg(badge=(10, 10, 10))
        next_img = _frame_jpeg(badge=(180, 50, 20))
        source = await _push_frame(s, 25, base, t=109.534, elements=[], table="t1")
        await _push_frame(s, 26, next_img, t=109.902, send_meta=False, send_elements=False)

        step = LiveStep(source, "background")
        result = await s.live_act(["click 150 95"], step=step)

        assert result == ["denied: stale_view"]
        assert step.sent is False
        assert ws.commands == []

    asyncio.run(run())


def test_rollover_wait_rejects_when_newer_incomplete_frame_arrives_after_target_table(monkeypatch):
    """If another frame arrives right after the waited table and is still incomplete, reject without looping."""

    async def run():
        s, ws = await _make_session(monkeypatch)
        base = _frame_jpeg(badge=(10, 10, 10))
        f26 = _frame_jpeg(badge=(160, 40, 20))
        f27 = _frame_jpeg(badge=(220, 40, 20))
        source = await _push_frame(s, 25, base, t=109.534, elements=[], table="t1")
        s.clock.t = 109.880
        entered = _watch_table_wait(monkeypatch, s, 26)

        async def deliver_26_and_incomplete_27():
            await entered.wait()
            await _push_frame(s, 26, f26, t=109.902, table="t1", unchanged=True)
            await _push_frame(s, 27, f27, t=109.910, send_elements=False)

        task = asyncio.create_task(deliver_26_and_incomplete_27())
        step = LiveStep(source, "background")
        await s.live_act(["click 150 95"], step=step)
        assert entered.is_set()
        await task

        assert step.sent is False
        assert ws.commands == []

    asyncio.run(run())


@pytest.mark.parametrize("latest_table", [True, False])
def test_changed_target_refuses_before_waiting_for_another_table(monkeypatch, latest_table):
    async def run():
        s, ws = await _make_session(monkeypatch)
        source = await _push_frame(s, 25, _frame_jpeg(), t=100.0, elements=[])
        covered = _frame_jpeg(patch=((138, 83, 162, 107), (15, 15, 15)))
        # The new frame arrives after the safety gate has read the source table.
        finalize = WireGate.finalize

        async def during_check(self, cmd, verdict):
            result = await finalize(self, cmd, verdict)
            await _push_frame(s, 26, covered, t=100.360, unchanged=True, send_elements=latest_table)
            s.clock.t = 100.706
            return result

        monkeypatch.setattr(WireGate, "finalize", during_check)
        entered = _watch_table_wait(monkeypatch, s, 27 if latest_table else 26)
        step = LiveStep(source, "background")
        await s.live_act(["click 150 95"], step=step)
        assert s.ring.newest().seq == 26 and not entered.is_set()
        assert not step.sent and not ws.commands

    asyncio.run(run())


@pytest.mark.parametrize("resume", [False, True])
def test_hold_cancels_table_wait_even_if_already_resumed(monkeypatch, resume):
    async def run():
        s, ws = await _make_session(monkeypatch)
        source = await _push_frame(s, 25, _frame_jpeg(), t=100.0, elements=[])
        s.clock.t = 100.346
        wait = s.elements.wait_for
        aborted = False

        async def hold(seq, *args, **kwargs):
            nonlocal aborted
            if seq != 26:
                return await wait(seq, *args, **kwargs)
            s.note_frames_held("password")
            if resume:
                s.note_frames_held(None)
            try:
                return await wait(seq, *args, **kwargs)
            except asyncio.CancelledError:
                aborted = True
                raise

        monkeypatch.setattr(s.elements, "wait_for", hold)
        step = LiveStep(source, "background")
        await s.live_act(["click 150 95"], step=step)
        assert aborted
        assert not step.sent and not ws.commands

    asyncio.run(run())


def test_cross_frame_at_rollover_risk_waits_for_next_frame_proof(monkeypatch):
    """Already cross-frame (25->26) but frame 26 is at rollover risk: wait for 27 and send 25->27."""

    async def run():
        s, ws = await _make_session(monkeypatch)
        base = _frame_jpeg(badge=(10, 10, 10))
        source = await _push_frame(s, 25, base, t=100.0, elements=[], table="t1")
        await _push_frame(s, 26, _frame_jpeg(badge=(90, 20, 20)), t=100.360, table="t1", unchanged=True)
        s.clock.t = 100.706
        entered = _watch_table_wait(monkeypatch, s, 27)

        async def deliver_frame_27():
            await entered.wait()
            await _push_frame(s, 27, _frame_jpeg(badge=(200, 20, 20)), t=100.728, table="t1", unchanged=True)

        task = asyncio.create_task(deliver_frame_27())
        step = LiveStep(source, "background")
        result = await s.live_act(["click 150 95"], step=step)
        assert entered.is_set()
        await task

        assert step.sent is True
        assert result and result[0].endswith("(ok)")
        assert len(ws.commands) == 1
        cmd = ws.commands[0]
        assert cmd["seq"] == 25 and cmd["frame_seq"] == 25 and cmd["private_click_seq"] == 27
        assert "target" not in cmd
        _validate_wire_command(cmd)

    asyncio.run(run())


@pytest.mark.parametrize(
    "failure_case",
    [
        "occluded_next_frame",
        "changed_table_next_frame",
        "missing_table_next_frame",
        "truncated_table_next_frame",
        "cancelled_during_wait",
        "frames_held_during_wait",
        "timeout_no_next_frame",
        "expired_source_no_wait",
    ],
)
def test_rollover_wait_never_downgrades_on_occlusion_table_change_missing_table_cancel_or_timeout(
    monkeypatch, failure_case
):
    async def run():
        monkeypatch.setattr(windows_click, "PRIVATE_CLICK_WAIT_S", 0.05)
        s, ws = await _make_session(monkeypatch)
        base = _frame_jpeg(badge=(10, 10, 10))
        occluded = _frame_jpeg(badge=(10, 10, 10), patch=((145, 90, 155, 100), (0, 0, 0)))
        source = await _push_frame(s, 25, base, t=109.534, elements=[], table="t1")
        s.clock.t = 112.100 if failure_case == "expired_source_no_wait" else 109.880
        entered = _watch_table_wait(monkeypatch, s, 26)

        task = None
        if failure_case not in ("timeout_no_next_frame", "expired_source_no_wait"):

            async def trigger_event():
                await entered.wait()
                if failure_case == "occluded_next_frame":
                    await _push_frame(s, 26, occluded, t=109.902, table="t1", unchanged=True)
                elif failure_case == "changed_table_next_frame":
                    els = [{"n": 1, "role": "AXButton", "title": "Send", "x": 90, "y": 75, "w": 140, "h": 40}]
                    await _push_frame(s, 26, base, t=109.902, elements=els, table="t2")
                elif failure_case == "missing_table_next_frame":
                    await _push_frame(s, 26, base, t=109.902, send_elements=False)
                elif failure_case == "truncated_table_next_frame":
                    await _push_frame(s, 26, base, t=109.902, elements=[], table="t2", truncated=True)
                elif failure_case == "cancelled_during_wait":
                    s.live._cancel_event.set()
                elif failure_case == "frames_held_during_wait":
                    s.note_frames_held("password")

            task = asyncio.create_task(trigger_event())

        step = LiveStep(source, "background")
        await s.live_act(["click 150 95"], step=step)
        assert entered.is_set() is (failure_case != "expired_source_no_wait")
        if task is not None:
            await task

        assert step.sent is False
        assert ws.commands == []

    asyncio.run(run())


@pytest.mark.parametrize(
    "case",
    [
        "fresh_same_frame",
        "double_click_at_rollover_age",
        "right_click_at_rollover_age",
        "key_press_at_rollover_age",
        "confirmed_send_at_rollover_age",
        "legacy_client_at_rollover_age",
    ],
)
def test_fresh_same_frame_and_non_eligible_commands_never_wait_for_rollover(monkeypatch, case):
    async def run():
        caps = ["ax.elements"] if case == "legacy_client_at_rollover_age" else None
        s, ws = await _make_session(monkeypatch, capabilities=caps)
        monkeypatch.setattr(windows_ui, "ask_ui", AsyncMock(return_value=True))
        els = (
            [{"n": 1, "role": "AXButton", "title": "Send", "x": 90, "y": 75, "w": 140, "h": 40}]
            if case == "confirmed_send_at_rollover_age"
            else []
        )
        source = await _push_frame(s, 25, _frame_jpeg(badge=(10, 10, 10)), t=100.0, elements=els, table="t1")
        s.clock.t = 100.150 if case == "fresh_same_frame" else 100.346

        waited_seqs: list[int] = []
        orig_wait_for = s.elements.wait_for

        async def spy_elements_wait_for(seq, *args, **kwargs):
            waited_seqs.append(seq)
            return await orig_wait_for(seq, *args, **kwargs)

        monkeypatch.setattr(s.elements, "wait_for", spy_elements_wait_for)
        line = {
            "fresh_same_frame": "click 150 95",
            "double_click_at_rollover_age": "double 150 95",
            "right_click_at_rollover_age": "click 150 95 right",
            "key_press_at_rollover_age": "press tab",
            "confirmed_send_at_rollover_age": "click 150 95",
            "legacy_client_at_rollover_age": "click 150 95",
        }[case]
        step = LiveStep(source, "background")
        result = await s.live_act([line], step=step)

        assert all(seq <= 25 for seq in waited_seqs)
        assert step.sent is True
        assert result and result[0].endswith("(ok)")
        assert len(ws.commands) == 1
        assert "private_click_seq" not in ws.commands[0]
        assert ws.commands[0]["seq"] == 25 and ws.commands[0]["frame_seq"] == 25

    asyncio.run(run())


def test_missing_middle_table_rejects_without_waiting_on_element_store(monkeypatch):
    async def run():
        s, ws = await _make_session(monkeypatch)
        b1, b2, b3 = _frame_jpeg(badge=(10, 10, 10)), _frame_jpeg(badge=(90, 90, 90)), _frame_jpeg(badge=(200, 10, 10))
        source = await _push_frame(s, 25, b1, t=100.0, elements=[], table="t1")
        await _push_frame(s, 26, b2, t=100.2, send_elements=False)
        await _push_frame(s, 27, b3, t=100.4, send_elements=False)

        wait_calls = 0
        orig_wait = s.elements.wait_for

        async def spy_wait(*args, **kwargs):
            nonlocal wait_calls
            wait_calls += 1
            return await orig_wait(*args, **kwargs)

        monkeypatch.setattr(s.elements, "wait_for", spy_wait)
        step = LiveStep(source, "background")
        await s.live_act(["click 150 95"], step=step)

        assert wait_calls == 0
        assert step.sent is False
        assert ws.commands == []

    asyncio.run(run())
