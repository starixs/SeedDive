"""Drive the standalone planner with generated frames and a recording backend."""

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
from PIL import Image

from freefall import cli, providers
from freefall.act import backend
from freefall.act.quartz import RecordingBackend
from freefall.capture import backends, displays
from freefall.config import Config
from freefall.providers.fake import FakeProvider
from freefall.telemetry import read_run
from freefall.types import DisplayGeometry


@pytest.mark.parametrize("when", ["startup", "between turns", "during turn"])
def test_capture_loss(monkeypatch, tmp_path, capsys, when):
    display = DisplayGeometry(1, 0, 0, 64, 48)
    provider = FakeProvider()
    turns = []
    held = threading.Event()
    retried = threading.Event()
    attempts = failures = 0
    at = {}  # perf_counter of the first failed grab and the key release

    class Recorder(RecordingBackend):
        def post(self, event):
            super().post(event)
            if event.kind == "key_down":
                held.set()
            elif event.kind == "key_up":
                at.setdefault("released", time.perf_counter())

    recorder = Recorder()

    def grab(*_):
        nonlocal attempts, failures
        attempts += 1
        if when == "startup" and attempts == 1:
            raise OSError("starting")
        if held.is_set():
            failures += 1
            if failures > 1:
                retried.set()
            at.setdefault("failed", time.perf_counter())
            raise OSError("display lost")
        color = "gray" if any(e.kind == "mouse_down" for e in recorder.posted) else "black"
        return Image.new("RGB", (64, 48), color)

    async def stream(*args, images, **kwargs):
        turns.append(images[-1].seq)
        if len(turns) == 1 and when != "startup":
            yield "hold shift\n"
            # If capture blindly retries, let the model try the stale click.
            # A busy runner can stall the capture thread for seconds before
            # that grab fails, so this only bounds a hang. How fast held input
            # goes is timed from the failed grab below.
            async with asyncio.timeout(30):
                while len(recorder.posted) < 2 and not retried.is_set():
                    await asyncio.sleep(0.005)
            if when == "between turns":
                return
        yield 'click 10 10\ndone "ok"\n'

    provider.stream = stream
    from test_voice_local import _NoopInputMonitor

    monkeypatch.setattr(providers, "get_provider", lambda *_: provider)
    monkeypatch.setattr(backend, "make_input_backend", lambda live: recorder)
    monkeypatch.setattr("freefall.act.interrupt.UserInputMonitor", _NoopInputMonitor)
    monkeypatch.setattr(displays, "pick_display", lambda _: display)
    monkeypatch.setattr(displays, "cursor_position", lambda: (0, 0))
    monkeypatch.setattr(backends, "make_backend", lambda *_: SimpleNamespace(name="fake", grab=grab))
    cfg = Config(provider="ollama:demo", decider="local", fps=100, runs_dir=str(tmp_path), data_dir=str(tmp_path))
    # A heartbeat while the CLI opens its task store would give the same
    # image a second frame number before the first planner turn.
    cfg.heartbeat_s = cfg.max_seconds
    monkeypatch.setattr(cli, "load_config", lambda *_: cfg)
    rc = cli.main(["run", "--yes-live", "--text", "test"])
    output = capsys.readouterr().out
    assert turns == [1]
    if when == "startup":
        assert rc == 0 and "result: done" in output
        assert any(e.kind == "mouse_down" for e in recorder.posted)
    else:
        assert rc == 1 and "screen capture failed" in output
        assert failures == 1
        assert [(e.kind, e.key) for e in recorder.posted] == [("key_down", "shift"), ("key_up", "shift")]
        # Held input goes as soon as the grab fails, however late a busy runner makes that grab.
        assert at["released"] - at["failed"] < 2.0, at
        log = read_run(next(tmp_path.glob("*.jsonl")))
        assert [e["status"] for e in log if e["type"] == "run_done"] == ["stopped"]
