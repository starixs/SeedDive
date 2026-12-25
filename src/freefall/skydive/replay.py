"""Read v1 timelines and check local file sizes without playing media or commands."""

import json
import math
import stat
import sys
from itertools import groupby
from pathlib import Path
from typing import TypeGuard

from .dsl import VERBS

_EVENTS = {
    "utterance",
    "model_start",
    "first_output",
    "action",
    "receipt",
    "turn_end",
    "takeover",
    "barge_in",
    "speech_end",
    "screen_wake",
    "dispatch",
    "ack",
    "view",
    "recall",
    "evidence",
}
_STATUSES = {
    "ok",
    "error",
    "skipped_stale_context",
    "skipped_roi_mutated",
    "incomplete",
    "done",
    "asked",
    "max_steps",
    "stuck",
    "timeout",
    "cancelled",
    "verified",
    "unverified",
    "failed",
    "blocked",
    "unknown",
    "dispatched",
}
_FIELDS = (
    "turn",
    "step",
    "source_step",
    "frame_seq",
    "verb",
    "status",
    "evidence_seq",
    "audio_seq",
    "ttft_ms",
    "serial",
    "duration_ms",
)


def _number(value: object) -> TypeGuard[int | float]:
    return (type(value) is int or type(value) is float) and math.isfinite(value) and value >= 0


def _describe(kind: str, payload: dict) -> str:
    if kind not in _EVENTS:
        return kind if kind in {"dsl", "sei", "meta"} else "other"
    parts = [kind]
    for key in _FIELDS:
        if payload.get(key) is None:
            continue
        value = payload[key]
        if key == "verb":
            valid = isinstance(value, str) and value in VERBS
        elif key == "status":
            valid = isinstance(value, str) and value in _STATUSES
        else:
            valid = _number(value) and (key in ("ttft_ms", "duration_ms") or type(value) is int)
        parts.append(f"{key}={value if valid else '?'}")
    return " ".join(parts)


def _check_file(path: Path, size: object) -> None:
    # Only inspect metadata at writer-defined names. No media or command is opened.
    item = path.lstat()
    if not stat.S_ISREG(item.st_mode) or type(size) is not int or item.st_size != size:
        raise ValueError


def _check_image(directory: Path, data: dict, role: str, index: object) -> None:
    if type(index) is not int or index < 0:
        raise ValueError
    name = f"frames/{role}_{index:06d}.jpg"
    if data.get("file") != name or (directory / "frames").is_symlink():
        raise ValueError
    _check_file(directory / name, data.get("bytes"))


def replay(directory: Path) -> int:
    manifest = directory / "manifest.json"
    log = directory / "trajectory.jsonl"
    rows: list[tuple[float, str]] = []
    frames = audio_bytes = 0
    images = {}
    required = []
    location = "manifest.json"
    try:
        if manifest.is_symlink() or not manifest.is_file():
            raise ValueError
        info = json.loads(manifest.read_text(encoding="utf-8"))
        if not isinstance(info, dict) or info.get("schema") != "stardive-flywheel-v1":
            raise ValueError
        if info.get("trajectory") != log.name:
            raise ValueError

        location = "trajectory.jsonl"
        if log.is_symlink() or not log.is_file():
            raise ValueError
        with log.open("rb") as stream:
            for index, line in enumerate(stream, 1):
                location = f"trajectory.jsonl line {index}"
                event = json.loads(line.decode("utf-8"))
                if not line.endswith(b"\n") or not isinstance(event, dict):
                    raise ValueError
                ts, kind = event.get("ts"), event.get("kind")
                if not _number(ts) or not isinstance(kind, str) or not kind:
                    raise ValueError
                if kind == "audio":
                    size = event.get("bytes")
                    if type(size) is not int or size <= 0:
                        raise ValueError
                    audio_bytes += size
                    if event.get("total_bytes") != audio_bytes:
                        raise ValueError
                    label = "audio"
                elif kind == "frame":
                    seq = event.get("seq")
                    if type(seq) is not int or seq < 0:
                        raise ValueError
                    if "pinned_images" in info:
                        _check_image(directory, event, "f", seq)
                    frames += 1
                    label = f"frame frame_seq={seq}"
                else:
                    payload = event.get("payload")
                    if not isinstance(payload, dict):
                        raise ValueError
                    step = payload.get("step")
                    if kind in ("view", "evidence", "recall"):
                        _check_image(directory, payload, kind, step)
                        if (kind, step) in images:
                            raise ValueError
                        images[kind, step] = payload.get("frame_seq")
                    elif kind == "model_start":
                        required.append(("view", step, payload.get("frame_seq")))
                    elif kind == "receipt" and "evidence_seq" in payload:
                        required.append(("evidence", step, payload["evidence_seq"]))
                    label = _describe(kind, payload)
                rows.append((ts, label))

        location = "manifest/trajectory counts"
        counts = {"events": len(rows), "frames": frames, "audio_bytes": audio_bytes}
        if not rows or any(type(info.get(k)) is not int or info[k] != n for k, n in counts.items()):
            raise ValueError
        # A v1 timeline from before per-step pinning may have only capture frames.
        location = "step images"
        if info.get("pinned_images", len(images)) != len(images):
            raise ValueError
        if images:
            for role, step, seq in required:
                if type(step) is not int or type(seq) is not int or images.get((role, step)) != seq:
                    raise ValueError
        if audio_bytes and "wav_bytes" in info:
            location = "audio.wav"
            _check_file(directory / "audio.wav", info["wav_bytes"])
        location = "trajectory timestamps"
        rows.sort(key=lambda row: row[0])
        start = rows[0][0]
        if not math.isfinite((rows[-1][0] - start) * 1000):
            raise ValueError
    except (OSError, ValueError, OverflowError, RecursionError):
        print(f"replay: invalid or incomplete recording ({location})", file=sys.stderr)
        return 1

    for audio, group in groupby(rows, key=lambda row: row[1] == "audio"):
        if audio:
            ts, _ = next(group)
            group = iter([(ts, f"audio packets={1 + sum(1 for _ in group)}")])
        for ts, label in group:
            print(f"{round((ts - start) * 1000):8d}ms {label}")
    return 0
