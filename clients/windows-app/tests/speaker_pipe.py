"""Cold-start the Windows input reader with the same open pipes as the launcher."""

import asyncio
import base64
import json
import os
import queue
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch


async def child():
    from freefall.config import RAIXIS_SEED
    from freefall.server import windows_ui
    from freefall.server.session import Session

    assert "numpy" not in sys.modules
    os.environ["STARDIVE_LIVE"] = "1"
    os.environ["STARDIVE_SPEAKER"] = "session"
    windows_ui.start()
    received = asyncio.Event()
    session = SimpleNamespace(
        platform="windows",
        owner=True,
        _closed=False,
        _mode_change=asyncio.Lock(),
        live=None,
        guard_tripped=lambda: False,
        live_starts=0,
        turn_busy=lambda: False,
        cfg=SimpleNamespace(provider=RAIXIS_SEED, live_silence_ms=700),
        transcription=None,
        desktop=windows_ui,
        label=AsyncMock(),
        emit=AsyncMock(),
        drop_audio=Mock(),
        draw_event=lambda _: received.set(),
    )
    assert windows_ui.attach(session)
    print("pipe-ready", flush=True)
    await asyncio.wait_for(received.wait(), 5)
    with (
        patch("freefall.raixis_auth.is_logged_in", return_value=True),
        patch("freefall.live.ark.RaixisProvider", return_value=SimpleNamespace(name="offline")),
        patch("freefall.server.session.voice_stays_local", return_value=False),
    ):
        await Session.live_start(session, RAIXIS_SEED)
    from freefall.audio.windows_speaker import SpeechGate

    assert isinstance(session.live.vad, SpeechGate)
    assert session.emit.await_args.kwargs["on"] is True
    assert session.label.await_args.args == ("Listening",)
    print("listening", flush=True)
    audio = asyncio.Event()
    feed = session.live.feed_audio

    def check_frame(pcm):
        assert pcm == bytes(2048)
        feed(pcm)
        assert not session.live.generation
        audio.set()

    session.live.feed_audio = check_frame
    await asyncio.wait_for(audio.wait(), 5)
    print("pcm-ok", flush=True)
    await asyncio.Event().wait()  # The real UI reader exits the process on EOF.


def run():
    args = [sys.executable, "-I", "-B", "-X", "utf8", "-u", __file__, "--child", *sys.argv[1:]]
    with subprocess.Popen(
        args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    ) as proc:
        events = queue.Queue()

        def collect():
            for line in proc.stdout:
                events.put(line.strip())
            events.put("exited")

        threading.Thread(target=collect, daemon=True).start()
        try:
            for expected, message in (
                ("pipe-ready", {"action": "clear"}),
                ("listening", {"pcm": base64.b64encode(bytes(2048)).decode()}),
                ("pcm-ok", None),
            ):
                try:
                    event = events.get(timeout=8)
                except queue.Empty as exc:
                    raise AssertionError(f"startup stalled before {expected}") from exc
                assert event == expected, (event, expected)
                print(event, flush=True)
                if message:
                    proc.stdin.write(json.dumps(message) + "\n")
                    proc.stdin.flush()
            proc.stdin.close()
            assert proc.wait(timeout=5) == 0
        finally:
            if proc.poll() is None:
                proc.kill()


if __name__ == "__main__":
    if "--child" in sys.argv:
        asyncio.run(child())
    else:
        run()
