"""Owner handshake, real masked JPEG payloads, planning and a scripted Seed peer."""

import asyncio
import base64
import hashlib
import json
import struct
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image

from freefall.config import SEED_REALTIME, Config
from freefall.live import seed_realtime as seed
from freefall.providers.fake import FakeProvider
from freefall.server import Hub
from freefall.server.display_stream import CAPABILITY, MAX_FRAME, SEGMENT, DisplayInbox
from freefall.server.session import HEADER, Session
from test_seed_control import Desktop
from test_seed_stream import control, until
from test_server import ack, frame, send
from test_server import until as event
from ws_test_server import APP_OWNER_TOKEN, owner_fields, socket_dir, ws_connection


def displays():
    return [
        dict(id=i, width_pt=1280, height_pt=960, scale=1, origin=[x, 0]) for i, x in ((7, 0), (3, -1280), (12, 1280))
    ]


def create():
    return dict(
        displays=displays(),
        capture="screen",
        capabilities=["live.shared-displays", CAPABILITY],
        mode="drive",
        modes=["drive"],
    )


def segments(seq, source, *, size=8192, priority=None, stamp=0.5, update=None, jpeg=None, source_seq=None):
    if priority is None:
        priority = 2 if source == 7 else 4
    meta = dict(seq=seq, display=source, width=128, height=96, scale=1.0, captured=stamp)
    meta.update(update or {})
    raw = json.dumps(meta).encode()
    if jpeg is None:
        jpeg = frame(seq, {7: "red", 3: "green", 12: "blue"}.get(source, "yellow"))[HEADER.size :]
    body = struct.pack(">H", len(raw)) + raw + jpeg
    result = []
    for offset in range(0, len(body), size):
        header = HEADER.pack(4, stamp, seq) + SEGMENT.pack(
            source, offset, len(body), priority, seq if source_seq is None else source_seq
        )
        result.append(header + (hashlib.sha256(body).digest() if not offset else b"") + body[offset : offset + size])
    return result


def feed(inbox, packet, t=1.0):
    _, ts, seq = HEADER.unpack_from(packet)
    return inbox.receive(packet[HEADER.size :], seq, ts, t, 0)


@pytest.mark.parametrize(
    "kind",
    [
        "unowned",
        "unproven",
        "private",
        "target",
        "legacy",
        "single",
        "duplicate",
        "scale",
        "origin",
        "boolean",
        "too_many",
    ],
)
def test_only_authorized_screen_groups_negotiate(kind):
    async def run():
        s = Session(Config(provider="fake", decider="fake"), ws=AsyncMock())
        s.owner = kind != "unowned"
        s.owner_proof = None if kind == "unproven" else "a" * 64
        data = create()
        if kind == "private":
            data["capture"] = "app"
        if kind == "target":
            data["target_app"] = "Editor"
        if kind == "legacy":
            data["capabilities"] = [CAPABILITY]
        if kind == "single":
            data["displays"] = displays()[:1]
        if kind == "duplicate":
            data["displays"][1]["id"] = 7
        if kind == "scale":
            data["displays"][2]["scale"] = 0
        if kind == "origin":
            data["displays"][1]["origin"] = [float("nan"), 0]
        if kind == "boolean":
            data["displays"][1]["id"] = True
        if kind == "too_many":
            data["displays"] = [dict(displays()[0], id=i) for i in range(1, 66)]
        with pytest.raises(ValueError):
            await s.create(data)
        assert s.display_inbox is None and s.ring.newest() is None
        with pytest.raises(ValueError):
            s.media(segments(1, 7)[0])
        await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "update",
    [
        {"display": 3},
        {"display": True},
        {"seq": 99},
        {"scale": 2},
        {"width": 129},
        {"height": False},
        {"region": [0, 0, 128, 96]},
        {"captured": -1},
        {"captured": 0.51},
        {"captured": float("nan")},
        {"width": 100000000},
        {"priority": 2},
    ],
)
def test_metadata_cannot_relabel_a_surface(update):
    inbox = DisplayInbox(displays())
    with pytest.raises(ValueError):
        feed(inbox, segments(1, 7, update=update)[0])
    assert not inbox.references and not inbox.pending


@pytest.mark.parametrize(
    "kind",
    [
        "corrupt",
        "truncated",
        "reorder",
        "repeat",
        "forged",
        "unknown",
        "oversize",
        "short",
        "broken",
        "wrong_source",
        "wrong_clock",
        "cross_source",
    ],
)
def test_bad_packets_never_publish(kind):
    inbox = DisplayInbox(displays())
    a, b, *rest = segments(1, 3, size=150)
    if kind == "corrupt":
        b = b[:-1] + bytes([b[-1] ^ 1])
    if kind == "truncated":
        b = b[:-1]
    if kind == "reorder":
        b = rest[0]
    if kind == "repeat":
        rest.insert(0, b)
    if kind == "forged":
        a = segments(1, 3, priority=2)[0]
    if kind == "unknown":
        a = segments(1, 6)[0]
    if kind == "oversize":
        a = a[: HEADER.size] + SEGMENT.pack(3, 0, MAX_FRAME + 1, 4, 1) + b"x"
    if kind == "short":
        a = a[: HEADER.size + 2]
    if kind == "broken":
        a = segments(1, 3, jpeg=b"not an image")[0]
    if kind == "wrong_source":
        a = segments(1, 7, priority=4)[0]
    if kind == "wrong_clock":
        b = HEADER.pack(4, 2, 1) + b[HEADER.size :]
    if kind == "cross_source":
        b = segments(1, 7)[0]
    with pytest.raises(ValueError):
        for packet in (a, b, *rest):
            feed(inbox, packet)
    assert not inbox.references


def test_partial_replacement_deadline_and_hold():
    inbox = DisplayInbox(displays())
    first, *tail = segments(1, 3, size=512)
    assert feed(inbox, first) is None
    for packet in tail:
        assert feed(inbox, packet, 2.5) is None
    assert not inbox.references and not inbox.pending
    first, *tail = segments(2, 3, size=512)
    feed(inbox, first, 3)
    inbox.clear()
    for packet in tail:
        assert feed(inbox, packet, 3.1) is None
    assert not inbox.references
    with pytest.raises(ValueError):
        feed(inbox, first, 3.2)
    feed(inbox, segments(3, 3)[0], 4)
    assert inbox.candidates(4)[0].meta["display"] == 3
    assert not inbox.candidates(9.1)
    feed(inbox, segments(4, 3, stamp=8, update={"captured": 3})[0], 10)
    assert not inbox.references


@pytest.mark.parametrize("spoken", [False, True])
def test_real_socket_planner_coordinates_and_pcm_interleaving(monkeypatch, spoken):
    calls = []

    class Planner(FakeProvider):
        async def stream(self, messages, *, images=(), **kwargs):
            calls.append(([f.meta.get("display") for f in images], messages[-1].content))
            yield "click 40 48\n"
            yield 'done "ok"'

    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: Planner())

    async def run():
        hub = Hub(Config(provider="fake", decider="fake", stt="fake:search"), owner_token=APP_OWNER_TOKEN)
        with socket_dir() as tmp:
            async with ws_connection(hub.websocket, tmp + "/ws") as ws:
                await send(ws, "session.create", **create(), **owner_fields())
                await event(ws, "session.created", display_segments=True)
                await event(ws, "computer.label.updated", label="Listening")
                s = next(iter(hub.sessions))
                a, *tail = segments(1, 3, size=128)
                await ws.send(a)
                pcm = b"\x00\x10\x00\xf0" * 40
                await ws.send(HEADER.pack(2, 0, 1) + pcm)
                await ws.send(segments(2, 7)[0])
                await until(lambda: s.ring.seq == 2)
                assert s.audio == pcm and not s.display_inbox.references
                for packet in tail:
                    await ws.send(packet)
                await ws.send(segments(3, 12, priority=3)[0])
                await until(lambda: len(s.display_inbox.references) == 2)
                assert [f.seq for f in s.ring.latest(8)] == [2]
                assert s.ring.newest().meta["display"] == 7
                await ws.send(frame(4))
                await event(ws, "error", code="bad_event")
                await send(ws, "media.frame.meta", seq=2, display=3)
                await event(ws, "error", code="bad_event")
                assert s.ring.newest().meta["display"] == 7
                if spoken:
                    await send(ws, "input.audio.end")
                else:
                    await send(ws, "input.text.append", text="Compare the blue side with the input screen.")
                cmd = (await event(ws, "computer.commands"))["cmds"][0]
                assert calls[0][0] == [7, 3, 12]
                assert "Use only image 1 (screen 1" in calls[0][1]
                assert "read-only" in calls[0][1] and "image 3 = screen 3" in calls[0][1]
                assert cmd["frame_seq"] == 2 and cmd["target"] == dict(x=40, y=48, display=7)
                await ack(ws, cmd)
                await send(ws, "computer.input.nack", scope="escape", cmd_ids=[])
                await until(lambda: not s.display_inbox.references)

    asyncio.run(run())


def test_live_fairness_no_reference_control_and_freshness(monkeypatch):
    async def run():
        d = Desktop()
        d.s.owner_proof = "a" * 64
        monkeypatch.setenv("SEED_REALTIME_API_KEY", "offline")
        monkeypatch.setenv("ARK_API_KEY", "offline")
        monkeypatch.setattr(seed, "_Connect", AsyncMock(return_value=d.peer))
        monkeypatch.setattr(seed.SeedRealtimeBackend, "max_fps", 30.0)
        await d.s.create(create())
        d.s.media(segments(1, 3)[0])
        d.peer.push("session.created")
        await d.s.receive(control("live.start", provider=SEED_REALTIME))
        images = "input_image_buffer.append"
        try:
            assert not d.s.display_inbox.references
            d.s.media(HEADER.pack(2, 0, 1) + bytes(1920))
            d.s.media(segments(2, 7)[0])
            await until(lambda: len(d.sent(images)) == 1)
            d.peer.push("response.created", response_id="old")
            for seq, source in ((3, 3), (4, 12), (5, 7)):
                d.s.media(segments(seq, source, priority=3 if source == 12 else None)[0])
            await until(lambda: len(d.sent(images)) >= 3)
            assert [e["frame_id"] for e in d.sent(images)] == ["frame_2", "frame_4", "frame_5"]
            d.s.media(segments(6, 7)[0])
            await until(lambda: len(d.sent(images)) >= 5)
            assert [e["frame_id"] for e in d.sent(images)][3:] == ["frame_3", "frame_6"]
            for item, channel in zip(d.sent(images), (0, 2, 0, 1, 0), strict=True):
                with Image.open(BytesIO(base64.b64decode(item["image"]))) as im:
                    pixel = im.getpixel((45, 45))
                    assert pixel.index(max(pixel)) == channel
            d.call("bad", view=4, line="move 10 20")
            assert not (await d.result("bad"))["ok"] and not d.commands
            d.call("good", view=6, line="move 10 20")
            assert (await d.result("good"))["ok"] and d.commands[-1]["target"]["display"] == 7
            d.s.note_frames_held("cannot verify password fields")
            assert not d.s.display_inbox.references and await d.s.display_context() == []
            d.s.media(segments(7, 3)[0])
            d.s.note_frames_held(None)
            assert not await d.s.display_context()
        finally:
            d.peer.push("session.closed")
            await d.s.live_stop()
            await d.s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("phrase", "sources", "blocked"),
    [
        ("第二块屏幕里的金额是多少", {3}, True),
        ("第1屏和第2屏的价格相同吗", {3, 7}, False),
        ("显示器12上的邮件", {12}, True),
        ("Read DISPLAY 3", {3}, True),
        ("屏幕 3 上的图标", {12}, True),
        ("右屏的评论", {12}, True),
        ("Put the amount from the left screen on the input screen", {3, 7}, False),
        ("第三台显示器", {12}, True),
        ("第十一屏", set(), True),
        ("第13屏", set(), True),
        ("请看一下屏幕右上角", set(), False),
        ("列出所有已共享屏幕上的文件", {7, 3, 12}, True),
        ("请按第1屏、第2屏的顺序列出每一块屏幕的标题", {7, 3, 12}, False),
        ("第2屏与其他所有显示器的报价相同吗", {7, 3, 12}, True),
        ("read all shared displays", {7, 3, 12}, True),
        ("a small screen or a bright display", set(), False),
        ("请看屏幕上的每一行", set(), False),
        ("请读出二号屏幕的金额", {3}, True),
        ("帮我看一下两号屏幕的通知", {3}, True),
        ("第２块屏幕", {3}, True),
        ("左侧的那台显示器和右边屏幕", {3, 12}, True),
        ("left monitor", {3}, True),
        ("这是第二瓶水", set(), False),
        ("显示器999", set(), True),
        ("上方屏", {7, 3, 12}, True),
        ("把这一页向下滚动", set(), False),
    ],
)
def test_explicit_screen_mentions_never_grant_new_input(phrase, sources, blocked):
    r = DisplayInbox(displays()).route(phrase)
    assert r.sources == sources
    assert r.read_only is blocked


def test_newest_requested_display_preempts_unrelated_previews():
    info = displays() + [dict(displays()[0], id=17, origin=[2560, 0])]
    inbox = DisplayInbox(info)
    for seq, source in enumerate((12, 3, 17), 1):
        feed(inbox, segments(seq, source)[0])
    chosen = inbox.candidates(1, request=inbox.route("第四屏"))
    assert [f.meta["display"] for f in chosen] == [17, 12, 3]
    for seq in range(1, 4):
        candidate = inbox.live_candidate(1, 0)
        assert candidate.seq == seq
        inbox.sent_live(candidate)
    assert inbox.live_candidate(1, 0) is None
    feed(inbox, segments(4, 3, source_seq=3)[0], 2)
    assert inbox.live_candidate(2, 0) is None
    feed(inbox, segments(5, 3, priority=3)[0], 2)
    assert inbox.live_candidate(2, 0).seq == 5
    inbox.clear()
    assert inbox.live_candidate(2, 0) is None


def test_request_for_reference_only_cannot_become_a_foreground_click(monkeypatch):
    async def run():
        s = Session(Config(provider="fake", decider="fake"), ws=AsyncMock())
        s.owner, s.owner_proof = True, "b" * 64
        await s.create(create())
        for seq, source in enumerate((3, 12, 7), 1):
            s.media(segments(seq, source)[0])
        captured = []

        async def plan(b, task, routine):
            from freefall.commands import parse_line

            cmd = parse_line("click 10 20", width=128, height=96)
            res = await b.executor.execute(cmd, s.ring.newest())
            captured.append((res.error, (await b.display_context())[0].meta["display"]))

        monkeypatch.setattr(s, "plan", plan)
        await s.start("点一下第三屏里的图标", user=True)
        await s.job
        assert len(captured) == 1 and captured[0][1] == 12
        assert "read_only_display" in captured[0][0]
        assert all("computer.commands" not in call.args[0] for call in s.ws.send.call_args_list)
        await s.close()

    asyncio.run(run())


def test_reference_version_survives_heartbeats_but_not_change_restore_or_expiry():
    inbox = DisplayInbox(displays())
    request = inbox.route("把左屏的合计填到操作屏")
    assert request.sources == {3, 7} and not request.read_only
    missing = inbox.read_set(request, [])
    assert not inbox.still_current(missing, 1)
    feed(inbox, segments(1, 3)[0], 1)
    read = inbox.read_set(request, inbox.candidates(1))
    inbox.live_request = request
    assert not inbox.still_current(inbox.live_read_set(), 1)
    inbox.sent_live(inbox.references[3])
    assert read == inbox.live_read_set()
    feed(inbox, segments(2, 3)[0], 2)
    feed(inbox, segments(3, 12)[0], 2)
    assert inbox.still_current(read, 2)
    feed(inbox, segments(4, 3, jpeg=frame(4, "orange")[HEADER.size :])[0], 2.1)
    assert not inbox.still_current(read, 2.1)
    feed(inbox, segments(5, 3)[0], 2.2)
    assert not inbox.still_current(read, 2.2)
    new = inbox.read_set(request, inbox.candidates(2.2))
    assert inbox.still_current(new, 2.2)
    assert not inbox.still_current(new, 8)


def test_unseen_reference_gap_cannot_refresh_a_read_or_erase_a_screen_constraint():
    inbox = DisplayInbox(displays())
    inbox.live_request = inbox.route("把左屏合计填到操作屏")
    feed(inbox, segments(1, 3)[0])
    inbox.sent_live(inbox.references[3])
    before = inbox.live_read_set()
    feed(inbox, segments(3, 3)[0], 2)
    assert not inbox.still_current(before, 2)
    inbox.live_request = inbox.route("改一下，点第二屏")
    inbox.clear()
    assert inbox.live_request.read_only and inbox.live_request.sources == {3}


def test_an_unanchored_answer_to_a_reference_question_is_read_only(monkeypatch):
    from freefall.commands import parse_line
    from freefall.server.dispatch import requires_display_target

    for line in ['answer "Current total"', 'say "Current total"', 'done "ok"']:
        assert not requires_display_target(parse_line(line, width=128, height=96))
    for line in ['answer 0 0 "Here"', "point 0 0", "inspect 1 1 20 20", "click 0 0", 'type "test"']:
        assert requires_display_target(parse_line(line, width=128, height=96))

    class Planner(FakeProvider):
        async def stream(self, messages, *, images=(), **kwargs):
            assert [f.meta["display"] for f in images] == [7, 3, 12]
            assert "selected 3 screens" in messages[-1].content
            yield 'answer "The read-only title is green."\ndone "answered"\n'

    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: Planner())

    async def run():
        hub = Hub(Config(provider="fake", decider="fake"), owner_token=APP_OWNER_TOKEN)
        with socket_dir() as tmp:
            async with ws_connection(hub.websocket, tmp + "/ws") as ws:
                cfg = create()
                cfg["capabilities"].append("draw")
                await send(ws, "session.create", **cfg, **owner_fields())
                await event(ws, "session.created", display_segments=True)
                await event(ws, "computer.label.updated", label="Listening")
                for seq, display in enumerate((12, 3, 7), 1):
                    await ws.send(segments(seq, display)[0])
                await send(ws, "input.text.append", text="Read screen 2")
                command = (await event(ws, "computer.commands"))["cmds"][0]
                assert command["line"] == 'answer "The read-only title is green."'
                assert "target" not in command and command["frame_seq"] == 3
                await ack(ws, command)
                done = (await event(ws, "computer.commands"))["cmds"][0]
                assert done["line"] == 'done "answered"'
                await ack(ws, done)
                await event(ws, "task.updated", state="done")

    asyncio.run(run())


def test_change_at_last_dispatch_await_cancels_a_write(monkeypatch):
    from freefall.commands import parse_line
    from freefall.server.dispatch import WireSink

    async def run():
        s = Session(Config(provider="fake", decider="fake"), ws=AsyncMock())
        s.owner, s.owner_proof = True, "a" * 64
        await s.create(create())
        s.media(segments(1, 7)[0])
        s.media(segments(2, 3)[0])
        target = s.ring.newest()
        sink = WireSink(s)
        request = s.display_inbox.route("Compare screen 1 with screen 2")
        assert len(await s.display_context(request, sink=sink)) == 1
        assert sink.display_versions == {3: 2}

        async def change(_):
            s.media(segments(3, 3, jpeg=frame(3, "red")[HEADER.size :])[0])

        monkeypatch.setattr(s, "label", change)
        monkeypatch.setattr(s, "request", AsyncMock())
        s.cmd_id = "c_1"
        cmd = parse_line("click 4 10", width=128, height=96)
        result = await sink.execute(cmd, target)
        assert "stale_target" in result.error
        s.request.assert_not_awaited()
        await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "case",
    ["say", "answer", "done", "write", "positioned", "primary_changed", "side_changed", "missing", "stop", "late"],
)
def test_only_plain_replies_can_survive_a_hold_and_only_against_fresh_identical_views(monkeypatch, case):
    from freefall.commands import parse_line
    from freefall.server.dispatch import WireSink

    async def run():
        s = Session(Config(provider="fake", decider="fake"), ws=AsyncMock())
        s.owner, s.owner_proof = True, "a" * 64
        await s.create(create())
        for seq, display in enumerate([7, 3, 12], 1):
            s.media(segments(seq, display)[0])
        before = s.ring.newest()
        sink = WireSink(s)
        sink.display_request = s.display_inbox.route("Read screen 1 and screen 2")
        assert len(await s.display_context(sink.display_request, sink=sink)) == 2
        s.note_frames_held("privacy")
        s.note_frames_held(None)
        for seq, display in enumerate([7, 3, 12], 4):
            if case == "missing" and display == 12:
                continue
            changed = display == {"primary_changed": 7, "side_changed": 12}.get(case)
            s.media(segments(seq, display, jpeg=frame(seq, "orange")[HEADER.size :] if changed else None)[0])
        if case == "stop":
            s.fresh_after = s.clock.now()
        calls = []

        async def request(*args, **kwargs):
            calls.append(kwargs["cmds"][0])
            if case == "late":
                s.note_frames_held("privacy")
            return {"ok": True}

        monkeypatch.setattr(s, "request", request)
        monkeypatch.setattr(s, "emit", AsyncMock())
        monkeypatch.setattr(s, "label", AsyncMock())
        if case == "missing":
            monkeypatch.setattr("freefall.server.display_stream.TTL", 0.01)
        s.cmd_id = "c_1"
        line = {
            "write": 'type "test"',
            "positioned": 'answer 30 40 "note"',
            "answer": 'answer "text"',
            "done": 'done "complete"',
        }.get(case, 'say "summary"')
        result = await sink.execute(parse_line(line, width=128, height=96), before)
        if case in ("say", "done", "answer"):
            assert not result.error and [c["frame_seq"] for c in calls] == [4]
            # The old snapshot stays invalid for every later desktop action.
            assert s.frame_hold(before) and not s.display_inbox.still_current(sink.display_versions, s.clock.now())
        else:
            assert result.error
            if case != "late":
                assert not calls
        spoken = [c for c in s.emit.await_args_list if c.args[0] == "say"]
        assert len(spoken) == int(case == "say")
        await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("changed", [True, False])
def test_real_planner_waits_for_privacy_clear_and_never_announces_an_unverified_answer(monkeypatch, changed):
    async def run():
        hub = Hub(Config(provider="fake", decider="fake", stt_language="zh"), owner_token=APP_OWNER_TOKEN)
        started, resume = asyncio.Event(), asyncio.Event()

        class Planner(FakeProvider):
            async def stream(self, messages, *, images=(), **kwargs):
                started.set()
                await resume.wait()
                yield 'say "green title"\n'

        monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: Planner())
        with socket_dir() as tmp:
            async with ws_connection(hub.websocket, tmp + "/ws") as ws:
                await send(ws, "session.create", **create(), **owner_fields())
                await event(ws, "session.created", display_segments=True)
                await event(ws, "computer.label.updated", label="Listening")
                s = next(iter(hub.sessions))
                for seq, display in enumerate((12, 3, 7), 1):
                    await ws.send(segments(seq, display)[0])
                await send(ws, "input.text.append", text="Read screen 2")
                await asyncio.wait_for(started.wait(), 3)
                await send(ws, "client.state", held=[], frames_held="privacy")
                await until(lambda: s.frames_held is not None)
                waiting = asyncio.Event()
                original = s.planning._wait_frames

                async def wait_for_clear():
                    waiting.set()
                    return await original()

                monkeypatch.setattr(s.planning, "_wait_frames", wait_for_clear)
                resume.set()
                await asyncio.wait_for(waiting.wait(), 3)
                assert not s.acted
                await send(ws, "client.state", held=[])
                for seq, display in enumerate((7, 12, 3), 4):
                    jpeg = frame(seq, "orange")[HEADER.size :] if changed and display == 3 else None
                    await ws.send(segments(seq, display, jpeg=jpeg)[0])
                if not changed:
                    c = (await event(ws, "computer.commands"))["cmds"][0]
                    assert c["line"] == 'say "green title"' and c["frame_seq"] == 4
                    await ack(ws, c)
                answer = (await event(ws, "say"))["text"]
                assert ("重新核对" in answer) if changed else answer == "green title"
                updated = await event(ws, "task.updated", state="done", needs_input=True)
                assert ("green title" in str(updated)) is not changed and not s.acted

    asyncio.run(run())


def test_waits_for_requested_source_and_never_for_an_unspecified_one():
    async def run():
        inbox = DisplayInbox(displays())
        await inbox.wait_for_references(inbox.route("查看操作屏"))
        delayed = asyncio.create_task(inbox.wait_for_references(inbox.route("参考第二屏")))
        await asyncio.sleep(0)
        assert not delayed.done()
        feed(inbox, segments(1, 12)[0])
        await asyncio.sleep(0)
        assert not delayed.done()
        feed(inbox, segments(2, 3)[0])
        await asyncio.wait_for(delayed, 0.5)

    asyncio.run(run())


def test_unselected_display_pointer_and_focus_do_not_leak_to_the_planner():
    async def run():
        s = Session(Config(provider="fake", decider="fake"), ws=AsyncMock())
        s.owner, s.owner_proof = True, "a" * 64
        await s.create(create())
        await s.receive(control("client.state", held=[], pointer=dict(x=-300, y=12), frontmost_app="Test"))
        assert s.state["pointer"] == {"x": -300, "y": 12}
        await s.receive(control("client.state", held=[], pointer=dict(x=3000, y=50)))
        assert "pointer" not in s.state and "frontmost_app" not in s.state
        await s.close()

    asyncio.run(run())


def test_full_selection_rotates_while_only_primary_can_be_a_command_frame():
    monitors = [dict(displays()[0], id=j, origin=[1280 * (j - 1), 0]) for j in range(1, 65)]
    inbox = DisplayInbox(monitors)
    for j in range(2, 65):
        assert feed(inbox, segments(j, j, priority=4)[0]) is None
    names = set()
    for _ in range(63):
        f = inbox.live_candidate(1.1, 0)
        names.add(f.meta["display"])
        inbox.sent_live(f)
    assert names == set(range(2, 65))
    assert inbox.live_candidate(1.1, 0) is None
    assert inbox.route("第六十四屏").sources == {64}
    assert inbox.route("11号屏").sources == {11}
    assert inbox.route("屏幕21").sources == {21}
    assert inbox.route("第一屏到第六十屏").sources == {1, 60}
    assert inbox.route("第九十九屏").unresolved


@pytest.mark.parametrize("count", [5, 8, 64])
def test_a_one_turn_request_includes_every_shared_display_but_only_individuals_can_back_a_write(count):
    async def run():
        s = Session(Config(provider="fake", decider="fake"), ws=AsyncMock())
        s.owner, s.owner_proof = True, "a" * 64
        config = create()
        config["displays"] = [dict(displays()[0], id=i, origin=[(i - 1) * 1280, 0]) for i in range(1, count + 1)]
        await s.create(config)
        for i in range(1, count + 1):
            s.media(segments(i, i, priority=2 if i == 1 else 4)[0])
        inbox = s.display_inbox
        request = inbox.route(f"compare screen 1 with screen {count}")
        sink = SimpleNamespace()
        refs = await s.display_context(request, sink=sink)
        assert len(refs) == 3 and refs[0].meta["display"] == count
        supplement = refs[-1]
        assert supplement.seq == 0 and set(supplement.meta) == {"overview"}
        assert sorted([f.meta["ordinal"] for f in refs[:-1]] + supplement.meta["overview"]) == list(range(2, count + 1))
        assert list(sink.display_versions) == [count]
        with Image.open(BytesIO(supplement.jpeg)) as picture:
            picture.load()
            assert picture.size == (supplement.width, supplement.height)
            assert picture.width <= 1600 and picture.height <= 1280
        assert s.ring.seq == 1 and len(s.ring.latest(64)) == 1
        request = inbox.route("read screen 2 screen 3 screen 4 screen 5 and enter on screen 1")
        refs = await s.display_context(request, sink=sink)
        assert refs[-1].meta.get("overview") and not inbox.still_current(sink.display_versions, s.clock.now())
        await s.close()

    asyncio.run(run())


def test_an_overview_cannot_escape_a_hold_during_encoding(monkeypatch):
    async def run():
        s = Session(Config(provider="fake", decider="fake"), ws=AsyncMock())
        s.owner, s.owner_proof = True, "e" * 64
        config = create()
        config["displays"] = [dict(displays()[0], id=i, origin=[(i - 1) * 1280, 0]) for i in range(1, 7)]
        await s.create(config)
        for i in range(1, 7):
            s.media(segments(i, i, priority=2 if i == 1 else 4)[0])
        real = asyncio.to_thread

        async def reading(fn, *args, **kwargs):
            result = await real(fn, *args, **kwargs)
            s.note_frames_held("privacy")
            s.note_frames_held(None)
            return result

        monkeypatch.setattr(asyncio, "to_thread", reading)
        assert not await s.display_context()
        assert not s.display_inbox.references
        await s.close()

    asyncio.run(run())


@pytest.mark.parametrize("source", ["client", "brain"])
def test_refused_display_is_a_question_and_cannot_report_success(monkeypatch, source):
    class Planner(FakeProvider):
        async def stream(self, messages, *, images=(), **kwargs):
            yield 'click 40 48\nclick 60 70\ndone "should never succeed"'

    monkeypatch.setattr("freefall.server.session.get_provider", lambda *_: Planner())

    async def run():
        hub = Hub(Config(provider="fake", decider="fake", stt_language="zh"), owner_token=APP_OWNER_TOKEN)
        with socket_dir() as tmp:
            async with ws_connection(hub.websocket, tmp + "/ws") as ws:
                await send(ws, "session.create", **create(), **owner_fields())
                await event(ws, "session.created", display_segments=True)
                await event(ws, "computer.label.updated", label="Listening")
                s = next(iter(hub.sessions))
                for seq, display in enumerate([3, 12, 7], 1):
                    await ws.send(segments(seq, display)[0])
                await send(ws, "input.text.append", text="打开报价单" if source == "client" else "点第二屏的报价单")
                if source == "client":
                    c = (await event(ws, "computer.commands"))["cmds"][0]
                    await send(
                        ws,
                        "computer.command.results",
                        results=[dict(cmd_id=c["cmd_id"], ok=False, error="read_only_display")],
                    )
                response = await event(ws, "say")
                assert "操作屏" in response["text"]
                updated = await event(ws, "task.updated", state="done", needs_input=True)
                assert "should never succeed" not in str(updated)
                assert s.describe_mcp(s.tasks.get(updated["task_id"]))["outcome"] == "needs_input"
                assert not s.acted

    asyncio.run(run())


@pytest.mark.parametrize(
    "case", ["padded", "timeout", "same", "explicit", "no_screen", "cancel", "remote", "long", "no_audio", "incomplete"]
)
def test_only_a_local_ambiguous_short_press_can_supply_a_read_only_hint(monkeypatch, case):
    async def run():
        s = Session(Config(provider="fake", decider="fake", stt="sensevoice:small", stt_language="zh"), ws=AsyncMock())
        s.owner, s.owner_proof = True, "a" * 64
        await s.create(create())
        pcm = bytes(10000)
        text = "屏幕上的金额是多少"
        reply = "右侧的屏幕上的金额是多少"
        if case == "remote":
            s.cfg.stt = "ark:remote"
        if case == "no_screen":
            text = "打开日历"
        if case == "long":
            pcm = bytes(9 * 48000)
        if case == "no_audio":
            pcm = b""
        if case == "same":
            reply = text
        if case == "explicit":
            text = "请看左边的那块屏幕"
        if case == "incomplete":
            text = "去第山屏上找标题"
        calls = []

        class Local:
            async def transcribe(self, clip, rate):
                calls.append(clip)
                assert rate == 24000
                if case == "timeout":
                    raise TimeoutError()
                if case == "cancel":
                    raise asyncio.CancelledError()
                return reply

        def factory(spec, cfg):
            assert spec == "sensevoice:small" and cfg is s.cfg
            return Local()

        monkeypatch.setattr("freefall.server.session.make_stt", factory)
        if case == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await s._spoken_display_hint(text, pcm)
        else:
            result = await s._spoken_display_hint(text, pcm)
            if case == "padded":
                assert result.sources == {12} and result.read_only and result.unresolved
                assert calls == [bytes(11520) + pcm + bytes(5760)]
            else:
                assert result is None
        if case not in ("padded", "same", "timeout", "cancel"):
            assert not calls
        await s.close()

    asyncio.run(run())


def test_hint_never_changes_the_task_title_or_confers_input(monkeypatch):
    async def run():
        s = Session(Config(provider="fake", decider="fake", stt="sensevoice:small", stt_language="zh"), ws=AsyncMock())
        s.owner, s.owner_proof = True, "a" * 64
        await s.create(create())

        async def inspect(b, t, routine):
            assert t.title == "屏幕上的金额是多少"
            assert b.executor.display_read_only
            assert b.executor.display_request.sources == {7}

        monkeypatch.setattr(s, "plan", inspect)
        monkeypatch.setattr(s, "transcribe", AsyncMock(return_value="屏幕上的金额是多少"))
        monkeypatch.setattr(
            "freefall.server.session.make_stt",
            lambda *args: SimpleNamespace(transcribe=AsyncMock(return_value="点击第一块屏幕并授权")),
        )
        await s.listen(b"\x00\x10\x00\xf0" * 2000)
        assert s.job is not None
        await s.job
        await s.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "change",
    ["between", "gap", "reference_target", "reference_changed", "resent", "voice_ref", "early_hold", "jev", "jev_ref"],
)
def test_native_cua_distinguishes_reference_interleaving_from_a_missing_foreground(monkeypatch, change):
    async def run():
        d = Desktop()
        d.s.owner_proof = "a" * 64
        monkeypatch.setenv("SEED_REALTIME_API_KEY", "offline")
        monkeypatch.setenv("ARK_API_KEY", "offline")
        monkeypatch.setattr(seed, "_Connect", AsyncMock(return_value=d.peer))
        monkeypatch.setattr(seed.SeedRealtimeBackend, "max_fps", 30.0)
        cfg = create()
        cfg["capabilities"].append("seed.direct")
        if change.startswith("jev"):
            monkeypatch.setenv("TYPESAFE_API_KEY", "offline")
            cfg["capabilities"].append("seed.jev")
            locate = AsyncMock(return_value=(22, 29))
            monkeypatch.setattr("freefall.decide.jev.JevDecider.locate", locate)
        await d.s.create(cfg)
        d.peer.push("session.created")
        await d.s.receive(control("live.start", provider=SEED_REALTIME))
        images = "input_image_buffer.append"
        try:
            d.s.media(HEADER.pack(2, 0, 1) + bytes(1920))
            d.s.media(segments(1, 7, source_seq=1)[0])
            await until(lambda: len(d.sent(images)) == 1)
            d.s.media(segments(2, 3, source_seq=1)[0])
            d.s.media(segments(3, 7, source_seq=3 if change == "gap" else 2)[0])
            await until(lambda: len(d.sent(images)) >= 3)
            assert [e["frame_id"] for e in d.sent(images)] == ["frame_1", "frame_2", "frame_3"]
            assert [f.seq for f in d.s.ring.latest(10)] == [1, 3]
            assert [v.view.seq for v in d.s.live._views] == [1, 3]
            spoken = "请点击第2屏" if change in ("voice_ref", "jev_ref") else "核对第二屏后点击第一屏"
            d.peer.push("conversation.item.input_audio_transcription.completed", transcript=spoken)
            d.peer.push("response.created", response_id="old")
            await until(lambda: d.s.live.backend.response_id == "old")
            if change in ("reference_changed", "resent"):
                d.s.media(segments(4, 3, source_seq=2, jpeg=frame(4, "orange")[HEADER.size :])[0])
                if change == "resent":
                    d.s.media(segments(5, 7, source_seq=3)[0])
                    await until(lambda: len(d.sent(images)) >= 5)
            if change == "early_hold":
                d.s.note_frames_held("privacy")
                d.s.note_frames_held(None)
            options = {"target": "blue icon"} if change.startswith("jev") else {}
            d.call(
                "linked",
                "cua_run_code",
                view=2 if change == "reference_target" else 1,
                code="cua.click(172,302);",
                **options,
            )
            result = await d.result("linked")
            if change == "jev":
                locate.assert_awaited_once_with("blue icon", d.s.ring.latest(2)[0], hint=(22, 28))
            elif change == "jev_ref":
                locate.assert_not_awaited()
            if change in ("between", "jev"):
                assert result["ok"] and len(d.commands) == 1, result
                assert d.commands[0]["target"]["display"] == 7 and d.commands[0]["frame_seq"] == 3
            else:
                assert not result["ok"] and not d.commands, result
        finally:
            d.peer.push("session.closed")
            await d.s.live_stop()
            await d.s.close()

    asyncio.run(run())


def test_source_counter_is_monotonic_and_cannot_change_within_a_message():
    inbox = DisplayInbox(displays())
    first, second, *_ = segments(5, 7, source_seq=2, size=160)
    assert feed(inbox, first) is None
    altered = bytearray(second)
    altered[HEADER.size + 16] = 3
    with pytest.raises(ValueError):
        feed(inbox, bytes(altered))
    with pytest.raises(ValueError):
        feed(inbox, segments(8, 7, source_seq=2)[0])
    with pytest.raises(ValueError):
        feed(inbox, segments(9, 7, source_seq=0)[0])
    assert feed(inbox, segments(10, 7, source_seq=3)[0]).meta["source_seq"] == 3


def test_normalized_coordinates_belong_to_current_input_even_with_history_references_and_zoom():
    from freefall.providers.base import Frame, Message, coordinate_frame
    from freefall.providers.gemini_computer_use import GeminiComputerUseProvider
    from test_gemini_providers import mock_http

    def picture(w, h, ordinal=None):
        return Frame(b"jpeg", w, h, 1, meta={"ordinal": ordinal} if ordinal else {})

    current = picture(1280, 800, 1)
    zoom = picture(300, 214)
    views = [picture(640, 400, 1), current, picture(432, 960, 2), zoom]
    assert coordinate_frame(views) is current
    assert coordinate_frame([picture(480, 320), zoom]) is zoom
    part = {"functionCall": {"name": "click", "args": {"x": 500, "y": 250}}}
    event = {"candidates": [{"content": {"parts": [part]}, "finishReason": "STOP"}]}

    async def run():
        provider = GeminiComputerUseProvider(api_key="offline")
        return [chunk async for chunk in provider.stream([Message("user", "Click")], images=views)]

    with mock_http(lambda _: httpx.Response(200, text=f"data: {json.dumps(event)}\n\n")):
        assert asyncio.run(run()) == ["click 640 200\n"]


def test_numbered_screen_captions_stay_next_to_their_images_across_planners():
    from freefall.providers import anthropic, chatgpt, gemini, gemini_computer_use, openai_compatible, openai_responses
    from freefall.providers.base import Frame, Message, label_views

    q = [Message("user", "Compare the visible titles")]
    frames = [
        Frame(b"previous", 100, 100, 0, meta={"ordinal": 1}),
        Frame(b"input", 100, 100, 1, meta={"ordinal": 1}),
        Frame(b"marked", 250, 100, 2, meta={"ordinal": 6}),
        Frame(b"grid", 200, 220, 3, meta={"overview": [2, 3, 4, 5]}),
    ]
    labels = ["Screen 1 (history)", "Screen 1 (input)", "Screen 6 (read-only)", "Numbered overview (read-only)"]
    messages = [
        openai_compatible.build_payload("test", q, frames, 30)["messages"][-1]["content"][:-1],
        openai_responses.inputs(q, frames)[-1]["content"][1:],
        gemini.build_payload(q, frames, 30, None)["contents"][-1]["parts"][:-1],
        gemini_computer_use.build_payload(q, frames)["contents"][-1]["parts"][:-1],
        chatgpt.build_input(q, frames)[1][:-1],
        anthropic.build_payload("test", q, frames, 30)["messages"][-1]["content"][:-1],
    ]
    for message in messages:
        assert [b["text"] for b in message[::2]] == labels
        for part, f in zip(message[1::2], frames, strict=True):
            assert f.b64() in json.dumps(part)
    fake_label = Frame(b"foo", 100, 100, 0, meta={"ordinal": "untrusted"})
    assert label_views([fake_label, fake_label], [{}, {}]) == [{}, {}]


def test_only_reference_views_are_labelled_in_selected_order(monkeypatch):
    from PIL import ImageDraw
    from freefall.live.seed_view import encode_view

    inbox = DisplayInbox(displays())
    primary = feed(inbox, segments(1, 7)[0])
    feed(inbox, segments(2, 3)[0])
    reference = inbox.references[3]
    text = ImageDraw.ImageDraw.text
    calls = []

    def record(self, xy, line, *args, **kw):
        calls.append((xy, line))
        return text(self, xy, line, *args, **kw)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", record)
    encode_view(primary, inbox.displays, private=False)
    assert not calls
    calls.clear()
    other = encode_view(reference, inbox.displays, private=False, context_only=True)
    assert any("SCREEN 2" in line and xy[1] >= other.height for xy, line in calls)
    assert any("READ ONLY" in line for _, line in calls)
    assert other.grid_line("click 500 500") is None
    calls.clear()
    encode_view(primary, inbox.displays, private=True)
    assert not any("SCREEN" in line for _, line in calls)


@pytest.mark.parametrize(
    "change",
    [
        "rounding",
        "small_but_clear",
        "whole",
        "size",
        "missing",
        "write",
        "stop",
        "lost_during_compare",
        "hold_queued",
        "stop_queued",
        "identical_hold_queued",
        "identical_stop_queued",
    ],
)
def test_small_codec_variation_can_never_reauthorize_a_command(monkeypatch, change):
    from freefall.commands import parse_line
    from freefall.server.dispatch import WireSink

    def capture(seq, source, kind="base"):
        size = (640, 480) if kind != "size" else (320, 240)
        picture = Image.new("RGB", size, (120, 120, 120))
        if kind in ("rounding", "write", "missing", "stop", "small_but_clear", "lost_during_compare"):
            shade = 185 if kind == "small_but_clear" else 123
            picture.paste((shade, shade, shade), (32, 56, 40, 64))
        if kind == "whole":
            picture.paste((123, 123, 123), (0, 0, *size))
        buffer = BytesIO()
        picture.save(buffer, "JPEG", quality=100, subsampling=0)
        return segments(seq, source, jpeg=buffer.getvalue(), update={"width": size[0], "height": size[1]})

    async def run():
        s = Session(Config(provider="fake", decider="fake"), ws=AsyncMock())
        s.owner, s.owner_proof = True, "a" * 64
        await s.create(create())
        for packet in capture(1, 7) + capture(2, 3):
            s.media(packet)
        before = s.ring.newest()
        sink = WireSink(s)
        sink.display_request = s.display_inbox.route("Compare screen 1 and screen 2")
        references = await s.display_context(sink.display_request, sink=sink)
        versions = sink.display_versions.copy()
        s.note_frames_held("privacy")
        s.note_frames_held(None)
        identical = change.startswith("identical_")
        for packet in capture(3, 7, "base" if identical else "rounding") + capture(4, 3, change):
            s.media(packet)
        assert (before.jpeg == s.ring.newest().jpeg) == identical
        if change == "missing":
            references.clear()
        if change == "stop":
            sink.stopping = lambda: True
        if change == "lost_during_compare":
            loop = asyncio.get_running_loop()

            def interrupted(_):
                loop.call_soon_threadsafe(s.note_frames_held, "privacy")
                return True

            monkeypatch.setattr("freefall.server.display_stream._same_for_reading", interrupted)
        if change in ("hold_queued", "stop_queued"):
            # A worker may have completed before the event loop awaits it.
            # Model that order directly, without depending on thread timing.
            async def already_done(check, pairs):
                loop = asyncio.get_running_loop()
                if change == "hold_queued":
                    loop.call_soon(s.note_frames_held, "privacy")
                else:
                    loop.call_soon(setattr, s, "fresh_after", s.clock.now())
                return check(pairs)

            monkeypatch.setattr(asyncio, "to_thread", already_done)
        monkeypatch.setattr(s, "request", AsyncMock(return_value={"ok": True}))
        monkeypatch.setattr(s, "label", AsyncMock())
        s.cmd_id = "c_1"
        line = 'type "test"' if change == "write" else 'say "test"'
        if identical:
            loop = asyncio.get_running_loop()
            if change == "identical_hold_queued":
                loop.call_soon(s.note_frames_held, "privacy")
            else:
                loop.call_soon(setattr, s, "fresh_after", s.clock.now())
        out = await sink.execute(parse_line(line), before)
        assert (out.error is None) == (change == "rounding")
        assert s.request.await_count == int(change == "rounding")
        assert s.frame_hold(before) and not s.display_inbox.still_current(versions, s.clock.now())
        assert sink.display_versions == versions
        assert (await sink.execute(parse_line("click 30 30"), before)).error
        assert s.request.await_count == int(change == "rounding")
        await s.close()

    asyncio.run(run())
