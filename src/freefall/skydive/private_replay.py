"""Private, explicitly requested Skydive recording. No content goes to the ordinary trace."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import time
import wave
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .audio import SAMPLE_RATE
from .flywheel import FlywheelRecorder


def replay_root() -> Path:
    return Path.home() / "Library/Application Support/StarDive/Skydive Replays"


def _select(data, *keys):
    return {
        key: data[key] for key in keys if key in data and isinstance(data[key], (int, float, str, bool, type(None)))
    }


_SECRET = re.compile(
    r"(?i)\b(?:sk-[a-z0-9_-]{16,}|bearer\s+[\w./+=-]{8,}|(?:api[_-]?key|access_token)\s*[:=]\s*[\w./+=-]{8,})"
)


def _clean(text: str) -> str:
    return _SECRET.sub("[已隐藏凭据]", text)


def _save_audio(path: Path, pcm: bytes | bytearray) -> None:
    with wave.open(str(path), "wb") as f:
        f.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        f.writeframes(pcm)


class PrivateReplay(FlywheelRecorder):
    """One stream, one owner-only directory. The inherited writer owns all media and HTML."""

    event_budget = 100_000
    byte_budget = 256 * 1024 * 1024

    def __init__(self, *, model: str, mode: str, capture: str):
        root = replay_root()
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if root.is_symlink() or root.parent.is_symlink():
            raise OSError("replay directory unavailable")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self._template = Path(__file__).with_name("trace.html").read_text(encoding="utf-8")
        self._origin = time.monotonic()
        super().__init__(
            root, episode_id=f"ep-{stamp}-{uuid4().hex}", meta={"model": model, "mode": mode, "capture": capture}
        )
        self._turn = self._step = self._speech = 0
        self._action_id: int | None = None
        self._command_id: str | None = None
        self._asr_lock = asyncio.Lock()
        self._asr: set[asyncio.Task] = set()
        self._rows: list[dict] = []
        self._images: dict[str, str] = {}
        self._buffers: dict[int, bytearray] = {}
        self._audio_start: dict[int, float] = {}
        self._sound_id = 0
        self._last_save = self._origin
        self._damage = ""
        self._part = 1
        self._published = 1
        self._in_turn = False
        self._written = self._entries = 0
        self._last_mic_sample = 0
        self._snapshot("recording")

    def record_image(self, role, step, seq, jpeg):
        super().record_image(role, step, seq, jpeg)
        # Recall metadata belongs to the producer and can span volumes.
        if len(self._view_seqs) > self.event_budget:
            del self._view_seqs[next(iter(self._view_seqs))]

    def detail(self, kind: str, **data) -> None:
        if not self._closed and not self._damage:
            self._queue.put_nowait(("detail", (time.monotonic(), kind, self._turn, self._step, data)))

    def wire(self, socket: int, direction: str, raw: str | bytes) -> None:
        self.detail("wire", socket=socket, direction=direction, raw=raw)

    def record_event(self, kind, payload, *, ts=None):
        if kind in ("utterance", "screen_wake"):
            self._turn, self._step = payload.get("turn", 0), 0
        if kind == "model_start":
            self._step = payload["step"]
            self._action_id = self._command_id = None
        if kind == "action":
            self._action_id = payload.get("action_id")
            self._command_id = None
        super().record_event(kind, payload, ts=ts)
        if kind == "turn_end":
            self._turn = self._step = 0

    def voice(self, pcm: bytes, seq: int | None, *, remaining_bytes: int = 0) -> int:
        self._speech += 1
        self.detail("voice", speech=self._speech, audio_seq=seq, pcm=pcm, remaining_bytes=remaining_bytes)
        if not self._closed and not self._damage:
            job = asyncio.create_task(self._transcribe(self._speech, pcm))
            self._asr.add(job)
            job.add_done_callback(self._asr.discard)
        return self._speech

    async def _transcribe(self, speech, pcm):
        # This copy never enters the model context. Keep the audio even without a bundled recognizer.
        if not any(pcm):
            return
        try:
            from ..audio import local_speech

            spec = local_speech.BUNDLED_DEFAULT
            if not local_speech.is_bundled(spec):
                return
            async with self._asr_lock:
                text = await local_speech.LocalTranscription(spec).transcribe(pcm, SAMPLE_RATE)
            if text:
                self.detail("local_text", speech=speech, text=text)
        except Exception:
            self.detail("local_text", speech=speech, unavailable=True)

    def parsed(self, event) -> None:
        data = {"phase": event.kind, "action_id": event.action_id, "verb": event.verb}
        if event.command:
            data.update(raw=event.command.raw, args=event.command.args)
        if event.delta:
            data["delta"] = event.delta
        if event.reason:
            data["reason"] = event.reason
        self.detail("parsed", **data)

    def command(self, item, reply) -> None:
        if item:
            row = _select(item, "cmd_id", "line", "frame_seq", "seq", "mode", "after_click")
            row["target"] = _select(item.get("target") or {}, "x", "y", "display")
            self._command_id = row.get("cmd_id")
            self.detail("command", action_id=self._action_id, **row)
        else:
            row = _select(reply or {}, "cmd_id", "ok")
            # Dispatch waits for one reply at a time. Local clients may omit the id,
            # including a no-ack timeout, so retain the id used by the request.
            row.setdefault("cmd_id", self._command_id)
            if not reply:
                row["status"] = "no_ack"
            elif reply.get("error"):
                from ..live.seed_trace import error_code

                row["error"] = error_code(reply["error"])
            if reply and type(reply.get("at")) in (int, float):
                row["client_at"] = reply["at"]
            observed = (reply or {}).get("observed")
            if isinstance(observed, dict):
                row["observed"] = _select(
                    observed, "screen_x", "screen_y", "via", "verified", "role", "display", "ax_result", "text_target"
                )
            self.detail("client_ack", action_id=self._action_id, **row)
            self._command_id = None

    def _append(self, ts: float, kind: str, **fields):
        self._rows.append({"at": round((ts - self._origin) * 1000, 2), "kind": kind, **fields})

    def _write_line(self, obj: dict) -> None:
        super()._write_line(obj)
        kind = obj["kind"]
        if kind == "audio":
            # Full per-packet timing remains in the v1 trajectory. Keep a seek table in the viewer.
            if self._audio_bytes >= self._last_mic_sample + 16000 or not self._last_mic_sample:
                self._append(obj["ts"], "mic", **_select(obj, "audio_seq", "client_ts", "total_bytes", "bytes"))
                self._last_mic_sample = self._audio_bytes
        elif kind == "frame":
            self._append(obj["ts"], kind, **_select(obj, "seq", "file", "w", "h", "tier", "bytes"))
        elif kind != "sei":
            self._append(obj["ts"], kind, **obj.get("payload", {}))

    def _flush_audio(self, socket: int) -> dict:
        pcm = self._buffers.pop(socket, None)
        if not pcm:
            return {}
        self._sound_id += 1
        name = f"sent-{self._sound_id:04d}.wav"
        _save_audio(self.audio_path.parent / name, pcm)
        return {
            "file": name,
            "bytes": len(pcm),
            "sha256": hashlib.sha256(pcm).hexdigest(),
            "first_ms": self._audio_start.pop(socket),
            "silence": not any(pcm),
        }

    def _wire_fields(self, ts, socket, direction, raw):
        msg = json.loads(raw)
        name = msg["type"]
        result = {"type": name, "direction": direction, "socket": socket}
        result.update(
            _select(msg, "event_id", "response_id", "item_id", "previous_item_id", "output_index", "content_index")
        )
        if direction == "send":
            if name == "input_audio_buffer.append":
                audio = base64.b64decode(msg["audio"], validate=True)
                self._audio_start.setdefault(socket, round((ts - self._origin) * 1000, 2))
                buf = self._buffers.setdefault(socket, bytearray())
                result.update(offset=len(buf), bytes=len(audio))
                buf.extend(audio)
            elif name in ("input_audio_buffer.clear", "input_audio_buffer.commit"):
                result.update(self._flush_audio(socket))
            elif name == "input_image_buffer.append":
                image = base64.b64decode(msg["image"], validate=True)
                sha = hashlib.sha256(image).hexdigest()
                if sha not in self._images:
                    path = f"frames/sent_{len(self._images):06d}.jpg"
                    (self.audio_path.parent / path).write_bytes(image)
                    self._images[sha] = path
                result.update(file=self._images[sha], sha256=sha, bytes=len(image))
            elif name == "session.update":
                s = msg["session"]
                result["session"] = {
                    key: s[key]
                    for key in ("modalities", "instructions", "input_audio_format", "turn_detection")
                    if key in s
                }
            elif name == "conversation.item.create":
                item = msg["item"]
                result["item"] = {
                    **_select(item, "role", "type"),
                    "content": [
                        _select(c, "type", "text") for c in item.get("content", []) if c.get("type") == "input_text"
                    ],
                }
        elif name == "conversation.item.created":
            result["item"] = _select(msg.get("item") or {}, "id", "role", "type", "status")
        elif name == "response.text.delta":
            result.update(_select(msg, "delta"))
        elif name == "response.text.done":
            result.update(_select(msg, "text"))
        elif name == "conversation.item.input_audio_transcription.completed":
            result.update(_select(msg, "transcript"))
        elif name == "response.done":
            response = msg.get("response") or {}
            result["status"] = response.get("status")
            if isinstance(response.get("id"), str):
                result["response_id"] = response["id"]
            result["usage"] = _select(response.get("usage") or {}, "input_tokens", "output_tokens", "total_tokens")
        elif name == "error":
            result.update(_select(msg.get("error") or {}, "code"))
        return result

    def _snapshot(self, state: str, *, rotating: bool = False) -> None:
        data = {
            "schema": "skydive-local-v1",
            "state": state,
            "issue": self._damage,
            "id": self.episode_id,
            "started": self._started_at,
            "duration": round((time.monotonic() - self._origin) * 1000),
            "meta": self._meta,
            "mic_ms": round(self._audio_bytes / 32),
            "events": self._rows,
        }
        raw = _clean(json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
        raw = raw.replace("&", r"\u0026").replace("<", r"\u003c").replace(">", r"\u003e")
        directory = self.audio_path.parent
        name = "index.html"
        template = self._template
        if self._part > 1 or rotating:
            if self._part == 1:
                name = "part-0001.html"
            back = "index.html" if self._part == 1 else "../index.html"
            nav = f'<nav class="wrap"><a href="{back}">全部分卷</a> · 第 {self._part} 卷</nav>'
            template = template.replace("<body>", "<body>" + nav, 1)
        tmp = directory / "index.tmp"
        tmp.write_text(template.replace("TRACE_DATA_HERE", raw), encoding="utf-8")
        tmp.chmod(0o600)
        os.replace(tmp, directory / name)
        if self._part > self._published:
            self._publish_contents()
        self._last_save = time.monotonic()

    def _publish_contents(self):
        tmp = self.dir / "index.tmp"
        with tmp.open("w", encoding="utf-8") as out:
            out.write("""<!doctype html><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'">
<title>实测回放</title><h1>实测回放</h1><p>仅本机 · 只读 · 各卷按录制顺序排列</p><ol>""")
            for part in range(1, self._part + 1):
                link = "part-0001.html" if part == 1 else f"part-{part:04d}/index.html"
                out.write(f'<li><a href="{link}">第 {part} 卷</a></li>')
            out.write("</ol>")
        tmp.chmod(0o600)
        os.replace(tmp, self.dir / "index.html")
        self._published = self._part

    def _finish_buffers(self, kind):
        for socket in list(self._buffers):
            data = self._flush_audio(socket)
            self._append(time.monotonic(), kind, socket=socket, **data)
        self._audio_start.clear()

    def _rotate(self):
        self._finish_buffers("audio_fragment")
        self._audio_files.close()
        self.manifest_path.write_text(json.dumps(self.manifest(), ensure_ascii=False), encoding="utf-8")
        self._snapshot("closed", rotating=True)
        self._part += 1
        directory = self.dir / f"part-{self._part:04d}"
        directory.mkdir(mode=0o700)
        self._open_volume(directory)
        self._rows.clear()
        self._images.clear()
        self._written = self._entries = self._last_mic_sample = 0

    def _continues_volume(self, kind, body):
        # The producer queues each pin immediately before its reference. Allow
        # only that one event past the limit, even across writer batches.
        if kind == "detail":
            return body[1] == "end" and (not self._rows or self._rows[-1]["kind"] != "end")
        if kind != "event" or not self._rows:
            return False
        pin = self._rows[-1]
        if pin.get("step") != body.payload.get("step"):
            return False
        if pin["kind"] == "view" and body.kind == "model_start":
            return pin["frame_seq"] == body.payload.get("frame_seq")
        if pin["kind"] == "evidence" and body.kind == "receipt":
            return pin["frame_seq"] == body.payload.get("evidence_seq")
        return False

    def _full(self):
        # Keep ordinary turns together, but bound a turn that never finishes.
        factor = 2 if self._in_turn else 1
        return self._written >= factor * self.byte_budget or self._entries >= factor * self.event_budget

    def _write_batch(self, batch) -> None:
        save = False
        for entry in batch:
            if self._damage:
                break
            kind, body = entry
            if kind == "close":
                break
            if self._full() and not self._continues_volume(kind, body):
                self._rotate()
                save = True
            self._entries += 1
            if kind == "detail":
                ts, event, turn, step, data = body
                if event == "wire":
                    self._written += len(data["raw"])
                    try:
                        data = self._wire_fields(ts, **data)
                    except (TypeError, KeyError, AttributeError, ValueError):
                        data = {"socket": data["socket"], "direction": data["direction"], "type": "invalid"}
                elif event == "voice":
                    self._in_turn = True
                    pcm = data.pop("pcm")
                    self._written += len(pcm)
                    name = f"voice-{data['speech']:04d}.wav"
                    _save_audio(self.audio_path.parent / name, pcm)
                    # A single client packet may span multiple utterances. Seek in the original WAV,
                    # without assuming that the native send time equals the service receive time.
                    end_byte = self._audio_bytes - data.pop("remaining_bytes")
                    data.update(file=name, duration_ms=len(pcm) / 32, mic_end_ms=max(0, end_byte) / 32)
                self._append(ts, event, turn=turn, step=step, **data)
            else:
                if kind == "image":
                    _, role, step, _, image = body
                    self._written += len(image)
                    self._images[hashlib.sha256(image).hexdigest()] = f"frames/{role}_{step:06d}.jpg"
                elif kind == "frame":
                    self._written += len(body[2])
                elif kind == "audio":
                    self._written += len(body[1])
                elif kind == "event":
                    if body.kind in ("utterance", "screen_wake"):
                        self._in_turn = True
                    elif body.kind == "turn_end":
                        self._in_turn = False
                        save = True
                super()._write_batch([entry])
        if batch[-1][0] == "close":
            self._finish_buffers("uncommitted")
        elif save or (not self._damage and time.monotonic() - self._last_save > 5):
            if self._wav is not None:
                self._wav.writeframes(b"")
                self._audio_file.flush()
            self._snapshot("recording")

    async def close(self):
        if self._asr:
            _, pending = await asyncio.wait(self._asr, timeout=1)
            for task in pending:
                task.cancel()
        try:
            manifest = await super().close()
            await asyncio.to_thread(self._snapshot, "closed")
            return manifest
        except (OSError, ValueError, wave.Error):
            # The last atomic snapshot remains usable if the disk filled before the user stopped.
            self._damage = "write_failed"
            return {}
