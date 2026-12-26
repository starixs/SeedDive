"""Regressions for fastbrain native `copy`, modality fallback, DSL key/type parity,
displacement-aware scroll guardrails, and inspect->cruise copy continuity."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import struct
import time

from PIL import Image, ImageDraw

from brain_host import as_brain_host
from freefall.commands import parse_line
from freefall.config import Config
from freefall.live.qwen_direct import (
    QwenDirectLiveAgent,
    _failure_reply_message,
    _no_visual_change_hint,
    dsl_to_stardive_line,
)
from freefall.server.dispatch import _copy_view_changed
from freefall.server.session import Session
from freefall.skydive.adapters.base import ModelSessionAdapter, TurnTelemetry
from freefall.skydive.dsl import ActionCommand, parse_dsl_line
from freefall.skydive.progress import TaskProgress
from freefall.skydive.vision import TileDiffDetector, remap_dsl_command_from_crop
from freefall.types import Frame

HEADER = struct.Struct(">BdI")


def _render_frame(w: int, h: int, *, fill=(40, 60, 80), card=None, seq: int = 1, ts: float = 100.0) -> Frame:
    im = Image.new("RGB", (w, h), fill)
    if card is not None:
        ImageDraw.Draw(im).rectangle(card, fill=(20, 148, 136))
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=85)
    jpg = buf.getvalue()
    luma = TileDiffDetector()._luma_grid(jpg)
    return Frame(
        t=ts,
        jpeg=jpg,
        width=w,
        height=h,
        seq=seq,
        meta={
            "display": 1,
            "scale": 2.0,
            "region": [0, 0, 1280, 800],
            "client_ts": ts,
            "captured": ts,
            "tile_grid_luma": luma,
            "meta_received": True,
        },
    )


class _StubAdapter(ModelSessionAdapter):
    arch = "realtime_ws"
    model = "qwen3.8-omni-flash-realtime"

    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.last_telemetry = TurnTelemetry(model=self.model, arch=self.arch, audio_mode="text")
        self._ws = object()

    async def open(self, system_prompt: str) -> None:
        pass

    async def close(self, *, abort: bool = False) -> None:
        pass

    async def stream_turn(self, **kwargs):
        self.last_telemetry = TurnTelemetry(model=self.model, arch=self.arch, audio_mode="text")
        text = self._responses.pop(0) if self._responses else "done ok\n"
        for line in text.splitlines(keepends=True):
            yield line


def test_dsl_parses_copy_and_keyboard_edge_cases():
    # Native copy verb + aliases + corner-to-size normalization
    c1 = parse_dsl_line("copy 100 200 400 300")
    assert c1 is not None and c1.verb == "copy" and c1.args == {"x": 100, "y": 200, "w": 400, "h": 300}
    c2 = parse_dsl_line("截图 100 200 700 850")
    assert c2 is not None and c2.verb == "copy" and c2.args == {"x": 100, "y": 200, "w": 600, "h": 650}
    assert parse_dsl_line("copy 100 200 0 300") is None

    # Keyboard edge cases (cmd++, +, space-separated modifiers, capitalized valid Key, prose rejection)
    assert parse_dsl_line("key cmd++").args == {"combo": "cmd++"}
    assert parse_dsl_line("key +").args == {"combo": "+"}
    assert parse_dsl_line("key cmd c").args == {"combo": "cmd+c"}
    assert parse_dsl_line("Key enter").args == {"combo": "enter"}
    assert parse_dsl_line("Key findings show improvement") is None

    # Type with leading quotes followed by text; capitalized prose still rejected
    assert parse_dsl_line('type "hello" world').args == {"text": '"hello" world'}
    assert parse_dsl_line("type 'can't stop'").args == {"text": "'can't stop'"}
    assert parse_dsl_line("Type the query into the box") is None

    # Canonical wire translation via parse_combo and quote()
    assert dsl_to_stardive_line(parse_dsl_line("key rightctrl+c"), 1280, 800) == "press rightcontrol+c"
    assert dsl_to_stardive_line(parse_dsl_line("key cmd++"), 1280, 800) == "press cmd++"
    assert dsl_to_stardive_line(c1, 1280, 800) == "copy 128 160 512 240"

    # ROI crop remapping for copy (inspect X Y -> copy X Y W H)
    remapped = remap_dsl_command_from_crop(c1, (500, 400, 1000, 800), 1000, 800)
    assert remapped.verb == "copy"
    assert remapped.args == {"x": 550, "y": 600, "w": 200, "h": 150}
    assert remapped.raw == "copy 550 600 200 150"
    assert parse_line("copy 128 160 512 240", width=1280, height=800).verb == "copy"


def test_copy_view_changed_allows_static_inspect_to_cruise_and_rejects_scroll():
    hires = _render_frame(2048, 1280, card=(200, 320, 1400, 620), seq=10)
    static_cruise = _render_frame(1280, 800, card=(125, 200, 875, 388), seq=11)
    moved_cruise = _render_frame(1280, 800, card=(125, 580, 875, 760), seq=12)

    assert _copy_view_changed(hires, static_cruise) is False
    assert _copy_view_changed(hires, moved_cruise) is True


def test_fastbrain_copy_clipboard_verified_no_legacy_say_and_readonly_blocked(monkeypatch):
    as_brain_host(monkeypatch, "macos")
    _check_copy("macos", "cmd+c")


def test_windows_copy_uses_windows_shortcuts_and_same_clipboard_guards(monkeypatch):
    as_brain_host(monkeypatch, "windows")
    _check_copy("windows", "ctrl+c")


def _check_copy(platform, shortcut):
    async def _run():
        events: list[dict] = []
        holder: list[Session | None] = [None]

        class _WS:
            async def send(self, raw):
                if isinstance(raw, bytes):
                    return
                ev = json.loads(raw)
                events.append(ev)
                if ev["type"] == "computer.commands":
                    s = holder[0]
                    item = ev["data"]["cmds"][0]
                    assert item["line"].startswith("copy ")
                    assert "image" in item and base64.b64decode(item["image"]["png"]).startswith(b"\x89PNG")
                    asyncio.get_running_loop().call_soon(
                        lambda: asyncio.create_task(
                            s.receive(
                                json.dumps(
                                    {
                                        "v": 1,
                                        "type": "computer.command.results",
                                        "ts": 101.0,
                                        "data": {
                                            "results": [
                                                {
                                                    "cmd_id": item["cmd_id"],
                                                    "ok": True,
                                                    "at": 100.5,
                                                    "observed": {"via": "clipboard", "copied": "picture"},
                                                }
                                            ]
                                        },
                                    }
                                )
                            )
                        )
                    )

        s = Session(Config(stt="none"), _WS())
        s.platform = platform
        s.owner = True
        s.modes = {"drive", "background"}
        s.mode = "drive"
        s.capabilities.update({"frame.inspect", "vision.tile_grid", "seed.direct", "draw", "ink.norm1000"})
        holder[0] = s

        agent = QwenDirectLiveAgent(
            s,
            "qwen-direct:qwen3.8-omni-flash-realtime",
            adapter=_StubAdapter([]),
            db_path=":memory:",
            speak=False,
            heartbeat_s=0.3,
        )
        await agent.start()
        try:
            # Verify host-specific shortcuts and browsing/copy guidance in system prompt
            sp = agent.context.system_prompt
            assert shortcut in sp and "copy X Y W H" in sp and "非精细化快速定位" in sp

            # Push hires inspect frame + static cruise heartbeat to prove continuity
            f_hires = _render_frame(2048, 1280, card=(200, 320, 1400, 620), seq=1, ts=100.0)
            s.ring.push(f_hires, seq=1)
            f_cruise = _render_frame(1280, 800, card=(125, 200, 875, 388), seq=2, ts=100.2)
            s.ring.push(f_cruise, seq=2)

            cmd = parse_dsl_line("copy 100 250 600 220")
            assert cmd is not None

            # Readonly turn MUST hard-block copy before wire dispatch
            ro_rcpt, ro_ctrl = await agent._dispatch_dsl(cmd, f_hires, time.monotonic(), readonly=True)
            assert ro_rcpt == "blocked_readonly" and ro_ctrl == "blocked"
            assert not any(e["type"] == "computer.commands" for e in events)

            # Normal turn succeeds immediately via clipboard_verified without legacy English `say`
            rcpt, ctrl = await agent._dispatch_dsl(cmd, f_hires, time.monotonic(), readonly=False)
            if platform == "windows":
                # Windows cannot negotiate seed.direct. Changing image geometry
                # invalidates the old command even when the visible region is stable.
                assert not s.direct_live_client
                assert rcpt == "stale_target"
                assert not any(e["type"] == "computer.commands" for e in events)
                rcpt, ctrl = await agent._dispatch_dsl(cmd, f_cruise, time.monotonic(), readonly=False)
            assert rcpt == "clipboard_copied" and ctrl == "observe"
            assert sum(e["type"] == "computer.commands" for e in events) == 1
            assert not any(e["type"] == "say" and "clipboard" in e["data"].get("text", "").lower() for e in events)
        finally:
            await agent.close()

    asyncio.run(_run())


def test_displacement_aware_scroll_progress_and_modality_hints():
    # 1. Real-displacement scrolling survives 11 scrolls without premature stall halt
    prog = TaskProgress()
    frames = []
    for i in range(13):
        im = Image.new("RGB", (640, 400), (245, 245, 245))
        dr = ImageDraw.Draw(im)
        # Distinct high-contrast layout bands simulating real scrolled document pages
        for b in range(3):
            y0 = (i * 67 + b * 120) % 340
            x0 = 40 + ((i * 53 + b * 90) % 280)
            dr.rectangle((x0, y0, x0 + 260, y0 + 55), fill=(30, 50, 90))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=85)
        jpg = buf.getvalue()
        frames.append(
            Frame(
                t=100.0 + i,
                jpeg=jpg,
                width=640,
                height=400,
                seq=i + 1,
                meta={"tile_grid_luma": TileDiffDetector()._luma_grid(jpg)},
            )
        )
    prog.seed_initial_state(frames[0].jpeg, frame_luma=frames[0].meta["tile_grid_luma"])
    scroll_cmd = ActionCommand("scroll", {"x": 500, "y": 500, "dx": 0, "dy": 320})
    for i in range(11):
        prog.observe(scroll_cmd, frames[i].jpeg, frame_luma=frames[i].meta["tile_grid_luma"])
        v = prog.evaluate_step(
            verbs=["scroll"],
            before_jpeg=frames[i].jpeg,
            after_jpeg=frames[i + 1].jpeg,
            before_luma=frames[i].meta["tile_grid_luma"],
            after_luma=frames[i + 1].meta["tile_grid_luma"],
        )
        assert not v.should_halt and v.stall_score == 0.0

    # 2. Zero-displacement scrolling halts fast (4 steps, scroll_no_displacement)
    stuck = TaskProgress()
    same = frames[0]
    stuck.seed_initial_state(same.jpeg, frame_luma=same.meta["tile_grid_luma"])
    halted_step = None
    for step in range(1, 10):
        stuck.observe(scroll_cmd, same.jpeg, frame_luma=same.meta["tile_grid_luma"])
        v = stuck.evaluate_step(
            verbs=["scroll"],
            before_jpeg=same.jpeg,
            after_jpeg=same.jpeg,
            before_luma=same.meta["tile_grid_luma"],
            after_luma=same.meta["tile_grid_luma"],
        )
        if v.should_halt:
            halted_step = (step, v.halt_reason)
            break
    assert halted_step == (4, "scroll_no_displacement")

    # 3. Evidence-driven modality switch hints & accurate permission failure message
    assert "方向键" in _no_visual_change_hint(ActionCommand("drag", {"x1": 100, "y1": 100, "x2": 500, "y2": 100}))
    assert "pagedown" in _no_visual_change_hint(scroll_cmd).lower()
    assert "其他有效方向" in _no_visual_change_hint(ActionCommand("key", {"combo": "right"}))
    assert "辅助功能权限" in _failure_reply_message("no permission to post events (Accessibility)")
    assert "指令格式" in _failure_reply_message("bad_command: unknown key")
