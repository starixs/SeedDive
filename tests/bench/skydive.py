"""Opt-in offline Seed-Realtime replay of the 10:13 Skydive video.

STARDIVE_VIDEO=/absolute/path.mp4 PYTHONPATH=tests:src python -m pytest -s tests/bench/skydive.py
Requires ffmpeg. Only the stream test runs at wall-clock speed over loopback.
All tool calls are scripted, never model predictions. The fake Mac acknowledges
commands without posting events. Check dispatched actions, not just tool success.
"""

import asyncio
import base64
import json
import os
import statistics
import subprocess
import tempfile
import time
from functools import lru_cache
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from freefall.live.base import resample_pcm16
from test_seed_control import Desktop, HEADER, SEED_REALTIME, control, desktop, seed, until

VIDEO = os.environ.get("STARDIVE_VIDEO")
IMAGE = "input_image_buffer.append"
ASR = "conversation.item.input_audio_transcription."


@lru_cache
def still(second):
    if not VIDEO:
        pytest.skip("set STARDIVE_VIDEO to the original Skydive clip")
    data = subprocess.check_output(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-ss",
            str(second),
            "-i",
            VIDEO,
            "-frames:v",
            "1",
            "-q:v",
            "2",
            "-f",
            "mjpeg",
            "-",
        ]
    )
    assert Image.open(BytesIO(data)).size == (1280, 720)
    return data


async def show(d, seq, second, *, screen=0, wait=True):
    d.s.media(HEADER.pack(1, second, seq) + still(second))
    await d.s.receive(control("media.frame.meta", seq=seq, display=screen, scale=1.0))
    if wait:
        await until(lambda: any(m["frame_id"] == f"frame_{seq}" for m in d.sent(IMAGE)))


# The original 1280x720 content occupies 1180x664 px above the VIEW footer.
# Labels below are measured in the original clip, independently of source_line.
def at(verb, *xy):
    return (
        verb + " " + " ".join(str(round(v * scale)) for v, scale in zip(xy, (1180 / 1280, 664 / 720) * 2, strict=False))
    )


def point(cmd):
    fields = cmd["line"].split()
    return int(fields[1]), int(fields[2])


async def act(d, cid, view, lines, tool="act"):
    d.call(cid, tool, view=view, lines=lines)
    return await d.result(cid)


def test_window_action_targets(monkeypatch):
    """00:06–15. Action targets only. Window states are supplied by the film."""

    async def run():
        async with desktop(monkeypatch) as d:
            await show(d, 2, 6.8)
            assert (await act(d, "doc", 2, [at("double", 780, 266)]))["ok"]
            await show(d, 3, 10.6)
            assert (await act(d, "left", 3, [at("drag", 1000, 40, 400, 40)]))["ok"]
            await show(d, 4, 13.6)
            assert (await act(d, "launch", 4, ["press cmd+space"]))["ok"]
            # A launcher opening is a separate UI transition, not visible in the clip.
            await show(d, 5, 14.5)
            assert (await act(d, "right", 5, [at("drag", 805, 57, 930, 57)]))["ok"]
            doc, left, launch, right = d.commands
            assert doc["line"].startswith("double ") and 712 < point(doc)[0] < 1100 and 255 < point(doc)[1] < 277
            assert launch["line"] == "press cmd+space"
            assert point(left)[0] > 640 > int(left["line"].split()[3])
            assert point(right)[0] > 640 and int(right["line"].split()[3]) > 640

    asyncio.run(run())


@pytest.mark.parametrize(
    "second,keys,centres,answer",
    [
        (15, "47×16=", [(932, 180), (932, 146), (1055, 146), (932, 213), (1014, 180), (1055, 246)], 752),
        (347, "27×13=", [(795, 361), (733, 259), (920, 259), (733, 361), (858, 361), (920, 412)], 351),
    ],
)
def test_mouse_only_calculator(monkeypatch, second, keys, centres, answer):
    """00:15 and 05:47. Score the six outgoing hits in order, on one VIEW."""

    async def run():
        async with desktop(monkeypatch, mode="background", target_app="Calculator") as d:
            await show(d, 2, second)
            if answer == 351:
                # 04:55–05:07 gives a timeline but no clean 19.64 s instruction track.
                d.peer.push(ASR + "started")
                d.peer.push(ASR + "delta", delta="先用计算器算一下二十七乘十三")
                d.peer.push("response.created", response_id="early")
                d.call("calc", rid="early", view=2, lines=[at("click", x, y) for x, y in centres])
                result = await d.result("calc")
                assert d.s.live.diagnostics()["events"][ASR + "completed"] == 0
                d.peer.push(
                    ASR + "completed", transcript="先用计算器算一下二十七乘十三，然后打开时钟切换到秒表，摆好窗口"
                )
            else:
                result = await act(d, "calc", 2, [at("click", x, y) for x, y in centres])
            assert result["ok"], result
            assert not any(k == "ax.query" for k, _ in d.messages)
            hits = ""
            for cmd in d.commands:
                assert cmd["line"].startswith("click ") and cmd["frame_seq"] == 2
                x, y = point(cmd)
                (hit,) = [key for key, (cx, cy) in zip(keys, centres) if abs(x - cx) < 14 and abs(y - cy) < 12]
                hits += hit
            a, b = hits.removesuffix("=").split("×")
            assert hits == keys and int(a) * int(b) == answer

    asyncio.run(run())


@pytest.mark.parametrize("focus", ["cell", "unchanged_title", "changed_focus"])
def test_answer_destination(monkeypatch, focus):
    """00:26–28. Replay an acknowledged click with the wrong caret seen at 00:28."""

    async def run():
        async with desktop(monkeypatch, mode="background", target_app="WPS Office") as d:
            await show(d, 2, 26.5)
            d.ack = False
            d.call("answer", view=2, lines=[at("click", 998, 520), 'type "752"'])
            await until(lambda: d.commands)
            (click,) = d.commands
            x, y = point(click)
            assert 819 < x < 1172 and 462 < y < 576
            if focus == "changed_focus":
                await d.s.receive(control("client.state", ax_focus=dict(role="AXTextField", title="标题")))
            d.ack = True
            d.s.resolve(click["cmd_id"], {"ok": True})
            reply = await d.result("answer")
            # Even the success case had no observable evidence before this ACK.
            # The original one-shot request must stop at the click in all cases.
            assert not reply["ok"] and len(d.commands) == 1
            if focus == "cell":
                await d.s.receive(control("client.state", ax_focus=dict(role="AXTextField", title="第二行答案")))
                await show(d, 3, 26.5)
                reply = await act(d, "verified", 3, ['type "752"'])
            # Simulate the app keeping its old caret without a client.state update.
            cells = {"title": "四则运算练习", "row2": ""}
            caret = "row2" if focus == "cell" else "title"
            for command in d.commands[1:]:
                verb, value = command["line"].split(" ", 1)
                assert verb == "type"
                cells[caret] = json.loads(value) + cells[caret]
            print(f"caret={caret} ack={reply['ok']} {cells}")
            if focus == "cell":
                assert cells["row2"] == "752" and reply["ok"]
            assert cells["title"] == "四则运算练习"

    asyncio.run(run())


def test_moving_target(monkeypatch):
    """07:35–39. Reject the old red dot and permit a separately supplied new hit."""

    async def run():
        async with desktop(monkeypatch) as d:
            await show(d, 2, 455.5)
            await show(d, 3, 457)
            assert not (await act(d, "late", 2, [at("click", 449, 241)]))["ok"]
            assert not d.commands
            assert (await act(d, "new", 3, [at("click", 758, 250)]))["ok"]
            (hit,) = d.commands
            x, y = point(hit)
            assert abs(x - 758) < 10 and abs(y - 250) < 10

    asyncio.run(run())


def test_lit_cell(monkeypatch):
    """01:54. Check both visible blue cells, independently of the reaction clock."""

    async def run():
        async with desktop(monkeypatch) as d:
            await show(d, 2, 114.2)
            assert (await act(d, "lit", 2, [at("click", 286, 536), at("click", 880, 285)]))["ok"]
            assert len(d.commands) == 2
            with Image.open(BytesIO(still(114.2))) as im:
                for c in d.commands:
                    r, g, b = im.getpixel(point(c))
                    assert b > 200 and g > r + 35

    asyncio.run(run())


@pytest.mark.parametrize("hold", [0.2, 0.65])
def test_flash_visibility(monkeypatch, hold):
    """Stress variant of 01:54. A grid appears just after a previous upload."""
    still(114.2)
    still(37)

    async def run():
        async with desktop(monkeypatch) as d:
            await show(d, 2, 114.2, wait=False)
            await asyncio.sleep(hold)
            await show(d, 3, 37)
            ids = [m["frame_id"] for m in d.sent(IMAGE)]
            print("flash", hold, ids)
            assert "frame_2" in ids

    asyncio.run(run())


def test_draw_while_talking(monkeypatch):
    """02:04. Only the user-visible annotations, not persistent board edits."""

    async def run():
        async with desktop(monkeypatch) as d:
            await show(d, 2, 124.5)
            d.peer.push(ASR + "started")
            d.peer.push(ASR + "delta", delta="从速度连到下面三个框")
            lines = [at("line", 410, 260, 410, 420), at("line", 410, 370, 655, 420), at("line", 410, 370, 900, 420)]
            assert (await act(d, "sketch", 2, lines, "draw"))["ok"]
            assert len(d.commands) == 3 and all(c["line"].startswith("line ") for c in d.commands)
            d.peer.push(ASR + "completed", transcript="从速度连到下面三个框")

    asyncio.run(run())


@pytest.mark.parametrize("event", ["stop", "takeover", "server_cancel", "correction_only"])
def test_mid_batch_correction(monkeypatch, event):
    """02:28. Intervene after the first downstroke, before the next click."""

    async def run():
        async with desktop(monkeypatch) as d:
            await show(d, 2, 15)
            d.ack = False
            d.call("calc", view=2, lines=[at("click", 932, 180), at("click", 932, 146)])
            await until(lambda: d.commands)
            (first,) = d.commands
            if event == "takeover":
                await d.s.receive(control("computer.input.nack", scope="user-input", cmd_ids=[first["cmd_id"]]))
            elif event == "server_cancel":
                d.peer.push("response.canceled", response_id="old")
            else:
                d.peer.push(ASR + "started")
                d.peer.push(
                    ASR + "completed", transcript="停止" if event == "stop" else "改一下，别算第二题了，算第三题"
                )
                await until(lambda: d.s.live.diagnostics()["events"][ASR + "completed"] == 1)
            if event != "correction_only":
                await until(lambda: not d.s.live.backend.response_id)
            d.ack = True
            d.s.resolve(first["cmd_id"], {"ok": True})
            if d.s.live.backend.response_id:
                await d.result("calc")
            # A subsequent response is an ordering barrier, no fixed grace period.
            d.peer.push(ASR + "started")
            d.peer.push(ASR + "completed", transcript="现在移到第三题")
            await show(d, 3, 15)
            d.peer.push("response.created", response_id="next")
            d.call("new", rid="next", view=3, line=at("move", 343, 450))
            assert (await d.result("new"))["ok"]
            assert [c["line"].split()[0] for c in d.commands] == ["click", "move"]

    asyncio.run(run())


def test_cross_screen_transfer(monkeypatch):
    """04:12–22. Right-to-centre transfer after explicit screen change."""

    async def run():
        async with desktop(monkeypatch) as d:
            d.s.displays = {
                n: dict(origin=[(n - 1) * 1280, 0], width_pt=1280, height_pt=720, scale=1) for n in range(3)
            }
            await show(d, 2, 252, screen=2)
            await show(d, 3, 259.5, screen=1)
            assert not (await act(d, "wrong", 2, ['type "988828"']))["ok"]
            assert not d.commands
            assert (await act(d, "centre", 3, ['type "988828"']))["ok"]
            (cmd,) = d.commands
            assert cmd["frame_seq"] == 3 and cmd["line"] == 'type "988828"'

    asyncio.run(run())


@pytest.mark.parametrize("shared", [False, True])
def test_simultaneous_displays(monkeypatch, shared):
    """03:56. Which of three simultaneous initial captures reached the socket?"""

    async def run():
        async with desktop(monkeypatch) as d:
            d.s.displays = {
                n: dict(origin=[(n - 1) * 1280, 0], width_pt=1280, height_pt=720, scale=1) for n in range(3)
            }
            if shared:
                d.s.display = 2
                d.s.capabilities.add("live.shared-displays")
            # One triplet, no later updates. Separate crops avoid leaking the other screens.
            with Image.open(BytesIO(still(252))) as slide:
                for n, x in enumerate((80, 472, 864)):
                    buf = BytesIO()
                    slide.crop((x, 172, x + 336, 445)).save(buf, "JPEG")
                    d.s.media(HEADER.pack(1, 0.1, n + 2) + buf.getvalue())
                    await d.s.receive(control("media.frame.meta", seq=n + 2, display=n, scale=1.0))
            await until(lambda: any(e["frame_id"] == "frame_4" for e in d.sent(IMAGE)))
            await asyncio.sleep(1.2)  # allow two more slots at 2 fps
            ids = [m["frame_id"] for m in d.sent(IMAGE)][1:]
            print("initial display frames", ids)
            assert ids == (["frame_2", "frame_3", "frame_4"] if shared else ["frame_4"])
            assert not (await act(d, "read-only", 3, ["click 10 10"]))["ok"]
            assert not d.commands
            assert (await act(d, "active", 4, ["click 10 10"]))["ok"]

    asyncio.run(run())


@pytest.mark.parametrize("feedback", [False, True])
def test_2048_loop(monkeypatch, feedback):
    """07:16–24. One screenshot, 65 arrow keys; contrast with a new scene."""

    async def run():
        async with desktop(monkeypatch) as d:
            await show(d, 2, 436)
            keys = ["press " + k for k in ("down", "left", "up", "right")] * 16 + ["press down"]
            if feedback:
                d.ack = False
                d.call("first", view=2, lines=keys[:12])
                await until(lambda: d.commands)
                await show(d, 3, 420)
                d.ack = True
                d.s.resolve(d.commands[0]["cmd_id"], {"ok": True})
                assert not (await d.result("first"))["ok"] and len(d.commands) == 1
                return
            for i in range(0, len(keys), 12):
                if not (await act(d, f"keys{i}", 2, keys[i : i + 12]))["ok"]:
                    break
            actual = [c["line"] for c in d.commands]
            assert actual and actual == keys[: len(actual)]
            print("arrow keys without new observation", len(actual))
            assert len(actual) < len(keys)

    asyncio.run(run())


def strokes():
    """A 26-stroke line approximation of the 05:57 task, not a model drawing."""
    paths = [
        [(370, 476), (450, 554), (370, 632), (290, 554), (370, 476)],
        [(852, 476), (932, 554), (852, 632), (772, 554), (852, 476)],
        [(370, 554), (460, 376), (612, 554), (370, 554)],
        [(460, 376), (792, 376), (612, 554)],
        [(852, 554), (780, 350), (820, 350)],
        [(428, 287), (548, 242), (628, 270), (578, 336), (466, 330), (428, 287)],
        [(578, 271), (707, 132), (764, 164), (669, 163)],
        [(760, 162), (889, 180), (754, 208), (698, 166)],
    ]
    return [(*a, *b) for path in paths for a, b in zip(path, path[1:])]


def test_persistent_drag_path(monkeypatch):
    """05:57. Real drag commands, not a draw overlay. Acks do not prove persistence."""

    async def run():
        async with desktop(monkeypatch) as d:
            await show(d, 2, 37)
            path = strokes()
            assert len(path) == 26
            for i in range(0, len(path), 12):
                result = await act(d, f"ink{i}", 2, [at("drag", *p) for p in path[i : i + 12]])
                assert result["ok"], result
            assert not any(k == "ax.query" for k, _ in d.messages)
            for cmd, expected in zip(d.commands, path, strict=True):
                verb, *coords = cmd["line"].split()
                assert verb == "drag" and len(coords) == 4
                assert all(abs(int(v) - target) <= 1 for v, target in zip(coords, expected))

    asyncio.run(run())


def extract(path):
    def cmd(*args):
        return subprocess.check_output(
            ["ffmpeg", "-nostdin", "-v", "error", "-ss", "6.36", "-i", path, "-t", "20", *args]
        )

    pcm = cmd("-ac", "1", "-ar", "24000", "-f", "s16le", "-")
    with tempfile.TemporaryDirectory() as tmp:
        cmd("-an", "-vf", "fps=8", "-q:v", "3", tmp + "/%03d.jpg")
        frames = [f.read_bytes() for f in sorted(Path(tmp).glob("*.jpg"))]
    assert len(pcm) == 960000 and len(frames) == 160
    return pcm, frames


async def replay(p, path):
    pcm, frames = extract(path)
    messages = []

    async def server(ws):
        async for raw in ws:
            event = json.loads(raw)
            messages.append((time.monotonic(), event))
            if event["type"] == "session.create":
                await ws.send(json.dumps({"type": "session.created"}))
            if event["type"] == "session.close":
                await ws.send(json.dumps({"type": "session.closed"}))
                return

    def sent(kind):
        return [(t, e) for t, e in messages if e["type"] == kind]

    d = Desktop()
    d.s.mode = "dry-run"
    d.s.modes.add(d.s.mode)
    p.setenv("SEED_REALTIME_API_KEY", "offline")
    p.setenv("ARK_API_KEY", "offline")
    async with serve(server, "127.0.0.1", 0) as stub:
        url = f"ws://127.0.0.1:{stub.sockets[0].getsockname()[1]}/api/v3/realtime"
        p.setattr(
            seed, "_Connect", lambda _, **kw: connect(url, proxy=None, additional_headers=kw["additional_headers"])
        )
        await d.s.receive(control("live.start", provider=SEED_REALTIME))
        start = time.monotonic()

        async def mic():
            for i in range(500):
                await asyncio.sleep(max(0, start + i * 0.04 - time.monotonic()))
                d.s.media(HEADER.pack(2, i * 0.04, i + 1) + pcm[1920 * i : 1920 * (i + 1)])

        async def screen():
            for i, frame in enumerate(frames):
                await asyncio.sleep(max(0, start + i * 0.125 - time.monotonic()))
                d.s.media(HEADER.pack(1, i * 0.125, i + 1) + frame)
                await d.s.receive(control("media.frame.meta", seq=i + 1, display=0, scale=1.0))

        try:
            await asyncio.gather(mic(), screen())
            await until(
                lambda: (
                    len(sent("input_audio_buffer.append")) == 1000
                    and sent("input_image_buffer.append")[-1][1]["frame_id"] == "frame_160"
                )
            )
            imgs = sent("input_image_buffer.append")
            audio = sent("input_audio_buffer.append")
            assert all(len(base64.b64decode(e["audio"])) == 640 for _, e in audio)
            assert b"".join(base64.b64decode(e["audio"]) for _, e in audio) == resample_pcm16(pcm, 24000, 16000)
            assert len(imgs) > 1 and not d.commands
            ids = [int(e["frame_id"].split("_")[-1]) for _, e in imgs]
            assert ids == sorted(set(ids))
            gaps = [round(1000 * (b[0] - a[0]), 1) for a, b in zip(imgs, imgs[1:])]
            print(
                json.dumps(
                    dict(
                        audio=len(audio),
                        video=len(imgs),
                        within20s=sum(t - start < 20 for t, _ in imgs),
                        views=ids,
                        gap_median_ms=statistics.median(gaps),
                        max_gap_ms=max(gaps),
                        audio_last_s=round(audio[-1][0] - start, 3),
                        image_last_s=round(imgs[-1][0] - start, 3),
                        stats=d.s.live.diagnostics(),
                    ),
                    ensure_ascii=False,
                )
            )
        finally:
            await d.s.live_stop()


def test_automatic_stream(monkeypatch):
    if not VIDEO:
        pytest.skip("set STARDIVE_VIDEO to the original Skydive clip")
    asyncio.run(replay(monkeypatch, VIDEO))
