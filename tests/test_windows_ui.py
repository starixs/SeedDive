"""Private process-pipe tests. No hardware, microphone or paid calls."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from freefall.server import windows_ui as ui


def test_unowned_sessions_cannot_use_window(monkeypatch):
    monkeypatch.setattr(ui, "_enabled", True)
    assert not ui.attach(SimpleNamespace(platform="windows", owner=False))
    assert not ui.attach(SimpleNamespace(platform="linux", owner=True))


def test_desktop_confirmations_default_on_and_owned_only(monkeypatch):
    monkeypatch.setattr(ui, "_enabled", True)
    monkeypatch.setattr(ui, "_loop", None)
    monkeypatch.setattr(ui, "_session", None)
    monkeypatch.delenv("STARDIVE_CONFIRM_RISKY", raising=False)

    async def run():
        owned = SimpleNamespace(platform="windows", owner=True, confirmations=True)
        assert ui.attach(owned) and owned.confirmations
        monkeypatch.setenv("STARDIVE_CONFIRM_RISKY", "0")
        other = SimpleNamespace(platform="windows", owner=False, confirmations=True)
        assert not ui.attach(other) and other.confirmations
        assert ui.attach(owned) and not owned.confirmations

    asyncio.run(run())


def test_single_use_approval_and_stale_reply(monkeypatch):
    captured = []
    marks = []
    monkeypatch.setattr(ui, "timeline_mark", lambda stage, **kw: marks.append((stage, kw)))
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
        assert marks == [
            ("confirmation_wait", {}),
            ("confirmation_end", {"reason": "denied"}),
            ("confirmation_wait", {}),
            ("confirmation_end", {"reason": "timeout"}),
        ]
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
        assert data["shape"] == shape
        assert data["args"] == {
            "x": 60,
            "y": 35,
            "r": 20,
            "element": {"x": 40, "y": 20, "w": 40, "h": 30},
        }
        return True

    monkeypatch.setattr(ui, "ask_ui", ask)
    el = dict(x=40, y=20, w=40, h=30, value="never pass through", label="private label")
    frame = SimpleNamespace(width=400, height=200, seq=7, meta=dict(region=[-100, 0, 800, 400]))
    for shape in ("point", "arrow"):
        cmd = SimpleNamespace(verb=f"el_{shape}", args=dict(element=el))
        assert asyncio.run(ui.show(None, cmd, frame))


def test_transcription_uses_ark_24khz(monkeypatch):
    from freefall.audio.stt import ArkTranscription

    async def check(self, pcm, rate):
        assert len(pcm) == 48000 and rate == 24000
        return "ok"

    monkeypatch.setattr(ArkTranscription, "transcribe", check)
    assert asyncio.run(ui.transcribe("doubao-seed-2-2-turbo-261215", bytes(48000))) == "ok"


def test_transcription_uses_official_raixis_model(monkeypatch):
    from freefall.audio.stt import ArkTranscription

    monkeypatch.setenv("STARDIVE_SPEECH_LANGUAGE", "ja")

    async def check(self, pcm, rate):
        assert self.language == "ja"
        assert self.name == "raixis:doubao-seed-2-2-turbo" and rate == 24000
        return "ok"

    monkeypatch.setattr(ArkTranscription, "transcribe", check)
    assert asyncio.run(ui.transcribe("raixis:doubao-seed-2-2-turbo", bytes(48000))) == "ok"


def test_transcription_supports_local_sensevoice_offline(monkeypatch):
    from freefall.audio.local_speech import LocalTranscription

    monkeypatch.setenv("STARDIVE_SPEECH_LANGUAGE", "zh")

    async def check(self, pcm, rate):
        assert self.language_hint == "zh"
        assert self.name == "sensevoice:small" and len(pcm) == 48000 and rate == 24000
        return "本地识别成功"

    monkeypatch.setattr(LocalTranscription, "transcribe", check)
    assert asyncio.run(ui.transcribe("sensevoice:small", bytes(48000))) == "本地识别成功"


def test_windows_speech_reuses_clip_locally_once_after_cloud_failure(monkeypatch):
    from freefall.audio import local_speech
    from freefall.audio.stt import ArkTranscription
    from freefall.providers.base import ProviderError

    calls = []
    clip = bytes(24000)

    async def unavailable(self, pcm, rate):
        calls.append(self.name)
        raise ProviderError("Raixis HTTP 502", status=502)

    async def fallback(self, pcm, rate):
        calls.append(self.name)
        assert pcm is clip and rate == 24000 and self.language_hint == "zh"
        return "测试文字"

    monkeypatch.setenv("STARDIVE_SPEECH_LANGUAGE", "zh")
    monkeypatch.setattr(ArkTranscription, "transcribe", unavailable)
    monkeypatch.setattr(local_speech, "downloaded", lambda exclude: "sensevoice:small")
    monkeypatch.setattr(local_speech.LocalTranscription, "transcribe", fallback)
    model = "raixis:doubao-seed-2-2-turbo"
    assert asyncio.run(ui.transcribe(model, clip)) == "测试文字"
    assert calls == [model, "sensevoice:small"]


def test_windows_ui_receive_forwards_live_text_only_for_open_owner_session(monkeypatch):
    submitted = []

    def accept(text):
        submitted.append(text)
        return True  # Accepted directly, never enqueue a second copy.

    live = SimpleNamespace(submit_text=accept)
    owner_session = SimpleNamespace(_closed=False, owner=True, live=live)
    monkeypatch.setattr(ui, "_session", owner_session)

    ui._receive({"live_text": "  微信  "})
    ui._receive({"live_text": "   "})
    assert submitted == ["微信"]

    # Non-owner or closed sessions must ignore live_text.
    monkeypatch.setattr(ui, "_session", SimpleNamespace(_closed=False, owner=False, live=live))
    ui._receive({"live_text": "浏览器"})
    monkeypatch.setattr(ui, "_session", SimpleNamespace(_closed=True, owner=True, live=live))
    ui._receive({"live_text": "浏览器"})
    assert submitted == ["微信"]


def test_windows_tauri_settings_window_is_capturable():
    conf_path = Path(__file__).resolve().parents[1] / "clients" / "windows-app" / "src-tauri" / "tauri.conf.json"
    conf = json.loads(conf_path.read_text(encoding="utf-8"))
    windows = {w["label"]: w for w in conf["app"]["windows"]}
    # Settings (`main`) must stay capturable so remote streaming / screenshot users
    # can open Settings and toggle floating overlay visibility (#286).
    assert windows["main"]["contentProtected"] is False
    assert windows["island"]["contentProtected"] is True
    assert windows["ink"]["contentProtected"] is True
