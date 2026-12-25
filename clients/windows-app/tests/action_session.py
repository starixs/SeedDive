"""Loopback integration. Only synthetic pixels, a local planner and an inert client."""

import asyncio
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

from PIL import Image
from websockets.asyncio.server import serve
from websockets.asyncio.client import connect

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tests"))
from ws_test_server import APP_OWNER_TOKEN, owner_fields
from freefall.config import Config
from freefall.server import Hub, windows_ui
from freefall.server.session import HEADER


class Sample:
    name = "local:sample"
    supports_images = True
    supports_audio_in = False
    coordinate_space = "pixels"

    async def stream(self, messages, *, images=(), **kwargs):
        assert images and "样例" in str(messages)
        yield 'click 40 60\ntype "你好"\npress return\n'


async def run(home):
    received, events = [], []
    hub = Hub(
        Config(provider="local:sample", decider="local", stt="off", data_dir=home, log_sessions=False),
        owner_token=APP_OWNER_TOKEN,
    )

    def event(kind, **data):
        events.append(kind)
        assert kind != "approve", "unexpected prompt"

    with (
        patch.object(windows_ui, "_enabled", True),
        patch.object(windows_ui, "send", event),
        patch("freefall.server.session.get_provider", return_value=Sample()),
        patch.dict(os.environ, STARDIVE_CONFIRM_RISKY="0", STARDIVE_PACE="2"),
    ):
        async with serve(hub.websocket, "127.0.0.1", 0, origins=[None]) as server:
            port = server.sockets[0].getsockname()[1]
            async with connect(f"ws://127.0.0.1:{port}/v1/session", proxy=None) as ws:

                async def send(kind, **data):
                    await ws.send(json.dumps(dict(type=kind, data=data)))

                await send(
                    "session.create",
                    platform="windows",
                    mode="drive",
                    modes=["drive"],
                    capture="app",
                    target_app="Sample",
                    **owner_fields(),
                )
                while json.loads(await ws.recv())["type"] != "session.created":
                    pass
                session = next(iter(hub.sessions))
                assert session.owner and session.desktop and session.confirmations is False
                image = io.BytesIO()
                Image.new("RGB", (320, 200), "white").save(image, "JPEG")

                async def frames():
                    for seq in range(1, 80):
                        await ws.send(HEADER.pack(1, seq / 10, seq) + image.getvalue())
                        await send("media.frame.meta", seq=seq, display=1, region=[0, 0, 320, 200])
                        await asyncio.sleep(0.1)

                feeder = asyncio.create_task(frames())
                await session.ring.wait_first()
                await send("input.text.append", text="在隔离样例中点击输入框，输入你好并按回车发送")
                try:
                    while len(received) < 3:
                        msg = json.loads(await ws.recv())
                        assert msg["type"] != "confirm.request"
                        if msg["type"] == "computer.commands":
                            cmd = msg["data"]["cmds"][0]
                            received.append(cmd["line"])
                            print("wire", cmd["line"].split()[0])
                            await send("computer.command.results", results=[dict(cmd_id=cmd["cmd_id"], ok=True, at=1)])
                    for _ in range(50):
                        if events.count("ack") == 3:
                            break
                        await asyncio.sleep(0.01)
                    assert received == ["click 40 60", 'type "你好"', "press return"]
                    assert events.count("ack") == 3 and "approve" not in events and "approval_pending" not in events
                    print("PASS input.text.append to 3 loopback acknowledgements, 0 approval prompts")
                finally:
                    feeder.cancel()
                    await asyncio.gather(feeder, return_exceptions=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home, USERPROFILE=home):
        asyncio.run(asyncio.wait_for(run(home), 10))
