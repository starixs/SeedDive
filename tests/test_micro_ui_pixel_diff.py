"""Regression tests for unified tile_diff `diff_tiles` confirmation, ambient-tile filtering,
replay-guard preservation on unrelated noise, out-of-order frame filtering, single-frame
identical-JPEG lossless confirmation, and TaskProgress small-UI progression + click_cycle."""

from __future__ import annotations

import asyncio
import base64
import json
from io import BytesIO

from PIL import Image, ImageDraw

import brain_host
from freefall.config import Config
from freefall.live.qwen_direct import QwenDirectLiveAgent
from freefall.server.session import HEADER, Session
from freefall.skydive.dsl import ActionCommand
from freefall.skydive.progress import TaskProgress
from freefall.skydive.vision import PixelDiffTracker, validate_diff_tiles
from freefall.types import Frame
from test_qwen_direct_session import _StubAdapter


def _make_jpeg(im: Image.Image, quality: int = 75) -> bytes:
    buf = BytesIO()
    im.convert("RGB").save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _solid_img(w: int = 1920, h: int = 1080, color=(240, 240, 240)) -> Image.Image:
    return Image.new("RGB", (w, h), color)


def _frame_with_diff(
    seq: int,
    *,
    tiles: list[tuple[int, int, int, int, int]] | None = None,
    overflow: bool = False,
    captured: float = 1.0,
    jpeg: bytes = b"jpg",
) -> Frame:
    meta: dict = {"captured": captured, "meta_received": True}
    if tiles is not None:
        meta["diff_tiles"] = tiles
    if overflow:
        meta["diff_tile_overflow"] = True
    elif tiles is not None:
        meta["diff_tile_overflow"] = False
    return Frame(jpeg, 1920, 1080, captured, changed=bool(tiles or overflow), seq=seq, meta=meta)


# ------------------------------------------------------------------ unit tests


def test_validate_diff_tiles_bounds_and_types():
    assert validate_diff_tiles([]) == []
    assert validate_diff_tiles([[0, 12, 20, 4, 8], [1023, 500, 255, 60, 34]]) == [
        (0, 12, 20, 4, 8),
        (1023, 500, 255, 60, 34),
    ]
    for bad in (
        "not-a-list",
        [[1, 2, 3, 4]],
        [[1, 2, 3, 4, 5, 6]],
        [[True, 10, 20, 4, 4]],
        [[1024, 10, 20, 4, 4]],
        [[-1, 10, 20, 4, 4]],
        [[1, 0, 20, 4, 4]],
        [[1, 10, 256, 4, 4]],
        [[1, 10, 20, 0, 4]],
        [[1, 10, 20, 4, 4]] * 33,
    ):
        assert validate_diff_tiles(bad) is None, bad


def test_pixel_diff_tracker_handles_tiny_remote_ui_and_ambient_noise():
    tracker = PixelDiffTracker(ambient_ttl_s=20.0, min_ambient_hits=2, ambient_cooldown_s=0.8)
    spinner_tile = 15 * 32 + 30  # interior animated badge
    top_corner_tile = 31  # row 0, col 31 (top-right clock / menu bar)
    bottom_clock_tile = 31 * 32 + 31  # row 31, col 31 (taskbar clock)

    # First-time small change on top/bottom edge strip away from click is rejected immediately.
    top_clock_once = _frame_with_diff(1, tiles=[(top_corner_tile, 110, 220, 11, 10)], captured=9.5)
    assert tracker.classify_change([top_clock_once], now=9.5, click_norm=(500, 500)) == (False, False)
    bottom_clock_once = _frame_with_diff(2, tiles=[(bottom_clock_tile, 96, 180, 36, 14)], captured=9.6)
    assert tracker.classify_change([bottom_clock_once], now=9.6, click_norm=(500, 700)) == (False, False)
    # Clicking directly on the corner/taskbar tile IS strong evidence.
    assert tracker.classify_change([bottom_clock_once], now=9.6, click_norm=(985, 985)) == (True, True)

    # Single spontaneous hit on an interior tile must NOT promote it to _ambient.
    tracker.record_ambient(_frame_with_diff(3, tiles=[(spinner_tile, 96, 180, 24, 14)]), now=10.0)
    only_spinner_early = _frame_with_diff(4, tiles=[(spinner_tile, 96, 180, 24, 14)], captured=10.5)
    # Observable remote interior change, but weak (cannot clear click replay guard).
    assert tracker.classify_change([only_spinner_early], now=10.5, click_norm=(500, 700)) == (True, False)

    # Second spontaneous hit promotes it into confirmed _ambient -> rejected.
    tracker.record_ambient(_frame_with_diff(4, tiles=[(spinner_tile, 96, 180, 24, 14)]), now=10.5)
    only_spinner = _frame_with_diff(5, tiles=[(spinner_tile, 96, 180, 24, 14)], captured=11.0)
    assert tracker.meaningful_change([only_spinner], now=11.0, click_norm=(500, 700)) is False

    # Post-action cooldown prevents trailing settle frames from poisoning a fresh tile.
    settle_tile = 6 * 32 + 10
    tracker.note_action_finished(now=11.0)
    tracker.record_ambient(_frame_with_diff(6, tiles=[(settle_tile, 120, 200, 20, 20)]), now=11.2)
    tracker.record_ambient(_frame_with_diff(7, tiles=[(settle_tile, 120, 200, 20, 20)]), now=11.5)
    assert (
        tracker.meaningful_change(
            [_frame_with_diff(8, tiles=[(settle_tile, 120, 200, 20, 20)], captured=11.7)],
            now=11.7,
            click_norm=(500, 700),
        )
        is True
    )

    # Escape hatch: major real UI change on an ambient tile still counts as strong evidence.
    major_on_spinner = _frame_with_diff(9, tiles=[(spinner_tile, 600, 220, 48, 24)], captured=11.8)
    assert tracker.classify_change([major_on_spinner], now=11.8, click_norm=(500, 700)) == (True, True)

    # Remote single digit "1" at top of Calculator (interior row 5, col 24) -> accepted for observe!
    digit_tile = 5 * 32 + 24
    calc_digit = _frame_with_diff(
        10, tiles=[(bottom_clock_tile, 96, 180, 36, 14), (digit_tile, 140, 210, 12, 36)], captured=11.5
    )
    assert tracker.classify_change([calc_digit], now=11.5, click_norm=(500, 700)) == (True, False)

    # Isolated remote blinking caret (2x20 px) far from click -> rejected.
    remote_caret_tile = 10 * 32 + 5
    remote_caret = _frame_with_diff(11, tiles=[(remote_caret_tile, 40, 200, 2, 20)], captured=12.0)
    assert tracker.meaningful_change([remote_caret], now=12.0, click_norm=(500, 700)) is False

    # Newly appearing vertical caret AT the click point -> accepted as strong evidence!
    click_tile = 22 * 32 + 16
    new_caret = _frame_with_diff(12, tiles=[(click_tile, 20, 200, 1, 20)], captured=12.5)
    assert tracker.classify_change([new_caret], now=12.5, click_norm=(500, 700)) == (True, True)

    # Old mouse pointer disappearing at pre-click tile (100, 100) -> rejected.
    old_ptr_tile = 3 * 32 + 3
    ptr_leave = _frame_with_diff(13, tiles=[(old_ptr_tile, 85, 220, 18, 24)], captured=13.0)
    assert (
        tracker.meaningful_change([ptr_leave], now=13.0, click_norm=(500, 700), pointer_before_norm=(100, 100)) is False
    )

    # Frames without diff_tiles metadata return None (caller falls back to legacy path).
    legacy = Frame(b"jpg", 1920, 1080, 13.5, changed=True, seq=14, meta={"meta_received": True})
    assert tracker.meaningful_change([legacy], now=13.5, click_norm=(500, 700)) is None


def test_task_progress_allows_progressive_small_clicks_and_catches_click_cycle():
    base = _solid_img(1280, 720, (240, 240, 240))
    jpegs = []
    for i in range(7):
        im = base.copy()
        ImageDraw.Draw(im).rectangle((900 + i * 14, 120, 910 + i * 14, 145), fill=(25, 25, 25))
        jpegs.append(_make_jpeg(im, quality=85))

    same_luma = bytes([240] * 1024)
    prog = TaskProgress()
    prog.seed_initial_state(jpegs[0], frame_luma=same_luma, page_key=("Calculator", ""))

    distinct_pts = [(300, 600), (400, 500), (600, 400), (300, 600), (400, 400), (600, 700)]
    for i, pt in enumerate(distinct_pts):
        cmd = ActionCommand(verb="click", args={"x": pt[0], "y": pt[1]}, raw=f"click {pt[0]} {pt[1]}")
        zone = prog.observe_click(
            cmd,
            frame_jpeg=jpegs[i],
            frame_w=1280,
            frame_h=720,
            receipt="dispatched_check_new_frame",
            failed=False,
            after_jpeg=jpegs[i + 1],
            frame_luma=same_luma,
            after_luma=same_luma,
            verified_pixel_change=True,
        )
        assert zone is None
        verdict = prog.evaluate_step(
            verbs=["click"],
            before_jpeg=jpegs[i],
            after_jpeg=jpegs[i + 1],
            before_luma=same_luma,
            after_luma=same_luma,
            page_key=("Calculator", ""),
            verified_pixel_change=True,
            click_points=[pt],
        )
        assert verdict.progressed is True, f"step {i} wrongly stalled: {verdict}"
        assert verdict.stall_score == 0.0

    # Misclick-and-clear loop: 1 -> 2 -> C -> 1 -> 2 -> C triggers click_cycle + inspect!
    loop_prog = TaskProgress()
    loop_prog.seed_initial_state(jpegs[0], frame_luma=same_luma, page_key=("Calculator", ""))
    cycle_pts = [(300, 600), (400, 600), (600, 300), (300, 600), (400, 600), (600, 300)]
    verdicts = []
    for i, pt in enumerate(cycle_pts):
        v = loop_prog.evaluate_step(
            verbs=["click"],
            before_jpeg=jpegs[i % len(jpegs)],
            after_jpeg=jpegs[(i + 1) % len(jpegs)],
            before_luma=same_luma,
            after_luma=same_luma,
            page_key=("Calculator", ""),
            verified_pixel_change=True,
            click_points=[pt],
        )
        verdicts.append(v)
    assert verdicts[-1].is_cycle is True
    assert verdicts[-1].stall_reason == "click_cycle"
    assert "[Watchdog]" in verdicts[-1].watchdog_hint
    assert loop_prog.consume_inspect_flag() == ("watchdog", None)


# ------------------------------------------------------------------ live session integration


class _TileDiffClient:
    """Offline fake Windows client emitting media + media.frame.meta with `diff_tiles`."""

    def __init__(self, *, mode: str = "drive", capabilities: list[str] | None = None):
        self.commands: list[str] = []
        self.answers: list[str] = []
        self.session = Session(Config(provider="fake:scripted", decider="local", stt="none"), self)
        self.session.modes = {"drive", "background"}
        self.session.mode = mode
        self.session.platform = "windows"
        self.session.capabilities = set(capabilities if capabilities is not None else ["ax.query", "vision.tile_grid"])
        self._seq = 0
        self._on_command = None
        self.command_at: float | None = None

    async def push_frame(
        self,
        jpeg: bytes,
        *,
        ts: float,
        captured: float | None = None,
        changed_rect: list[int] | None = None,
        diff_tiles: list[list[int]] | None = None,
        diff_tile_overflow: bool | None = None,
        tile_diff_ratio: float | None = None,
        tile_rgb_diff_ratio: float | None = None,
        tile_grid: str | None = None,
    ) -> int:
        self._seq += 1
        seq = self._seq
        self.session.media(HEADER.pack(1, ts, seq) + jpeg)
        meta: dict = {
            "seq": seq,
            "width": 1920,
            "height": 1080,
            "display": 1,
            "scale": 1.0,
            "captured": ts if captured is None else captured,
        }
        if changed_rect is not None:
            meta["changed_rect"] = changed_rect
        if diff_tiles is not None:
            meta["diff_tiles"] = diff_tiles
        if diff_tile_overflow is not None:
            meta["diff_tile_overflow"] = diff_tile_overflow
        if tile_grid is not None:
            meta["tile_grid"] = tile_grid
        if tile_diff_ratio is not None:
            meta["tile_diff_ratio"] = tile_diff_ratio
        if tile_rgb_diff_ratio is not None:
            meta["tile_rgb_diff_ratio"] = tile_rgb_diff_ratio
        await self.session.receive(json.dumps({"type": "media.frame.meta", "data": meta}))
        return seq

    async def send(self, raw: str):
        msg = json.loads(raw)
        d = msg["data"]
        if msg["type"] == "live.transcript":
            self.answers.append(d["text"])
        if msg["type"] == "confirm.request":
            await self.session.receive(
                json.dumps(
                    {
                        "type": "confirm.reply",
                        "data": {"confirm_id": d["confirm_id"], "approved": True},
                    }
                )
            )
            return
        if msg["type"] != "computer.commands":
            return
        for item in d["cmds"]:
            self.commands.append(item["line"])
            at = self.command_at if self.command_at is not None else 10.0 + len(self.commands)
            result = {"cmd_id": item["cmd_id"], "ok": True, "at": at}
            await self.session.receive(json.dumps({"type": "computer.command.results", "data": {"results": [result]}}))
            if self._on_command is not None:
                asyncio.create_task(self._on_command(item["line"], at, len(self.commands)))


def test_calculator_single_digit_confirms_without_jpeg_decode(monkeypatch):
    """Positive control: clicking button '1' on a 1920x1080 screen where only a tiny remote
    Calculator digit '1' changes confirms immediately via client diff_tiles."""
    brain_host.as_brain_host(monkeypatch, "windows")

    async def run():
        client = _TileDiffClient()
        s = client.session
        base_img = _solid_img(1920, 1080, (240, 240, 240))
        digit_img = base_img.copy()
        ImageDraw.Draw(digit_img).rectangle((1440, 180, 1452, 216), fill=(20, 20, 20))
        j_base = _make_jpeg(base_img)
        j_digit = _make_jpeg(digit_img)

        adapter = _StubAdapter(["click 500 700\n", "done typed 1\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.35)

        def _forbid(*_a, **_kw):
            raise AssertionError("legacy ROI/tile diff must not run when diff_tiles metadata is present")

        monkeypatch.setattr("freefall.live.qwen_direct.check_frame_roi_mutation", _forbid)
        monkeypatch.setattr(agent.diff_detector, "frame_change_ratio", _forbid)

        async def on_cmd(_line: str, at: float, _n: int):
            # Unrelated corner clock tick arrives first -> must be ignored.
            await client.push_frame(
                j_base,
                ts=at + 0.02,
                captured=at + 0.01,
                changed_rect=[1860, 1040, 36, 14],
                diff_tiles=[[31 * 32 + 31, 96, 180, 36, 14]],
                diff_tile_overflow=False,
            )
            # Tiny remote Calculator digit "1" arrives -> confirms immediately!
            await client.push_frame(
                j_digit,
                ts=at + 0.05,
                captured=at + 0.04,
                changed_rect=[1440, 180, 12, 36],
                diff_tiles=[[5 * 32 + 24, 144, 220, 12, 36]],
                diff_tile_overflow=False,
            )

        client._on_command = on_cmd
        await agent.start()
        try:
            await client.push_frame(
                j_base, ts=1.0, changed_rect=[0, 0, 1920, 1080], diff_tiles=[], diff_tile_overflow=True
            )
            await agent._run_utterance(bytes(640))
            assert client.commands == ["click 960 756"]
            assert agent._unconfirmed == ""
            assert client.answers == ["typed 1"]
        finally:
            await agent.close()

    asyncio.run(run())


def test_first_time_corner_clock_change_does_not_verify_or_block_acked_click(monkeypatch):
    """A corner clock tick is not click evidence. A new model decision may click again."""
    brain_host.as_brain_host(monkeypatch, "windows")

    async def run():
        client = _TileDiffClient()
        s = client.session
        base_img = _solid_img(1920, 1080, (240, 240, 240))
        corner_img = base_img.copy()
        ImageDraw.Draw(corner_img).rectangle((1900, 4, 1911, 14), fill=(20, 20, 20))
        j_base = _make_jpeg(base_img)
        j_corner = _make_jpeg(corner_img)

        adapter = _StubAdapter(["click 500 500\n", "click 500 500\n", "done stopped\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.18)

        async def on_cmd(_line: str, at: float, _n: int):
            # Inject a brand-new, never-learned top-right corner tick strictly AFTER ack.
            await client.push_frame(
                j_corner,
                ts=at + 0.02,
                captured=at + 0.01,
                changed_rect=[1900, 4, 11, 10],
                diff_tiles=[[31, 110, 220, 11, 10]],
                diff_tile_overflow=False,
            )

        client._on_command = on_cmd
        await agent.start()
        try:
            await client.push_frame(
                j_base, ts=1.0, changed_rect=[0, 0, 1920, 1080], diff_tiles=[], diff_tile_overflow=True
            )
            await agent._run_utterance(bytes(640))
            assert client.commands == ["click 960 540"] * 2
            assert "dispatched_no_visual_change" in adapter.turn_texts[1]
            assert agent.stats["auto_inspect_steps"] == 1
        finally:
            await agent.close()

    asyncio.run(run())


def test_grid_drift_neither_overrides_later_tiles_nor_changes_true_overflow():
    tracker = PixelDiffTracker()
    click = (500, 500)
    frame = _frame_with_diff(2, tiles=[], overflow=True)
    frame.meta["tile_rgb_diff_ratio"] = 1 / 1024
    assert tracker.classify_change([frame], now=1, click_norm=click) is None
    assert tracker.classify_change([frame], now=1) == (True, True)
    edge = _frame_with_diff(3, tiles=[(31, 40, 200, 12, 10)])
    assert tracker.classify_change([frame, edge], now=1, click_norm=click) == (False, False)
    frame.meta["diff_tiles"] = [(i, 20, 60, 5, 4) for i in range(32)]
    assert tracker.classify_change([frame], now=1, click_norm=click) == (True, True)


def test_unlocated_grid_drift_only_verifies_a_change_at_the_click(monkeypatch):
    """An empty overflow list can mean that only consecutive wire grids differed."""
    brain_host.as_brain_host(monkeypatch, "windows")

    async def run(tile, receipt):
        client = _TileDiffClient()
        s = client.session
        adapter = _StubAdapter(["click 500 500\n", "click 500 500\n", "done stopped\n"])
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.12)

        async def show(level, stamp, ratio, overflow):
            image = _solid_img(color=(140, 140, 140))
            x, y = tile % 32, tile // 32
            image.paste((level,) * 3, (x * 60, y * 1080 // 32, (x + 1) * 60, (y + 1) * 1080 // 32))
            grid = bytearray([140] * 3072)
            grid[tile * 3 : tile * 3 + 3] = bytes([level]) * 3
            await client.push_frame(
                _make_jpeg(image),
                ts=stamp,
                tile_grid=base64.b64encode(grid).decode("ascii"),
                diff_tiles=[],
                diff_tile_overflow=overflow,
                tile_diff_ratio=ratio,
                tile_rgb_diff_ratio=ratio,
            )

        async def after_click(_line, at, n):
            if n == 1:
                await show(131, at + 0.1, 1 / 1024, True)

        client._on_command = after_click
        await agent.start()
        try:
            # Each step is within 12 of the local baseline, but the last two
            # emitted frames differ by 20 in exactly one tile.
            await show(140, 1.0, 1.0, True)
            await show(151, 2.0, 0.0, False)
            await agent._run_utterance(bytes(640))
            # Delivery was acknowledged. A second model decision may click again,
            # but an unrelated change must not verify the first click.
            assert client.commands == ["click 960 540"] * 2
            assert receipt in adapter.turn_texts[1]
        finally:
            await agent.close()

    asyncio.run(run(31, "dispatched_no_visual_change"))
    asyncio.run(run(16 * 32 + 16, "dispatched_check_new_frame"))


def test_late_pre_action_frame_is_never_used_as_post_action_evidence(monkeypatch):
    """P2 regression: when a post-action blinking caret frame (captured=1.6 > client_at=1.5)
    is followed by an out-of-order late pre-action frame (captured=1.2 < client_at=1.5),
    the late pre-action frame must neither replace `changed` nor confirm the click."""
    brain_host.as_brain_host(monkeypatch, "windows")

    async def run():
        client = _TileDiffClient()
        client.command_at = 1.5
        s = client.session
        base_img = _solid_img(1920, 1080, (240, 240, 240))
        caret_img = base_img.copy()
        ImageDraw.Draw(caret_img).rectangle((300, 340, 302, 360), fill=(20, 20, 20))
        late_pre_img = base_img.copy()
        ImageDraw.Draw(late_pre_img).rectangle((940, 520, 980, 560), fill=(40, 120, 220))
        j_base = _make_jpeg(base_img)
        j_caret = _make_jpeg(caret_img)
        j_late_pre = _make_jpeg(late_pre_img)

        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), heartbeat_s=0.18)

        async def on_cmd(_line: str, at: float, _n: int):
            # Post-action frame with only an isolated remote blinking caret -> rejected.
            await client.push_frame(
                j_caret,
                ts=at + 0.12,
                captured=1.6,
                diff_tiles=[[10 * 32 + 5, 40, 200, 2, 20]],
                diff_tile_overflow=False,
            )
            # Out-of-order higher-seq frame captured BEFORE the action (1.2 < 1.5) with
            # big change at click point -> MUST be ignored as pre-action!
            await client.push_frame(
                j_late_pre,
                ts=at + 0.14,
                captured=1.2,
                diff_tiles=[[16 * 32 + 16, 500, 220, 40, 40]],
                diff_tile_overflow=False,
            )

        client._on_command = on_cmd
        await agent.start()
        try:
            await client.push_frame(j_base, ts=1.0, captured=1.0, diff_tiles=[], diff_tile_overflow=True)
            raw = s.ring.newest()
            assert raw is not None
            cmd = ActionCommand(verb="click", args={"x": 500, "y": 500}, raw="click 500 500")
            rcpt, _ctrl = await agent._dispatch_dsl(cmd, raw, raw.t)
            assert rcpt != "dispatched_check_new_frame"
            assert agent._last_action_pixel_changed is False
        finally:
            await agent.close()

    asyncio.run(run())


def test_session_frame_meta_refines_changed_flag_and_respects_adjacent_tile_ratios():
    """P2 regression: empty diff_tiles sets changed=False when tile ratios agree, but NEVER
    overrides f.changed=True when adjacent emitted tile ratios (e.g. 140->151->131) are nonzero."""

    async def run():
        client = _TileDiffClient()
        j1 = _make_jpeg(_solid_img(320, 180, (140, 140, 140)))
        j2 = _make_jpeg(_solid_img(320, 180, (151, 151, 151)))
        j3 = _make_jpeg(_solid_img(320, 180, (131, 131, 131)))

        await client.push_frame(j1, ts=1.0, diff_tiles=[], diff_tile_overflow=True)
        # Different JPEG bytes, lossless zero change and zero adjacent ratios -> changed=False.
        await client.push_frame(
            j2, ts=2.0, diff_tiles=[], diff_tile_overflow=False, tile_diff_ratio=0.0, tile_rgb_diff_ratio=0.0
        )
        f2 = client.session.ring.newest()
        assert f2 is not None
        assert f2.changed is False

        # Adjacent emitted frames 151 -> 131 differ by 100% RGB even if local baseline 140
        # reported empty diff_tiles -> must preserve changed=True!
        await client.push_frame(
            j3, ts=3.0, diff_tiles=[], diff_tile_overflow=False, tile_diff_ratio=1.0, tile_rgb_diff_ratio=1.0
        )
        f3 = client.session.ring.newest()
        assert f3 is not None
        assert f3.changed is True

        # Identical JPEG bytes, but client reports lossless changed tile -> changed=True.
        await client.push_frame(j3, ts=4.0, diff_tiles=[[10, 24, 180, 6, 4]], diff_tile_overflow=False)
        f4 = client.session.ring.newest()
        assert f4 is not None
        assert f4.changed is True
        assert f4.meta["diff_tiles"] == [(10, 24, 180, 6, 4)]

    asyncio.run(run())


def test_single_frame_identical_jpeg_with_lossless_diff_tiles_confirms(monkeypatch):
    """P2 regression: when only one post-action frame arrives with lossless diff_tiles
    at the click point whose scaled/quantized JPEG matches raw_frame.jpeg, it must
    confirm cleanly rather than being misclassified as a reverted flash."""
    brain_host.as_brain_host(monkeypatch, "windows")

    async def run():
        client = _TileDiffClient()
        s = client.session
        j_same = _make_jpeg(_solid_img(1920, 1080, (240, 240, 240)), quality=85)
        click_tile = 22 * 32 + 16  # (500, 700)

        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), heartbeat_s=0.2)

        async def on_cmd(_line: str, at: float, _n: int):
            await client.push_frame(
                j_same,
                ts=at + 0.02,
                captured=at + 0.01,
                diff_tiles=[[click_tile, 36, 180, 6, 6]],
                diff_tile_overflow=False,
            )

        client._on_command = on_cmd
        await agent.start()
        try:
            await client.push_frame(j_same, ts=1.0, diff_tiles=[], diff_tile_overflow=True)
            raw = s.ring.newest()
            assert raw is not None
            cmd = ActionCommand(verb="click", args={"x": 500, "y": 700}, raw="click 500 700")
            rcpt, ctrl = await agent._dispatch_dsl(cmd, raw, raw.t)
            assert rcpt == "dispatched_check_new_frame"
            assert ctrl == "observe"
            assert agent._last_action_pixel_changed is True
        finally:
            await agent.close()

    asyncio.run(run())


def test_multi_frame_flash_then_revert_to_raw_jpeg_is_still_rejected(monkeypatch):
    """P2 companion regression: when frame N changes JPEG (hover flash) and frame N+1
    reverts back to raw_frame.jpeg, it MUST still be rejected as a reverted flash."""
    brain_host.as_brain_host(monkeypatch, "windows")

    async def run():
        client = _TileDiffClient()
        s = client.session
        base_img = _solid_img(1920, 1080, (240, 240, 240))
        hover_img = base_img.copy()
        ImageDraw.Draw(hover_img).rectangle((940, 730, 980, 770), fill=(180, 200, 230))
        j_base = _make_jpeg(base_img, quality=85)
        j_hover = _make_jpeg(hover_img, quality=85)
        click_tile = 22 * 32 + 16

        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), heartbeat_s=0.18)

        async def on_cmd(_line: str, at: float, _n: int):
            await client.push_frame(
                j_hover,
                ts=at + 0.01,
                captured=at + 0.005,
                diff_tiles=[[click_tile, 400, 60, 40, 30]],
                diff_tile_overflow=False,
            )
            await client.push_frame(
                j_base,
                ts=at + 0.02,
                captured=at + 0.015,
                diff_tiles=[[click_tile, 400, 60, 40, 30]],
                diff_tile_overflow=False,
            )

        client._on_command = on_cmd
        await agent.start()
        try:
            await client.push_frame(j_base, ts=1.0, diff_tiles=[], diff_tile_overflow=True)
            raw = s.ring.newest()
            assert raw is not None
            cmd = ActionCommand(verb="click", args={"x": 500, "y": 700}, raw="click 500 700")
            rcpt, ctrl = await agent._dispatch_dsl(cmd, raw, raw.t)
            assert (rcpt, ctrl) == ("dispatched_no_visual_change", "observe")
            assert agent._last_action_pixel_changed is False
        finally:
            await agent.close()

    asyncio.run(run())


def test_reverted_hover_flash_with_ambient_clock_never_confirms_as_visual_change(monkeypatch):
    """Hover flash reverting on frame N+1 alongside an ambient clock tick must NOT confirm."""
    brain_host.as_brain_host(monkeypatch, "windows")

    async def run():
        client = _TileDiffClient()
        s = client.session
        base_img = _solid_img(1920, 1080, (240, 240, 240))
        hover_img = base_img.copy()
        ImageDraw.Draw(hover_img).rectangle((940, 730, 980, 770), fill=(180, 200, 230))
        clock_img = base_img.copy()
        ImageDraw.Draw(clock_img).rectangle((1865, 1045, 1900, 1060), fill=(40, 40, 40))

        j_base = _make_jpeg(base_img, quality=85)
        j_hover = _make_jpeg(hover_img, quality=85)
        j_clock = _make_jpeg(clock_img, quality=85)

        click_tile = 22 * 32 + 16
        clock_tile = 31 * 32 + 31

        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), heartbeat_s=0.18)

        async def on_cmd(_line: str, at: float, _n: int):
            await client.push_frame(
                j_hover,
                ts=at + 0.01,
                captured=at + 0.005,
                diff_tiles=[[click_tile, 400, 60, 40, 30]],
                diff_tile_overflow=False,
            )
            await client.push_frame(
                j_clock,
                ts=at + 0.02,
                captured=at + 0.015,
                diff_tiles=[[click_tile, 400, 60, 40, 30], [clock_tile, 96, 180, 35, 15]],
                diff_tile_overflow=False,
            )

        client._on_command = on_cmd
        await agent.start()
        try:
            await client.push_frame(j_base, ts=1.0, diff_tiles=[], diff_tile_overflow=True)
            await client.push_frame(
                j_clock, ts=2.0, diff_tiles=[[clock_tile, 96, 180, 35, 15]], diff_tile_overflow=False
            )
            await client.push_frame(
                j_base, ts=3.0, diff_tiles=[[clock_tile, 96, 180, 35, 15]], diff_tile_overflow=False
            )
            raw = s.ring.newest()
            assert raw is not None
            cmd = ActionCommand(verb="click", args={"x": 500, "y": 700}, raw="click 500 700")
            rcpt, _ctrl = await agent._dispatch_dsl(cmd, raw, raw.t)
            assert rcpt != "dispatched_check_new_frame"
            assert agent._last_action_pixel_changed is False
        finally:
            await agent.close()

    asyncio.run(run())


def test_pixel_diff_resets_on_hold_recovery_and_physical_pointer_tracks_ai_resting_pt(monkeypatch):
    """Learned ambient tiles clear on frame-hold recovery, and _physical_pointer_norm
    tracks _ai_resting_pt when no human pointer is present."""
    brain_host.as_brain_host(monkeypatch, "windows")

    async def run():
        client = _TileDiffClient()
        s = client.session
        s.displays[1] = {"origin": [0, 0], "width_pt": 1920, "height_pt": 1080}
        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), heartbeat_s=0.3)
        await agent.start()
        try:
            j1 = _make_jpeg(_solid_img(1920, 1080, (240, 240, 240)))
            clock_tile = 31 * 32 + 31
            await client.push_frame(j1, ts=1.0, diff_tiles=[], diff_tile_overflow=True)
            await client.push_frame(j1, ts=2.0, diff_tiles=[[clock_tile, 96, 180, 36, 14]], diff_tile_overflow=False)
            await client.push_frame(j1, ts=3.0, diff_tiles=[[clock_tile, 96, 180, 36, 14]], diff_tile_overflow=False)
            assert clock_tile in agent.pixel_diff._ambient

            s.note_frames_held("recovery")
            s.note_frames_held(None)
            await client.push_frame(j1, ts=4.0, diff_tiles=[], diff_tile_overflow=True)
            assert agent.pixel_diff._ambient == {}

            s.pointer_trail.mark_ai_pointer_action(192.0, 108.0)
            raw = s.ring.newest()
            assert raw is not None
            assert agent._normalized_pointer(raw) is None
            assert agent._physical_pointer_norm(raw) == (100, 100)
        finally:
            await agent.close()

    asyncio.run(run())


def test_nav_key_boundary_ignores_ambient_clock_and_degrades_to_no_visual_change(monkeypatch):
    """Arrow key at a boundary while an ambient clock ticks degrades to dispatched_no_visual_change."""
    brain_host.as_brain_host(monkeypatch, "windows")

    async def run():
        client = _TileDiffClient()
        s = client.session
        base_img = _solid_img(1920, 1080, (240, 240, 240))
        clock_img = base_img.copy()
        ImageDraw.Draw(clock_img).rectangle((1865, 1045, 1900, 1060), fill=(40, 40, 40))
        j_base = _make_jpeg(base_img)
        j_clock = _make_jpeg(clock_img)
        clock_tile = 31 * 32 + 31

        agent = s.live = QwenDirectLiveAgent(s, adapter=_StubAdapter([]), heartbeat_s=0.18)

        async def on_cmd(_line: str, at: float, _n: int):
            await client.push_frame(
                j_clock,
                ts=at + 0.02,
                captured=at + 0.01,
                diff_tiles=[[clock_tile, 96, 180, 35, 15]],
                diff_tile_overflow=False,
            )

        client._on_command = on_cmd
        await agent.start()
        try:
            await client.push_frame(j_base, ts=1.0, diff_tiles=[], diff_tile_overflow=True)
            await client.push_frame(
                j_clock, ts=2.0, diff_tiles=[[clock_tile, 96, 180, 35, 15]], diff_tile_overflow=False
            )
            await client.push_frame(
                j_base, ts=3.0, diff_tiles=[[clock_tile, 96, 180, 35, 15]], diff_tile_overflow=False
            )
            raw = s.ring.newest()
            assert raw is not None
            cmd = ActionCommand(verb="key", args={"combo": "right"}, raw="key right")
            rcpt, ctrl = await agent._dispatch_dsl(cmd, raw, raw.t)
            assert rcpt == "dispatched_no_visual_change"
            assert ctrl == "observe"
            assert agent._last_action_pixel_changed is False
        finally:
            await agent.close()

    asyncio.run(run())


def test_e2e_small_click_cycle_triggers_inspect_and_halts_on_live_agent(monkeypatch):
    """End-to-end check on QwenDirectLiveAgent: repeating a small-change click cycle
    (1 -> 2 -> C -> 1 -> 2 -> C) with button-press feedback triggers click_cycle watchdog & halts."""
    brain_host.as_brain_host(monkeypatch, "windows")

    async def run():
        client = _TileDiffClient()
        s = client.session
        base_img = _solid_img(1920, 1080, (240, 240, 240))
        frames_j = []
        for idx in range(12):
            im = base_img.copy()
            ImageDraw.Draw(im).rectangle(
                (1400 + (idx % 4) * 14, 180, 1410 + (idx % 4) * 14, 212),
                fill=(20 + idx * 5, 20, 20),
            )
            frames_j.append(_make_jpeg(im, quality=85))

        cycle_pts = [(300, 600), (400, 600), (600, 300)] * 3
        cycle_script = [f"click {x} {y}\n" for x, y in cycle_pts] + ["done should have halted\n"]
        adapter = _StubAdapter(cycle_script)
        agent = s.live = QwenDirectLiveAgent(s, adapter=adapter, heartbeat_s=0.35, stall_limit=4.0)
        digit_tile = 5 * 32 + 24

        async def on_cmd(_line: str, at: float, n: int):
            px, py = cycle_pts[(n - 1) % len(cycle_pts)]
            btn_tile = int(py * 32 / 1000) * 32 + int(px * 32 / 1000)
            await client.push_frame(
                frames_j[n % len(frames_j)],
                ts=at + 0.02,
                captured=at + 0.01,
                diff_tiles=[[btn_tile, 90, 140, 16, 12], [digit_tile, 120, 210, 12, 32]],
                diff_tile_overflow=False,
            )

        client._on_command = on_cmd
        await agent.start()
        try:
            await client.push_frame(frames_j[0], ts=1.0, diff_tiles=[], diff_tile_overflow=True)
            await agent._run_utterance(bytes(640))
            assert agent.stats["watchdog_fires"] >= 1
            assert agent.stats["stall_halts"] >= 1
            assert "should have halted" not in " ".join(client.answers)
        finally:
            await agent.close()

    asyncio.run(run())
