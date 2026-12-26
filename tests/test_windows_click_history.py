"""Synthetic frame streams. No desktop or voice data is used."""

import asyncio
from io import BytesIO
from types import SimpleNamespace as NS
from unittest.mock import Mock

from PIL import Image
import pytest

from freefall.server import windows_click
from freefall.server.dispatch import _refresh_click
from freefall.types import Frame


def jpeg(x):
    image = Image.new("RGB", (640, 360), "white")
    if x:
        image.paste("black", (x, 90, x + 8, 98))
    out = BytesIO()
    image.save(out, format="JPEG")
    return out.getvalue()


@pytest.mark.parametrize("delay,frames", [(5, 17), (8, 20), (12, 31)])
@pytest.mark.parametrize("change", ["badge", "covered", "window", "scale", "held", "gap", "missing", "obstructed"])
def test_gateway_click_rechecks_every_frame(monkeypatch, delay, frames, change):
    key = 1

    def front(point=None):
        if point:
            assert point == (-979, 191)
            if change == "obstructed":
                return 2
        return key

    monkeypatch.setattr(windows_click, "foreground", front)
    history = windows_click.ClickHistory()
    blank, badge, covered = jpeg(None), jpeg(540), jpeg(150)
    chain = []
    for i in range(frames):
        key = 2 if change == "window" and i == 3 else 1
        meta = {"display": 1, "scale": 0.5, "meta_received": True}
        if i == 3:
            if change == "gap":
                continue
            if change == "scale":
                meta["scale"] = 1
            if change == "missing":
                meta["meta_received"] = False
            if change == "held":
                meta["hold_generation"] = 1
        payload = covered if i == 3 and change == "covered" else badge if i == frames - 1 else blank
        frame = Frame(payload, 640, 360, delay * i / (frames - 1), seq=i + 1, meta=meta)
        chain.append(frame)
        history.record(frame, (-1280, 0, 1280, 720))
    s = NS(
        click_history=history,
        mapping_floor=frames - 15,
        private_capture=False,
        desktop=Mock(),
        frame_hold=lambda f: None,
        clock=NS(now=lambda: delay + 0.02),
        ring=NS(newest=lambda: chain[-1]),
    )
    cmd = NS(verb="click", args={"x": 150, "y": 95})
    item = dict(cmd_id="c_7", seq=1, frame_seq=1)
    ok = asyncio.run(_refresh_click(s, chain[0], item, cmd))
    assert ok == (change == "badge")
    assert item["seq"] == item["frame_seq"] == (frames if ok else 1)
    assert cmd.args == {"x": 150, "y": 95}
    # Never reuse click evidence for a key or double-click.
    for verb in ("press", "type", "double"):
        cmd.verb = verb
        assert not asyncio.run(_refresh_click(s, chain[0], item, cmd))


def test_history_is_bounded(monkeypatch):
    monkeypatch.setattr(windows_click, "foreground", lambda: 1)
    history = windows_click.ClickHistory()
    for i in range(60):
        history.record(Frame(b"a", 10, 10, i / 10, seq=i), (0, 0, 10, 10))
    assert len(history.frames) == history.size == windows_click.MAX_FRAMES
    history.record(Frame(b"a", 10, 10, 30, seq=60), (0, 0, 10, 10))
    assert len(history.frames) == history.size == 1
    monkeypatch.setattr(windows_click, "MAX_BYTES", 2)
    history.record(Frame(b"abc", 10, 10, 31, seq=61), (0, 0, 10, 10))
    assert not history.frames and not history.size


def test_session_enables_click_history_for_hosted_realtime_only(monkeypatch):
    import json
    from freefall.live.ark import ArkConversation
    from freefall.live.seed_agent import SeedRealtimeAgent
    from freefall.server import session as session_mod

    monkeypatch.setattr(windows_click, "foreground", lambda point=None: 1)

    def run_frame_meta(live):
        frame = Frame(jpeg(None), 640, 360, 1.0, seq=1, meta={"client_ts": 1.0})
        ring = NS(
            latest=lambda n: [frame],
            newest=lambda: frame,
            notify=Mock(),
        )
        s = session_mod.Session.__new__(session_mod.Session)
        s.cfg = NS(ring_size=8, provider="raixis:doubao-seed")
        s.ring = ring
        s.display_inbox = None
        s.desktop = Mock()
        s.platform = "windows"
        s.owner = "owner"
        s.mode = "drive"
        s.capture_mode = "screen"
        s.target_app = None
        s.local = False
        s.live = live
        s.mapping_floor = None
        s.click_history = None
        s.frame_hold = lambda f: None
        payload = json.dumps(
            {
                "type": "media.frame.meta",
                "data": {
                    "seq": 1,
                    "display": 1,
                    "scale": 1.0,
                    "region": [0, 0, 640, 360],
                    "mapping_floor": 1,
                    "captured": 1.0,
                },
            }
        )
        asyncio.run(session_mod.Session.receive(s, payload))
        return s.click_history

    ark = ArkConversation.__new__(ArkConversation)
    hosted_seed = SeedRealtimeAgent.__new__(SeedRealtimeAgent)
    hosted_seed.hosted = object()
    direct_seed = SeedRealtimeAgent.__new__(SeedRealtimeAgent)
    direct_seed.hosted = None

    assert run_frame_meta(ark) is not None
    assert run_frame_meta(hosted_seed) is not None
    assert run_frame_meta(direct_seed) is None


def test_session_enables_click_history_and_frame_hooks_for_hosted_qwen_text_agent(monkeypatch):
    import json
    from unittest.mock import AsyncMock
    from freefall.config import RAIXIS_SKYDIVE
    from freefall.server import session as session_mod

    monkeypatch.setattr(windows_click, "foreground", lambda point=None: (100, 200, 0, 0, 640, 360))

    def run_text_frame(spec, *, desktop=True):
        frame = Frame(jpeg(None), 640, 360, 1.0, seq=1, meta={"client_ts": 1.0})
        recorded_meta = []
        text_agent = NS(
            spec=spec,
            _interrupt_seq=3,
            record_frame_meta=lambda f: recorded_meta.append(f),
            stop_stream=AsyncMock(),
        )
        ring = NS(
            latest=lambda n: [frame],
            newest=lambda: frame,
            notify=Mock(),
        )
        s = session_mod.Session.__new__(session_mod.Session)
        s.cfg = NS(ring_size=8, provider="raixis:doubao-seed")
        s.ring = ring
        s.display_inbox = None
        s.desktop = Mock() if desktop else None
        s.platform = "windows"
        s.owner = "owner"
        s.mode = "drive"
        s.capture_mode = "screen"
        s.target_app = None
        s.local = False
        s.live = None
        s._qwen_text_agent = text_agent
        s._qwen_text_scope = ("scope",)
        s._skydive_text_epoch = 0
        s._live_writes = set()
        s._track_retiring_live = Mock()
        s.mapping_floor = None
        s.click_history = None
        s.frame_hold = lambda f: None
        payload = json.dumps(
            {
                "type": "media.frame.meta",
                "data": {
                    "seq": 1,
                    "display": 1,
                    "scale": 1.0,
                    "region": [0, 0, 640, 360],
                    "mapping_floor": 1,
                    "captured": 1.0,
                },
            }
        )
        asyncio.run(session_mod.Session.receive(s, payload))
        return s, recorded_meta

    s_hosted, meta_hosted = run_text_frame(RAIXIS_SKYDIVE)
    assert s_hosted.click_history is not None
    assert len(s_hosted.click_history.frames) == 1
    assert len(meta_hosted) == 1

    asyncio.run(session_mod.Session._close_qwen_text_agent(s_hosted))
    assert s_hosted.click_history is None
    assert s_hosted._qwen_text_agent is None
    # The desktop bridge shares its input queue with the next agent.
    assert s_hosted._skydive_text_epoch == 4

    # The native WebSocket client resets its epoch on a fresh live run.
    s_wire, meta_wire = run_text_frame(RAIXIS_SKYDIVE, desktop=False)
    assert s_wire.click_history is None and len(meta_wire) == 1
    asyncio.run(session_mod.Session._close_qwen_text_agent(s_wire))
    assert s_wire._qwen_text_agent is None
    assert s_wire._skydive_text_epoch == 3

    s_direct, meta_direct = run_text_frame("qwen-direct:qwen3.8-omni-flash-realtime")
    assert s_direct.click_history is None
    assert len(meta_direct) == 1


def test_foreground_point_allows_verified_shell_taskbar_and_blocks_popups(monkeypatch):
    import ctypes
    import sys

    class FakeUser32:
        def __init__(self, *, hit_root, root_class, root_pid, shell_pid=500):
            self.hit_root = hit_root
            self.root_class = root_class
            self.root_pid = root_pid
            self.shell_pid = shell_pid

        def GetForegroundWindow(self):
            return 100

        def GetShellWindow(self):
            return 900

        def WindowFromPhysicalPoint(self, pt):
            return self.hit_root

        def GetAncestor(self, hwnd, flags):
            return self.hit_root

        def GetClassNameW(self, hwnd, buf, n):
            buf.value = self.root_class
            return len(self.root_class)

        def GetWindowThreadProcessId(self, hwnd, pid_ptr):
            pid = 1000 if hwnd.value == 100 else (self.shell_pid if hwnd.value == 900 else self.root_pid)
            ctypes.cast(pid_ptr, ctypes.POINTER(ctypes.c_ulong))[0] = pid
            return 1

        def GetWindowRect(self, hwnd, rect_ptr):
            return 1

    monkeypatch.setattr(sys, "platform", "win32")
    assert windows_click.foreground_key((100, 1000, 0, 0, 10, 10)) == (100, 1000)
    assert windows_click.foreground_key(1) == 1
    assert windows_click.foreground_key(None) is None

    # Clicking foreground window itself succeeds.
    monkeypatch.setattr(
        windows_click,
        "_user32",
        lambda: FakeUser32(hit_root=100, root_class="Chrome_WidgetWin_1", root_pid=1000),
    )
    fg = windows_click.foreground((50, 50))
    assert fg is not None and fg[:2] == (100, 1000)

    # Clicking real Explorer shell taskbar while foreground stays unchanged succeeds.
    for cls in ("Shell_TrayWnd", "Shell_SecondaryTrayWnd"):
        monkeypatch.setattr(
            windows_click,
            "_user32",
            lambda cls=cls: FakeUser32(hit_root=200, root_class=cls, root_pid=500, shell_pid=500),
        )
        fg = windows_click.foreground((50, 1060))
        assert fg is not None and fg[:2] == (100, 1000)

    # Spoofed Shell_TrayWnd owned by a non-shell process must be rejected.
    monkeypatch.setattr(
        windows_click,
        "_user32",
        lambda: FakeUser32(hit_root=200, root_class="Shell_TrayWnd", root_pid=777, shell_pid=500),
    )
    assert windows_click.foreground((50, 1060)) is None

    # Unrelated popup window over foreground app must be rejected.
    monkeypatch.setattr(
        windows_click,
        "_user32",
        lambda: FakeUser32(hit_root=300, root_class="PopupToastClass", root_pid=888, shell_pid=500),
    )
    assert windows_click.foreground((50, 50)) is None


def test_refresh_click_catches_up_on_unchanged_frame_and_avoids_duplicate_decodes(monkeypatch):
    monkeypatch.setattr(windows_click, "foreground", lambda point=None: 1)
    history = windows_click.ClickHistory()
    blank = jpeg(None)
    badge1 = jpeg(540)
    badge2 = jpeg(520)
    badge3 = jpeg(500)
    meta = {"display": 1, "scale": 1.0, "meta_received": True}
    frames = [
        Frame(blank, 640, 360, 0.0, seq=1, meta=dict(meta)),
        Frame(badge1, 640, 360, 0.3, seq=2, meta=dict(meta)),
        Frame(badge2, 640, 360, 0.6, seq=3, meta=dict(meta)),
    ]
    for f in frames:
        history.record(f, (0, 0, 640, 360))

    late_frame = Frame(badge3, 640, 360, 0.9, seq=4, meta=dict(meta))
    open_count = 0
    real_open = windows_click.Image.open

    def counting_open(*args, **kwargs):
        nonlocal open_count
        open_count += 1
        return real_open(*args, **kwargs)

    monkeypatch.setattr(windows_click.Image, "open", counting_open)

    s = NS(
        click_history=history,
        mapping_floor=2,
        private_capture=False,
        desktop=Mock(),
        frame_hold=lambda f: None,
        clock=NS(now=lambda: 0.95),
        ring=NS(newest=lambda: frames[-1]),
    )

    real_to_thread = windows_click.asyncio.to_thread
    injected = False

    async def racing_to_thread(fn, *args, **kwargs):
        nonlocal injected
        res = await real_to_thread(fn, *args, **kwargs)
        if not injected:
            injected = True
            frames.append(late_frame)
            history.record(late_frame, (0, 0, 640, 360))
            s.mapping_floor = 3
        return res

    monkeypatch.setattr(windows_click.asyncio, "to_thread", racing_to_thread)

    cmd = NS(verb="click", args={"x": 150, "y": 95})
    item = dict(cmd_id="c_race", seq=1, frame_seq=1)
    ok = asyncio.run(_refresh_click(s, frames[0], item, cmd))
    assert ok is True
    assert item["seq"] == item["frame_seq"] == 4
    # Exactly 1 decode per unique frame (origin + badge1 + badge2 + badge3 = 4), not 3N+1.
    assert open_count == 4


def test_refresh_click_waits_briefly_for_late_frame_meta(monkeypatch):
    monkeypatch.setattr(windows_click, "foreground", lambda point=None: 1)
    history = windows_click.ClickHistory()
    blank = jpeg(None)
    badge = jpeg(540)
    f1 = Frame(blank, 640, 360, 0.0, seq=1, meta={"display": 1, "scale": 1.0, "meta_received": True})
    f2 = Frame(badge, 640, 360, 0.3, seq=2, meta={})
    history.record(f1, (0, 0, 640, 360))

    async def wait_for(pred, timeout):
        await asyncio.sleep(0.005)
        f2.meta.update({"display": 1, "scale": 1.0, "meta_received": True})
        history.record(f2, (0, 0, 640, 360))
        assert pred(f2)
        return f2

    s = NS(
        click_history=history,
        mapping_floor=1,
        private_capture=False,
        desktop=Mock(),
        frame_hold=lambda f: None,
        clock=NS(now=lambda: 0.32),
        ring=NS(newest=lambda: f2, wait_for=wait_for),
    )
    cmd = NS(verb="click", args={"x": 150, "y": 95})
    item = dict(cmd_id="c_meta", seq=1, frame_seq=1)
    ok = asyncio.run(_refresh_click(s, f1, item, cmd, verify_live=True))
    assert ok is True


@pytest.mark.parametrize("hazard", ["popup", "foreground_switch"])
def test_refresh_click_rejects_hazards_in_catchup_frame(monkeypatch, hazard):
    fg = 1
    monkeypatch.setattr(windows_click, "foreground", lambda point=None: fg)
    history = windows_click.ClickHistory()
    blank = jpeg(None)
    badge = jpeg(540)
    covered = jpeg(150)
    meta = {"display": 1, "scale": 1.0, "meta_received": True}
    frames = [
        Frame(blank, 640, 360, 0.0, seq=1, meta=dict(meta)),
        Frame(badge, 640, 360, 0.3, seq=2, meta=dict(meta)),
    ]
    for f in frames:
        history.record(f, (0, 0, 640, 360))

    s = NS(
        click_history=history,
        mapping_floor=1,
        private_capture=False,
        desktop=Mock(),
        frame_hold=lambda f: None,
        clock=NS(now=lambda: 0.62),
        ring=NS(newest=lambda: frames[-1]),
    )

    real_to_thread = windows_click.asyncio.to_thread
    injected = False

    async def racing_to_thread(fn, *args, **kwargs):
        nonlocal fg, injected
        res = await real_to_thread(fn, *args, **kwargs)
        if not injected:
            injected = True
            if hazard == "foreground_switch":
                fg = 2
            late = Frame(covered if hazard == "popup" else badge, 640, 360, 0.6, seq=3, meta=dict(meta))
            frames.append(late)
            history.record(late, (0, 0, 640, 360))
        return res

    monkeypatch.setattr(windows_click.asyncio, "to_thread", racing_to_thread)

    cmd = NS(verb="click", args={"x": 150, "y": 95})
    item = dict(cmd_id="c_hazard", seq=1, frame_seq=1)
    ok = asyncio.run(_refresh_click(s, frames[0], item, cmd, verify_live=True))
    assert ok is False


def test_click_baseline_preserves_full_decode_same_scene_boundary():
    def panel_frame(panel: bool) -> Frame:
        image = Image.new("RGB", (1280, 720), "white")
        if panel:
            image.paste((61, 65, 73), (350, 120, 510, 248))
        out = BytesIO()
        image.save(out, format="JPEG", quality=70)
        return Frame(out.getvalue(), 1280, 720, 0.0, seq=1, meta={})

    plain, marked = panel_frame(False), panel_frame(True)
    # Click far away from the panel so only the 16x12 scene check decides.
    assert not windows_click._ClickBaseline(plain, 50, 50).check_frames([marked])
    assert not windows_click._ClickBaseline(marked, 50, 50).check_frames([plain])
