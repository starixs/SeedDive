"""The base install has no numpy; live voice and speaker helpers must still load."""

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _run_without_numpy(code: str) -> dict:
    script = "import sys\nsys.modules['numpy'] = None\n" + code
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_live_imports_and_injected_vad_run_without_numpy():
    data = _run_without_numpy(
        """
import json
import freefall.live.qwen_direct
import freefall.audio.firered_vad
from freefall.audio.silero import SileroDetector

sizes = []
detector = SileroDetector(probability=lambda samples: sizes.append(len(samples)) or 1.0)
value = detector.feed(b"\\x00\\x20" * 512)
print(json.dumps({"value": value, "sizes": sizes, "backend": detector.backend}))
"""
    )
    assert data == {"value": 1.0, "sizes": [512], "backend": "injected"}


def test_speaker_helpers_report_missing_numpy_without_breaking_empty_store():
    data = _run_without_numpy(
        """
import json
from freefall.audio import speaker_embedding
from freefall.audio.speaker_profile import (
    MemoryProfileBackend,
    MacSpeakerProfileStore,
    SpeakerProfileError,
)

store = MacSpeakerProfileStore(MemoryProfileBackend())
out = {"status": store.status(expected_model_sha256=speaker_embedding.MODEL_SHA256)}
try:
    speaker_embedding.cosine_similarity(b"", b"")
except speaker_embedding.SpeakerModelUnavailableError as exc:
    out["embedding"] = str(exc)
store._backend.write(b"stored")
try:
    store.load(expected_model_sha256=speaker_embedding.MODEL_SHA256)
except SpeakerProfileError as exc:
    out["profile"] = str(exc)
print(json.dumps(out))
"""
    )
    assert data["status"] == "missing"
    assert "numpy" in data["embedding"]
    assert "numpy" in data["profile"]
