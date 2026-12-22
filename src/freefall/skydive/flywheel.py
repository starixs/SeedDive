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
import time
import wave
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .audio import SAMPLE_RATE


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
    ) -> None:
        ts_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.episode_id = episode_id or f"ep-{ts_id}"
        self.dir = Path(root_dir).expanduser() / self.episode_id
        self.frames_dir = self.dir / "frames"
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        self.trajectory_path = self.dir / "trajectory.jsonl"
        self.audio_path = self.dir / "audio.wav"
        self.manifest_path = self.dir / "manifest.json"
        self._meta = dict(meta or {})
        self._started_at = time.time()
        self._frame_count = 0
        self._audio_bytes = 0
        self._event_count = 0
        self._pcm_chunks: list[bytes] = []
        self._queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        self._worker: asyncio.Task[None] | None = None
        self._closed = False

    def start(self) -> None:
        if self._worker is None:
            self._worker = asyncio.create_task(self._drain(), name=f"flywheel-{self.episode_id}")

    def record_frame(self, seq: int, ts: float, jpeg: bytes, *, width: int = 0, height: int = 0, tier: str = "cruise") -> None:
        if self._closed:
            return
        self._queue.put_nowait(("frame", (seq, ts, jpeg, width, height, tier)))

    def record_audio(self, ts: float, pcm16: bytes) -> None:
        if self._closed or not pcm16:
            return
        self._queue.put_nowait(("audio", (ts, pcm16)))

    def record_event(self, kind: str, payload: dict[str, Any], *, ts: float | None = None) -> None:
        if self._closed:
            return
        self._queue.put_nowait(("event", FlywheelEvent(ts=ts if ts is not None else time.monotonic(), kind=kind, payload=payload)))

    def _write_line(self, obj: dict[str, Any]) -> None:
        with self.trajectory_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self._event_count += 1

    async def _drain(self) -> None:
        while True:
            kind, data = await self._queue.get()
            if kind == "close":
                break
            if kind == "frame":
                seq, ts, jpeg, w, h, tier = data
                fname = f"f_{seq:06d}.jpg"
                (self.frames_dir / fname).write_bytes(jpeg)
                self._frame_count += 1
                self._write_line(
                    {"ts": round(ts, 4), "kind": "frame", "seq": seq, "file": f"frames/{fname}", "w": w, "h": h, "tier": tier, "bytes": len(jpeg)}
                )
            elif kind == "audio":
                ts, pcm16 = data
                self._pcm_chunks.append(pcm16)
                self._audio_bytes += len(pcm16)
                self._write_line({"ts": round(ts, 4), "kind": "audio", "bytes": len(pcm16), "total_bytes": self._audio_bytes})
            elif kind == "event":
                ev: FlywheelEvent = data
                self._write_line(asdict(ev))

    async def close(self) -> dict[str, Any]:
        if self._closed:
            return self.manifest()
        self._closed = True
        if self._worker is not None:
            self._queue.put_nowait(("close", None))
            await asyncio.gather(self._worker, return_exceptions=True)
            self._worker = None
        else:
            # Synchronous drain if start() was not called (e.g. unit test).
            while not self._queue.empty():
                kind, data = self._queue.get_nowait()
                if kind == "frame":
                    seq, ts, jpeg, w, h, tier = data
                    fname = f"f_{seq:06d}.jpg"
                    (self.frames_dir / fname).write_bytes(jpeg)
                    self._frame_count += 1
                    self._write_line({"ts": round(ts, 4), "kind": "frame", "seq": seq, "file": f"frames/{fname}", "w": w, "h": h, "tier": tier, "bytes": len(jpeg)})
                elif kind == "audio":
                    ts, pcm16 = data
                    self._pcm_chunks.append(pcm16)
                    self._audio_bytes += len(pcm16)
                    self._write_line({"ts": round(ts, 4), "kind": "audio", "bytes": len(pcm16), "total_bytes": self._audio_bytes})
                elif kind == "event":
                    self._write_line(asdict(data))

        if self._pcm_chunks:
            with wave.open(str(self.audio_path), "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(SAMPLE_RATE)
                wf.writeframes(b"".join(self._pcm_chunks))

        m = self.manifest()
        self.manifest_path.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
        return m

    def manifest(self) -> dict[str, Any]:
        return {
            "schema": "stardive-flywheel-v1",
            "episode_id": self.episode_id,
            "started_at": self._started_at,
            "ended_at": time.time(),
            "frames": self._frame_count,
            "audio_bytes": self._audio_bytes,
            "audio_duration_s": round(self._audio_bytes / (SAMPLE_RATE * 2), 3),
            "events": self._event_count,
            "has_audio_wav": self.audio_path.exists(),
            "trajectory": str(self.trajectory_path.name),
            "meta": self._meta,
        }
