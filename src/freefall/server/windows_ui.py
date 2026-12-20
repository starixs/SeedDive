"""One authenticated Windows session and its launcher's private stdio pipes.

Only typed UI messages travel on this pipe. Model replies are data, never
commands. The app cannot replace the model's input gate or grant blanket
approval. A response must match a fresh, pending request on this pipe.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import uuid

_enabled = False
_loop = None
_session = None
_pending = {}


def start():
    global _enabled
    _enabled = True

    def reader():
        try:
            for line in sys.stdin.buffer:
                if not _loop or len(line) > 4096:
                    continue
                try:
                    msg = json.loads(line.decode("utf-8-sig"))
                    if isinstance(msg, dict):
                        _loop.call_soon_threadsafe(_receive, msg)
                except (ValueError, RuntimeError):
                    continue
        finally:
            os._exit(0)  # parent exited, never leave its service running

    threading.Thread(target=reader, daemon=True).start()


def attach(session):
    global _loop, _session
    if not (_enabled and session.owner and session.platform == "windows"):
        return False
    _loop = asyncio.get_running_loop()
    _session = session
    return True


def _receive(msg):
    key = msg.get("id")
    if isinstance(key, str) and key in _pending:
        session, future = _pending[key]
        if session is _session and not future.done():
            future.set_result(msg.get("ok") is True)
    elif msg.get("action") == "clear" and _session and not _session._closed:
        _session.draw_event({"kind": "cleared", "by": "user", "ids": []})


def send(event, **data):
    print("SDUI " + json.dumps(dict(event=event, **data), ensure_ascii=True, allow_nan=False), flush=True)


async def ask_ui(session, event, timeout, **data):
    key = uuid.uuid4().hex
    future = asyncio.get_running_loop().create_future()
    _pending[key] = session, future
    try:
        send(event, id=key, **data)
        async with asyncio.timeout(timeout):
            return await future
    except TimeoutError:
        return False
    finally:
        _pending.pop(key, None)
        if event == "approve":
            send("dismiss", id=key)


def surface(session, frame):
    if frame is None or not frame.width or not frame.height:
        return None
    region = frame.meta.get("region")
    if not region:
        display = session.displays.get(frame.meta.get("display", session.display), {})
        region = [
            *display.get("origin", [0, 0]),
            display.get("width_pt", frame.width),
            display.get("height_pt", frame.height),
        ]
    return dict(region=region, width=frame.width, height=frame.height, seq=frame.seq)


async def show(session, cmd, frame):
    geometry = surface(session, frame)
    if not geometry:
        return False
    args = {
        k: v
        for k, v in cmd.args.items()
        if k
        in {
            "x",
            "y",
            "w",
            "h",
            "r",
            "n",
            "x1",
            "x2",
            "y1",
            "y2",
            "pts",
            "moves",
            "label",
            "text",
            "id",
            "color",
            "width",
            "keep",
            "straight",
        }
    }
    verb = cmd.verb.removeprefix("el_")
    if el := cmd.args.get("element"):
        x, y, w, h = (el[k] for k in ("x", "y", "w", "h"))
        args.update(x=x + w / 2, y=y + h / 2, r=max(w, h) / 2)
        if verb in ("box", "highlight", "ellipse"):
            args.update(x=x, y=y, w=w, h=h)
        if verb == "arrow":
            verb = "point"
    return await ask_ui(session, "draw", 3, shape=verb, args=args, **geometry)


def selection(session):
    raw = os.environ.get("STARDIVE_GUIDE_POINTS")
    if not raw or session.mode != "guide":
        return None
    frame = session.ring.newest()
    geo = surface(session, frame)
    if not geo:
        return None
    x, y, w, h = geo["region"]
    try:
        points = [
            {"x": int((px - x) * frame.width // w), "y": int((py - y) * frame.height // h)}
            for px, py in json.loads(raw)
        ]
    except (ValueError, TypeError, ZeroDivisionError, OverflowError):
        return None
    return session._guide_selection({"seq": frame.seq, "points": points})


async def transcribe(model, pcm):
    """An opt-in one-shot pipe, separate from screen/task sessions."""
    from ..audio.local_speech import LocalTranscription, is_local
    from ..audio.stt import ArkTranscription
    from ..config import Config

    if not 0 < len(pcm) <= 24000 * 2 * 30 or len(pcm) % 2:
        raise ValueError("invalid PCM length")
    if is_local(model):
        engine = LocalTranscription(model)
    else:
        engine = ArkTranscription(model, Config(), "zh")
    async with asyncio.timeout(35):
        return await engine.transcribe(pcm, 24000)


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--transcribe":
    try:
        result = asyncio.run(transcribe(sys.argv[2], sys.stdin.buffer.read(24000 * 2 * 30 + 1)))
    except Exception:
        sys.exit(1)
    print(result)
