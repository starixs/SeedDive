"""Use the configured language for each utterance, including on a warm model."""

import asyncio
import sys
from unittest.mock import MagicMock

import pytest

from freefall.audio import local_speech
from freefall.audio.stt import make_stt
from freefall.config import Config

CANARY = "canary:180m-flash"
PCM = bytes(6400)


@pytest.fixture
def runtime(monkeypatch):
    # A long enough wave for the recognizer, without the optional ONNX dependencies.
    numpy = MagicMock()
    wave = numpy.frombuffer.return_value.astype.return_value.__truediv__.return_value
    wave.__len__.return_value = len(PCM) // 2
    asr = MagicMock()
    asr.load_model.return_value.recognize.return_value = "test"
    monkeypatch.setitem(sys.modules, "numpy", numpy)
    monkeypatch.setitem(sys.modules, "onnx_asr", asr)
    monkeypatch.setitem(sys.modules, "onnxruntime", MagicMock())
    monkeypatch.setattr(local_speech, "_model", None)
    monkeypatch.setattr(local_speech, "problem", lambda _: None)
    monkeypatch.setenv("FREEFALL_SPEECH_LANGUAGE", "en")
    return asr


def recognize(spec, code):
    stt = make_stt(spec, Config(stt_language=code))
    return asyncio.run(stt.transcribe(PCM, local_speech.RATE))


@pytest.mark.parametrize(
    "code,expected", [("fr-FR", "fr"), ("ES", "es"), ("de_DE", "de"), ("auto", "en"), ("ja", "en")]
)
def test_canary_uses_supported_language_or_system_default(runtime, code, expected):
    assert recognize(CANARY, code) == "test"
    assert runtime.load_model.return_value.recognize.call_args.kwargs["language"] == expected


def test_preloaded_model_does_not_keep_another_requests_language(runtime):
    local_speech._run(CANARY, None)
    for code in ("fr", "es", "", "fr"):
        recognize(CANARY, code)
    assert runtime.load_model.call_count == 1
    calls = runtime.load_model.return_value.recognize.call_args_list
    assert [call.kwargs["language"] for call in calls] == ["fr", "es", "en", "fr"]


@pytest.mark.parametrize("spec", ["parakeet:v3"])
def test_auto_detecting_models_keep_their_own_language_detection(runtime, spec):
    recognize(spec, "fr")
    assert "language" not in runtime.load_model.return_value.recognize.call_args.kwargs


@pytest.mark.parametrize("spec", ["whisper:small", "whisper:turbo"])
@pytest.mark.parametrize("code,expected", [("zh-CN", "zh"), ("fr-FR", "fr"), ("EN", "en")])
def test_whisper_passes_configured_stt_language(runtime, spec, code, expected):
    assert recognize(spec, code) == "test"
    assert runtime.load_model.return_value.recognize.call_args.kwargs["language"] == expected


@pytest.mark.parametrize("spec", ["whisper:small", "whisper:turbo"])
@pytest.mark.parametrize("code", ["", "auto"])
def test_whisper_auto_language_omits_explicit_language(runtime, spec, code):
    assert recognize(spec, code) == "test"
    assert "language" not in runtime.load_model.return_value.recognize.call_args.kwargs


def test_whisper_constrained_language_detection_avoids_nocaptions(monkeypatch):
    import numpy as np

    tokens = {
        "<|endoftext|>": 50257,
        "<|startoftranscript|>": 50258,
        "<|en|>": 50259,
        "<|zh|>": 50260,
        "<|ja|>": 50261,
        "<|translate|>": 50262,
        "<|transcribe|>": 50263,
        "<|nocaptions|>": 50266,
        "<|notimestamps|>": 50267,
    }
    vocab_size = 50270

    class FakeWhisperBackend:
        def __init__(self):
            self._tokens = tokens
            self._transcribe_input = np.array([[50258, 50257, 50263, 50267]], dtype=np.int64)
            self._detect_lang_input = np.array([[50258]], dtype=np.int64)
            self.decoded_prompts = []

        def _encode(self, waveforms, waveforms_len):
            return waveforms

        def _create_state(self):
            return {}

        def _decode(self, input_tokens, state, encoding):
            logits = np.full((len(input_tokens), 1, vocab_size), -10.0, dtype=np.float32)
            # Simulate Whisper scoring <|nocaptions|> highest overall, while <|zh|> wins among languages.
            logits[:, 0, tokens["<|nocaptions|>"]] = 9.5
            logits[:, 0, tokens["<|en|>"]] = 2.0
            logits[:, 0, tokens["<|zh|>"]] = 6.0
            return logits, state

        def _decoding(self, encoding, input_tokens, max_length=448):
            self.decoded_prompts.append(input_tokens.copy())
            return input_tokens

        def _decode_tokens(self, seq):
            if seq[1] == tokens["<|zh|>"]:
                return type("Res", (), {"text": "打开设置"})()
            return type("Res", (), {"text": ""})()

        def recognize_batch(self, waveforms, waveforms_len, /, **kwargs):
            language = kwargs.get("language")
            input_tokens = np.repeat(self._transcribe_input, len(waveforms), axis=0)
            if language:
                input_tokens[:, 1] = self._tokens[f"<|{language}|>"]
            else:
                # Unconstrained bug: picks <|nocaptions|>
                input_tokens[:, 1] = tokens["<|nocaptions|>"]
            return map(self._decode_tokens, self._decoding(waveforms, input_tokens))

    class FakeAdapter:
        def __init__(self):
            self.asr = FakeWhisperBackend()
            self.seen_waves = []

        def recognize(self, wave, *, sample_rate=16000, **kwargs):
            self.seen_waves.append(wave.copy())
            batch = wave[None, :]
            lens = np.array([len(wave)], dtype=np.int64)
            return next(self.asr.recognize_batch(batch, lens, **kwargs)).text

    adapter = FakeAdapter()
    fake_onnx_asr = MagicMock()
    fake_onnx_asr.load_model.return_value = adapter
    monkeypatch.setitem(sys.modules, "onnx_asr", fake_onnx_asr)
    monkeypatch.setitem(sys.modules, "onnxruntime", MagicMock())
    monkeypatch.setattr(local_speech, "_model", None)
    monkeypatch.setattr(local_speech, "problem", lambda _: None)

    # Quiet -45 dBFS sine wave (1 second at 16 kHz)
    t = np.arange(local_speech.RATE, dtype=np.float32) / local_speech.RATE
    amp = 10 ** (-45.0 / 20.0) * np.sqrt(2.0)
    quiet_pcm = np.clip(amp * np.sin(2 * np.pi * 440 * t) * 32768, -32768, 32767).astype(np.int16).tobytes()

    auto_stt = make_stt("whisper:small", Config(stt_language=""))
    assert asyncio.run(auto_stt.transcribe(quiet_pcm, local_speech.RATE)) == "打开设置"
    assert adapter.asr.decoded_prompts[-1][0, 1] == tokens["<|zh|>"]
    # Quiet speech at -45 dBFS was lifted toward Whisper's -20 dBFS target without clipping.
    lifted = adapter.seen_waves[-1]
    assert lifted.dtype == np.float32
    lifted_rms = float(np.sqrt(np.mean(lifted * lifted)))
    assert 0.08 <= lifted_rms <= 0.12
    assert float(np.max(np.abs(lifted))) <= 0.901

    # Unsupported language code falls back cleanly instead of crashing.
    unknown_stt = make_stt("whisper:small", Config(stt_language="zz"))
    assert asyncio.run(unknown_stt.transcribe(quiet_pcm, local_speech.RATE)) == "打开设置"

    # Pure silence is never boosted.
    silence_pcm = bytes(local_speech.RATE * 2)
    asyncio.run(auto_stt.transcribe(silence_pcm, local_speech.RATE))
    assert float(np.max(np.abs(adapter.seen_waves[-1]))) == 0.0
