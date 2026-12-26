"""Offline regression tests for unified 256 KiB realtime image cap, smooth codec ladder,
server-aligned inspect budget, focused local ROI crop + single-point coordinate remap,
and per-step observability.
"""

from __future__ import annotations

import asyncio
import base64
import json
import math
import random
from io import BytesIO
from typing import AsyncIterator
from unittest.mock import AsyncMock

import pytest
from PIL import Image, ImageDraw

from freefall.agent_trace import format_agent_trace, sanitize_agent_trace_line
from freefall.config import Config
from freefall.live.qwen import QwenOmniBackend
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.live.qwen_duplex import QwenDuplex
from freefall.server.session import HEADER, Session
from freefall.skydive.adapters import qwen_realtime
from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter
from freefall.skydive.context import ContextManager
from freefall.skydive.dsl import ActionCommand, StreamActionEvent, parse_dsl_line
from freefall.skydive.vision import (
    CRUISE_TOKEN_BUDGET,
    INSPECT_TOKEN_BUDGET,
    REALTIME_MAX_IMAGE_BYTES,
    ROI_CROP_TOKEN_BUDGET,
    ScaledFrame,
    compute_roi_crop_box,
    ensure_realtime_image_cap,
    logical_to_norm,
    map_crop_norm_to_global_norm,
    norm_to_logical,
    remap_dsl_command_from_crop,
    scale_frame,
)
from freefall.types import Frame


def _noisy_rgb(width: int, height: int, *, seed: int = 7, scale: int = 1) -> Image.Image:
    rng = random.Random(seed)
    sw, sh = max(1, width // scale), max(1, height // scale)
    raw = bytes(rng.getrandbits(8) for _ in range(sw * sh * 3))
    im = Image.frombytes("RGB", (sw, sh), raw)
    return im.resize((width, height), Image.Resampling.BILINEAR) if scale > 1 else im


def _jpeg_bytes(im: Image.Image, *, quality: int = 90, subsampling: int = 0) -> bytes:
    buf = BytesIO()
    im.save(buf, format="JPEG", quality=quality, subsampling=subsampling)
    return buf.getvalue()


class _NoopAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"
    name = "stub:noop"

    async def stream_turn(
        self, *, context, frame, user_text, audio_pcm=None, audio_wav=None, cancel_event=None
    ) -> AsyncIterator[str]:
        self.last_telemetry = TurnTelemetry(
            model=self.model, arch=self.arch, audio_mode="text_only", ttft_ms=1.0, raw_text="done ok\n"
        )
        yield "done ok\n"


def test_scale_frame_hard_cap_and_pillow_optimize_fallback_on_extreme_noise():
    """Extreme random-noise 2K frame must stay strictly <= cap and < 256 KiB WS frame."""
    im = _noisy_rgb(1920, 1080, seed=11)
    scaled = scale_frame(
        im,
        frame_ts=1.0,
        seq=1,
        tier="inspect",
        budget_tokens=INSPECT_TOKEN_BUDGET,
        max_bytes=REALTIME_MAX_IMAGE_BYTES,
    )
    assert len(scaled.jpeg) <= REALTIME_MAX_IMAGE_BYTES
    assert scaled.wire_json_bytes < 262_144
    assert scaled.downgraded is True
    assert scaled.jpeg_quality > 0
    assert scaled.subsampling in (0, 2)


def test_scale_frame_smooth_ladder_avoids_cliff_collapse_to_cruise():
    """High-entropy desktop must step down smoothly to intermediate tiles instead of collapsing to 768t."""
    bg = _noisy_rgb(2560, 1440, seed=777, scale=2)
    dr = ImageDraw.Draw(bg)
    dr.rectangle([200, 120, 2100, 1300], fill=(22, 26, 34))
    for y in range(140, 1280, 22):
        dr.text((220, y), f"ROW-{y:04d} CHK-739W 418,625.37 status=READY", fill=(230, 235, 245))
    raw_q90 = _jpeg_bytes(bg, quality=90, subsampling=0)
    assert len(raw_q90) > REALTIME_MAX_IMAGE_BYTES

    scaled = scale_frame(
        raw_q90,
        frame_ts=1.0,
        seq=1,
        tier="inspect",
        budget_tokens=INSPECT_TOKEN_BUDGET,
        max_bytes=REALTIME_MAX_IMAGE_BYTES,
    )
    assert len(scaled.jpeg) <= REALTIME_MAX_IMAGE_BYTES
    assert scaled.wire_json_bytes < 262_144
    assert scaled.tiles > CRUISE_TOKEN_BUDGET
    assert scaled.downgraded is True
    assert scaled.requested_tier == "inspect"


def test_dsl_inspect_supports_bare_and_optional_focus_coordinates():
    bare = parse_dsl_line("inspect")
    assert bare is not None and bare.verb == "inspect" and bare.args == {}

    focused = parse_dsl_line("inspect 670 631")
    assert focused is not None and focused.verb == "inspect" and focused.args == {"x": 670, "y": 631}

    comma = parse_dsl_line("inspect 670, 631")
    assert comma is not None and comma.verb == "inspect" and comma.args == {"x": 670, "y": 631}

    assert parse_dsl_line("inspect the red button") is None
    assert parse_dsl_line("inspect 100 200 300 400") is None
    assert parse_dsl_line("inspect 1500 500") is None


def test_roi_crop_coordinate_invariance_and_all_verb_remaps():
    """Verify crop box clamping, single-transform accuracy across 5 geometries, and all DSL verbs."""
    geometries = [
        (3024, 1964, 1512.0, 982.0, 0.0, 0.0),
        (2560, 1440, 2560.0, 1440.0, 0.0, 0.0),
        (3840, 2160, 1920.0, 1080.0, -1920.0, 0.0),
        (3440, 1440, 3440.0, 1440.0, 0.0, 0.0),
        (1040, 720, 520.0, 360.0, 120.0, 88.0),
    ]
    focuses = [(0, 0), (15, 20), (500, 500), (985, 990), (1000, 1000), (990, 15), (12, 980)]
    for sw, sh, lw, lh, ox, oy in geometries:
        for fp in focuses:
            box = compute_roi_crop_box(sw, sh, fp, crop_frac=0.45)
            x1, y1, x2, y2 = box
            assert 0 <= x1 < x2 <= sw and 0 <= y1 < y2 <= sh
            for cx_n, cy_n in ((500, 500), (100, 100), (900, 900)):
                gx_n, gy_n = map_crop_norm_to_global_norm(cx_n, cy_n, box, sw, sh)
                exact_lx = ox + ((x1 + (cx_n / 1000.0) * (x2 - x1)) / sw) * lw
                exact_ly = oy + ((y1 + (cy_n / 1000.0) * (y2 - y1)) / sh) * lh
                via_lx, via_ly = norm_to_logical(gx_n, gy_n, lw, lh, ox, oy)
                assert math.hypot(via_lx - exact_lx, via_ly - exact_ly) <= max(lw, lh) / 1000.0
                rt_x, rt_y = logical_to_norm(exact_lx, exact_ly, lw, lh, ox, oy)
                assert abs(rt_x - gx_n) <= 1 and abs(rt_y - gy_n) <= 1

    # Concrete ERP case: 2560x1440, focus=(670, 631), local click (503, 496) -> global (671, 629)
    erp_box = compute_roi_crop_box(2560, 1440, (670, 631), crop_frac=0.45)
    assert erp_box == (1139, 585, 2291, 1233)
    remapped_click = remap_dsl_command_from_crop(
        ActionCommand("click", {"x": 503, "y": 496}, raw="click 503 496"), erp_box, 2560, 1440
    )
    assert remapped_click.args == {"x": 671, "y": 629}
    assert remapped_click.raw == "click 671 629"

    # All other coordinate-bearing verbs + non-coordinate pass-through
    remapped_drag = remap_dsl_command_from_crop(
        ActionCommand("drag", {"x1": 0, "y1": 0, "x2": 1000, "y2": 1000}, raw="drag 0 0 1000 1000"),
        erp_box,
        2560,
        1440,
    )
    assert remapped_drag.args == {"x1": 445, "y1": 406, "x2": 895, "y2": 856}

    remapped_box = remap_dsl_command_from_crop(
        ActionCommand("draw_box", {"x": 500, "y": 500, "w": 200, "h": 100, "label": "按键"}, raw="draw_box"),
        erp_box,
        2560,
        1440,
    )
    assert remapped_box.args["w"] == 90 and remapped_box.args["h"] == 45 and remapped_box.args["label"] == "按键"

    remapped_circle = remap_dsl_command_from_crop(
        ActionCommand("draw_circle", {"x": 500, "y": 500, "r": 100, "label": "这"}, raw="draw_circle"),
        erp_box,
        2560,
        1440,
    )
    assert remapped_circle.args["r"] == 45

    # Non-proportional edge-clamped crop: circle radius scales by min(crop_w, crop_h) / min(sw, sh).
    clamped_box = compute_roi_crop_box(1000, 400, (500, 500), crop_frac=0.45)  # 450x200 (min_h clamped to 200)
    clamped_circle = remap_dsl_command_from_crop(
        ActionCommand("draw_circle", {"x": 500, "y": 500, "r": 100, "label": "圆"}, raw="draw_circle"),
        clamped_box,
        1000,
        400,
    )
    assert clamped_circle.args["r"] == 50

    remapped_ink = remap_dsl_command_from_crop(
        ActionCommand("draw_ink", {"points": [(0, 0), (1000, 1000)]}, raw="draw_ink 0 0 1000 1000"),
        erp_box,
        2560,
        1440,
    )
    assert remapped_ink.args["points"] == [(445, 406), (895, 856)]

    remapped_inspect = remap_dsl_command_from_crop(
        ActionCommand("inspect", {"x": 503, "y": 496}, raw="inspect 503 496"), erp_box, 2560, 1440
    )
    assert remapped_inspect.args == {"x": 671, "y": 629} and remapped_inspect.raw == "inspect 671 629"

    bare_inspect = ActionCommand("inspect", {}, raw="inspect")
    assert remap_dsl_command_from_crop(bare_inspect, erp_box, 2560, 1440) is bare_inspect
    typed = ActionCommand("type", {"text": "hello"}, raw="type hello")
    assert remap_dsl_command_from_crop(typed, erp_box, 2560, 1440) is typed


def test_qwen_realtime_adapter_wire_gate_caps_oversize_current_and_recalled_frames(monkeypatch):
    """Transport boundary inside QwenRealtimeAdapter must cap any oversize JPEG before WS send."""
    from test_ws_reconnect_memory import _Peer, _Turn

    peer = _Peer([_Turn(reply="done ok")])
    monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(return_value=peer))

    oversize_jpg = _jpeg_bytes(_noisy_rgb(1600, 960, seed=42, scale=2), quality=95, subsampling=0)
    assert len(oversize_jpg) > REALTIME_MAX_IMAGE_BYTES

    big_cur = ScaledFrame(
        jpeg=oversize_jpg,
        width=1600,
        height=960,
        src_width=1600,
        src_height=960,
        frame_ts=2.0,
        seq=2,
        tiles=1500,
        tier="inspect",
    )
    big_recalled = ScaledFrame(
        jpeg=oversize_jpg,
        width=1600,
        height=960,
        src_width=1600,
        src_height=960,
        frame_ts=1.0,
        seq=1,
        tiles=1500,
        tier="inspect",
    )

    async def run():
        adapter = QwenRealtimeAdapter("offline", max_hot_ws_turns=4)
        ctx = ContextManager("sys")
        try:
            ctx.start_turn(user_text="check", frame=big_cur, recalled_frame=big_recalled)
            async for _ in adapter.stream_turn(
                context=ctx, frame=big_cur, user_text="check", recalled_frame=big_recalled
            ):
                pass
            img_events = [ev for ev in peer.sent if ev.get("type") == "input_image_buffer.append"]
            assert len(img_events) == 2
            for ev in img_events:
                wire_len = len(json.dumps(ev))
                assert wire_len < 262_144
                assert len(base64.b64decode(ev["image"])) <= REALTIME_MAX_IMAGE_BYTES
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


def test_ensure_realtime_image_cap_preserves_small_frames_zero_copy():
    small = scale_frame(Image.new("RGB", (640, 400), (20, 40, 60)), frame_ts=1.0, seq=1)
    assert ensure_realtime_image_cap(small) is small


def test_ensure_realtime_image_cap_handles_zero_tiles_without_squashing_to_32px():
    oversize_jpg = _jpeg_bytes(_noisy_rgb(1600, 960, seed=43, scale=2), quality=95, subsampling=0)
    assert len(oversize_jpg) > REALTIME_MAX_IMAGE_BYTES
    zero_tiles = ScaledFrame(
        jpeg=oversize_jpg,
        width=1600,
        height=960,
        src_width=1600,
        src_height=960,
        frame_ts=1.0,
        seq=1,
        tiles=0,
        tier="inspect",
    )
    capped = ensure_realtime_image_cap(zero_tiles)
    assert len(capped.jpeg) <= REALTIME_MAX_IMAGE_BYTES
    assert capped.wire_json_bytes < 262_144
    assert capped.width >= 640 and capped.tiles >= 300


class _RecordingRealtimeAdapter(QwenRealtimeAdapter):
    def __init__(self, monkeypatch, replies, *, reconnect=False):
        from test_skydive_ws_window import _Peer, _Turn

        turns = [_Turn(reply=reply) for reply in replies]
        peers = [_Peer(turns[:1]), _Peer(turns[1:])] if reconnect else [_Peer(turns)]
        monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=peers))
        super().__init__("offline", max_hot_ws_turns=4)
        self.frames: list[ScaledFrame] = []
        self.texts: list[str] = []

    async def stream_turn(self, **kwargs):
        self.frames.append(kwargs["frame"])
        self.texts.append(kwargs["user_text"])
        async for delta in super().stream_turn(**kwargs):
            yield delta


def test_qwen_direct_direct_mode_enforces_cap_and_focused_roi_remaps_to_fullscreen_click(capsys, monkeypatch):
    """End-to-end offline verification:
    1) Direct mode (hosted=False) enforces <= REALTIME_MAX_IMAGE_BYTES and 1280t inspect ceiling.
    2) `inspect 670 631` crops 45% around (670, 631) at <= 640t, injects local crop hint, hides global cursor.
    3) Model `click 503 496` on the crop is remapped at single entry point to global (671, 629) before `_dispatch_dsl`,
       so downstream `LiveStep`/client receive full-screen pixel coords and action history records `click 671 629`.
    4) Next step clears `crop_box` cleanly back to full-screen.
    """

    class _FakeWS:
        def __init__(self, holder: list[Session | None]) -> None:
            self.messages: list[dict] = []
            self.executed_lines: list[str] = []
            self._holder = holder

        async def send(self, raw) -> None:
            msg = json.loads(raw) if isinstance(raw, str) else {"binary": len(raw)}
            self.messages.append(msg)
            s = self._holder[0]
            assert s is not None
            if msg.get("type") == "frame.request":
                edge = msg["data"]["max_edge"]
                w, h = edge, int(edge * 1440 / 2560)
                seq = s.ring.seq + 1
                img = _jpeg_bytes(_noisy_rgb(w, h, seed=99, scale=2), quality=90, subsampling=0)
                ts = s.clock.now() + 0.01
                loop = asyncio.get_running_loop()
                loop.call_soon(s.media, HEADER.pack(1, ts, seq) + img)
                meta = json.dumps(
                    {
                        "type": "media.frame.meta",
                        "id": f"m_{seq}",
                        "session": s.id,
                        "ts": ts,
                        "data": {"seq": seq, "width": w, "height": h, "display": 1, "scale": 2},
                    }
                )
                loop.call_soon(lambda: asyncio.create_task(s.receive(meta)))
            elif msg.get("type") == "computer.commands":
                loop = asyncio.get_running_loop()
                for item in msg["data"]["cmds"]:
                    self.executed_lines.append(item["line"])
                    res = json.dumps(
                        {
                            "type": "computer.command.results",
                            "data": {"results": [{"cmd_id": item["cmd_id"], "ok": True, "via": "cg"}]},
                        }
                    )
                    await s.receive(res)
                # Push a visibly changed post-click frame strictly after command acknowledgement.
                seq = s.ring.seq + 1
                changed = _jpeg_bytes(Image.new("RGB", (2048, 1152), (10, 220, 30)), quality=80, subsampling=2)

                async def _push_changed(next_seq: int = seq, payload: bytes = changed) -> None:
                    await asyncio.sleep(0.01)
                    ts2 = s.clock.now()
                    s.media(HEADER.pack(1, ts2, next_seq) + payload)
                    meta = json.dumps(
                        {
                            "type": "media.frame.meta",
                            "id": f"m_{next_seq}",
                            "session": s.id,
                            "ts": ts2,
                            "data": {
                                "seq": next_seq,
                                "width": 2048,
                                "height": 1152,
                                "display": 1,
                                "scale": 2,
                                "changed": [[0, 0, 2048, 1152]],
                            },
                        }
                    )
                    await s.receive(meta)

                loop.create_task(_push_changed())

    async def run():
        holder: list[Session | None] = [None]
        ws = _FakeWS(holder)
        cfg = Config(stt="none", live_silence_ms=650)
        s = Session(cfg, ws)
        holder[0] = s
        s.mode = "drive"
        s.modes.add("drive")
        s.capabilities.add("frame.inspect")
        adapter = _RecordingRealtimeAdapter(monkeypatch, ["inspect 670 631\n", "click 503 496\n", "done 已点击驳回\n"])
        agent = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=adapter,
            max_steps=4,
            enable_roi_guard=False,
        )
        assert agent._hosted is False
        s.live = agent
        await agent.start()
        init_jpg = _jpeg_bytes(_noisy_rgb(1280, 720, seed=3, scale=2), quality=90, subsampling=0)
        s.media(HEADER.pack(1, 0.1, 1) + init_jpg)
        await s.receive(
            json.dumps(
                {
                    "type": "media.frame.meta",
                    "id": "m_1",
                    "session": s.id,
                    "ts": 0.1,
                    "data": {"seq": 1, "width": 1280, "height": 720, "display": 1, "scale": 2},
                }
            )
        )
        await agent._run_utterance(None, "点击 ORD-88426 的驳回按钮", text_input=True)
        await agent.close()
        return ws, adapter, agent

    ws, adapter, agent = asyncio.run(run())
    assert len(adapter.frames) == 3

    # Every frame sent in Direct mode stays strictly under the 256 KiB WS ceiling.
    for fr in adapter.frames:
        assert len(fr.jpeg) <= REALTIME_MAX_IMAGE_BYTES
        assert fr.wire_json_bytes < 262_144

    # Step 2 is the focused ROI crop centered on (670, 631) of the 2048x1152 hires capture.
    roi_frame = adapter.frames[1]
    assert roi_frame.tier == "inspect"
    assert roi_frame.crop_box is not None
    assert roi_frame.tiles <= ROI_CROP_TOKEN_BUDGET
    assert "局部高清放大视图" in adapter.texts[1]
    assert "cursor=(" not in adapter.texts[1]

    # Downstream client received full-screen pixel coords for global (671, 629) on 2048x1152!
    expected_px_x = round(671 * 2048 / 1000.0)
    expected_px_y = round(629 * 1152 / 1000.0)
    assert ws.executed_lines == [f"click {expected_px_x} {expected_px_y}"]
    # Action history and archived turn reply both record canonical global coords, never crop-local `503 496`.
    assert any("click 671 629" in act for act in agent.context._live_actions)
    assert not any("503 496" in act for act in agent.context._live_actions)
    assert any("click 671 629" in t.assistant_text for t in agent.context._window_turns)
    assert not any("503 496" in t.assistant_text for t in agent.context._window_turns)

    # Step 3 cleanly reset crop_box back to full-screen.
    assert adapter.frames[2].crop_box is None

    # Diagnostic trace emitted sanitized wire_b and roi=1 observability fields.
    err_lines = [ln for ln in capsys.readouterr().err.splitlines() if ln.startswith("agent.trace ")]
    assert any("wire_b=" in ln and "roi=1" in ln for ln in err_lines)
    for ln in err_lines:
        assert sanitize_agent_trace_line(ln) is not None


def test_qwen_direct_streaming_overlay_preview_remaps_crop_coords():
    """Streaming `draw_ink` preview during a cropped ROI turn remaps coords to full-screen before emitting."""
    emitted: list[dict] = []

    class _CapWS:
        async def send(self, raw) -> None:
            emitted.append(json.loads(raw))

    async def run():
        cfg = Config(stt="none", live_silence_ms=650)
        s = Session(cfg, _CapWS())
        s.mode = "drive"
        agent = QwenDirectLiveAgent(s, adapter=_NoopAdapter(), stream_dsl_deltas=True)
        raw_frame = Frame(seq=1, t=1.0, jpeg=b"\xff\xd8\xff\xd9", width=2560, height=1440)
        crop_box = compute_roi_crop_box(2560, 1440, (670, 631), crop_frac=0.45)

        await agent._handle_stream_event(StreamActionEvent("begin", 1, "draw_ink"), raw_frame, crop_box=crop_box)
        await agent._handle_stream_event(
            StreamActionEvent("delta", 1, "draw_ink", delta="0 0 1000 1000 "),
            raw_frame,
            frame_ts=1.0,
            crop_box=crop_box,
        )

    asyncio.run(run())
    draws = [m for m in emitted if m.get("type") == "ink.draw"]
    assert draws, "expected remapped streaming ink.draw preview"
    p = draws[-1]["data"]["params"]
    # Local (0,0)->(1000,1000) maps to crop box corners (~1139,585)->(~2291,1233) on 2560x1440.
    assert abs(p["x1"] - 1139) <= 4 and abs(p["y1"] - 585) <= 4
    assert abs(p["x2"] - 2291) <= 4 and abs(p["y2"] - 1233) <= 4


@pytest.mark.parametrize(
    "case", ["continue", "new_goal", "new_screen", "both", "late_switch", "disconnect", "empty_ws", "revoke"]
)
def test_checkpoint_click_inspect_keeps_full_screen_even_after_reconnect(case, monkeypatch, capsys):
    from test_qwen_live_control import Client

    async def run():
        client = Client("frozen")
        s = client.session
        reconnect = case in ("disconnect", "empty_ws")
        replies = ["click 250 750", "done ok"]
        if case == "continue":
            replies.insert(1, "inspect 670 631")
        adapter = _RecordingRealtimeAdapter(monkeypatch, replies, reconnect=reconnect)
        agent = s.live = QwenDirectLiveAgent(
            s,
            adapter=adapter,
            heartbeat_s=0.05,
            max_steps=1,
            max_observe_steps=2,
            enable_roi_guard=False,
            db_path=":memory:",
        )

        async def show(seq, color, width=1280, height=720):
            jpg = _jpeg_bytes(Image.new("RGB", (width, height), color), quality=85)
            s.media(HEADER.pack(1, float(seq), seq) + jpg)
            await s.receive(
                json.dumps(
                    {
                        "type": "media.frame.meta",
                        "id": f"m_{seq}",
                        "session": s.id,
                        "ts": float(seq),
                        "data": {"seq": seq, "width": width, "height": height, "display": 1, "scale": 2},
                    }
                )
            )

        await agent.start()
        try:
            await show(1, (30, 40, 50))
            await agent._run_utterance(None, "点击左下角按钮", text_input=True)
            assert client.commands == ["click 320 540"]
            assert agent.stats["checkpoint_pauses"] == 1
            if case == "revoke":
                agent.revoke_memory()
                assert agent._inspect_next_turn is None
                return adapter.frames, adapter.texts
            if reconnect:
                await adapter.disconnect_idle()
                if case == "empty_ws":
                    await adapter.open(agent.context.system_prompt)
            if case in ("new_screen", "both"):
                await show(2, (220, 220, 220))
            if case == "late_switch":
                s.capabilities.add("frame.inspect")
                emit = s.emit

                async def switch_on_inspect(kind, **data):
                    await emit(kind, **data)
                    if kind == "frame.request":
                        await show(2, (220, 220, 220), 2048, 1152)

                s.emit = switch_on_inspect
            prompt = "算了，帮我点右上角设置" if case in ("new_goal", "both") else "继续"
            await agent._run_utterance(None, prompt, text_input=True)
            return adapter.frames, adapter.texts
        finally:
            await agent.close()

    frames, texts = asyncio.run(run())
    assert frames[0].tier == "cruise" and frames[0].crop_box is None
    if case == "revoke":
        return
    if case in ("continue", "disconnect", "empty_ws"):
        assert frames[1].tier == "inspect" and frames[1].crop_box is None
        assert any(
            "inspect_src=click_loop" in line and "roi=1" not in line for line in capsys.readouterr().err.splitlines()
        )
        if case == "continue":
            assert frames[2].tier == "inspect" and frames[2].crop_box == compute_roi_crop_box(1280, 720, (670, 631))
            assert frames[2].tiles <= ROI_CROP_TOKEN_BUDGET
    else:
        if case == "late_switch":
            assert frames[1].seq == 2
        assert frames[1].crop_box is None
        assert frames[1].tier == "cruise"
        assert "上一轮整屏画面仍在会话上下文中" not in texts[1]


@pytest.mark.parametrize(
    "keep, high, prior, can_crop", [(2, None, 0, False), (3, None, 0, True), (2, 10, 6, True), (2, 10, 7, False)]
)
def test_explicit_inspect_needs_a_full_screen_after_upcoming_eviction(monkeypatch, keep, high, prior, can_crop):
    from test_qwen_live_control import Client
    from test_skydive_ws_window import _step

    async def run():
        client = Client("frozen")
        s = client.session
        adapter = _RecordingRealtimeAdapter(monkeypatch, ["done ok"] * prior + ["inspect 500 500"] * 3 + ["done ok"])
        adapter.max_hot_ws_turns = keep
        adapter.prune_high_water = high
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:")
        await agent.start()
        try:
            # At the production high-water mark, the next upload drops all but the two crops.
            for seq in range(1, prior + 1):
                turn, reply = await _step(adapter, agent.context, seq, text="查看进度")
                agent.context.finish_turn(turn, reply, "ok")
            client.frame(prior + 1)
            await agent._run_utterance(None, "请检查列表里的细节", text_input=True)
            assert len(adapter.frames) == prior + 4
            assert [frame.crop_box is not None for frame in adapter.frames[prior:-1]] == [False, True, True]
            assert adapter.frames[-1].tier == "inspect"
            assert (adapter.frames[-1].crop_box is not None) is can_crop
            assert ("上一轮整屏画面仍在会话上下文中" in adapter.texts[-1]) is can_crop
            assert not client.commands
        finally:
            await agent.close()

    asyncio.run(run())


def test_inspect_socket_retired_before_scaling_returns_uses_same_full_frame(monkeypatch):
    from test_qwen_live_control import Client

    async def run():
        client = Client("frozen")
        s = client.session
        adapter = _RecordingRealtimeAdapter(monkeypatch, ["inspect 500 500", "done ok"], reconnect=True)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:")
        await agent.start()
        try:
            client.frame(1)
            run_vision = agent._run_vision
            retired = []

            async def retire_during_scale(fn, *args, **kwargs):
                result = await run_vision(fn, *args, **kwargs)
                if kwargs.get("crop_focus_norm") is not None:
                    retired.append(result.seq)
                    await adapter.disconnect_idle()
                return result

            monkeypatch.setattr(agent, "_run_vision", retire_during_scale)
            await agent._run_utterance(None, "请检查列表里的细节", text_input=True)
            assert retired == [1] and adapter.frames[-1].seq == 1
            assert adapter.frames[-1].crop_box is None
            assert "上一轮整屏画面仍在会话上下文中" not in adapter.texts[-1]
            assert not client.commands
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("retired", [False, True])
def test_cropped_upload_rechecks_context_after_transport_open(monkeypatch, retired):
    from dataclasses import replace

    from test_skydive_ws_window import _frame, _Peer, _step, _Turn

    from freefall.skydive.lazy_transport import LazyTransport

    async def run():
        ctx = ContextManager("sys")
        old, fresh = _Peer([_Turn(reply="done ok")]), _Peer([_Turn(reply="done ok")])
        monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[old, fresh]))
        adapter = QwenRealtimeAdapter("offline", max_hot_ws_turns=2)
        transport = LazyTransport(adapter, ctx)
        try:
            turn, reply = await _step(adapter, ctx, 1, text="查看按钮")
            ctx.finish_turn(turn, reply, "ok")
            crop = replace(_frame(2), src_width=128, src_height=128, crop_box=(0, 0, 64, 64))
            if retired:
                # The idle connection can expire between scaling and the queued commit.
                await adapter.disconnect_idle()
                with pytest.raises(ConnectionError, match="crop"):
                    await transport.commit(1, 1, frame=crop, user_text="继续")
                assert not any(e["type"] in ("input_image_buffer.append", "response.create") for e in fresh.sent)
            else:
                await transport.commit(1, 1, frame=crop, user_text="继续")
                images = [e["image"] for e in old.sent if e["type"] == "input_image_buffer.append"]
                assert len(images) == 2 and images[-1] == crop.b64()
        finally:
            await transport.close()
            ctx.store.close()

    asyncio.run(run())


def test_cropped_upload_rechecks_after_deferred_prompt_reconnect(monkeypatch):
    from dataclasses import replace

    from test_skydive_ws_window import _frame, _Peer, _step, _Turn

    async def run():
        ctx = ContextManager("sys")
        old, fresh = _Peer([_Turn(reply="done ok")]), _Peer([_Turn(reply="done ok")])
        monkeypatch.setattr(qwen_realtime, "ws_connect", AsyncMock(side_effect=[old, fresh]))
        adapter = QwenRealtimeAdapter("offline", max_hot_ws_turns=2)
        try:
            turn, reply = await _step(adapter, ctx, 1, text="查看列表")
            ctx.finish_turn(turn, reply, "ok")
            crop = replace(_frame(2), src_width=128, src_height=128, crop_box=(0, 0, 64, 64))
            assert await adapter.push_live_audio(bytes(640))
            await adapter.update_system_prompt("revised")
            await adapter.clear_live_audio()
            monkeypatch.setattr(old, "recv", AsyncMock(side_effect=ConnectionResetError()))
            with pytest.raises(ConnectionError, match="crop"):
                async for _ in adapter.stream_turn(context=ctx, frame=crop, user_text="继续"):
                    pytest.fail("no reply without a full-frame reference")
            assert adapter._ws is fresh
            assert not any(e["type"] in ("input_image_buffer.append", "response.create") for e in fresh.sent)
        finally:
            await adapter.close()
            ctx.store.close()

    asyncio.run(run())


def test_oscillation_keeps_full_screen_for_another_route(monkeypatch):
    import brain_host
    from test_progress_driven_autonomy import _distinct_jpeg, _new_session, _SteppingWS

    brain_host.as_brain_host(monkeypatch, "macos")

    async def run():
        ws = _SteppingWS(lambda step, _line: _distinct_jpeg(step % 2))
        s = _new_session(ws)
        adapter = _RecordingRealtimeAdapter(monkeypatch, ["click 200 200", "click 400 200", "done ok"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, db_path=":memory:")
        await agent.start()
        try:
            await agent._run_utterance(None, "找到导出报表页面", text_input=True)
            assert "震荡" in adapter.texts[2] and "请切高清" not in adapter.texts[2]
            assert adapter.frames[2].tier == "inspect" and adapter.frames[2].crop_box is None
        finally:
            await agent.close()

    asyncio.run(run())


def test_qwen_duplex_preview_and_legacy_qwen_backend_cap_oversize_frames():
    oversize_jpg = _jpeg_bytes(_noisy_rgb(1600, 960, seed=19, scale=2), quality=95, subsampling=0)
    assert len(oversize_jpg) > REALTIME_MAX_IMAGE_BYTES

    # 1. Legacy QwenOmniBackend.send_frame caps oversize JPEG
    sent: list[dict] = []

    class _FakeQwen(QwenOmniBackend):
        def __init__(self):
            self.frames_sent = 0

        async def _send(self, event: dict) -> None:
            sent.append(event)

    async def run_legacy():
        backend = _FakeQwen()
        big = Frame(seq=1, t=1.0, jpeg=oversize_jpg, width=1600, height=960)
        await backend.send_frame(big)
        assert len(sent) == 1
        assert len(base64.b64decode(sent[0]["image"])) <= REALTIME_MAX_IMAGE_BYTES
        assert len(json.dumps(sent[0])) < 262_144

    asyncio.run(run_legacy())

    # 2. QwenDuplex.preview passes max_bytes=REALTIME_MAX_IMAGE_BYTES to scale_frame
    captured: list[ScaledFrame] = []

    class _FakeTransport:
        async def commit(self, epoch, uid, *, audio_pcm, frame, on_delta):
            captured.append(frame)

    async def run_duplex():
        from test_qwen_live_control import speech_gate

        cfg = Config(stt="none", live_silence_ms=650)
        s = Session(cfg, AsyncMock())
        agent = QwenDirectLiveAgent(s, adapter=_NoopAdapter())
        s.media(HEADER.pack(1, 1.0, 1) + oversize_jpg)
        duplex = QwenDuplex(agent, _FakeTransport(), speech_gate(), None)
        duplex.transport = _FakeTransport()
        speech = type(
            "S",
            (),
            {
                "key": (1, "1"),
                "frame": None,
                "preview": None,
                "eou": type("E", (), {"pcm_buf": bytearray(b"\x00" * 640), "hold_mutating_action": lambda *_: False})(),
            },
        )()
        duplex.preview(speech)
        assert speech.preview is not None
        await speech.preview
        assert len(captured) == 1
        assert len(captured[0].jpeg) <= REALTIME_MAX_IMAGE_BYTES
        assert captured[0].wire_json_bytes < 262_144

    asyncio.run(run_duplex())


def test_agent_trace_sanitizes_new_image_observability_keys():
    # Realistic full ev=step trace with every observability, token, and error field must not truncate.
    line = format_agent_trace(
        agent="skydive",
        sid="a1b2c3d4",
        turn=1,
        step=2,
        idx=1,
        ev="step",
        **{"in": "voice"},
        mode="drive",
        tier="inspect",
        inspect_src="model",
        hires="ok",
        src="2048x1280",
        sent="1024x640",
        tiles=640,
        roi=1,
        downgraded=1,
        wire_b=196210,
        verbs=["click"],
        ctrl="failed",
        rcpt=["effect_unknown"],
        err="realtime_timeout",
        ttft_ms=526,
        dur_ms=1380,
        in_tok=1216,
        out_tok=12,
        img_tok=640,
        cache_tok=600,
        jpeg_q=89,
        jpeg_sub=0,
    )
    for token in (
        "roi=1",
        "downgraded=1",
        "wire_b=196210",
        "err=realtime_timeout",
        "in_tok=1216",
        "out_tok=12",
        "img_tok=640",
        "cache_tok=600",
        "jpeg_q=89",
        "jpeg_sub=0",
    ):
        assert token in line, f"missing {token} in {line}"
    assert sanitize_agent_trace_line(line) == line
    # Bools must still be rejected for integer keys.
    bad = format_agent_trace(agent="skydive", sid="a1b2c3d4", ev="step", downgraded=True, roi=True)
    assert "downgraded=" not in bad and "roi=" not in bad
