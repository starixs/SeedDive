"""Packaged brain only. Real pipe and VAD, fake login, no screen, network or real profile."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(sys.executable).parents[2]))
import bridge

CHILD = """
import asyncio, os, time
from unittest.mock import patch
from freefall.config import Config, RAIXIS_SEED
from freefall.server import windows_ui as ui
from freefall.server.session import Session

async def boot():
    ui.start()
    # Leave stdin idle during the first native import, as the island does.
    await asyncio.sleep(0.1)
    if not os.getenv('STARDIVE_FILTER_MIC'):
        from freefall.audio.windows_frontend import Microphone
        Microphone()
        print('late_import_ok', flush=True)
        return
    mic = ui._prepared_mic
    assert mic is not None
    assert (mic.owner is not None) == bool(os.getenv('TEST_FAKE_PROFILE'))
    s = Session(Config(provider=RAIXIS_SEED, live_provider=RAIXIS_SEED, decider='fake'))
    s.owner, s.platform = True, 'windows'
    assert ui.attach(s)
    s.desktop = ui
    with patch('freefall.raixis_auth.is_logged_in', return_value=True):
        await s.live_start(RAIXIS_SEED)
    assert s.live.microphone is mic
    assert not mic.process(bytes(48000))
    await s.close()

asyncio.run(boot())
os._exit(0)
"""


def probe(folder, *, preload, fake_profile=False):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("STARDIVE_", "FREEFALL_", "RAIXIS_"))}
    env.update(USERPROFILE=folder, HOME=folder, STARDIVE_DESKTOP_UI="1", STARDIVE_LIVE="1")
    if preload:
        env.update(STARDIVE_FILTER_MIC="1", STARDIVE_CONTEXT_PIPE="1")
    env["TEST_FAKE_PROFILE"] = "1" if fake_profile else ""
    with subprocess.Popen(
        [sys.executable, "-IB", "-u", "-c", CHILD],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as p:
        try:
            if preload:
                p.stdin.write(b"{}\n")
                p.stdin.flush()
            # communicate() closes the writer, hiding the regression.
            assert p.wait(timeout=12) == 0, p.stderr.read().decode(errors="replace")
            raw = p.stdout.read().splitlines()
            if preload:
                events = [json.loads(line[5:]) for line in raw if line.startswith(b"SDUI ")]
                assert [x["event"] for x in events[:2]] == ["mic_loading", "mic_ready"]
                assert any(e.get("kind") == "state" and e.get("on") for e in events)
            else:
                assert b"late_import_ok" in raw
        finally:
            if p.poll() is None:
                p.kill()


def deadline():
    for ready in (False, True):
        task = bridge.Task()
        task.live_id = "test"
        task.record = Mock()
        task.client = Mock()
        task.client.poll.return_value = None
        task.service = Mock()
        task.service.stdout = [b'SDUI {"event":"live","kind":"state","on":true}']
        with patch.object(bridge, "emit"):
            if ready:
                task.read_events()
            task.expire_live_start()
            task.expire_live_start()
            task.read_events()
        assert task.client.kill.call_count == int(not ready)
        assert task.live_ready == ready
        assert bool(task.live_error) != ready


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as home:
        probe(home, preload=False)
        probe(home, preload=True)
        if len(sys.argv) > 1:
            from freefall.audio import windows_frontend as audio

            # Only copy the two public model files. Never read a user's template.
            audio.HOME = Path(home) / ".stardive" / "voice-filter-v1"
            audio.HOME.mkdir(parents=True, exist_ok=True)
            for name in ("cam.onnx", "turns.onnx"):
                shutil.copyfile(audio.model(Path(sys.argv[1]), name), audio.HOME / name)
            audio.save(True, audio.np.eye(1, 192, dtype=audio.np.float32)[0])
            probe(home, preload=True, fake_profile=True)
            print("PASS cold live startup with protected synthetic profile and real speaker models")
    deadline()
    print("PASS idle pipe, cold import, context preamble, VAD, live_on, timeout and late ready")
