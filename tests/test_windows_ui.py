"""Private process-pipe tests. No hardware, microphone or paid calls."""

import asyncio
from types import SimpleNamespace

from freefall.server import windows_ui as ui


def test_unowned_sessions_cannot_use_window(monkeypatch):
    monkeypatch.setattr(ui, "_enabled", True)
    assert not ui.attach(SimpleNamespace(platform="windows", owner=False))
    assert not ui.attach(SimpleNamespace(platform="linux", owner=True))


def test_single_use_approval_and_stale_reply(monkeypatch):
    captured = []
    monkeypatch.setattr(ui, "send", lambda event, **data: captured.append((event, data)))

    async def run():
        session = object()
        monkeypatch.setattr(ui, "_session", session)
        task = asyncio.create_task(ui.ask_ui(session, "approve", 1, summary="step"))
        await asyncio.sleep(0)
        key = captured[0][1]["id"]
        ui._receive({"id": "not-pending", "ok": True})
        assert not task.done()
        ui._receive({"id": key, "ok": False})
        ui._receive({"id": key, "ok": True})
        assert not await task
        assert key not in ui._pending
        assert captured[-1] == ("dismiss", {"id": key})
        assert not await ui.ask_ui(session, "approve", 0.005)
        assert not ui._pending

    asyncio.run(run())


def test_cancelled_approval_dismisses_and_ignores_late_yes(monkeypatch):
    events = []
    monkeypatch.setattr(ui, "send", lambda event, **data: events.append((event, data["id"])))

    async def run():
        session = object()
        monkeypatch.setattr(ui, "_session", session)
        task = asyncio.create_task(ui.ask_ui(session, "approve", 60))
        await asyncio.sleep(0)
        key = events[0][1]
        ui._receive({"id": key, "ok": True})
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
        ui._receive({"id": key, "ok": True})
        assert key not in ui._pending
        assert events == [("approve", key), ("dismiss", key)]

    asyncio.run(run())


def test_element_geometry_without_accessible_text(monkeypatch):
    async def ask(session, kind, timeout, **data):
        assert kind == "draw"
        assert data["region"] == [-100, 0, 800, 400]
        assert data["args"] == {"x": 60, "y": 35, "r": 20}
        return True

    monkeypatch.setattr(ui, "ask_ui", ask)
    el = dict(x=40, y=20, w=40, h=30, value="never pass through")
    frame = SimpleNamespace(width=400, height=200, seq=7, meta=dict(region=[-100, 0, 800, 400]))
    cmd = SimpleNamespace(verb="el_point", args=dict(element=el))
    assert asyncio.run(ui.show(None, cmd, frame))


def test_screen_to_frame_for_two_anchors(monkeypatch):
    frame = SimpleNamespace(width=400, height=200, seq=7, meta=dict(region=[-100, 0, 800, 400]))
    session = SimpleNamespace(mode="guide", ring=SimpleNamespace(newest=lambda: frame), _guide_selection=lambda d: d)
    monkeypatch.setenv("STARDIVE_GUIDE_POINTS", "[[0,0],[100,200]]")
    assert ui.selection(session) == {"seq": 7, "points": [{"x": 50, "y": 0}, {"x": 100, "y": 100}]}
    session.mode = "background"
    assert ui.selection(session) is None


def test_transcription_uses_ark_24khz(monkeypatch):
    from freefall.audio.stt import ArkTranscription

    async def check(self, pcm, rate):
        assert len(pcm) == 48000 and rate == 24000
        return "ok"

    monkeypatch.setattr(ArkTranscription, "transcribe", check)
    assert asyncio.run(ui.transcribe("doubao-seed-2-2-turbo-261215", bytes(48000))) == "ok"


def test_transcription_supports_local_sensevoice_offline(monkeypatch):
    from freefall.audio.local_speech import LocalTranscription

    async def check(self, pcm, rate):
        assert self.name == "sensevoice:small" and len(pcm) == 48000 and rate == 24000
        return "本地识别成功"

    monkeypatch.setattr(LocalTranscription, "transcribe", check)
    assert asyncio.run(ui.transcribe("sensevoice:small", bytes(48000))) == "本地识别成功"
