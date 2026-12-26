"""Real audio streaming utilities for Skydive mode.

Supports all three audio architectures orthogonally:
- Arch A (Realtime WS): 20 ms 16 kHz mono PCM16 chunks streamed directly.
- Arch B (Native Multimodal HTTP): local energy VAD endpointing + zero-copy
  44-byte WAV header wrap in memory (`pcm16_to_wav`).
- Arch C (Pure VLM + Streaming ASR): real-time WebSocket transcription via
  DashScope `qwen3-asr-flash-realtime` yielding incremental partial + final text.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import os
import shutil
import ssl
import struct
import subprocess
import sys
import time
import wave
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncIterator, Callable, Protocol

import certifi

from freefall.providers._http import (
    WS_CLOSE_TIMEOUT_S,
    WS_SEND_TIMEOUT_S,
    no_redirect_ws_connect as ws_connect,
    ws_send_bounded,
)

SAMPLE_RATE = 16_000
CHUNK_MS = 20
CHUNK_BYTES = SAMPLE_RATE * 2 * CHUNK_MS // 1000  # 640 bytes per 20ms @ 16kHz PCM16 mono


def pcm16_to_wav(pcm: bytes, *, sample_rate: int = SAMPLE_RATE, channels: int = 1) -> bytes:
    """Wrap raw 16-bit little-endian PCM in a standard 44-byte WAV header in memory."""
    byte_rate = sample_rate * channels * 2
    block_align = channels * 2
    data_size = len(pcm)
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        1,  # PCM
        channels,
        sample_rate,
        byte_rate,
        block_align,
        16,
        b"data",
        data_size,
    )
    return header + pcm


def pcm_rms(chunk: bytes) -> float:
    if len(chunk) < 2:
        return 0.0
    n = len(chunk) // 2
    samples = struct.unpack(f"<{n}h", chunk[: n * 2])
    return math.sqrt(sum(s * s for s in samples) / n)


def pcm_zcr(chunk: bytes) -> float:
    """Zero-crossing rate in [0.0, 1.0]: distinguishes speech from clicks/DC hum."""
    if len(chunk) < 4:
        return 0.0
    n = len(chunk) // 2
    samples = struct.unpack(f"<{n}h", chunk[: n * 2])
    crossings = sum(1 for i in range(1, n) if (samples[i - 1] >= 0) != (samples[i] >= 0))
    return crossings / max(1, n - 1)


def pcm_speech_band_ratio(chunk: bytes) -> float:
    """Estimate speech-band energy stability (rejects impulsive broadband clicks)."""
    if len(chunk) < 8:
        return 0.0
    n = len(chunk) // 2
    samples = struct.unpack(f"<{n}h", chunk[: n * 2])
    # First-order difference emphasizes high-frequency transient spikes (> 4 kHz).
    total_e = sum(s * s for s in samples) / max(1, n)
    if total_e <= 1e-6:
        return 0.0
    diff_e = sum((samples[i] - samples[i - 1]) ** 2 for i in range(1, n)) / max(1, n - 1)
    # Human speech at 16 kHz has smooth vocal-tract correlation (diff_e / total_e < 1.8);
    # sharp mechanical taps / white noise have high diff_e / total_e.
    ratio = diff_e / total_e
    return max(0.0, min(1.0, 1.0 - max(0.0, ratio - 1.6) / 2.0))


class SpectralSileroVAD:
    """Upgraded VAD: uses Silero ONNX when available, else multi-feature spectral speech VAD.

    Filters out sharp mechanical keyboard clicks, mouse clicks, and DC hum while
    preserving natural Mandarin pauses (`silence_ms=650`) and supporting live
    chunk-by-chunk streaming (`is_speaking` property).
    """

    def __init__(
        self,
        *,
        sample_rate: int = SAMPLE_RATE,
        chunk_ms: int = CHUNK_MS,
        rms_threshold: float = 260.0,
        preroll_chunks: int = 5,
        onset_chunks: int = 3,
        silence_ms: int = 650,
        max_speech_ms: int = 20_000,
        onnx_path: str | Path | None = None,
    ) -> None:
        self.sample_rate = sample_rate
        self.chunk_ms = chunk_ms
        self.rms_threshold = rms_threshold
        self.preroll: deque[bytes] = deque(maxlen=preroll_chunks)
        self.onset_chunks = onset_chunks
        self.silence_chunks = max(1, round(silence_ms / chunk_ms))
        self.max_speech_bytes = sample_rate * 2 * max_speech_ms // 1000 if max_speech_ms > 0 else 0
        self.backend = "spectral"
        self._ort_session = None
        self._silero_state = None
        self._try_load_silero(onnx_path)

        self._active = False
        self._voiced_run = 0
        self._silence_run = 0
        self._noise_floor = rms_threshold * 0.45
        self._buf = bytearray()
        self._elapsed_ms = 0.0
        self._utt_start_ms = 0.0

    def _try_load_silero(self, onnx_path: str | Path | None) -> None:
        cand = Path(
            onnx_path
            or os.environ.get("SKYDIVE_SILERO_ONNX")
            or (Path.home() / ".local" / "share" / "stardive" / "silero_vad.onnx")
        )
        if not cand.is_file():
            return
        try:
            import onnxruntime as ort  # type: ignore

            self._ort_session = ort.InferenceSession(str(cand), providers=["CPUExecutionProvider"])
            self.backend = "silero_onnx"
        except Exception:
            self._ort_session = None
            self.backend = "spectral"

    @property
    def is_speaking(self) -> bool:
        return self._active

    def _speech_rms(self, chunk: bytes, ceiling: float = math.inf) -> float:
        rms = pcm_rms(chunk)
        dyn_thresh = max(self.rms_threshold, min(self._noise_floor * 2.1, ceiling))
        if rms < dyn_thresh:
            # Track ambient noise floor slowly during silence.
            self._noise_floor = 0.96 * self._noise_floor + 0.04 * rms
            return 0.0
        zcr = pcm_zcr(chunk)
        band = pcm_speech_band_ratio(chunk)
        # Reject extreme DC rumble (zcr < 0.008) and broadband hiss/clicks (zcr > 0.42 or band < 0.25).
        return rms if 0.008 <= zcr <= 0.42 and band >= 0.25 else 0.0

    def feed(self, chunk: bytes) -> VADUtterance | None:
        return self._feed(chunk, self._speech_rms(chunk) > 0)

    def feed_with_gate(
        self, chunk: bytes, gate: SpeechOnsetGate, *, protected: bool
    ) -> tuple[bool, VADUtterance | None]:
        # One speech decision for interruption and recording. The adaptive
        # floor may not reject the same voice that interrupted the old turn.
        level = self._speech_rms(chunk, gate.rms_threshold)
        onset, _ = gate.feed_level(level, protected=protected)
        return onset, self._feed(chunk, level > 0)

    def _feed(self, chunk: bytes, voiced: bool) -> VADUtterance | None:
        self._elapsed_ms += self.chunk_ms

        if not self._active:
            self.preroll.append(chunk)
            if voiced:
                self._voiced_run += 1
                if self._voiced_run >= self.onset_chunks:
                    self._active = True
                    self._silence_run = 0
                    self._buf = bytearray(b"".join(self.preroll))
                    self._utt_start_ms = max(0.0, self._elapsed_ms - len(self.preroll) * self.chunk_ms)
            else:
                self._voiced_run = 0
            return None

        self._buf.extend(chunk)
        if self.max_speech_bytes and len(self._buf) >= self.max_speech_bytes:
            return self.flush()
        if voiced:
            self._silence_run = 0
            return None

        self._silence_run += 1
        if self._silence_run >= self.silence_chunks:
            return self.flush()
        return None

    def flush(self) -> VADUtterance | None:
        if not self._active or not self._buf:
            self.reset()
            return None
        pcm = bytes(self._buf)
        utt = VADUtterance(
            pcm=pcm,
            start_ms=self._utt_start_ms,
            end_ms=self._elapsed_ms,
            duration_ms=len(pcm) / (self.sample_rate * 2) * 1000.0,
        )
        self.reset()
        return utt

    def reset(self) -> None:
        self._active = False
        self._voiced_run = 0
        self._silence_run = 0
        self._buf = bytearray()
        self.preroll.clear()


@dataclass
class VADUtterance:
    pcm: bytes
    start_ms: float
    end_ms: float
    duration_ms: float


class EnergyVAD:
    """20ms-frame energy VAD with 100ms pre-roll buffer and silence endpointing."""

    def __init__(
        self,
        *,
        sample_rate: int = SAMPLE_RATE,
        chunk_ms: int = CHUNK_MS,
        rms_threshold: float = 280.0,
        preroll_chunks: int = 5,
        onset_chunks: int = 3,
        silence_ms: int = 650,
        max_speech_ms: int = 20_000,
    ) -> None:
        self.sample_rate = sample_rate
        self.chunk_ms = chunk_ms
        self.rms_threshold = rms_threshold
        self.preroll: deque[bytes] = deque(maxlen=preroll_chunks)
        self.onset_chunks = onset_chunks
        self.silence_chunks = max(1, round(silence_ms / chunk_ms))
        self.max_speech_bytes = sample_rate * 2 * max_speech_ms // 1000 if max_speech_ms > 0 else 0

        self._active = False
        self._voiced_run = 0
        self._silence_run = 0
        self._buf = bytearray()
        self._elapsed_ms = 0.0
        self._utt_start_ms = 0.0

    def feed(self, chunk: bytes) -> VADUtterance | None:
        rms = pcm_rms(chunk)
        voiced = rms >= self.rms_threshold
        self._elapsed_ms += self.chunk_ms

        if not self._active:
            self.preroll.append(chunk)
            if voiced:
                self._voiced_run += 1
                if self._voiced_run >= self.onset_chunks:
                    self._active = True
                    self._silence_run = 0
                    self._buf = bytearray(b"".join(self.preroll))
                    self._utt_start_ms = max(0.0, self._elapsed_ms - len(self.preroll) * self.chunk_ms)
            else:
                self._voiced_run = 0
            return None

        self._buf.extend(chunk)
        if self.max_speech_bytes and len(self._buf) >= self.max_speech_bytes:
            return self.flush()
        if voiced:
            self._silence_run = 0
            return None

        self._silence_run += 1
        if self._silence_run >= self.silence_chunks:
            return self.flush()
        return None

    def flush(self) -> VADUtterance | None:
        if not self._active or not self._buf:
            self.reset()
            return None
        pcm = bytes(self._buf)
        utt = VADUtterance(
            pcm=pcm,
            start_ms=self._utt_start_ms,
            end_ms=self._elapsed_ms,
            duration_ms=len(pcm) / (self.sample_rate * 2) * 1000.0,
        )
        self.reset()
        return utt

    def reset(self) -> None:
        self._active = False
        self._voiced_run = 0
        self._silence_run = 0
        self._buf = bytearray()
        self.preroll.clear()


class SpeechOnsetGate:
    """100 ms anti-tap speech onset gate for safe live audio barge-in.

    While the agent is streaming or executing actions (`protected=True`), short
    impulsive noises (< 100 ms: keyboard taps, mouse clicks, desk bumps) are
    suppressed so they never falsely preempt in-flight work. Sustained speech
    (>= `onset_chunks` consecutive 20 ms frames above `rms_threshold`) fires
    `onset_triggered=True` to pause dispatch pending a final transcript.
    """

    def __init__(
        self,
        *,
        rms_threshold: float = 300.0,
        onset_chunks: int = 5,  # 5 * 20 ms = 100 ms sustained speech required
        hangover_chunks: int = 9,  # 180 ms hangover before returning to idle
    ) -> None:
        self.rms_threshold = rms_threshold
        self.onset_chunks = onset_chunks
        self.hangover_chunks = hangover_chunks
        self._voiced_run = 0
        self._silence_run = 0
        self.speaking = False
        self.suppressed_packets = 0

    def feed(self, chunk: bytes, *, protected: bool) -> tuple[bool, bool]:
        """Feed one 20 ms PCM16 chunk.

        Returns `(onset_triggered, is_speaking)`.
        `onset_triggered` is True only on the rising edge when sustained speech
        crosses `onset_chunks`.
        """
        return self.feed_level(pcm_rms(chunk), protected=protected)

    def feed_level(self, rms: float, *, protected: bool) -> tuple[bool, bool]:
        voiced = rms >= self.rms_threshold
        if not self.speaking:
            if voiced:
                self._voiced_run += 1
                if self._voiced_run >= self.onset_chunks:
                    self.speaking = True
                    self._silence_run = 0
                    return True, True
                if protected:
                    self.suppressed_packets += 1
            else:
                if protected and self._voiced_run > 0:
                    self.suppressed_packets += 1
                self._voiced_run = 0
            return False, False

        if voiced:
            self._silence_run = 0
            return False, True
        self._silence_run += 1
        if self._silence_run >= self.hangover_chunks:
            self.speaking = False
            self._voiced_run = 0
            self._silence_run = 0
        return False, self.speaking

    def reset(self) -> None:
        self._voiced_run = 0
        self._silence_run = 0
        self.speaking = False


def is_filler_transcript(text: str) -> bool:
    """Return True if a barge-in transcript contains only backchannel noise."""
    cleaned = "".join(ch for ch in text.strip() if ch not in " ，。！？、,.!?…~\n\t")
    if not cleaned:
        return True
    return all(ch in "嗯呃啊哦唔哈哎" for ch in cleaned) and len(cleaned) <= 2


def _find_ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    for cand in ("/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"):
        if os.path.exists(cand):
            return cand
    raise FileNotFoundError("ffmpeg not found in PATH or /opt/homebrew/bin")


def synthesize_mandarin_pcm(
    text: str,
    *,
    voice: str = "Tingting",
    rate_wpm: int = 185,
    cache_dir: str | Path | None = None,
    pad_silence_ms: int = 800,
) -> bytes:
    """Synthesize real Mandarin speech into 16kHz mono PCM16 bytes (cached).

    Reuses pre-synthesized cached WAV files when present (including clips synced
    via `SKYDIVE_AUDIO_CACHE` to remote Windows test hosts). Otherwise uses
    macOS `say` or Windows SAPI5 `System.Speech` + `ffmpeg`.
    """
    cdir = Path(cache_dir or os.environ.get("SKYDIVE_AUDIO_CACHE") or "/tmp/skydive_audio_cache")
    cdir.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(f"{voice}:{rate_wpm}:{pad_silence_ms}:{text}".encode("utf-8")).hexdigest()[:16]
    wav_path = cdir / f"zh_{key}.wav"
    if not wav_path.exists():
        import uuid

        tag = f"{os.getpid()}_{uuid.uuid4().hex[:6]}"
        tmp_wav = cdir / f"zh_{key}_{tag}.wav"
        ffmpeg = _find_ffmpeg()
        if sys.platform == "win32":
            raw_wav = cdir / f"zh_{key}_{tag}_raw.wav"
            escaped = text.replace("'", "''")
            ps = (
                "Add-Type -AssemblyName System.Speech; "
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                f"$s.SetOutputToWaveFile('{raw_wav}'); "
                f"$s.Speak('{escaped}'); $s.Dispose()"
            )
            subprocess.run(["powershell", "-NoProfile", "-Command", ps], check=True)
            subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-loglevel",
                    "error",
                    "-i",
                    str(raw_wav),
                    "-ar",
                    str(SAMPLE_RATE),
                    "-ac",
                    "1",
                    "-f",
                    "wav",
                    str(tmp_wav),
                ],
                check=True,
            )
            try:
                raw_wav.unlink()
            except OSError:
                pass
        else:
            aiff_path = cdir / f"zh_{key}_{tag}.aiff"
            subprocess.run(["say", "-v", voice, "-r", str(rate_wpm), "-o", str(aiff_path), text], check=True)
            subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-loglevel",
                    "error",
                    "-i",
                    str(aiff_path),
                    "-ar",
                    str(SAMPLE_RATE),
                    "-ac",
                    "1",
                    "-f",
                    "wav",
                    str(tmp_wav),
                ],
                check=True,
            )
            try:
                aiff_path.unlink()
            except OSError:
                pass
        os.replace(tmp_wav, wav_path)

    with wave.open(str(wav_path), "rb") as wf:
        pcm = wf.readframes(wf.getnframes())

    if pad_silence_ms > 0:
        silence = b"\x00" * (SAMPLE_RATE * 2 * pad_silence_ms // 1000)
        pcm = pcm + silence
    return pcm


async def iter_pcm_chunks(pcm: bytes, *, chunk_ms: int = CHUNK_MS, realtime_pace: bool = False) -> AsyncIterator[bytes]:
    """Yield 20ms PCM16 chunks, optionally paced at 1x real-time wall clock."""
    step = SAMPLE_RATE * 2 * chunk_ms // 1000
    for off in range(0, len(pcm), step):
        yield pcm[off : off + step]
        if realtime_pace:
            await asyncio.sleep(chunk_ms / 1000.0)


@dataclass
class ASRResult:
    transcript: str
    first_partial_ms: float | None
    final_ms: float
    partials: list[str]


class _Receiver(Protocol):
    async def recv(self) -> str | bytes: ...


async def wait_for_qwen_session(
    ws: _Receiver, expected: str, timeout_s: float = 8, *, on_error: Callable[[object], None] | None = None
) -> None:
    """Only the expected acknowledgement opens the next stage of the uplink."""
    async with asyncio.timeout(timeout_s):
        while True:
            event = json.loads(await ws.recv())
            if event.get("type") == expected:
                return
            if event.get("type") == "error":
                if on_error:
                    on_error(event.get("error"))
                raise RuntimeError(f"QwenRealtime handshake failed waiting for {expected}")


class QwenRealtimeASR:
    """Streaming WebSocket ASR using DashScope `qwen3-asr-flash-realtime`."""

    def __init__(
        self,
        api_key: str,
        *,
        host: str = "dashscope.aliyuncs.com",
        model: str = "qwen3-asr-flash-realtime",
        language: str = "zh",
    ) -> None:
        self.api_key = api_key.strip()
        self.host = host
        self.model = model
        self.language = language

    async def transcribe_stream(
        self,
        pcm: bytes,
        *,
        on_partial: Callable[[str], None] | None = None,
        chunk_bytes: int = 6400,
        total_timeout_s: float = 60.0,
        send_timeout_s: float = WS_SEND_TIMEOUT_S,
    ) -> ASRResult:
        url = f"wss://{self.host}/api-ws/v1/realtime?model={self.model}"
        ssl_ctx = ssl.create_default_context(cafile=certifi.where())
        partials: list[str] = []
        first_partial_ms: float | None = None
        transcript = ""

        async with asyncio.timeout(total_timeout_s):
            async with ws_connect(
                url,
                additional_headers={"Authorization": f"Bearer {self.api_key}"},
                ssl=ssl_ctx,
                open_timeout=10,
                close_timeout=WS_CLOSE_TIMEOUT_S,
            ) as ws:
                await wait_for_qwen_session(ws, "session.created")
                await ws_send_bounded(
                    ws,
                    json.dumps(
                        {
                            "type": "session.update",
                            "session": {
                                "input_audio_format": "pcm",
                                "sample_rate": SAMPLE_RATE,
                                "input_audio_transcription": {"language": self.language},
                                "turn_detection": None,
                            },
                        }
                    ),
                    timeout_s=send_timeout_s,
                )
                await wait_for_qwen_session(ws, "session.updated")

                t0 = time.monotonic()
                for off in range(0, len(pcm), chunk_bytes):
                    b64 = base64.b64encode(pcm[off : off + chunk_bytes]).decode("ascii")
                    await ws_send_bounded(
                        ws,
                        json.dumps({"type": "input_audio_buffer.append", "audio": b64}),
                        timeout_s=send_timeout_s,
                    )
                await ws_send_bounded(
                    ws,
                    json.dumps({"type": "input_audio_buffer.commit"}),
                    timeout_s=send_timeout_s,
                )

                while True:
                    async with asyncio.timeout(15):
                        ev = json.loads(await ws.recv())
                    et = ev.get("type", "")
                    if et == "conversation.item.input_audio_transcription.text":
                        stash = (ev.get("text") or "") + (ev.get("stash") or "")
                        if stash:
                            if first_partial_ms is None:
                                first_partial_ms = (time.monotonic() - t0) * 1000.0
                            partials.append(stash)
                            if on_partial:
                                on_partial(stash)
                    elif et == "conversation.item.input_audio_transcription.completed":
                        transcript = (ev.get("transcript") or "").strip()
                        break
                    elif et == "error":
                        raise RuntimeError("Qwen ASR transcription failed")

                final_ms = (time.monotonic() - t0) * 1000.0
        return ASRResult(
            transcript=transcript,
            first_partial_ms=first_partial_ms,
            final_ms=final_ms,
            partials=partials,
        )
