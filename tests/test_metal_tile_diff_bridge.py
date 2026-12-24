"""End-to-end verification that client-computed 32x32 Metal tile grids bypass PIL JPEG decoding."""

from __future__ import annotations

import asyncio
import base64
import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PIL import Image

from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER, Session
from freefall.skydive.context import FailureRecord
from freefall.skydive.dsl import ActionCommand
from freefall.skydive.progress import TaskProgress
from freefall.skydive.vision import (
    TILE_GRID_LUMA_BYTES,
    TILE_GRID_RGB_BYTES,
    TileDiffDetector,
    decode_tile_grid_rgb,
    frame_tile_grid_luma,
    rgb_grid_to_luma,
)
from freefall.types import Frame
from test_qwen_direct_session import _StubAdapter, _jpeg


def _solid_tile_b64(
    rgb: tuple[int, int, int], *, patch_tiles: int = 0, patch_rgb: tuple[int, int, int] = (0, 0, 0)
) -> str:
    buf = bytearray(bytes(rgb) * 1024)
    for i in range(min(patch_tiles, 1024)):
        o = i * 3
        buf[o : o + 3] = bytes(patch_rgb)
    return base64.b64encode(bytes(buf)).decode("ascii")


def _meta_event(seq: int, **extra) -> str:
    return json.dumps(
        {
            "type": "media.frame.meta",
            "id": f"m_{seq}",
            "session": "s_1",
            "ts": float(seq),
            "data": {"seq": seq, "width": 640, "height": 400, "display": 1, "scale": 2.0, **extra},
        }
    )


def test_decode_tile_grid_rgb_validates_strictly_at_boundary():
    valid = _solid_tile_b64((100, 150, 200))
    raw = decode_tile_grid_rgb(valid)
    assert raw is not None and len(raw) == TILE_GRID_RGB_BYTES
    luma = rgb_grid_to_luma(raw)
    assert len(luma) == TILE_GRID_LUMA_BYTES
    # BT.601 matches Swift Metal formula: (100*299 + 150*587 + 200*114 + 500) // 1000 = 141
    assert luma[0] == 141

    # Invalid inputs are rejected cleanly without raising.
    for bad in ("", "not-base64!!!", base64.b64encode(b"short").decode("ascii"), "A" * 4097, None, 123):
        assert decode_tile_grid_rgb(bad) is None


def test_session_validates_tile_meta_and_rejects_malformed_payloads():
    class _SinkWS:
        async def send(self, _msg):
            return None

    async def run():
        s = Session(Config(provider="fake:demo", decider="fake", stt="none"), _SinkWS())
        jpg = _jpeg(640, 400, (100, 150, 200))
        s.media(HEADER.pack(1, 1.0, 1) + jpg)
        valid_b64 = _solid_tile_b64((100, 150, 200))
        await s.receive(_meta_event(1, tile_grid=valid_b64, tile_diff_ratio=0.25, tile_rgb_diff_ratio=0.5))
        f1 = s.ring.newest()
        assert f1 is not None
        assert len(f1.meta["tile_grid_rgb"]) == TILE_GRID_RGB_BYTES
        assert len(f1.meta["tile_grid_luma"]) == TILE_GRID_LUMA_BYTES
        assert f1.meta["tile_diff_ratio"] == pytest.approx(0.25)
        assert f1.meta["tile_rgb_diff_ratio"] == pytest.approx(0.5)

        # Malformed tile_grid and out-of-range ratios are ignored without breaking the frame.
        s.media(HEADER.pack(1, 2.0, 2) + jpg)
        await s.receive(_meta_event(2, tile_grid="AAAA", tile_diff_ratio=1.5, tile_rgb_diff_ratio=-0.2))
        f2 = s.ring.newest()
        assert f2 is not None and f2.meta["meta_received"] is True
        assert "tile_grid_rgb" not in f2.meta
        assert "tile_diff_ratio" not in f2.meta
        assert "tile_rgb_diff_ratio" not in f2.meta

    asyncio.run(run())


def test_qwen_direct_vision_tile_grid_runs_with_zero_pil_jpeg_decodes():
    """With vision.tile_grid negotiated, auto_screen_wake, wait settle, RGB change ratio,
    and TaskProgress anti-loop checks execute end-to-end without ever invoking PIL.Image.open."""

    class _SinkWS:
        async def send(self, _msg):
            return None

    async def run():
        s = Session(Config(provider="fake:demo", decider="fake", stt="none"), _SinkWS())
        s.capabilities.add("vision.tile_grid")
        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), auto_screen_wake=True)
        jpg_a = _jpeg(640, 400, (100, 100, 100))
        jpg_b = _jpeg(640, 400, (120, 120, 120))
        grid_base = _solid_tile_b64((100, 100, 100))
        grid_popup = _solid_tile_b64((100, 100, 100), patch_tiles=200, patch_rgb=(245, 245, 245))
        grid_minor = _solid_tile_b64((100, 100, 100), patch_tiles=40, patch_rgb=(245, 245, 245))
        grid_isoluma = _solid_tile_b64((100, 100, 100), patch_tiles=200, patch_rgb=(240, 30, 30))

        def _forbid_pil(*_args, **_kwargs):
            raise AssertionError("PIL.Image.open must not run when client provides 32x32 Metal tile_grid")

        try:
            forbid_vision_pil = SimpleNamespace(open=_forbid_pil, Resampling=Image.Resampling)
            with patch("freefall.skydive.vision.Image", new=forbid_vision_pil):
                # 1. Baseline frame establishes silent baseline (0 wakes, 0 PIL decodes).
                s.media(HEADER.pack(1, 1.0, 1) + jpg_a)
                await s.receive(_meta_event(1, tile_grid=grid_base, tile_diff_ratio=1.0, tile_rgb_diff_ratio=1.0))
                f1 = s.ring.newest()
                assert f1 is not None and agent._queue.empty()

                # 2. Large popup (>= 12% tiles) wakes immediately with 0 PIL decodes.
                s.media(HEADER.pack(1, 2.0, 2) + jpg_b)
                await s.receive(
                    _meta_event(2, tile_grid=grid_popup, tile_diff_ratio=200 / 1024, tile_rgb_diff_ratio=200 / 1024)
                )
                f2 = s.ring.newest()
                assert f2 is not None
                ev_kind, (reason, ratio) = agent._queue.get_nowait()
                assert ev_kind == "screen_wake" and reason == "popup_changed" and ratio == pytest.approx(200 / 1024)

                # 3. Consecutive frame RGB ratio uses O(1) client Metal metric directly;
                # arbitrary non-consecutive pairs (including equal-luma red) compare 32x32 RGB grids with 0 PIL decodes.
                det = agent.diff_detector
                assert det.frame_change_ratio(f1, f2) == pytest.approx(200 / 1024)
                s.media(HEADER.pack(1, 3.0, 3) + jpg_b)
                await s.receive(_meta_event(3, tile_grid=grid_minor, tile_diff_ratio=0.2, tile_rgb_diff_ratio=0.2))
                f3 = s.ring.newest()
                assert f3 is not None
                assert det.frame_change_ratio(f1, f3) == pytest.approx(40 / 1024)
                s.media(HEADER.pack(1, 4.0, 4) + jpg_b)
                await s.receive(
                    _meta_event(4, tile_grid=grid_isoluma, tile_diff_ratio=0.0, tile_rgb_diff_ratio=200 / 1024)
                )
                f4 = s.ring.newest()
                assert f4 is not None
                assert det.frame_change_ratio(f1, f4) == pytest.approx(200 / 1024)

                # 4. wait_for_change settles on client-supplied tile_grid with 0 PIL decodes.
                agent.diff_detector.settle_ms = 0
                wait_task = asyncio.create_task(agent.diff_detector.wait_for_change(f1, 5000))
                await asyncio.sleep(0)
                s.media(HEADER.pack(1, 5.0, 5) + jpg_b)
                await s.receive(_meta_event(5, tile_grid=grid_popup, tile_diff_ratio=0.2, tile_rgb_diff_ratio=0.2))
                s.media(HEADER.pack(1, 6.0, 6) + jpg_b)
                await s.receive(_meta_event(6, tile_grid=grid_popup, tile_diff_ratio=0.0, tile_rgb_diff_ratio=0.0))
                settled = await asyncio.wait_for(wait_task, timeout=1.0)
                assert settled == "screen_settled"

                # 5. TaskProgress 16px anti-loop, hydrate_failures & wait hint consume frame_luma with 0 PIL decodes.
                progress = TaskProgress()
                click = ActionCommand("click", {"x": 500, "y": 500}, raw="click 500 500")
                luma1 = frame_tile_grid_luma(f1)
                luma2 = frame_tile_grid_luma(f2)
                assert luma1 is not None and luma2 is not None
                progress.observe(ActionCommand("wait", {"ms": 300}, raw="wait 300"), f1.jpeg, frame_luma=luma1)
                assert progress.next_hint(f2.jpeg, frame_luma=luma2) == ""
                assert progress.waits == 0

                progress.observe_click(
                    click,
                    frame_jpeg=f1.jpeg,
                    frame_w=640,
                    frame_h=400,
                    receipt="effect_unknown",
                    failed=True,
                    frame_luma=luma1,
                )
                progress.observe_click(
                    click,
                    frame_jpeg=f1.jpeg,
                    frame_w=640,
                    frame_h=400,
                    receipt="effect_unknown",
                    failed=True,
                    frame_luma=luma1,
                )
                assert (
                    progress.should_block_click(click, frame_jpeg=f1.jpeg, frame_w=640, frame_h=400, frame_luma=luma1)
                    is not None
                )
                # Genuine screen progression (200/1024 = 19.5% >= 8%) clears dead zone with 0 PIL decodes.
                assert (
                    progress.should_block_click(click, frame_jpeg=f2.jpeg, frame_w=640, frame_h=400, frame_luma=luma2)
                    is None
                )

                hydrated = TaskProgress()
                anchor_hash = agent._remember_click_anchor(f1.jpeg, luma1)
                rec = FailureRecord(
                    step_id=1,
                    verb="click",
                    raw="click 500 500",
                    reason="effect_unknown",
                    x_norm=500,
                    y_norm=500,
                    x_px=320,
                    y_px=200,
                    frame_w=640,
                    frame_h=400,
                    frame_hash=anchor_hash,
                    hits=2,
                    ts=1.0,
                )
                hydrated.hydrate_failures(
                    [rec],
                    frame_w=640,
                    frame_h=400,
                    frame_jpeg=f1.jpeg,
                    anchor_jpegs=agent._click_anchors,
                    frame_luma=luma1,
                    anchor_lumas=agent._click_anchor_lumas,
                )
                assert len(hydrated.click_zones) == 1
                assert hydrated.click_zones[0].anchor_luma == luma1
        finally:
            await agent.close()

    asyncio.run(run())


def test_legacy_client_without_tile_grid_falls_back_to_pil():
    """Frames without client tile_grid keep exact PIL fallback semantics."""
    f1 = Frame(_jpeg(320, 200, (240, 240, 240)), 320, 200, 1.0, seq=1)
    im2 = Image.new("RGB", (320, 200), (240, 240, 240))
    for y in range(60, 140):
        for x in range(80, 240):
            im2.putpixel((x, y), (20, 40, 220))
    buf = BytesIO()
    im2.save(buf, format="JPEG", quality=80)
    f2 = Frame(buf.getvalue(), 320, 200, 2.0, seq=2)

    det = TileDiffDetector(settle_ms=150.0)
    c1, _, s1 = det.feed(f1, 1.0)
    c2, r2, s2 = det.feed(f2, 1.1)
    assert c1 and not s1
    assert c2 and r2 >= 0.15 and not s2
    assert det.frame_change_ratio(f1, f2) >= 0.15
