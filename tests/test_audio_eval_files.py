"""Acoustic diagnostics must never break voice shutdown or write through links."""

import json
import os
import stat
from types import SimpleNamespace

from freefall.audio import mic_calibration


def _log(path):
    return mic_calibration.AudioEvalLog(
        path,
        meta=dict(
            mic_uid="synthetic-mic-id",
            device_name="fixture",
            sensitivity_mode="auto",
            calibrated=False,
            vad_backend="offline",
        ),
    )


def test_append_without_unix_only_flags_and_rotate_after_close(tmp_path, monkeypatch):
    # Match the Windows feature set on POSIX runners too.
    portable = SimpleNamespace(**vars(os))
    for name in ("O_NOFOLLOW", "fchmod", "O_NONBLOCK"):
        if hasattr(portable, name):
            delattr(portable, name)
    monkeypatch.setattr(mic_calibration, "os", portable)
    path = tmp_path / "audio-eval.jsonl"
    log = _log(path)
    log.write("window", {"transcript": "never include this"})
    log.write("utterance", {"outcome": "finished", "close_reason": "steady"})
    lines = path.read_text().splitlines()
    assert [json.loads(line)["kind"] for line in lines] == ["window", "utterance"]
    assert all("synthetic-mic-id" not in line and "never include this" not in line for line in lines)
    path.write_bytes(b'{"old":1}\n' * 220_000)
    log.write("window", {})
    assert path.stat().st_size < 2 * 1024**2
    rows = path.read_bytes().splitlines()
    assert json.loads(rows[0]) == {"old": 1}
    assert json.loads(rows[-1])["kind"] == "window"


def test_log_does_not_append_to_another_files_hardlink(tmp_path):
    target = tmp_path / "other"
    target.write_bytes(b"unchanged")
    path = tmp_path / "audio-eval.jsonl"
    os.link(target, path)
    _log(path).write("window", {})
    assert target.read_bytes() == b"unchanged"


def test_log_refuses_symlinks_and_restricts_new_files(tmp_path):
    path = tmp_path / "audio-eval.jsonl"
    target = tmp_path / "other"
    target.write_bytes(b"unchanged")
    if os.name == "posix":
        path.symlink_to(target)
        _log(path).write("window", {})
        assert target.read_bytes() == b"unchanged"
        path.unlink()
    _log(path).write("window", {})
    assert json.loads(path.read_text())["kind"] == "window"
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_audio_log_redacts_windows_account_name(tmp_path, monkeypatch):
    monkeypatch.delenv("USER", raising=False)
    monkeypatch.setenv("USERNAME", "Test-Owner")
    log = _log(tmp_path / "audio-eval.jsonl")
    log.meta["device_name"] = "test-owner headset"
    log.write("window", {})
    assert json.loads(log.path.read_bytes())["device_name"] == "麦克风"
