"""Offline CLI checks against the v1 writer and damaged copies."""

import asyncio
import json
import stat
import sys
from types import SimpleNamespace

import pytest

from freefall.skydive import FlywheelRecorder
from freefall.skydive import __main__ as cli


@pytest.fixture
def episode(tmp_path):
    async def record():
        rec = FlywheelRecorder(tmp_path, meta={"title": "PRIVATE"})
        rec.record_frame(7, 12.04, b"PRIVATE")
        rec.record_audio(12, b"abcd")
        rec.record_audio(12.02, b"abcd")
        rec.record_event("utterance", {"turn": 1, "audio_seq": 2, "text": "PRIVATE"}, ts=12.05)
        rec.record_event("model_start", {"step": 1, "frame_seq": 7}, ts=12.06)
        rec.record_event("first_output", {"ttft_ms": 30.0}, ts=12.09)
        rec.record_event("action", {"verb": "click"}, ts=12.1)
        rec.record_event("receipt", {"status": "ok", "evidence_seq": 8}, ts=12.1)
        rec.record_event("turn_end", {"status": "done"}, ts=12.12)
        rec.record_audio(12.14, b"abcd")
        rec.record_event("barge_in", {"reason": "PRIVATE"}, ts=12.16)
        rec.record_event("takeover", {"scope": "PRIVATE"}, ts=12.18)
        await rec.close()
        return rec.dir

    return asyncio.run(record())


def test_replay(episode, capsys, monkeypatch):
    monkeypatch.setattr(cli, "load_env_file", lambda _: pytest.fail("read credentials"))
    before = {p: p.read_bytes() for p in episode.rglob("*") if p.is_file()}
    assert cli.main(["replay", str(episode)]) == 0
    out, err = capsys.readouterr()
    assert not err
    assert [line.strip() for line in out.splitlines()] == [
        "0ms audio packets=2",
        "40ms frame frame_seq=7",
        "50ms utterance turn=1 audio_seq=2",
        "60ms model_start step=1 frame_seq=7",
        "90ms first_output ttft_ms=30.0",
        "100ms action verb=click",
        "100ms receipt status=ok evidence_seq=8",
        "120ms turn_end status=done",
        "140ms audio packets=1",
        "160ms barge_in",
        "180ms takeover",
    ]
    assert before == {p: p.read_bytes() for p in episode.rglob("*") if p.is_file()}


@pytest.mark.parametrize("damage", ["duplicate", "wrong_seq", "redirect", "lost", "view", "audio", "symlink"])
def test_replay_checks_pinned_evidence_before_reporting_success(tmp_path, capsys, monkeypatch, damage):
    async def record():
        rec = FlywheelRecorder(tmp_path)
        rec.record_audio(1, bytes(640))
        for step in (1, 2):
            rec.record_image("view", step, step, b"source")
            rec.record_event("model_start", {"step": step, "frame_seq": step})
            rec.record_image("evidence", step, step + 1, b"result")
            rec.record_event("receipt", {"step": step, "status": "verified", "evidence_seq": step + 1})
        rec.record_event("turn_end", {"status": "done"})
        await rec.close()
        return rec.dir

    directory = asyncio.run(record())
    assert cli.main(["replay", str(directory)]) == 0
    assert capsys.readouterr().out.count("status=verified") == 2
    path = directory / "trajectory.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    first, last = [item for item in rows if item["kind"] == "evidence"]
    if damage == "duplicate":
        last.update(first)
    elif damage == "wrong_seq":
        last["payload"]["frame_seq"] = 2
    elif damage == "redirect":
        last["payload"]["file"] = "../PRIVATE"
    elif damage == "lost":
        last.update(kind="meta", payload={})
    elif damage == "view":
        (directory / "frames/view_000001.jpg").write_bytes(b"src")
    elif damage == "symlink":
        image = directory / last["payload"]["file"]
        image.unlink()
        try:
            image.symlink_to(directory / first["payload"]["file"])
        except OSError as exc:
            if sys.platform != "win32" or getattr(exc, "winerror", None) != 1314:
                raise
            image.write_bytes(b"result")
            lstat = type(image).lstat

            def fake_lstat(path, *args, **kwargs):
                if path == image:
                    return SimpleNamespace(st_mode=stat.S_IFLNK, st_size=len(b"result"))
                return lstat(path, *args, **kwargs)

            monkeypatch.setattr(type(image), "lstat", fake_lstat)
    else:
        (directory / "audio.wav").write_bytes(bytes(64))
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    assert cli.main(["replay", str(directory)]) == 1
    out, err = capsys.readouterr()
    assert not out and "incomplete" in err and "PRIVATE" not in err


def test_legacy_and_untrusted_strings(tmp_path, capsys):
    async def record():
        rec = FlywheelRecorder(tmp_path)
        rec.record_event("dsl", {"raw": "PRIVATE", "cmds": ["PRIVATE"]}, ts=1)
        rec.record_event("PRIVATE", {"text": "PRIVATE"}, ts=2)
        rec.record_event("receipt", {"verb": "PRIVATE", "status": "PRIVATE", "step": "PRIVATE"}, ts=3)
        await rec.close()
        return rec.dir

    assert cli.main(["replay", str(asyncio.run(record()))]) == 0
    out, err = capsys.readouterr()
    assert not err
    assert [line.strip() for line in out.splitlines()] == [
        "0ms dsl",
        "1000ms other",
        "2000ms receipt step=? verb=? status=?",
    ]


@pytest.mark.parametrize(
    "damage",
    [
        "missing",
        "schema",
        "events",
        "frames",
        "audio_bytes",
        "partial",
        "whole_line",
        "timestamp",
        "null_timestamp",
        "payload",
        "redirect",
    ],
)
def test_bad_recording_fails_without_echoing_input(episode, capsys, damage):
    manifest = episode / "manifest.json"
    log = episode / "trajectory.jsonl"
    data = json.loads(manifest.read_text())
    lines = log.read_bytes().splitlines(keepends=True)
    if damage == "missing":
        manifest.unlink()
    elif damage == "partial":
        log.write_bytes(b"".join(lines[:-1]) + b'{"PRIVATE":')
    elif damage == "whole_line":
        log.write_bytes(b"".join(lines[:-1]))
    elif damage in ("timestamp", "null_timestamp", "payload"):
        lines[-1] = (
            json.dumps(
                {
                    "ts": {"timestamp": float("nan"), "null_timestamp": None}.get(damage, 13),
                    "kind": "PRIVATE",
                    "payload": [] if damage == "payload" else {},
                }
            ).encode()
            + b"\n"
        )
        log.write_bytes(b"".join(lines))
    else:
        if damage == "redirect":
            data["trajectory"] = "../PRIVATE"
        elif damage == "schema":
            data["schema"] = "PRIVATE"
        else:
            data[damage] += 1
        manifest.write_text(json.dumps(data))

    assert cli.main(["replay", str(episode)]) != 0
    out, err = capsys.readouterr()
    assert not out
    assert "incomplete" in err and "PRIVATE" not in err
