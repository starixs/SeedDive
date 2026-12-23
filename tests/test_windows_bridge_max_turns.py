"""Windows bridge surfaces actual turn counts and extensions for max_turns."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

BRIDGE_PATH = Path(__file__).resolve().parents[1] / "clients" / "windows-app" / "bridge.py"


def _load_bridge(monkeypatch):
    stub = SimpleNamespace(
        apps=lambda: [],
        dismissible_dialog=None,
        focus_bound_app=lambda *a, **kw: None,
        prepare_bound_app=lambda *a, **kw: None,
        screens=lambda: [],
        u=SimpleNamespace(),
    )
    monkeypatch.setitem(sys.modules, "native", stub)
    spec = importlib.util.spec_from_file_location("windows_app_bridge", BRIDGE_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_max_turns_notice_formats_plain_and_extended_counts(monkeypatch):
    bridge = _load_bridge(monkeypatch)
    plain = bridge.max_turns_notice("Stopped after 10 turns without finishing")
    assert "10" in plain and "步数上限" in plain
    ext = bridge.max_turns_notice("Stopped after 16 turns (extended 6) without finishing")
    assert "16" in ext and "6" in ext and "延长" in ext
    fallback = bridge.max_turns_notice("")
    assert fallback == bridge.REASONS["max_turns"]


def test_live_problem_and_task_finish_preserve_max_turns_counts(monkeypatch):
    bridge = _load_bridge(monkeypatch)
    msg = bridge.live_problem("max_turns", "Stopped after 14 turns (extended 4) without finishing")
    assert "14" in msg and "4" in msg

    task = bridge.Task()
    task.record = Mock()
    task.problem_code = "max_turns"
    task.failure = bridge.max_turns_notice("Stopped after 12 turns (extended 2) without finishing")
    with pytest.raises(bridge.Failure) as exc:
        task.finish("SD verified\nSD terminal task_stopped\n", 0)
    assert "12" in str(exc.value) and "2" in str(exc.value)
