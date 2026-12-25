import asyncio
import json
import time

import pytest

from freefall.config import Config
from freefall.live.seed_context import INSPECT, inspect_view, session_context
from freefall.server.session import Session
from freefall.types import Frame


class View:
    seq, width, height = 1, 400, 200

    def same_surface(self, frame):
        return frame.meta["display"] == 7 and (frame.width, frame.height) == (800, 400)

    def to_source(self, x, y):
        return x * 2, y * 2


def push(s, display=7):
    return s.ring.push(Frame(b"fixture", 800, 400, s.clock.now(), meta=dict(display=display, meta_received=True)))


BUTTON = dict(role="AXButton", title="保存文件", x=80, y=40, w=40, h=20)


@pytest.fixture
def client():
    s = Session(Config(provider="fake", decider="fake", log_sessions=False))
    s.mode = "drive"
    s.capabilities.add("ax.query")
    s.displays = {7: dict(origin=[-1600, 0], width_pt=1600, height_pt=800), 8: dict(origin=[8888, 0])}
    s.state = dict(
        frontmost_app="Other",
        pointer=dict(x=-1400, y=100),
        ax_focus=dict(role="AXButton", title="PRIVATE", context="PRIVATE"),
    )
    s.state_t = time.monotonic()
    s.memory = "PRIVATE" * 1000
    push(s)
    reply = dict(frame=[800, 400], windows=[[0, 0, 400, 400]], elements=[BUTTON])

    async def request(key, event, timeout, **kwargs):
        assert event == "ax.query" and kwargs == {"query_id": key}
        return reply

    s.request = request
    return s, reply


def test_inspect_chinese_and_layout(client):
    s, reply = client
    assert INSPECT.name == "inspect" and set(INSPECT.parameters["properties"]) == {"query", "limit"}
    reply["elements"].insert(0, dict(BUTTON, title="关闭"))
    result = asyncio.run(inspect_view(s, View(), query="存文", limit=1))
    assert result["controls"] == [dict(role="AXButton", name="保存文件", x=50, y=25)]
    assert result["cursor"] == dict(x=50, y=25)
    assert result["focus_role"] == "AXButton"
    assert result["display_pt"] == [-1600, 0, 1600, 800]
    assert "8888" not in str(result) and "PRIVATE" not in str(result)
    assert "drive" in session_context(s) and "PRIVATE" not in session_context(s)


def test_private_crop_and_unsafe_fields(client):
    s, reply = client
    s.capture_mode, s.target_app = "app", "画板"
    s.ring.newest().meta["region"] = [-1500, 50, 800, 400]
    reply["elements"] = [
        dict(BUTTON, dialog="PRIVATE", ancestor="PRIVATE", value="PRIVATE", help="PRIVATE", id="PRIVATE"),
        dict(BUTTON, role="AXSearchField", placeholder="搜索", value="PRIVATE", title="PRIVATE"),
        *[
            dict(BUTTON, title="PRIVATE", **extra)
            for extra in (
                dict(x=-1),
                dict(x=500),
                dict(x=399),
                dict(x=900),
                dict(y=399),
                dict(x=True),
                dict(role="AXSecureTextField"),
                dict(subrole="AXSecureTextField"),
                dict(hidden=True),
                dict(role="AXTextField"),
                dict(role="AXStaticText"),
                dict(role=[]),
                dict(enabled=False),
            )
        ],
        dict(BUTTON, title="sk-fixture"),
        dict(BUTTON, title="密码"),
        dict(BUTTON, title="令牌 abc"),
    ]
    result = asyncio.run(inspect_view(s, View()))
    assert result["target_app"] == "画板" and result["cursor"] == dict(x=50, y=25)
    assert [c["name"] for c in result["controls"]] == ["保存文件", "搜索"]
    assert all(k not in str(result) for k in ("PRIVATE", "Other"))
    s.state["pointer"]["x"] = -1000
    assert "cursor" not in asyncio.run(inspect_view(s, View()))
    s.target_app = None
    assert asyncio.run(inspect_view(s, View())) == {"error": "stale_view"}


@pytest.mark.parametrize("change", ["switch", "hold", "target", "size", "metadata", "stop"])
def test_reject_late_reply(client, change):
    s, reply = client

    async def delayed(*args, **kwargs):
        await asyncio.sleep(0)
        if change == "switch":
            push(s, 8)
            push(s)
        elif change == "hold":
            s.note_frames_held("PRIVATE")
            s.note_frames_held(None)
            push(s).meta["hold_generation"] = 1
        elif change == "target":
            s.target_app = "Other"
        elif change == "metadata":
            push(s).meta.clear()
        elif change == "stop":
            s._fresh_cutoff = (s.clock.now(), 1)
        else:
            reply["frame"] = [400, 800]
        return reply

    s.request = delayed
    assert asyncio.run(inspect_view(s, View())) == {"error": "stale_view"}


def test_missing_ax_and_boundaries(client):
    s, reply = client
    reply["elements"] = [dict(BUTTON, title="中文" * 32)] * 400
    result = asyncio.run(inspect_view(s, View()))
    assert len(result["controls"]) == 16
    assert len(json.dumps(result, ensure_ascii=False).encode()) < 5000 and len(session_context(s)) < 200
    for args in (dict(limit=True), dict(limit=33), dict(query=[]), dict(query="x" * 81)):
        assert asyncio.run(inspect_view(s, View(), **args)) == {"error": "invalid_arguments"}
    s.capabilities.clear()
    result = asyncio.run(inspect_view(s, View()))
    assert result["controls"] == [] and result["ax"] == "unavailable" and "focus_role" not in result


def test_invalid_geometry_and_obsolete_focus(client):
    s, reply = client
    s.focus_moved_serial = s.serial = 1
    assert "focus_role" not in asyncio.run(inspect_view(s, View()))
    s.state["ax_focus"]["after_cmd"] = "c_²"
    assert "focus_role" not in asyncio.run(inspect_view(s, View()))
    reply["windows"] = [[0, 0, True, 400], [0, 0, 9999, 400]]
    assert not asyncio.run(inspect_view(s, View()))["controls"]
    reply["frame"] = 800
    assert asyncio.run(inspect_view(s, View())) == {"error": "stale_view"}
    reply["frame"] = [800, 400]
    s.ring.newest().meta["region"] = [-100, 0, 800, 400]
    assert asyncio.run(inspect_view(s, View())) == {"error": "stale_view"}


@pytest.mark.parametrize("switch", [False, True])
def test_ax_timeout_does_not_mix_view_metadata(monkeypatch, client, switch):
    from types import SimpleNamespace

    s, _ = client
    now = 100.0
    monkeypatch.setattr("freefall.live.seed_context.time", SimpleNamespace(monotonic=lambda: now))

    async def timeout():
        nonlocal now
        now += 2.05
        if switch:
            push(s, 8)
        return None

    s.ax_query = timeout
    result = asyncio.run(inspect_view(s, View()))
    if switch:
        assert result == {"error": "stale_view"}
    else:
        assert result["latest_view"] == 1 and result["controls"] == [] and result["ax"] == "unavailable"
