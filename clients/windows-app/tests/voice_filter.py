"""Offline smoke using four synthetic 24 kHz mono WAVs and pre-fetched, pinned models.

Run with the Windows brain's Python, passing a model directory and a fixture directory.
Fixtures: enroll.wav (12 s), owner.wav and short.wav from voice A, other.wav from voice B.
No user profile, microphone, audio playback or outbound requests.
"""

import sys
import tempfile
import wave
from pathlib import Path

import numpy as np

from freefall.audio import windows_frontend as audio


def sample(folder, name):
    with wave.open(str(folder / (name + ".wav"))) as wav:
        assert (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) == (1, 2, 24000)
        return wav.readframes(12 * 24000)


def stream(mic, pcm):
    gate = audio.LiveInput(mic)
    size = audio.PACKET
    delay = (gate.context + gate.window - 1) * size
    result = b"".join(gate.push(pcm[i : i + size].ljust(size, b"\0")) for i in range(0, len(pcm) + delay + size, size))
    assert not any(result[:delay])
    return result[delay:][: len(pcm)]


def check(models, fixtures, temp):
    audio.HOME = temp
    audio.BUNDLED = models
    for name in ("cam.onnx", "turns.onnx"):
        (temp / name).write_bytes(Path(audio.model(models, name)).read_bytes())
    assert not audio.profile("status")["enrolled"]
    assert not audio.profile("enroll", sample(fixtures, "enroll"))["enabled"]
    protected = (temp / "profile.bin").read_bytes()
    assert len(protected) > 192 * 4
    other = sample(fixtures, "other")
    owner = sample(fixtures, "owner")
    noise = np.random.default_rng(9).normal(0, 64, 24000).astype("<i2").tobytes()
    for enabled in (False, True):
        assert audio.profile("toggle", enabled=enabled)["enabled"] == enabled
        mic = audio.Microphone()
        assert not mic.process(bytes(48000)) and not mic.process(noise)
        assert mic.process(owner)
        assert bool(mic.process(other)) != enabled
        if enabled:
            assert not mic.process(owner + other)
        for name in ("short", "owner", "other"):
            for offset in (0, 4000, 8000, 12000):
                pcm = bytes(offset) + sample(fixtures, name)
                out = stream(mic, pcm)
                loud = np.abs(np.frombuffer(pcm, "<i2")) > 200
                if enabled and name == "other":
                    assert not any(out)
                else:
                    assert np.all(np.frombuffer(out, "<i2")[loud] != 0), (enabled, name, offset)
    assert not audio.profile("delete")["enrolled"]
    assert not (temp / "profile.bin").exists()
    print("PASS offline enrollment, optional gate, silence, noise, mixed speakers and 24 packet alignments")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        check(Path(sys.argv[1]), Path(sys.argv[2]), Path(folder))
