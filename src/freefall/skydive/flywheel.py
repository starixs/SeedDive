"""End-to-end diagnostic data flywheel recorder for StarDive / Skydive.

Synchronizes screen frames (JPEG), uplink 16 kHz audio (WAV), and high-fidelity
action/receipt/SEI trajectory logs (JSONL) into self-contained episode bundles
ready for replay auditing, SFT, and online RL.

All disk writes run on a dedicated async background queue so recording never
blocks live mouse/keyboard dispatch.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import wave
from contextlib import ExitStack
from uuid import uuid4
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from freefall.skydive.audio import SAMPLE_RATE

_log = logging.getLogger(__name__)
DEFAULT_MAX_QUEUE_SIZE = 256


@dataclass
class FlywheelEvent:
    ts: float
    kind: str  # "frame" | "audio" | "dsl" | "receipt" | "barge_in" | "takeover" | "sei" | "meta"
    payload: dict[str, Any] = field(default_factory=dict)


class FlywheelRecorder:
    """Async synchronized episode recorder (video frames + WAV audio + JSONL log)."""

    def __init__(
        self,
        root_dir: str | Path,
        *,
        episode_id: str | None = None,
        meta: dict[str, Any] | None = None,
        max_queue_size: int = DEFAULT_MAX_QUEUE_SIZE,
    ) -> None:
        ts_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.episode_id = episode_id or f"ep-{ts_id}"
        self.dir = Path(root_dir).expanduser() / self.episode_id
        # Reserve the directory atomically, including on repeated benchmark runs.
        try:
            self.dir.mkdir(mode=0o700, parents=True)
        except FileExistsError:
            self.episode_id = f"{self.episode_id}-{uuid4().hex}"
            self.dir = Path(root_dir).expanduser() / self.episode_id
            self.dir.mkdir(mode=0o700, parents=True)
        self._meta = dict(meta or {})
        self._started_at = time.time()
        self._max_queue_size = max(1, int(max_queue_size))
        self._queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=self._max_queue_size)
        self._dropped_records = 0
        self._worker: asyncio.Task[dict[str, Any]] | None = None
        self._closed = False
        self._view_seqs: dict[int, int] = {}
        self._open_volume(self.dir)

    @property
    def dropped_records(self) -> int:
        return self._dropped_records

    def _enqueue(self, item: tuple[str, Any]) -> None:
        while self._queue.full():
            try:
                oldest = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if oldest[0] == "close":
                # Keep close sentinel if already queued.
                self._queue.put_nowait(oldest)
                self._dropped_records += 1
                return
            self._dropped_records += 1
            if self._dropped_records == 1 or self._dropped_records % 64 == 0:
                _log.warning(
                    "flywheel_queue_overflow episode_id=%s dropped_records=%d maxsize=%d",
                    self.episode_id,
                    self._dropped_records,
                    self._max_queue_size,
                )
        self._queue.put_nowait(item)

    def _open_volume(self, directory: Path) -> None:
        self.frames_dir = directory / "frames"
        self.frames_dir.mkdir()
        self.trajectory_path = directory / "trajectory.jsonl"
        self.audio_path = directory / "audio.wav"
        self.manifest_path = directory / "manifest.json"
        self._frame_count = 0
        self._pinned_images = 0
        self._audio_bytes = 0
        self._event_count = 0
        self._audio_files = ExitStack()
        self._wav: wave.Wave_write | None = None

    def start(self) -> None:
        if self._worker is None:
            self._worker = asyncio.create_task(self._drain(), name=f"flywheel-{self.episode_id}")

    def record_frame(
        self, seq: int, ts: float, jpeg: bytes, *, width: int = 0, height: int = 0, tier: str = "cruise"
    ) -> None:
        if self._closed:
            return
        self._enqueue(("frame", (seq, ts, jpeg, width, height, tier)))

    def record_image(self, role: str, step: int, seq: int, jpeg: bytes) -> None:
        """Pin the exact image for a step, independent of capture deduplication."""
        if self._closed:
            return
        if role not in ("view", "recall", "evidence"):
            raise ValueError("unknown image role")
        if role == "view":
            self._view_seqs[step] = seq
        self._enqueue(("image", (time.monotonic(), role, step, {"frame_seq": seq}, jpeg)))

    def record_recall(self, step: int, source_step: int, jpeg: bytes) -> None:
        """History identifies a step, not the client's capture sequence."""
        if self._closed:
            return
        ref = {"source_step": source_step}
        if source_step in self._view_seqs:
            ref["frame_seq"] = self._view_seqs[source_step]
        self._enqueue(("image", (time.monotonic(), "recall", step, ref, jpeg)))

    def record_audio(self, ts: float, pcm16: bytes, *, seq: int | None = None, client_ts: float | None = None) -> None:
        if self._closed or not pcm16:
            return
        self._enqueue(("audio", (ts, pcm16, seq, client_ts)))

    def record_event(self, kind: str, payload: dict[str, Any], *, ts: float | None = None) -> None:
        if self._closed:
            return
        self._enqueue(
            ("event", FlywheelEvent(ts=ts if ts is not None else time.monotonic(), kind=kind, payload=payload))
        )

    def _write_line(self, obj: dict[str, Any]) -> None:
        with self.trajectory_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self._event_count += 1

    async def _drain(self) -> dict[str, Any]:
        try:
            while True:
                batch = [await self._queue.get()]
                while len(batch) < 64 and not self._queue.empty():
                    batch.append(self._queue.get_nowait())
                await asyncio.to_thread(self._write_batch, batch)
                if batch[-1][0] == "close":
                    break
        finally:
            self._closed = True
            self._view_seqs.clear()
            await asyncio.to_thread(self._audio_files.close)

        manifest = await asyncio.to_thread(self.manifest)
        await asyncio.to_thread(
            self.manifest_path.write_text, json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return manifest

    def _write_batch(self, batch: list[tuple[str, Any]]) -> None:
        for kind, data in batch:
            if kind == "frame":
                seq, ts, jpeg, w, h, tier = data
                fname = f"f_{seq:06d}.jpg"
                (self.frames_dir / fname).write_bytes(jpeg)
                self._frame_count += 1
                self._write_line(
                    {
                        "ts": round(ts, 4),
                        "kind": "frame",
                        "seq": seq,
                        "file": f"frames/{fname}",
                        "w": w,
                        "h": h,
                        "tier": tier,
                        "bytes": len(jpeg),
                    }
                )
            elif kind == "image":
                ts, role, step, ref, jpeg = data
                name = f"{role}_{step:06d}.jpg"
                (self.frames_dir / name).write_bytes(jpeg)
                self._pinned_images += 1
                self._write_line(
                    {
                        "ts": ts,
                        "kind": role,
                        "payload": {"step": step, **ref, "file": f"frames/{name}", "bytes": len(jpeg)},
                    }
                )
            elif kind == "audio":
                ts, pcm16, seq, client_ts = data
                if self._wav is None:
                    self._audio_file = self._audio_files.enter_context(self.audio_path.open("wb"))
                    self._wav = self._audio_files.enter_context(wave.open(self._audio_file, "wb"))
                    self._wav.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
                self._wav.writeframesraw(pcm16)
                self._audio_bytes += len(pcm16)
                self._write_line(
                    {
                        "ts": round(ts, 4),
                        "kind": "audio",
                        "bytes": len(pcm16),
                        "total_bytes": self._audio_bytes,
                        "audio_seq": seq,
                        "client_ts": client_ts,
                    }
                )
            elif kind == "event":
                ev: FlywheelEvent = data
                self._write_line(asdict(ev))

    async def close(self) -> dict[str, Any]:
        if not self._closed:
            self._closed = True
            self.start()
            self._enqueue(("close", None))
        # Repeated closes share the worker's result, including any write failure.
        assert self._worker is not None
        return await asyncio.shield(self._worker)

    def manifest(self) -> dict[str, Any]:
        return {
            "schema": "stardive-flywheel-v1",
            "episode_id": self.episode_id,
            "started_at": self._started_at,
            "ended_at": time.time(),
            "frames": self._frame_count,
            "pinned_images": self._pinned_images,
            "wav_bytes": self.audio_path.stat().st_size if self._audio_bytes else 0,
            "audio_bytes": self._audio_bytes,
            "audio_duration_s": round(self._audio_bytes / (SAMPLE_RATE * 2), 3),
            "events": self._event_count,
            "dropped_records": self._dropped_records,
            "has_audio_wav": self.audio_path.exists(),
            "trajectory": str(self.trajectory_path.name),
            "meta": self._meta,
        }
