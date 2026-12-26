"""Test-only input for CLI runs. Keep the real startup policy, never hook the desktop."""

from types import SimpleNamespace

from freefall.act.quartz import RecordingBackend


def record_cli_input(monkeypatch, recorder=None):
    if recorder is None:
        recorder = RecordingBackend()
    monkeypatch.setattr("freefall.act.backend.live_backend", lambda: recorder)

    def monitor(*args, **kwargs):
        return SimpleNamespace(start=lambda: True, stop=lambda: None, idle_for=lambda: 999.0, error=None)

    monkeypatch.setattr("freefall.act.interrupt.UserInputMonitor", monitor)
    return recorder
