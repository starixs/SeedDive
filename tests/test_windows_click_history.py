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
