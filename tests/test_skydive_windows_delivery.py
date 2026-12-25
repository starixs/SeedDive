"""Offline Windows SkyDive delivery through the native mapping and UI boundaries."""

import asyncio
import json
from functools import partial
from unittest.mock import AsyncMock, Mock

import pytest

from brain_host import as_brain_host

from freefall.commands import Command
from freefall.config import RAIXIS_SKYDIVE
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server import windows_click, windows_ui
from freefall.server.dispatch import LiveStep, WireSink
from freefall.server.session import NoModel
from freefall.skydive.dsl import ActionCommand
from freefall.types import Frame
from test_qwen_live_control import Client
from test_windows_click_history import jpeg


def desktop():
    s = Client("success").session
    s.platform, s.owner, s.desktop = "windows", True, windows_ui
    s.brain = partial(s.brain, model=NoModel())
    s.cfg.provider = "raixis:test"
    s.voice_session_id = "offline"
    s.live = QwenDirectLiveAgent(s, RAIXIS_SKYDIVE)
    s.ws.send = AsyncMock()
    return s


def test_windows_desktop_hold_blocks_new_ink_but_allows_clear(monkeypatch):
    as_brain_host(monkeypatch, "windows")

    async def run():
        s = desktop()
        sink = WireSink(s)
        ask = AsyncMock(return_value=True)
        monkeypatch.setattr(windows_ui, "ask_ui", ask)
        frame = s.ring.push(Frame(jpeg(None), 640, 360, s.clock.now()))
        point = Command("point_at", {"x": 0, "y": 0}, "point_at 0 0")
        s.note_frames_held("paused")
        assert (await sink.execute(point, frame)).error == s.held_message()
        ask.assert_not_awaited()
        assert (await sink.execute(Command("clear", {}, "clear"), frame)).error is None
        assert ask.await_args.kwargs["shape"] == "clear"
        s.note_frames_held(None)
        assert (await sink.execute(point, frame)).error == s.held_message()
        frame = s.ring.push(Frame(jpeg(None), 640, 360, s.clock.now(), meta={"hold_generation": s._frame_generation}))
        assert (await sink.execute(point, frame)).error is None
        assert ask.await_count == 2
        s.ws.send.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("case", ["blink", "evicted", "both", "focus", "covered"])
def test_windows_live_click(monkeypatch, case):
    as_brain_host(monkeypatch, "windows")

    async def run():
        s = desktop()
        monkeypatch.setattr(windows_ui, "send", Mock())
        monkeypatch.setattr(windows_click, "foreground", lambda point=None: 2 if point and case == "focus" else 1)
        s.request = AsyncMock(return_value={"ok": False, "error": "stale_target"})
        count = 2 if case == "blink" else 20
        for seq in range(1, count + 1):
            x = 8 if seq == count and case != "evicted" else None
            if case == "covered" and seq == 3:
                x = 150
            f = s.ring.push(Frame(jpeg(x), 640, 360, s.clock.now()))
            if seq == 1:
                source = f
            data = dict(seq=seq, display=1, scale=1, mapping_floor=max(0, seq - 15))
            await s.receive(json.dumps(dict(type="media.frame.meta", data=data)))
        assert not s.direct_live_client
        step = LiveStep(source, "drive")
        await s.live_act(["click 150 95"], step=step)
        if case in ("focus", "covered"):
            assert not step.sent
            s.request.assert_not_awaited()
        else:
            s.request.assert_awaited_once()
            item = s.request.await_args.kwargs["cmds"][0]
            assert item["frame_seq"] == item["seq"] == (1 if count == 2 else 20)
            assert item["line"] == "click 150 95"

    asyncio.run(run())


@pytest.mark.parametrize("verb", ["draw_box", "clear"])
def test_windows_failed_overlay_has_no_success_receipt(monkeypatch, verb):
    async def run():
        s = desktop()
        ask = AsyncMock(return_value=False)
        monkeypatch.setattr(windows_ui, "ask_ui", ask)
        f = s.ring.push(Frame(jpeg(None), 640, 360, s.clock.now(), meta={"region": [-1280, 0, 1280, 720]}))
        cmd = ActionCommand(verb, {} if verb == "clear" else dict(x=500, y=250, w=100, h=100))
        assert await s.live._dispatch_dsl(cmd, f, s.clock.now()) == ("draw_failed", "failed")
        ask.assert_awaited_once()
        assert s.live.stats["draws_emitted"] == 0
        s.ws.send.assert_not_awaited()

    asyncio.run(run())


def test_windows_draw_uses_mapped_ui(monkeypatch):
    async def run():
        s = desktop()
        ask = AsyncMock(return_value=True)
        monkeypatch.setattr(windows_ui, "ask_ui", ask)
        f = s.ring.push(Frame(jpeg(None), 640, 360, s.clock.now(), meta={"region": [-1280, 0, 1280, 720]}))
        await s.live._draw_overlay(ActionCommand("draw_box", dict(x=500, y=250, w=100, h=100)), f)
        await s.live._draw_overlay(ActionCommand("clear"), f)
        box, clear = ask.await_args_list
        assert box.args == (s, "draw", 3)
        assert box.kwargs["region"] == [-1280, 0, 1280, 720]
        assert box.kwargs["args"] == dict(x=320, y=90, w=64, h=36, label="")
        assert box.kwargs["shape"] == "rect" and clear.kwargs["shape"] == "clear"
        s.ws.send.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize(
    "line,fg_changes,expect_sent",
    [
        ('open "计算器"', False, True),
        ('open "计算器"', True, True),
        ("press ArrowLeft", False, True),
        ('type "2048"', False, True),
        ("press ArrowLeft", True, False),
        ('type "2048"', True, False),
    ],
)
def test_windows_live_open_and_drive_input_survive_pixel_blink(monkeypatch, line, fg_changes, expect_sent):
    as_brain_host(monkeypatch, "windows")

    async def run():
        s = desktop()
        monkeypatch.setattr(windows_ui, "send", Mock())
        fg_state = [1]
        monkeypatch.setattr(windows_click, "foreground", lambda point=None: fg_state[0])
        s.request = AsyncMock(
            return_value={
                "ok": True,
                "observed": {"via": "windows-app", "open": "app", "opened_app": "计算器"}
                if line.startswith("open ")
                else {"via": "hid-events"},
            }
        )
        source = s.ring.push(Frame(jpeg(None), 640, 360, s.clock.now()))
        await s.receive(
            json.dumps(
                dict(
                    type="media.frame.meta",
                    data=dict(seq=1, display=1, scale=1, region=[0, 0, 640, 360], mapping_floor=0),
                )
            )
        )
        if fg_changes:
            fg_state[0] = 2
        s.ring.push(Frame(jpeg(8), 640, 360, s.clock.now()))
        await s.receive(
            json.dumps(
                dict(
                    type="media.frame.meta",
                    data=dict(seq=2, display=1, scale=1, region=[0, 0, 640, 360], mapping_floor=0),
                )
            )
        )
        step = LiveStep(source, "drive")
        await s.live_act([line], step=step)
        assert step.sent is expect_sent
        if expect_sent:
            s.request.assert_awaited_once()
        else:
            s.request.assert_not_awaited()

    asyncio.run(run())
