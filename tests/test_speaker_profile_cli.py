import importlib.util
import io
import json
import sys
from types import SimpleNamespace

import pytest

np = pytest.importorskip("numpy")

from freefall import cli  # noqa: E402
from freefall.audio import speaker_embedding as emb  # noqa: E402
from freefall.audio import speaker_profile as profiles  # noqa: E402
from freefall.server import session  # noqa: E402


@pytest.fixture
def store(monkeypatch, tmp_path):
    backend = profiles.MemoryProfileBackend()
    monkeypatch.setattr(profiles, "KeychainProfileBackend", lambda: backend)
    monkeypatch.setattr(session, "_default_mac_speaker_store", profiles.MacSpeakerProfileStore)
    monkeypatch.setenv("FREEFALL_MODELS_DIR", str(tmp_path))
    original = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec", lambda n: True if n == "sherpa_onnx" else original(n))
    return backend


def test_management(store, monkeypatch, capsys, tmp_path):
    def run(*args):
        assert cli.main(["speaker-profile", *args]) == 0
        return json.loads(capsys.readouterr().out)

    assert not run("status")["models_ready"]
    assert session._mac_speaker_encoder(None) is None
    monkeypatch.setattr(emb, "models_ready", lambda root: root == tmp_path)
    monkeypatch.setattr(emb, "_sherpa", lambda: pytest.fail("disabled profile loaded runtime"))

    def encode(self, pcm):
        assert self.root == tmp_path and len(pcm) == 320000
        return np.ones(emb.DIM, dtype=np.float32) / np.sqrt(emb.DIM)

    monkeypatch.setattr(emb.SpeakerEncoder, "enroll_16k", encode)
    for rate in (24000, 16000):
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(bytes(rate * 20))))
        status = run("enroll", "--rate", str(rate))
        assert status["enrolled"] and not status["enabled"]
        assert session._mac_speaker_encoder(None) is None
        assert run("toggle", "on")["enabled"]
    monkeypatch.setattr(emb, "_sherpa", lambda: None)
    assert session._mac_speaker_encoder(None)[1].root == tmp_path
    monkeypatch.setattr(emb, "models_ready", lambda root: False)
    with pytest.raises(emb.SpeakerModelUnavailableError):
        session._mac_speaker_encoder(None)
    assert not run("toggle", "off")["enabled"]
    assert cli.main(["speaker-profile", "toggle", "on"]) == 1
    assert capsys.readouterr().out.startswith("error ")
    store.write(b"bad")
    status = run("status")
    assert status["broken"] and status["error"]
    assert not run("delete")["enrolled"] and store.read() is None


@pytest.mark.parametrize("size", [10, 480001, 768001])
def test_invalid_pcm(store, monkeypatch, capsys, size):
    monkeypatch.setattr(emb, "models_ready", lambda root: True)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(bytes(size))))
    assert cli.main(["speaker-profile", "enroll"]) == 1
    assert capsys.readouterr().out.startswith("error ") and store.read() is None


def test_prepare(store, monkeypatch, capsys):
    monkeypatch.setattr(emb, "prepare_models", lambda root, progress: progress(0.5))
    assert cli.main(["speaker-profile", "prepare"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[:2] == ["progress 0.50", "ready"]
    assert not json.loads(lines[2])["enrolled"]
    monkeypatch.setattr(importlib.util, "find_spec", lambda n: None)
    assert cli.main(["speaker-profile", "prepare"]) == 1
    assert "sherpa-onnx" in capsys.readouterr().out
