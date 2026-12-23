"""Windows offline ASR. Only explicit installs may access the model hosts."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import threading
import time
from pathlib import Path

SMALL = "qwen3-asr:0.6b"
LARGE = "qwen3-asr:1.7b"
DEFAULT = "sensevoice:small"
TOKENIZER = {
    "tokenizer/merges.txt": (1671853, "8831e4f1a044471340f7c0a83d7bd71306a5b867e95fd870f74d0c5308a904d5"),
    "tokenizer/tokenizer_config.json": (12487, "4942d005604266809309cabc9f4e9cb89ce855d59b14681fdc0e1cc62ea26c4c"),
    "tokenizer/vocab.json": (2776833, "ca10d7e9fb3ed18575dd1e277a2579c16d108e32f27439684afa0e10b1440910"),
}
MODELS = {
    SMALL: (
        "csukuangfj2/sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25/resolve/68818b2313fe77bd06f6a7c5068ff3ef59d02b8a",
        {
            "conv_frontend.onnx": (44148281, "d22dc4423e0940e49884e903d2ea2f7e5567c14fc1aed97e4e26d6b8f208ef9e"),
            "encoder.int8.onnx": (182491662, "60748d3e6744a57c9c91e1b17424a6c2990567e8adceb0783940c03ed98fa9d9"),
            "decoder.int8.onnx": (755914231, "4f6885be5959ae26af3089d38ee7972c5fafbeeb1cf8d5e76eab6d8b61ca5771"),
            **TOKENIZER,
        },
    ),
    LARGE: (
        "thieunv/sherpa-onnx-qwen3-asr-1.7B-int8/resolve/69eb686fd94a4a865bb5340a3d6ac0d7f1fec0d5",
        {
            "conv_frontend.onnx": (48080441, "3cb27a9fe94d95c938e476f2012b21aba2ec0bfceef33b0e58acd208946bafdd"),
            "encoder.int8.onnx": (314222162, "a5deedae034ece715de8ed204378d8c77f889af3a60c2566581135e84cced7cd"),
            "decoder.int8.onnx": (2037458645, "c43c853fa6e97d08365cb8a5502b360b595cd43c00dc60e4d8ca7cc18cad460b"),
            **TOKENIZER,
        },
    ),
}


class ModelError(Exception):
    pass


def folder(spec):
    if spec not in (SMALL, LARGE):
        raise ModelError("请重新选择本机语音模型。")
    return Path.home() / ".stardive" / "models" / (spec.replace(":", "-") + "-onnx-int8")


def _matches(path, size):
    return path.is_file() and path.stat().st_size == size


def installed(spec):
    root = folder(spec)
    return all(_matches(root / name, size) for name, (size, _) in MODELS[spec][1].items())


def _valid(path, size, digest):
    if not _matches(path, size):
        return False
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest() == digest


def _download(url, part, size, progress):
    import httpx

    from concurrent.futures import ThreadPoolExecutor

    offset = part.stat().st_size if part.exists() else 0
    chunk = 8 * 1024 * 1024

    def fetch(start):
        end = min(start + chunk, size) - 1
        for attempt in range(3):
            try:
                with client.stream("GET", url, headers={"Range": f"bytes={start}-{end}"}) as response:
                    response.raise_for_status()
                    if response.status_code == 206:
                        if response.headers.get("content-range") != f"bytes {start}-{end}/{size}":
                            raise ModelError("模型下载范围异常，请重试。")
                    elif start or end + 1 != size:
                        raise ModelError("下载源不支持分段下载，请检查网络后重试。")
                    data = bytearray()
                    for block in response.iter_bytes(512 * 1024):
                        data.extend(block)
                        if len(data) > end - start + 1:
                            raise ModelError("模型大小不符，请重试。")
                    if len(data) == end - start + 1:
                        return data
            except httpx.HTTPError:
                pass
            time.sleep(attempt + 1)
        raise ModelError("下载中断，请检查 Hugging Face 连接。再次点击可续传。")

    # Write only a contiguous prefix. Limit buffered data even on slow connections.
    with httpx.Client(follow_redirects=True, timeout=45) as client, ThreadPoolExecutor(4) as pool:
        with part.open("ab") as f:
            for base in range(offset, size, 4 * chunk):
                for data in pool.map(fetch, range(base, min(size, base + 4 * chunk), chunk)):
                    f.write(data)
                    progress(f.tell())


def install(spec, progress):
    root = folder(spec)
    repo, files = MODELS[spec]
    root.mkdir(parents=True, exist_ok=True)
    total = sum(n for n, _ in files.values())
    done = 0
    for name, (size, digest) in files.items():
        path = root / name
        if not _valid(path, size, digest):
            path.parent.mkdir(parents=True, exist_ok=True)
            part = path.with_suffix(path.suffix + ".part")
            if part.exists() and part.stat().st_size > size:
                part.unlink()
            if shutil.disk_usage(root).free < size - (part.stat().st_size if part.exists() else 0):
                raise ModelError("磁盘空间不足，请清理空间再试。")
            source = os.environ.get("STARDIVE_BLURT_ASR")
            if spec == SMALL and source and _valid(Path(source) / name, size, digest):
                shutil.copyfile(Path(source) / name, part)
            else:
                _download(
                    f"https://huggingface.co/{repo}/{name}", part, size, lambda n, base=done: progress(base + n, total)
                )
            if not _valid(part, size, digest):
                part.unlink(missing_ok=True)
                raise ModelError("模型文件校验失败，请重新下载。")
            part.replace(path)
        done += size
        progress(done, total)


def transcript_text(text):
    # Some ONNX exports include the Qwen language header, even for silence.
    return re.sub(r"^(?:language [^<>\r\n]{1,60})?<asr_text>", "", text.strip()).strip()


class QwenTranscription:
    def __init__(self, spec):
        self.root = folder(spec)
        if not installed(spec):
            raise ModelError("请先在「模型与语音 → 语音」下载所选千问模型。")
        self.lock = threading.Lock()
        self.recognizer = None

    def _load(self):
        import sherpa_onnx as so

        with self.lock:
            if self.recognizer is None:
                self.recognizer = so.OfflineRecognizer.from_qwen3_asr(
                    conv_frontend=str(self.root / "conv_frontend.onnx"),
                    encoder=str(self.root / "encoder.int8.onnx"),
                    decoder=str(self.root / "decoder.int8.onnx"),
                    tokenizer=str(self.root / "tokenizer"),
                    num_threads=min(4, os.cpu_count() or 1),
                )
            return self.recognizer

    async def warm(self):
        await asyncio.to_thread(self._load)

    def _decode(self, pcm, rate):
        import numpy as np

        samples = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768
        recognizer = self._load()
        with self.lock:
            stream = recognizer.create_stream()
            stream.accept_waveform(rate, samples)
            recognizer.decode_stream(stream)
            return transcript_text(stream.result.text)

    async def transcribe(self, pcm, rate):
        return await asyncio.to_thread(self._decode, pcm, rate)


def recognizer(spec, language=""):
    if spec == DEFAULT:
        from .local_speech import LocalTranscription

        return LocalTranscription(DEFAULT, language)
    return QwenTranscription(spec)
