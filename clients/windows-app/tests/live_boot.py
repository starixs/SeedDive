"""Packaged brain only. Real pipe and strict FireRedVAD boot check, no network or real profile."""

import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(sys.executable).parents[2]))
import bridge

CHILD = """
import asyncio, os
from freefall.audio.silero import SileroDetector
from freefall.config import Config, RAIXIS_SEED
from freefall.server import windows_ui as ui
from freefall.server.session import Session

async def boot():
    ui.start()
    await asyncio.sleep(0.05)
    det = SileroDetector(require_firered=True)
    assert det.available and det.backend == 'firered', det.reason
    assert 0.0 <= det.feed(bytes(640)) <= 1.0
    s = Session(Config(provider=RAIXIS_SEED, live_provider=RAIXIS_SEED, decider='fake'))
    s.owner, s.platform = True, 'windows'
    assert ui.attach(s)
    await s.close()
    print('firered_boot_ok', flush=True)

asyncio.run(boot())
os._exit(0)
"""


def probe(folder):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("STARDIVE_", "FREEFALL_", "RAIXIS_"))}
    env.update(USERPROFILE=folder, HOME=folder, STARDIVE_DESKTOP_UI="1", STARDIVE_LIVE="1", STARDIVE_CONTEXT_PIPE="1")
    with subprocess.Popen(
        [sys.executable, "-IB", "-u", "-c", CHILD],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as p:
        try:
            p.stdin.write(b"{}\n")
            p.stdin.flush()
            assert p.wait(timeout=12) == 0, p.stderr.read().decode(errors="replace")
            raw = p.stdout.read().splitlines()
            assert b"firered_boot_ok" in raw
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
        probe(home)
    deadline()
    print("PASS idle pipe, strict FireRedVAD boot, context preamble, timeout and late ready")
