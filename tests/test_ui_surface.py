"""Offline tests for StarDive's declarative micro-surface (A2UI v1 subset)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from freefall.config import Config
from freefall.decide import get_decider
from freefall.live.agent import LiveAgent
from freefall.live.base import LiveEvent
from freefall.live.fake import FakeLiveBackend
from freefall.live.resolve import Resolver
from freefall.live.seed_agent import SeedRealtimeAgent
from freefall.server.session import Session
from freefall.skydive.dsl import parse_dsl_line
from freefall.ui_surface import (
    CAP_UI_PINNED,
    CAP_UI_SURFACE,
    SurfaceValidationError,
    build_countdown_surface,
    normalize_ui_tool_args,
    validate_surface_payload,
)

SPEC_PATH = Path(__file__).resolve().parents[1] / "protocol" / "freefall-protocol.v1.json"
VALIDATOR = Draft202012Validator(json.loads(SPEC_PATH.read_text(encoding="utf-8")))


class FakeWS:
    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []

    async def send(self, msg: Any) -> None:
        if isinstance(msg, str):
            self.frames.append(json.loads(msg))


def _assert_valid_envelope(frame: dict[str, Any]) -> None:
    errs = [f"{'/'.join(map(str, e.absolute_path))}: {e.message}" for e in VALIDATOR.iter_errors(frame)]
    assert not errs, (frame, errs)


# ------------------------------------------------------------------ validation
def test_validate_countdown_surface_and_preset_normalization():
    kind, normalized = normalize_ui_tool_args({"preset": "countdown", "duration_s": 10, "label": "泡茶"})
    assert kind == "surface"
    validated = validate_surface_payload(
        normalized,
        capabilities={CAP_UI_SURFACE, CAP_UI_PINNED},
        default_epoch=2,
    )
    assert validated.placement == "corner_pill"
    assert validated.lifecycle == "pinned"
    assert validated.epoch == 2
    assert "10 秒" in validated.fallback_text
    assert any(c["type"] == "Countdown" and c["duration_ms"] == 10_000 for c in validated.wire["components"])


@pytest.mark.parametrize("value", ["false", "true", 0, 1, None])
def test_checklist_preset_never_turns_a_non_boolean_into_a_completed_item(value):
    with pytest.raises(SurfaceValidationError, match="checked"):
        normalize_ui_tool_args({"preset": "checklist", "items": [{"text": "回邮件", "checked": value}]})


def test_checklist_preset_keeps_item_order_and_requires_explicit_boolean_state():
    _, card = normalize_ui_tool_args(
        {
            "preset": "checklist",
            "items": ["发周报", {"text": "回邮件", "checked": False}, {"text": "归档", "checked": True}],
        }
    )
    rows = next(c["items"] for c in card["components"] if c["type"] == "Checklist")
    assert [row["id"] for row in rows] == ["todo_1", "todo_2", "todo_3"]
    assert [row["checked"] for row in rows] == [False, False, True]


@pytest.mark.parametrize("preset,limit", [("checklist", 12), ("choices", 8)])
def test_list_presets_never_silently_drop_the_last_item(preset, limit):
    items = [f"Item {i}" for i in range(limit)]
    _, card = normalize_ui_tool_args({"preset": preset, "items": items})
    assert len(next(c["items"] for c in card["components"] if "items" in c)) == limit
    with pytest.raises(SurfaceValidationError):
        normalize_ui_tool_args({"preset": preset, "items": [*items, "Important"]})


@pytest.mark.parametrize(
    "fields",
    [
        {"preset": "countdown", "duration_s": 30, "sound_on_end": "false"},
        {"preset": "stopwatch", "autostart": "false"},
        {"preset": "checklist", "items": ["Item"], "pinned": "false"},
        {"preset": "keyvalue", "items": [{"label": "L", "value": "V"}], "pinned": "true"},
    ],
)
def test_presets_reject_non_boolean_settings(fields):
    with pytest.raises(SurfaceValidationError, match="boolean"):
        normalize_ui_tool_args(fields)


def test_ephemeral_corner_surface_is_visible_without_becoming_persistent():
    card = build_countdown_surface(5000, sound_on_end=False)
    card["lifecycle"] = "ephemeral"
    result = validate_surface_payload(card, capabilities={CAP_UI_SURFACE, CAP_UI_PINNED})
    assert (result.placement, result.lifecycle) == ("island", "ephemeral")
    assert (result.wire["placement"], result.wire["lifecycle"]) == ("island", "ephemeral")


def test_downgrades_pinned_to_ephemeral_island_when_client_lacks_pinned_cap():
    payload = build_countdown_surface(10_000, label="倒计时", surface_id="cd_1")
    validated = validate_surface_payload(payload, capabilities={CAP_UI_SURFACE})
    assert validated.placement == "island"
    assert validated.lifecycle == "ephemeral"


@pytest.mark.parametrize(
    "bad_components",
    [
        # Unknown component type (no HTML/script injection)
        [{"id": "root", "type": "Html", "html": "<script>alert(1)</script>"}],
        # Cycle in component graph
        [
            {"id": "root", "type": "Row", "children": ["child"]},
            {"id": "child", "type": "Column", "children": ["root"]},
        ],
        # Duplicate id
        [
            {"id": "root", "type": "Text", "text": "a"},
            {"id": "root", "type": "Text", "text": "b"},
        ],
        # Too many components (> 32)
        [{"id": "root", "type": "Column", "children": [f"t{i}" for i in range(33)]}]
        + [{"id": f"t{i}", "type": "Text", "text": "x"} for i in range(33)],
        # Unknown field on whitelisted component
        [{"id": "root", "type": "Text", "text": "hi", "onclick": "evil()"}],
        # Countdown out of range (< 1000ms)
        [{"id": "root", "type": "Countdown", "duration_ms": 500}],
        # Button missing both local_op and action
        [{"id": "root", "type": "Button", "label": "Go"}],
        # Button local_op pointing at non-Countdown
        [
            {"id": "root", "type": "Row", "children": ["txt", "btn"]},
            {"id": "txt", "type": "Text", "text": "hi"},
            {"id": "btn", "type": "Button", "label": "暂停", "local_op": {"target": "txt", "op": "toggle_pause"}},
        ],
    ],
)
def test_invalid_components_are_rejected(bad_components):
    payload = {
        "surface_id": "bad_1",
        "op": "upsert",
        "placement": "island",
        "lifecycle": "ephemeral",
        "fallback_text": "fallback",
        "components": bad_components,
    }
    with pytest.raises(SurfaceValidationError):
        validate_surface_payload(payload, capabilities={CAP_UI_SURFACE, CAP_UI_PINNED})


def test_skydive_dsl_parses_ui_verb():
    cmd = parse_dsl_line('ui {"preset":"countdown","duration_s":10,"label":"泡茶"}')
    assert cmd is not None
    assert cmd.verb == "ui"
    assert cmd.args == {"preset": "countdown", "duration_s": 10, "label": "泡茶"}

    assert parse_dsl_line("ui not-json") is None
    assert parse_dsl_line("ui [1, 2, 3]") is None


# ------------------------------------------------------------------ session lifecycle
def test_session_emits_valid_ui_surface_and_falls_back_for_legacy_clients():
    async def run():
        # Legacy client without ui.surface.v1 falls back to say
        ws_old = FakeWS()
        s_old = Session(Config(provider="fake:demo", decider="fake", stt="fake:ok"), ws_old)
        await s_old.create({"mode": "drive", "modes": ["drive"], "capabilities": ["live"]})
        res_old = await s_old.dispatch_ui_tool({"preset": "countdown", "duration_s": 10, "label": "倒计时"})
        assert res_old["ok"] is True
        assert res_old["fallback"] == "say"
        assert any(f["type"] == "say" and "10 秒" in f["data"]["text"] for f in ws_old.frames)
        assert not any(f["type"] == "ui.surface" for f in ws_old.frames)
        await s_old.close()

        # Modern client with ui.surface.v1 + ui.pinned.v1 receives schema-valid ui.surface
        ws_new = FakeWS()
        s_new = Session(Config(provider="fake:demo", decider="fake", stt="fake:ok"), ws_new)
        await s_new.create({"mode": "drive", "modes": ["drive"], "capabilities": [CAP_UI_SURFACE, CAP_UI_PINNED]})
        res_new = await s_new.dispatch_ui_tool(
            {"preset": "countdown", "duration_s": 10, "label": "倒计时", "surface_id": "cd_10"}
        )
        assert res_new == {"ok": True, "surface_id": "cd_10", "placement": "corner_pill", "lifecycle": "pinned"}
        surface_frames = [f for f in ws_new.frames if f["type"] == "ui.surface"]
        assert len(surface_frames) == 1
        _assert_valid_envelope(surface_frames[0])

        # Patch data on existing surface
        patch_res = await s_new.emit_surface(
            {
                "surface_id": "cd_10",
                "op": "patch_data",
                "placement": "corner_pill",
                "lifecycle": "pinned",
                "fallback_text": "已更新",
                "data": {"note": "还剩几秒"},
            }
        )
        assert patch_res["ok"] is True
        _assert_valid_envelope(ws_new.frames[-1])

        # Close surface
        await s_new.close_surface("cd_10", include_pinned=True, reason="user_request")
        assert ws_new.frames[-1]["type"] == "ui.surface.close"
        _assert_valid_envelope(ws_new.frames[-1])
        assert "cd_10" not in s_new.active_surfaces
        await s_new.close()

    asyncio.run(run())


@pytest.mark.parametrize("state", ["idle", "live", "queued", "planner"])
def test_countdown_finish_never_supersedes_work_in_progress(state):
    from unittest.mock import AsyncMock, Mock

    from freefall.live.qwen_direct import QwenDirectLiveAgent

    async def run():
        s = Session(Config(provider="fake:demo", decider="fake", stt="fake:ok"), FakeWS())
        await s.create({"mode": "drive", "modes": ["drive"], "capabilities": [CAP_UI_SURFACE, CAP_UI_PINNED]})
        pending = asyncio.get_running_loop().create_future()
        live = Mock(spec=QwenDirectLiveAgent)
        live._active_turn = pending if state == "live" else None
        live._has_queued_task.return_value = state == "queued"
        live.submit_text.return_value = True
        s.live = live if state != "planner" else None
        s.job = pending if state == "planner" else None
        s.start = AsyncMock()
        try:
            await s.emit_surface(build_countdown_surface(5000, surface_id="tea", on_finish={"name": "tea_ready"}))
            event = {"surface_id": "tea", "action": "tea_ready", "epoch": s.active_surfaces["tea"].epoch}
            await s.handle_ui_action(event)
            pending.set_result(None)
            live._has_queued_task.return_value = False
            await s.handle_ui_action(event)
            assert live.submit_text.call_count == int(state == "idle")
            s.start.assert_not_awaited()
        finally:
            s.live = s.job = None
            await s.close()

    asyncio.run(run())


def test_pinned_surface_limit_evicts_oldest_fifo():
    async def run():
        ws = FakeWS()
        s = Session(Config(provider="fake:demo", decider="fake", stt="fake:ok"), ws)
        await s.create({"mode": "drive", "modes": ["drive"], "capabilities": [CAP_UI_SURFACE, CAP_UI_PINNED]})
        for i in range(4):
            await s.dispatch_ui_tool({"preset": "countdown", "duration_s": 10 + i, "surface_id": f"cd_{i}"})
        assert set(s.active_surfaces.keys()) == {"cd_1", "cd_2", "cd_3"}
        closes = [f for f in ws.frames if f["type"] == "ui.surface.close"]
        assert len(closes) == 1
        assert closes[0]["data"]["surface_id"] == "cd_0"
        assert closes[0]["data"]["reason"] == "limit"
        _assert_valid_envelope(closes[0])
        await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("close_first", [False, True])
def test_replacing_a_timer_rejects_late_events_from_its_previous_instance(close_first):
    from unittest.mock import AsyncMock

    async def run():
        ws = FakeWS()
        s = Session(Config(provider="fake:demo", decider="fake", stt="fake:ok"), ws)
        await s.create({"mode": "drive", "modes": ["drive"], "capabilities": [CAP_UI_SURFACE, CAP_UI_PINNED]})
        s.start = AsyncMock()
        try:
            timer = build_countdown_surface(5000, surface_id="tea", on_finish={"name": "tea_ready"})
            await s.emit_surface(timer)
            old = ws.frames[-1]["data"]["epoch"]
            if close_first:
                await s.close_surface("tea")
            await s.emit_surface(timer)
            current = ws.frames[-1]["data"]["epoch"]
            assert current > old
            action = {"surface_id": "tea", "action": "tea_ready"}
            await s.handle_ui_action(dict(action, epoch=old))
            s.start.assert_not_awaited()
            await s.handle_ui_action(dict(action, epoch=current))
            await s.handle_ui_action(dict(action, epoch=current))
            s.start.assert_awaited_once()
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("overlap", ["insert", "escape", "clear"])
def test_pinned_eviction_rechecks_the_registry_after_a_delayed_close(overlap):
    async def run():
        ws = FakeWS()
        s = Session(Config(provider="fake:demo", decider="fake", stt="fake:ok"), ws)
        await s.create({"mode": "drive", "modes": ["drive"], "capabilities": [CAP_UI_SURFACE, CAP_UI_PINNED]})
        sent, resume = asyncio.Event(), asyncio.Event()
        emit = s.emit

        async def delayed(kind, **data):
            await emit(kind, **data)
            if kind == "ui.surface.close" and data["surface_id"] == "a":
                sent.set()
                await resume.wait()

        s.emit = delayed
        try:
            for name in ("a", "b", "c"):
                await s.emit_surface(build_countdown_surface(5000, surface_id=name))
            pending = asyncio.create_task(s.emit_surface(build_countdown_surface(5000, surface_id="d")))
            async with asyncio.timeout(2):
                await sent.wait()
                if overlap == "insert":
                    await s.emit_surface(build_countdown_surface(5000, surface_id="e"))
                elif overlap == "escape":
                    await s.invalidate_surfaces_on_interrupt()
                else:
                    await s.close_surface("*", include_pinned=True)
                resume.set()
                result = await pending
            if overlap == "insert":
                assert result["ok"] and list(s.active_surfaces) == ["c", "e", "d"]
            else:
                assert not result["ok"] and "d" not in s.active_surfaces
                assert not any(f["type"] == "ui.surface" and f["data"]["surface_id"] == "d" for f in ws.frames)
        finally:
            resume.set()
            await s.close()

    asyncio.run(run())


def test_promoting_existing_card_to_pinned_uses_its_new_fifo_position():
    async def run():
        s = Session(Config(provider="fake:demo", decider="fake", stt="fake:ok"), FakeWS())
        await s.create({"mode": "drive", "modes": ["drive"], "capabilities": [CAP_UI_SURFACE, CAP_UI_PINNED]})
        try:
            card = {"preset": "checklist", "items": ["确认会议时间"], "surface_id": "notes"}
            await s.dispatch_ui_tool(dict(card, pinned=False))
            for name in ("a", "b", "c"):
                await s.emit_surface(build_countdown_surface(5000, surface_id=name))
            await s.dispatch_ui_tool(dict(card, pinned=True))
            await s.emit_surface(build_countdown_surface(5000, surface_id="d"))
            assert list(s.active_surfaces) == ["c", "notes", "d"]
        finally:
            await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("initial_pinned", [False, True])
def test_surface_move_closes_old_window_and_patches_follow_current_location(initial_pinned):
    async def run():
        ws = FakeWS()
        s = Session(Config(provider="fake:demo", decider="fake", stt="fake:ok"), ws)
        await s.create({"mode": "drive", "modes": ["drive"], "capabilities": [CAP_UI_SURFACE, CAP_UI_PINNED]})
        card = {
            "surface_id": "route",
            "fallback_text": "Card",
            "components": [{"id": "root", "type": "Text", "text": {"@path": "/label"}}],
            "data": {"label": "Original"},
        }
        patch = {"surface_id": "route", "op": "patch_data", "fallback_text": "Changed", "data": {"label": "Changed"}}
        try:
            issued = []
            for pinned in (initial_pinned, not initial_pinned):
                placement = "corner_pill" if pinned else "island"
                lifecycle = "pinned" if pinned else "ephemeral"
                await s.emit_surface(dict(card, placement=placement, lifecycle=lifecycle))
                issued.append(ws.frames[-1]["data"]["epoch"])
                result = await s.dispatch_ui_tool(patch)
                assert result["ok"] and (result["placement"], result["lifecycle"]) == (placement, lifecycle)
                wire = ws.frames[-1]["data"]
                assert (wire["placement"], wire["lifecycle"], wire["epoch"]) == (placement, lifecycle, issued[-1])
            assert issued[0] < issued[1]
            events = [f for f in ws.frames if f["type"].startswith("ui.surface")]
            assert [f["type"] for f in events] == ["ui.surface"] * 2 + ["ui.surface.close"] + ["ui.surface"] * 2
            assert events[2]["data"]["surface_id"] == "route"
            count = len(ws.frames)
            for field in ("placement", "lifecycle", "epoch"):
                conflicting = dict(patch, **{field: events[0]["data"][field]})
                assert not (await s.dispatch_ui_tool(conflicting))["ok"]
            assert len(ws.frames) == count
        finally:
            await s.close()

    asyncio.run(run())


def test_escape_keeps_pinned_surface_but_invalidates_on_finish_and_clears_ephemeral():
    async def run():
        ws = FakeWS()
        s = Session(Config(provider="fake:demo", decider="fake", stt="fake:ok"), ws)
        started_prompts: list[str] = []

        async def fake_start(text: str, **kwargs):
            started_prompts.append(text)
            return {"task_id": 1}

        s.start = fake_start  # type: ignore[method-assign]
        await s.create({"mode": "drive", "modes": ["drive"], "capabilities": [CAP_UI_SURFACE, CAP_UI_PINNED]})

        # Register 1 pinned countdown with on_finish + 1 ephemeral card with action button.
        await s.emit_surface(
            build_countdown_surface(
                10_000,
                label="提醒",
                surface_id="cd_hook",
                on_finish={"name": "timer_done"},
            )
        )
        await s.emit_surface(
            {
                "surface_id": "card_1",
                "op": "upsert",
                "placement": "island",
                "lifecycle": "ephemeral",
                "fallback_text": "确认继续",
                "components": [
                    {"id": "root", "type": "Row", "children": ["btn"]},
                    {"id": "btn", "type": "Button", "label": "继续", "action": {"name": "confirm_go"}},
                ],
            }
        )
        assert set(s.active_surfaces.keys()) == {"cd_hook", "card_1"}

        # Double-Esc nack arrives.
        nack = {
            "type": "computer.input.nack",
            "id": "evt_esc",
            "session": s.id,
            "ts": 1.0,
            "data": {"scope": "escape", "cmd_ids": [], "released": []},
        }
        await s.receive(json.dumps(nack))

        # Ephemeral cleared, pinned kept on screen, on_finish invalidated.
        assert "card_1" not in s.active_surfaces
        assert "cd_hook" in s.active_surfaces
        assert s.active_surfaces["cd_hook"].finish_invalidated is True
        closes = [f for f in ws.frames if f["type"] == "ui.surface.close"]
        assert any(c["data"]["surface_id"] == "*" and c["data"].get("include_pinned") is False for c in closes)

        # Late timer_done callback from invalidated pinned surface MUST be dropped.
        late_finish = {
            "type": "ui.action",
            "id": "evt_act1",
            "session": s.id,
            "ts": 2.0,
            "data": {"surface_id": "cd_hook", "action": "timer_done", "epoch": 0},
        }
        await s.receive(json.dumps(late_finish))
        assert started_prompts == []

        # Fresh ephemeral card's valid action IS routed as structured user input.
        await s.emit_surface(
            {
                "surface_id": "card_2",
                "op": "upsert",
                "placement": "island",
                "lifecycle": "ephemeral",
                "fallback_text": "继续",
                "components": [
                    {"id": "root", "type": "Row", "children": ["btn"]},
                    {"id": "btn", "type": "Button", "label": "继续", "action": {"name": "confirm_go"}},
                ],
            }
        )
        valid_action = {
            "type": "ui.action",
            "id": "evt_act2",
            "session": s.id,
            "ts": 3.0,
            "data": {"surface_id": "card_2", "action": "confirm_go", "context": {"choice": "微信"}},
        }
        await s.receive(json.dumps(valid_action))
        assert len(started_prompts) == 1
        assert "card_2:confirm_go" in started_prompts[0]
        assert "微信" in started_prompts[0]
        assert "card_2" not in s.active_surfaces
        await s.close()

    asyncio.run(run())


# ------------------------------------------------------------------ live agent tool exposure
def test_live_and_seed_agents_only_expose_ui_tool_when_negotiated():
    async def run():
        # LiveAgent without capability -> no ui tool
        ws1 = FakeWS()
        s1 = Session(Config(provider="fake:demo", decider="fake", stt="fake:ok"), ws1)
        await s1.create({"mode": "drive", "modes": ["drive"], "capabilities": ["live"]})
        backend1 = FakeLiveBackend(script=[])
        agent1 = LiveAgent(s1, backend1, Resolver(None, None, lambda: None), get_decider("fake"))
        await agent1.start()
        assert "ui" not in set(backend1.tools)
        await agent1.close()
        await s1.close()

        # LiveAgent with ui.surface.v1 -> ui tool exposed and dispatches ui.surface
        ws2 = FakeWS()
        s2 = Session(Config(provider="fake:demo", decider="fake", stt="fake:ok"), ws2)
        await s2.create({"mode": "drive", "modes": ["drive"], "capabilities": ["live", CAP_UI_SURFACE, CAP_UI_PINNED]})
        backend2 = FakeLiveBackend(script=[])
        agent2 = LiveAgent(s2, backend2, Resolver(None, None, lambda: None), get_decider("fake"))
        await agent2.start()
        assert "ui" in set(backend2.tools)
        backend2.q.put_nowait(
            LiveEvent(
                kind="tool_call",
                call_id="c1",
                name="ui",
                args={"preset": "countdown", "duration_s": 10, "label": "开会"},
            )
        )
        for _ in range(40):
            if any(f["type"] == "ui.surface" for f in ws2.frames):
                break
            await asyncio.sleep(0.02)
        surfaces = [f for f in ws2.frames if f["type"] == "ui.surface"]
        assert len(surfaces) == 1
        _assert_valid_envelope(surfaces[0])
        await agent2.close()
        await s2.close()

        # SeedRealtimeAgent exposes ui tool and withholds tool_ui while action results are unconfirmed (ADR 0001)
        ws3 = FakeWS()
        s3 = Session(Config(provider="fake:demo", decider="fake", stt="fake:ok"), ws3)
        await s3.create({"mode": "drive", "modes": ["drive"], "capabilities": ["live", CAP_UI_SURFACE]})
        seed_backend = FakeLiveBackend(script=[])
        seed = SeedRealtimeAgent(s3, seed_backend, Resolver(None, None, lambda: None), get_decider("fake"))
        await seed.start()
        assert "ui" in set(seed_backend.tools)
        seed._feedback.pending.add("act_1")
        blocked = await seed.tool_ui(preset="countdown", duration_s=10)
        assert blocked == {"ok": False, "error": "action_result_unconfirmed"}
        assert seed._feedback.suppressed is True
        await seed.close()
        await s3.close()

    asyncio.run(run())


# ------------------------------------------------------------------ Phase 2 presets & components
def test_phase2_presets_validate_and_choice_list_action_routes():
    for preset_args, expected_type in (
        ({"preset": "stopwatch", "label": "演讲计时"}, "Stopwatch"),
        (
            {
                "preset": "checklist",
                "title": "今日待办",
                "items": ["发周报", {"id": "b", "text": "回邮件", "checked": True}],
            },
            "Checklist",
        ),
        (
            {
                "preset": "keyvalue",
                "title": "提取结果",
                "items": [{"label": "邮箱", "value": "ming@example.com", "copyable": True, "insertable": True}],
            },
            "KeyValue",
        ),
        (
            {
                "preset": "choices",
                "title": "选择联系人",
                "action": "pick_contact",
                "items": [
                    {"id": "c1", "title": "张明", "subtitle": "产品组", "badge": "微信"},
                    {"id": "c2", "title": "张铭", "subtitle": "研发组", "badge": "飞书"},
                ],
            },
            "ChoiceList",
        ),
    ):
        kind, payload = normalize_ui_tool_args(preset_args)
        assert kind == "surface"
        validated = validate_surface_payload(payload, capabilities={CAP_UI_SURFACE, CAP_UI_PINNED})
        assert any(c["type"] == expected_type for c in validated.wire["components"])

    async def run():
        ws = FakeWS()
        s = Session(Config(provider="fake:demo", decider="fake", stt="fake:ok"), ws)
        prompts: list[str] = []

        async def fake_start(text: str, **kwargs):
            prompts.append(text)
            return {"task_id": 1}

        s.start = fake_start  # type: ignore[method-assign]
        await s.create({"mode": "drive", "modes": ["drive"], "capabilities": [CAP_UI_SURFACE, CAP_UI_PINNED]})
        res = await s.dispatch_ui_tool(
            {
                "preset": "choices",
                "surface_id": "pick_1",
                "title": "找哪位？",
                "action": "pick_contact",
                "items": [{"id": "c1", "title": "张明", "subtitle": "产品组", "badge": "微信"}],
            }
        )
        assert res["ok"] is True
        _assert_valid_envelope(ws.frames[-1])

        await s.receive(
            json.dumps(
                {
                    "type": "ui.action",
                    "id": "evt_pick",
                    "session": s.id,
                    "ts": 1.0,
                    "data": {
                        "surface_id": "pick_1",
                        "action": "pick_contact",
                        "context": {"id": "c1", "index": 1, "title": "张明"},
                    },
                }
            )
        )
        assert len(prompts) == 1
        assert "pick_1:pick_contact" in prompts[0]
        assert "张明" in prompts[0]
        assert "pick_1" not in s.active_surfaces
        await s.close()

    asyncio.run(run())
