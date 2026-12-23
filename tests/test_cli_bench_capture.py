"""Capture benchmark statistics with a scripted clock and synthetic JPEG sizes."""

from types import SimpleNamespace

import pytest

from freefall import cli
from freefall.capture import backends, displays, gate
from freefall.config import Config


@pytest.mark.parametrize("count, grab_ms, jpeg_ms, kb", [(2, 5, 2, 2), (3, 4, 3, 3)])
def test_capture_medians(monkeypatch, capsys, count, grab_ms, jpeg_ms, kb):
    # Start, grab complete, encode complete for each sample, in milliseconds.
    ticks = iter([0, 2, 3, 100, 108, 111, 200, 204, 209])
    sizes = iter([1, 3, 5])
    backend = SimpleNamespace(name="fixture", grab=lambda *_: SimpleNamespace(width=8, height=8))
    monkeypatch.setattr(cli, "_command_config", lambda _: Config(jpeg_quality=80))
    monkeypatch.setattr(cli, "time", SimpleNamespace(perf_counter=lambda: next(ticks) / 1000))
    monkeypatch.setattr(displays, "pick_display", lambda _: None)
    monkeypatch.setattr(backends, "make_backend", lambda *_: backend)
    monkeypatch.setattr(gate, "encode_jpeg", lambda *_: bytes(next(sizes) * 1024))

    assert cli.main(["bench", "-n", str(count)]) == 0
    out = capsys.readouterr().out
    assert f"grab median {grab_ms:.1f} ms" in out
    assert f"jpeg q80 median {jpeg_ms:.1f} ms, {kb} KB" in out


@pytest.mark.parametrize("count", ["0", "-1"])
def test_capture_rejects_empty_sample_before_display_access(monkeypatch, capsys, count):
    monkeypatch.setattr(cli, "_command_config", lambda _: Config())
    monkeypatch.setattr(displays, "pick_display", lambda _: pytest.fail("unexpected display access"))
    assert cli.main(["bench", "capture", "-n", count]) == 2
    assert "-n must be positive" in capsys.readouterr().err
