"""Post-dispatch observation and pre-click ROI regressions for fast-brain actions."""

import asyncio
import time

import pytest
from PIL import Image, ImageDraw

import brain_host
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.skydive.dsl import parse_dsl_line
from freefall.skydive.roi_guard import check_frame_roi_mutation
from freefall.types import Frame
from test_lane_c_roi_guard import _make_frame
from test_skydive_gate_convergence import _FakeMacWS, _ScriptedAdapter, _jpeg, _make_mac_session, _push_frame


@pytest.mark.parametrize(
    "scenario, receipt, earliest, latest",
    [
        ("quiet", "dispatched_no_visual_change", 0.28, 0.60),
        ("late_paint", "dispatched_check_new_frame", 0.24, 0.42),
        ("paced_paint", "dispatched_check_new_frame", 0.35, 0.60),
        ("digit", "dispatched_check_new_frame", 0.25, 0.50),
        ("unproven", "effect_unknown", 0.95, 1.25),
        ("no_meta_change", "dispatched_check_new_frame", 0.19, 0.42),
        ("no_meta_change_coarse_clock", "dispatched_check_new_frame", 0.19, 0.30),
        ("stale_meta_change", "effect_unknown", 0.95, 1.25),
        ("flash", "effect_unknown", 0.95, 1.25),
        ("flash_then_paint", "dispatched_check_new_frame", 0.44, 0.70),
    ],
)
def test_post_action_observation(monkeypatch, scenario, receipt, earliest, latest):
    brain_host.as_brain_host(monkeypatch, "macos")
    base = _jpeg(640, 400, (240, 240, 240))
    repaint = _jpeg(640, 400, (60, 60, 60))
    digit = _jpeg(640, 400, (240, 240, 240), (220, 90, 238, 108, (10, 10, 10)))

    async def run():
        loop = asyncio.get_running_loop()

        def on_command(ws, session, cmd):
            at = session.clock.now()
            session.resolve(cmd["cmd_id"], {"ok": True, "at": at, "observed": {"via": "hid-events"}})

            def deliver():
                if scenario == "no_meta_change_coarse_clock":
                    # Align delivery with a Windows 3.12 tick so the 50 ms grace wakes on tick 3 (46.875 ms).
                    tick = 0.015625
                    origin, start = loop.time(), time.perf_counter()
                    monkeypatch.setattr(loop, "_clock_resolution", tick)
                    monkeypatch.setattr(loop, "time", lambda: origin + (time.perf_counter() - start) // tick * tick)
                if scenario == "unproven":
                    _push_frame(session, 2, 640, 400, base, ts=at)
                    _push_frame(session, 3, 640, 400, base, ts=at + 0.15).meta.pop("captured")
                    frame = _push_frame(session, 4, 640, 400, base, ts=at + 0.15)
                    frame.meta.pop("meta_received")
                elif scenario in ("no_meta_change", "no_meta_change_coarse_clock", "stale_meta_change"):
                    frame = _push_frame(session, 2, 640, 400, repaint, ts=at + 0.15)
                    frame.meta.pop("captured")
                    frame.meta.pop("meta_received")
                    if scenario == "stale_meta_change":
                        loop.call_later(0.02, stale_meta, frame)
                elif scenario == "digit":
                    _push_frame(session, 2, 640, 400, digit, ts=at + 0.15)
                else:
                    _push_frame(session, 2, 640, 400, base, ts=at + 0.15)
                    if scenario == "paced_paint":
                        # The first unchanged capture consumed the 4 FPS send slot.
                        loop.call_later(0.25, lambda: _push_frame(session, 3, 640, 400, repaint, ts=at + 0.40))
                    if scenario in ("late_paint", "flash", "flash_then_paint"):
                        loop.call_later(0.10, paint)

            def stale_meta(frame):
                frame.meta.update(meta_received=True, captured=at)
                session.ring.notify()

            def paint():
                _push_frame(session, 3, 640, 400, repaint, ts=at + 0.25)
                if scenario in ("flash", "flash_then_paint"):
                    _push_frame(session, 4, 640, 400, base, ts=at + 0.26)
                if scenario == "flash_then_paint":
                    loop.call_later(0.20, lambda: _push_frame(session, 5, 640, 400, repaint, ts=at + 0.45))

            loop.call_later(0.15, deliver)

        holder = []
        ws = _FakeMacWS(holder, on_command=on_command)
        session = _make_mac_session(ws)
        holder.append(session)
        agent = session.live = QwenDirectLiveAgent(session, adapter=_ScriptedAdapter([]), heartbeat_s=1.0)
        try:
            raw = _push_frame(session, 1, 640, 400, base)
            cmd = parse_dsl_line("click 500 500" if scenario == "digit" else "key right")
            start = time.monotonic()
            result = await agent._dispatch_dsl(cmd, raw, start)
            elapsed = time.monotonic() - start
            assert result == (receipt, "failed" if receipt == "effect_unknown" else "observe")
            assert earliest <= elapsed < latest
            assert len(ws.commands) == 1
        finally:
            await agent.close()

    asyncio.run(run())


def test_open_waits_for_new_window_after_quiet_frame(monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")
    notes = _jpeg(640, 400, (240, 240, 240))
    safari = _jpeg(640, 400, (40, 100, 200))

    async def run():
        loop = asyncio.get_running_loop()

        def on_command(ws, session, cmd):
            at = session.clock.now()
            observed = {"via": "workspace", "open": "app", "opened_app": "Safari", "opened_bundle": "com.apple.Safari"}
            session.resolve(cmd["cmd_id"], {"ok": True, "at": at, "observed": observed})
            loop.call_later(0.15, lambda: _push_frame(session, 2, 640, 400, notes, ts=at + 0.15))
            loop.call_later(
                0.45, lambda: session.state.update(frontmost_app="Safari", frontmost_bundle="com.apple.Safari")
            )
            loop.call_later(0.50, lambda: _push_frame(session, 3, 640, 400, safari, ts=at + 0.50))

        holder = []
        ws = _FakeMacWS(holder, on_command=on_command)
        session = _make_mac_session(ws)
        session.state.update(frontmost_app="Notes", frontmost_bundle="com.apple.Notes")
        holder.append(session)
        agent = session.live = QwenDirectLiveAgent(session, adapter=_ScriptedAdapter([]), heartbeat_s=1.0)
        evidence = []
        monkeypatch.setattr(agent, "_trace", lambda kind, **data: evidence.append(data.get("evidence_seq")))
        try:
            raw = _push_frame(session, 1, 640, 400, notes)
            result = await agent._dispatch_dsl(parse_dsl_line("open Safari"), raw, time.monotonic())
            assert result == ("dispatched_check_new_frame", "observe")
            assert evidence[-1] == 3
            assert len(ws.commands) == 1
        finally:
            await agent.close()

    asyncio.run(run())


def _grid_frame(size, grid, seq):
    return Frame(
        jpeg=b"",
        width=size[0],
        height=size[1],
        t=float(seq),
        seq=seq,
        meta={"display": 1, "scale": 2, "meta_received": True, "tile_grid_rgb": bytes(grid)},
    )


def test_grid_threshold_distinguishes_default_from_fastbrain():
    grid = bytearray([120] * (32 * 32 * 3))
    before = _grid_frame((1280, 831), grid, 1)
    offset = (16 * 32 + 16) * 3
    grid[offset : offset + 3] = bytes([143] * 3)
    after = _grid_frame((1280, 831), grid, 2)
    assert check_frame_roi_mutation(before, after, 500, 500).mutated
    assert not check_frame_roi_mutation(before, after, 500, 500, mean_diff_threshold=28.0).mutated


@pytest.mark.parametrize("opposing", [False, True])
@pytest.mark.parametrize(
    "source, cruise, region",
    [
        ((2048, 1330), (1280, 831), None),
        ((2048, 1330), (1088, 704), None),
        ((2048, 1122), (1152, 640), [0, 0, 1040, 570]),
        ((2048, 1122), (1152, 640), None),
    ],
)
def test_scaled_surface_jitter_does_not_accumulate_across_the_neighborhood(opposing, source, cruise, region):
    grid = bytearray([120] * (32 * 32 * 3))
    before = _grid_frame(source, grid, 1)
    for row in range(15, 18):
        for col in range(15, 18):
            offset = (row * 32 + col) * 3
            jitter = 4 + (row + col) % 4
            if (row + col) % 2:
                jitter = -jitter
            blue = 120 - jitter if opposing else 120 + jitter
            grid[offset : offset + 3] = bytes([120 + jitter, 120, blue])
    after = _grid_frame(cruise, grid, 2)
    if region:
        for frame in (before, after):
            frame.meta.update(region=region, windows=1)
    for a, b in [(before, after), (after, before)]:
        result = check_frame_roi_mutation(a, b, 500, 500, mean_diff_threshold=28.0)
        assert result.used_tile_grid and not result.mutated
    original = after.meta
    for change in (
        dict(display=2),
        dict(region=[1, 0, 1040, 570]),
        dict(scale=1),
        dict(windows=2),
        dict(hold_generation=1),
    ):
        after.meta = original | change
        assert check_frame_roi_mutation(before, after, 500, 500, mean_diff_threshold=28.0).mutated, change


@pytest.mark.parametrize(
    "mutation, source, scaled",
    [
        ("blue_to_red", (2048, 1330), (1280, 831)),
        ("gray_to_red", (2048, 1330), (1280, 831)),
        ("white_to_red", (2048, 1330), (1280, 831)),
        ("blue_to_black", (2048, 1330), (1280, 831)),
        ("popup", (2048, 1330), (1280, 831)),
        ("glyph", (2048, 1330), (1280, 831)),
        ("glyph", (2048, 1330), (1088, 704)),
        ("glyph", (2048, 1122), (1152, 640)),
        ("glyph", (2880, 1800), (1280, 800)),
        ("glyph", (3840, 2160), (1280, 720)),
    ],
)
def test_scaled_surface_still_blocks_target_replacement_at_four_tile_corner(mutation, source, scaled):
    background = (245, 246, 248)
    before = Image.new("RGB", source, background)
    after = before.copy()
    x, y = before.width // 2, before.height // 2
    if mutation == "popup":
        ImageDraw.Draw(after).rectangle((x - 180, y - 90, x + 180, y + 90), fill=(32, 36, 44))
    else:
        blue, red = (30, 120, 240), (230, 50, 50)
        old, new = {
            "blue_to_red": (blue, red),
            "gray_to_red": ((220, 222, 226), red),
            "white_to_red": (background, red),
            "blue_to_black": (blue, (30, 30, 30)),
            "glyph": (blue, red),
        }[mutation]
        for image, color in [(before, old), (after, new)]:
            draw = ImageDraw.Draw(image)
            draw.rectangle((x - 10, y - 10, x + 9, y + 9), fill=color)
            if mutation == "glyph":
                draw.rectangle((x - 6, y - 6, x + 5, y + 5), fill=background)
    inspect = _make_frame(before)
    cruise = _make_frame(after.resize(scaled, Image.Resampling.LANCZOS), seq=2)
    for a, b in [(inspect, cruise), (cruise, inspect)]:
        result = check_frame_roi_mutation(a, b, 500, 500, mean_diff_threshold=28.0)
        assert result.used_tile_grid and result.mutated, result
