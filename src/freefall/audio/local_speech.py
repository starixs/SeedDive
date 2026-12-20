"""Speech-to-text on this computer: SenseVoice Small (bundled default, CPU via
sherpa-onnx) and Qwen3-ASR 1.7B (Apple Silicon GPU via mlx-qwen3-asr).

Specs: `sensevoice:small`, `qwen3-asr:1.7b`.
SenseVoice Small ships inside StarDive.dmg and works offline out of the box.
Any model can also be fetched with `stardive speech-model install <spec>`,
pinned to one revision and checked against the SHA-256 hashes below. After
that nothing leaves the machine to transcribe.

Needs the `local-stt` extra (`sherpa-onnx`, `numpy`, and on Apple Silicon
`mlx-qwen3-asr`). StarDive.dmg's brain ships with it (hashed in
scripts/brain-lock.txt) and install.sh adds it on Python 3.12 or 3.13. Nothing
installs Python packages at runtime: only model files are downloaded, each
checked against its SHA-256.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import cache
import hashlib
import importlib
import importlib.metadata
import os
from pathlib import Path
import platform
import shutil
import sys
import tempfile
import threading
import time
from typing import Callable, Iterable

import httpx

RATE = 16_000
THREADS = 4
CHUNK = 1 << 20

DOWNLOAD_HOSTS = ("https://huggingface.co", "https://hf-mirror.com")

UNSUPPORTED = (
    "On-device speech needs Python 3.12 or 3.13; StarDive runs on "
    f"{sys.version_info[0]}.{sys.version_info[1]} here. Install Python 3.13, delete the .venv folder in the StarDive folder, then run: make app"
)

NO_RUNTIME = (
    "On-device speech is not part of this brain (the local-stt extra). StarDive.dmg includes it; "
    "for a source install with Python 3.12 or 3.13, run in the StarDive folder: make app"
)

QWEN_LANG_NAMES = {
    "zh": "Chinese",
    "en": "English",
    "yue": "Cantonese",
    "ja": "Japanese",
    "ko": "Korean",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "it": "Italian",
    "pt": "Portuguese",
    "ru": "Russian",
    "ar": "Arabic",
    "hi": "Hindi",
    "th": "Thai",
    "vi": "Vietnamese",
    "id": "Indonesian",
    "ms": "Malay",
    "tr": "Turkish",
    "nl": "Dutch",
    "sv": "Swedish",
    "da": "Danish",
    "fi": "Finnish",
    "pl": "Polish",
    "cs": "Czech",
    "el": "Greek",
    "hu": "Hungarian",
    "ro": "Romanian",
    "fa": "Persian",
    "fil": "Filipino",
    "mk": "Macedonian",
}


class LocalSpeechError(RuntimeError):
    """The local model cannot run. The message is for the user.

    `detail`: the whole reason, for brain.log, when the message is the short
    line push to talk shows (the app's overlay fits 40 characters)."""

    def __init__(self, message: str, detail: str | None = None):
        super().__init__(message)
        self.detail = detail or message


@dataclass(frozen=True)
class LocalModel:
    folder: str
    repo: str
    revision: str
    files: dict[str, tuple[str, int, str]]  # saved name: (name in the repo, bytes, sha256)
    backend: str  # "sherpa-sensevoice" | "mlx-qwen3-asr"
    languages: tuple[str, ...] = ()  # known language codes; () detects automatically
    platforms: tuple[str, ...] = ()  # () = any platform; else e.g. ("darwin-arm64",)
    bundled: bool = False  # shipped inside StarDive.dmg
    copy_folders: tuple[str, ...] = ()  # alternate folder names in other local apps (e.g. Blurt)


MODELS = {
    "sensevoice:small": LocalModel(
        "sensevoice-small",
        "csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17",
        "2365baeacb507f821a0c8120fcee3d484dba7a07",
        {
            "model.int8.onnx": (
                "model.int8.onnx",
                239233841,
                "c71f0ce00bec95b07744e116345e33d8cbbe08cef896382cf907bf4b51a2cd51",
            ),
            "tokens.txt": (
                "tokens.txt",
                315894,
                "f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc",
            ),
        },
        backend="sherpa-sensevoice",
        languages=("zh", "en", "ja", "ko", "yue"),
        bundled=True,
        copy_folders=("sensevoice",),
    ),
    "qwen3-asr:1.7b": LocalModel(
        "qwen3-asr-1.7b-8bit",
        "mlx-community/Qwen3-ASR-1.7B-8bit",
        "a8379a2e2f9e313c9292cdf1af4055ab56d50d55",
        {
            "chat_template.json": (
                "chat_template.json",
                1161,
                "75a8cfca24f00de72d796fbfed6858fc9614ef3dabd8696684cc3bc03a9c58ff",
            ),
            "config.json": (
                "config.json",
                7188,
                "1b76b3b6c655fc54595da025f7a96474ad9fa86363303fbdd61a7d8483ccfaf7",
            ),
            "generation_config.json": (
                "generation_config.json",
                142,
                "1da527824d81e07118facff437e03f2e24a23311e3bdeb2368973fe77e5f275c",
            ),
            "merges.txt": (
                "merges.txt",
                1671853,
                "8831e4f1a044471340f7c0a83d7bd71306a5b867e95fd870f74d0c5308a904d5",
            ),
            "model.safetensors": (
                "model.safetensors",
                2463307541,
                "bf304b009cc7eca79283056f787b44c952d24ac22cec787b39732bba3c23c13c",
            ),
            "model.safetensors.index.json": (
                "model.safetensors.index.json",
                78968,
                "0a5d0ec11188602242ff81a9969883d0fdeb98cd5d85cd1413089d897c201af5",
            ),
            "preprocessor_config.json": (
                "preprocessor_config.json",
                330,
                "45e120a4eda2c20c5d7f2ea9354e63536bf35e27aa573fb7cdf78017b378770d",
            ),
            "tokenizer_config.json": (
                "tokenizer_config.json",
                12487,
                "4942d005604266809309cabc9f4e9cb89ce855d59b14681fdc0e1cc62ea26c4c",
            ),
            "vocab.json": (
                "vocab.json",
                2776833,
                "ca10d7e9fb3ed18575dd1e277a2579c16d108e32f27439684afa0e10b1440910",
            ),
        },
        backend="mlx-qwen3-asr",
        platforms=("darwin-arm64",),
        copy_folders=("asr/Qwen3-ASR-1.7B-8bit",),
    ),
}
DEFAULT = "sensevoice:small"
BUNDLED_DEFAULT = "sensevoice:small"

BACKEND_REQUIREMENTS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "sherpa-sensevoice": (("sherpa-onnx", "numpy"), ("numpy", "sherpa_onnx")),
    "mlx-qwen3-asr": (("mlx-qwen3-asr", "mlx", "numpy"), ("numpy", "mlx.core", "mlx_qwen3_asr")),
}


def is_local(spec: str) -> bool:
    return spec in MODELS


def platform_key() -> str:
    arch = platform.machine().lower()
    arch = {"amd64": "x86_64", "x64": "x86_64", "aarch64": "arm64"}.get(arch, arch)
    osname = "darwin" if sys.platform == "darwin" else "windows" if sys.platform == "win32" else "linux"
    return f"{osname}-{arch}"


def platform_supported(spec: str) -> bool:
    model = MODELS[spec]
    return not model.platforms or platform_key() in model.platforms


def models_root() -> Path:
    root = os.environ.get("FREEFALL_MODELS_DIR")
    if root:
        return Path(root).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library/Application Support/StarDive/models"
    return Path.home() / ".stardive/models"


def bundled_models_root() -> Path | None:
    """Read-only models directory shipped inside StarDive.app's bundled brain."""
    override = os.environ.get("FREEFALL_BUNDLED_MODELS_DIR")
    if override is not None:
        return Path(override).expanduser() if override.strip() else None
    candidate = Path(sys.prefix).parent / "models"
    return candidate if candidate.is_dir() else None


def model_dir(spec: str) -> Path:
    return models_root() / MODELS[spec].folder


def bundled_model_dir(spec: str) -> Path | None:
    root = bundled_models_root()
    return root / MODELS[spec].folder if root is not None else None


def other_copies() -> list[Path]:
    """Model folders of other local apps that may already hold identical files."""
    if sys.platform == "darwin":
        return [
            Path.home() / ".blurt/models",
            Path.home() / "Library/Application Support/com.pais.handy/models",
        ]
    return [Path.home() / ".blurt/models"]


def python_supported() -> bool:
    """The versions the extra's pins have wheels for (pyproject.toml)."""
    return (3, 12) <= sys.version_info[:2] < (3, 14)


_runtime_lock = threading.Lock()


@cache
def _runtime_imports(backend: str = "sherpa-sensevoice") -> bool:
    """Check once per brain, without loading a model or retrying broken native imports on every utterance."""
    _, modules = BACKEND_REQUIREMENTS[backend]
    try:
        for module in modules:
            importlib.import_module(module)
    except Exception:
        # Native extensions can fail to load even after a complete install.
        return False
    return True


def runtime_available(spec: str | None = None) -> bool:
    """Whether the local speech packages for `spec` (or the base runtime) are installed and can load."""
    if not python_supported():
        return False
    if spec is not None:
        if spec not in MODELS or not platform_supported(spec):
            return False
        backend = MODELS[spec].backend
    else:
        backend = MODELS[DEFAULT].backend
    dists, _ = BACKEND_REQUIREMENTS[backend]
    # pip and uv write INSTALLER last. Avoid importing a partial installation.
    try:
        if not all(importlib.metadata.distribution(d).read_text("INSTALLER") for d in dists):
            return False
    except importlib.metadata.PackageNotFoundError:
        return False
    # Concurrent cache misses can both run the imports. Keep this lock
    # separate because _run already holds the model lock here.
    with _runtime_lock:
        return _runtime_imports(backend)


def _folder_complete(folder: Path | None, model: LocalModel) -> bool:
    if folder is None:
        return False
    return all(
        (folder / n).is_file() and (folder / n).stat().st_size == size for n, (_, size, _) in model.files.items()
    )


def user_installed(spec: str) -> bool:
    """Sizes only: the hashes were checked when the files were written."""
    return _folder_complete(model_dir(spec), MODELS[spec])


def is_bundled(spec: str) -> bool:
    """Whether a verified copy of `spec` ships inside the app bundle."""
    return _folder_complete(bundled_model_dir(spec), MODELS[spec])


def installed(spec: str) -> bool:
    """Whether `spec` is ready on disk (downloaded by the user or bundled)."""
    return user_installed(spec) or is_bundled(spec)


def resolved_model_dir(spec: str) -> Path:
    """Directory to load `spec` from: user copy first, then bundled copy."""
    if user_installed(spec):
        return model_dir(spec)
    bundled = bundled_model_dir(spec)
    if bundled is not None and _folder_complete(bundled, MODELS[spec]):
        return bundled
    return model_dir(spec)


def problem(spec: str) -> str | None:
    """Why this model cannot run now and what to do about it, or None."""
    fix = f"Download it in Settings > Voice, or run: stardive speech-model install {spec}"
    if not python_supported():
        return UNSUPPORTED
    if not platform_supported(spec):
        return f"The speech model {spec} requires Apple Silicon (arm64)."
    if not runtime_available(spec):
        return NO_RUNTIME
    if not installed(spec):
        return f"The speech model {spec} is not downloaded. {fix}"
    return None


def downloaded(exclude: str = "") -> str | None:
    """A speech model on this computer that can run now, other than `exclude`:
    push to talk's fallback when the configured speech-to-text cannot work."""
    for spec in MODELS:
        if spec != exclude and installed(spec):
            if runtime_available(spec):
                return spec
    return None


def _candidate_sources(target: Path, model: LocalModel, remote: str, copies: Iterable[Path]) -> list[Path]:
    folders = (model.folder, *model.copy_folders)
    out = [target]
    for root in copies:
        for folder in folders:
            out.append(root / folder / remote)
    return out


def install(
    spec: str,
    progress: Callable[[float], None] = lambda _: None,
    *,
    copies: Iterable[Path] | None = None,
    http: httpx.Client | None = None,
    dest: Path | None = None,
    hosts: tuple[str, ...] | None = None,
) -> Path:
    """Copy or download the model. A file appears under its name only after
    its hash matched, so a stopped download never looks installed."""
    model = MODELS[spec]
    folder = dest if dest is not None else model_dir(spec)
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise LocalSpeechError(f"Cannot create the speech model folder: {exc.strerror or exc}") from exc
    total = sum(size for _, size, _ in model.files.values())
    done = 0
    client = http or httpx.Client(follow_redirects=True, timeout=httpx.Timeout(30.0))
    # When a caller passes a custom httpx.Client (tests), query only the primary host unless overridden.
    active_hosts = hosts if hosts is not None else (DOWNLOAD_HOSTS[:1] if http is not None else DOWNLOAD_HOSTS)
    extra_copies = list(other_copies() if copies is None else copies)
    try:
        for name, (remote, size, sha) in model.files.items():
            target = folder / name

            # The helper runs within this iteration with these file values.
            def save(chunks: Iterable[bytes], target=target, size=size, sha=sha, done=done) -> bool:
                digest, got = hashlib.sha256(), 0
                fd, temp_path = tempfile.mkstemp(prefix=f"{target.name}.", suffix=".part", dir=folder)
                part = Path(temp_path)
                try:
                    with os.fdopen(fd, "wb") as f:
                        for chunk in chunks:
                            got += len(chunk)
                            if got > size:
                                return False
                            f.write(chunk)
                            digest.update(chunk)
                            progress(min(1.0, (done + got) / total))
                    if digest.hexdigest() != sha:
                        return False
                    part.replace(target)
                    return True
                finally:
                    part.unlink(missing_ok=True)

            def read(path: Path) -> Iterable[bytes]:
                with path.open("rb") as f:
                    while chunk := f.read(CHUNK):
                        yield chunk

            sources = _candidate_sources(target, model, remote, extra_copies)
            try:
                ok = any(p.is_file() and p.stat().st_size == size and save(read(p)) for p in sources)
                if not ok:
                    last_exc: Exception | None = None
                    for idx, host in enumerate(active_hosts):
                        url = f"{host.rstrip('/')}/{model.repo}/resolve/{model.revision}/{remote}"
                        try:
                            with client.stream("GET", url) as resp:
                                resp.raise_for_status()
                                ok = save(resp.iter_bytes(CHUNK))
                            if ok:
                                break
                        except httpx.HTTPStatusError as exc:
                            last_exc = exc
                            # Client errors (404, 403, ...) on primary fail directly unless a mirror can still serve it.
                            if exc.response.status_code < 500 and idx == len(active_hosts) - 1:
                                raise
                            if exc.response.status_code < 500 and http is not None:
                                raise
                        except httpx.HTTPError as exc:
                            last_exc = exc
                    if not ok and last_exc is not None:
                        raise last_exc
            except httpx.HTTPStatusError as exc:
                raise LocalSpeechError(
                    f"Download failed for {name} (HTTP {exc.response.status_code} from Hugging Face)."
                ) from exc
            except httpx.HTTPError as exc:
                raise LocalSpeechError(
                    f"Download failed ({type(exc).__name__}). Check your connection and try again."
                ) from exc
            if not ok:
                raise LocalSpeechError(f"The downloaded file {name} is not the expected one. Try again.")
            done += size
    except OSError as exc:
        raise LocalSpeechError(f"Cannot save the speech model: {exc.strerror or exc}") from exc
    finally:
        if http is None:
            client.close()
    return folder


def remove(spec: str) -> None:
    folder = model_dir(spec)
    had_user_copy = folder.exists()
    try:
        shutil.rmtree(folder)
    except OSError as exc:
        if not (isinstance(exc, FileNotFoundError) and not folder.exists()):
            raise LocalSpeechError(f"Cannot remove the speech model: {exc.strerror or exc}") from exc
    if not had_user_copy and is_bundled(spec):
        raise LocalSpeechError("This speech model is bundled with StarDive and cannot be removed.")


def language(supported: tuple[str, ...]) -> str:
    """The user's first preferred language the model knows, else its first."""
    wanted = [os.environ.get("FREEFALL_SPEECH_LANGUAGE", "")]
    if sys.platform == "darwin":
        try:
            from Foundation import NSLocale

            wanted += list(NSLocale.preferredLanguages())
        except ImportError:
            pass
    wanted.append(os.environ.get("LANG", ""))
    for tag in wanted:
        code = tag.replace("_", "-").split("-")[0].lower()
        if code in supported:
            return code
    return supported[0]


class _SherpaSenseVoice:
    def __init__(self, folder: Path, languages: tuple[str, ...]):
        import sherpa_onnx

        self._sherpa = sherpa_onnx
        self._folder = folder
        self._languages = languages
        self._threads = min(THREADS, os.cpu_count() or 1)
        self._recognizers: dict[str, object] = {}
        # Warm the default auto-detect recognizer now so the first utterance is immediate.
        self._get("auto")

    def _get(self, lang: str):
        rec = self._recognizers.get(lang)
        if rec is None:
            rec = self._sherpa.OfflineRecognizer.from_sense_voice(
                model=str(self._folder / "model.int8.onnx"),
                tokens=str(self._folder / "tokens.txt"),
                num_threads=self._threads,
                use_itn=True,
                language=lang,
            )
            self._recognizers[lang] = rec
        return rec

    def recognize(self, wave, language_hint: str = "") -> str:
        lang = language_hint if language_hint in self._languages else "auto"
        rec = self._get(lang)
        stream = rec.create_stream()
        stream.accept_waveform(RATE, wave)
        rec.decode_stream(stream)
        return str(stream.result.text).strip()

    def close(self) -> None:
        self._recognizers.clear()


class _MlxQwen3Asr:
    """Qwen3-ASR via mlx-qwen3-asr on a dedicated thread (MLX streams are thread-affine)."""

    def __init__(self, folder: Path):
        self._folder = str(folder)
        self._ex = ThreadPoolExecutor(1, thread_name_prefix="mlx-asr")
        self._ex.submit(self._load).result()

    def _load(self) -> None:
        import mlx.core as mx
        import mlx_qwen3_asr
        from mlx_qwen3_asr.load_models import _ModelHolder

        self._mod = mlx_qwen3_asr
        self._mx = mx
        _ModelHolder.get(self._folder, dtype=mx.float16)

    def _decode(self, wave, language_hint: str) -> str:
        lang = QWEN_LANG_NAMES.get(language_hint) if language_hint else None
        result = self._mod.transcribe(wave, model=self._folder, language=lang)
        return str(getattr(result, "text", result) or "").strip()

    def recognize(self, wave, language_hint: str = "") -> str:
        return self._ex.submit(self._decode, wave, language_hint).result()

    def close(self) -> None:
        self._ex.shutdown(wait=False)


class Model:
    def __init__(self, spec: str):
        import numpy as np

        m = MODELS[spec]
        folder = resolved_model_dir(spec)
        self.np, self.spec = np, spec
        if m.backend == "sherpa-sensevoice":
            self._engine = _SherpaSenseVoice(folder, m.languages)
        elif m.backend == "mlx-qwen3-asr":
            self._engine = _MlxQwen3Asr(folder)
        else:
            raise LocalSpeechError(f"Unsupported local speech backend: {m.backend}")

    def transcribe(self, pcm: bytes, rate: int, language_hint: str = "") -> str:
        np = self.np
        wave = np.frombuffer(pcm[: len(pcm) // 2 * 2], np.int16).astype(np.float32) / 32768
        if rate != RATE and len(wave):
            at = np.arange(int(len(wave) * RATE / rate)) * rate / RATE
            wave = np.interp(at, np.arange(len(wave)), wave).astype(np.float32)
        if len(wave) < RATE // 10:
            return ""
        return self._engine.recognize(wave, language_hint)

    def close(self) -> None:
        self._engine.close()


_model: Model | None = None
_lock = threading.Lock()  # one load, and one utterance at a time


def _run(spec: str, pcm: bytes | None, rate: int = RATE, language_hint: str = "") -> str:
    global _model
    with _lock:
        if _model is None or _model.spec != spec:
            if why := problem(spec):
                raise LocalSpeechError(why)
            if _model is not None:
                _model.close()
            _model = None  # free the other one first
            _model = Model(spec)
        return _model.transcribe(pcm, rate, language_hint) if pcm is not None else ""


def preload(spec: str, *, report: Callable[[str], None] | None = None) -> None:
    """Check native imports and load the model off the server startup path."""

    def load():
        try:
            _run(spec, None)
        except LocalSpeechError as exc:
            if report:
                report(str(exc))

    threading.Thread(target=load, name="speech-model", daemon=True).start()


class LocalTranscription:
    def __init__(self, spec: str, language_hint: str = ""):
        self.name = spec
        self.language_hint = language_hint
        self.last_ms = 0.0

    async def warm(self) -> None:
        """Load the model now (seconds), so the first request does not wait."""
        await asyncio.to_thread(_run, self.name, None)

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        t0 = time.perf_counter()
        text = await asyncio.to_thread(_run, self.name, pcm, rate, self.language_hint)
        self.last_ms = (time.perf_counter() - t0) * 1000
        return text
