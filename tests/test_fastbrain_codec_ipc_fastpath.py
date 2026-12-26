"""Offline checks at the Mac cruise, media ingress and live dispatch boundaries."""

import asyncio
import base64
import json
import threading
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import brain_host
import pytest
from PIL import Image

from freefall import server
from freefall.capture import encode_jpeg
from freefall.config import Config
from freefall.elements import ElementTable
from freefall.live import qwen_direct
from freefall.live.qwen_duplex import Speech
from freefall.server import session
from freefall.server.dispatch import LiveStep, _approval_mismatch, _copy_view_changed
from freefall.server.session import HEADER, Session
from freefall.skydive.adapters.qwen_realtime import QwenRealtimeAdapter
from freefall.skydive.vision import REALTIME_MAX_IMAGE_BYTES, compute_tile_dimensions, scale_frame
from freefall.types import Frame


@pytest.fixture
def mac(tmp_path, monkeypatch):
    brain_host.as_brain_host(monkeypatch, "macos")
    s = Session(
        Config(provider="fake:scripted", decider="local", log_sessions=False, data_dir=str(tmp_path)), AsyncMock()
    )
    s.owner = True
    s.platform = "macos"
    s.capabilities.add("seed.direct")
    try:
        yield s
    finally:
        s.tasks.close()


def packet(seq, size=(1088, 704)):
    return HEADER.pack(1, float(seq), seq) + encode_jpeg(Image.new("RGB", size, "blue"))


def test_cruise_size_matches_swift_tile_grid():
    cases = json.loads((Path(__file__).parent / "fixtures" / "tile_grid_parity.json").read_text(encoding="utf-8"))
    assert len(cases) >= 25
    for case in cases:
        scale = case["scale"]
        size = compute_tile_dimensions(int(case["widthPt"] * scale), int(case["heightPt"] * scale))
        assert size[:2] == (case["width"], case["height"]), case


def test_cruise_jpeg_passes_through_unchanged():
    for seq in range(1, 9):
        jpeg = encode_jpeg(Image.new("RGB", (1088, 704), (seq * 20, 30, 40)))
        result = scale_frame(jpeg, frame_ts=seq / 4, seq=seq, max_bytes=REALTIME_MAX_IMAGE_BYTES)
        assert result.jpeg is jpeg and result.jpeg_quality == 0 and result.tiles == 748


@pytest.mark.parametrize(
    "region, scale, previous, inspect",
    [
        (None, 2, (1088, 704), (2048, 1330)),
        (None, 1, (1152, 640), (1920, 1080)),
        (None, 1, (1088, 672), (2048, 1280)),
        ([0, 0, 1040, 570], 2, (1152, 640), (2048, 1122)),
        ([0, 0, 400, 300], 2, (768, 576), (800, 600)),
        ([0, 0, 400, 300], 2, (800, 600), (800, 600)),
        ([0, 0, 544, 352], 2, (1088, 704), (1088, 704)),
        (None, 2, (640, 400), (640, 400)),
        (None, 1, (800, 600), (800, 600)),
    ],
)
def test_inspect_skips_interleaved_cruise_unless_already_at_source_size(mac, region, scale, previous, inspect):
    from test_qwen_direct_session import _StubAdapter

    mac.capabilities.add("frame.inspect")
    if region:
        mac.capture_mode, mac.target_app = "app", "FixtureApp"

    def push(seq, size):
        mac.media(packet(seq, size))
        frame = mac.ring.newest()
        frame.meta.update(meta_received=True, display=1, scale=scale)
        if region:
            frame.meta.update(region=region, windows=1)
        mac.ring.notify()
        return frame

    async def reply(raw):
        msg = json.loads(raw)
        if msg["type"] == "frame.request":
            assert msg["data"]["max_edge"] == 2048
            push(2, previous)
            if inspect != previous:
                asyncio.get_running_loop().call_later(0.04, push, 3, inspect)

    async def run():
        mac.ws.send.side_effect = reply
        agent = qwen_direct.QwenDirectLiveAgent(mac, adapter=_StubAdapter([]), db_path=":memory:")
        await agent.start()
        try:
            got = await agent._request_inspect_frame(push(1, previous))
            assert got is not None
            assert (got.width, got.height) == inspect
            assert got.seq == (2 if inspect == previous else 3)
            assert agent._last_hires_status == "ok"
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "display,scale,region,windows,previous,cruise,inspect",
    [
        ((1512, 982), 2, None, None, (2048, 1330), (1088, 704), (2048, 1330)),
        ((1080, 1920), 1, None, None, (1080, 1920), (640, 1152), (1080, 1920)),
        ((1920, 1080), 1, None, 1, (1920, 1080), (1152, 640), (1920, 1080)),
        ((1512, 982), 2, [8, 8, 400, 300], 1, (800, 600), (768, 576), (800, 600)),
        ((1512, 982), 2, [8, 8, 80, 60], 1, (256, 192), (256, 192), (160, 120)),
        ((1512, 982), 1.25, [8, 8, 794, 328], 1, (992, 416), (992, 416), (993, 410)),
        ((1512, 982), 1.5, [8, 8, 1131, 128], 2, (1696, 192), (1696, 192), (1697, 192)),
        (None, 2, None, None, (2048, 1280), (1088, 672), (2048, 1280)),
    ],
)
def test_inspect_waits_for_snapshot_dimensions(
    mac, monkeypatch, display, scale, region, windows, previous, cruise, inspect
):
    from test_qwen_direct_session import _StubAdapter

    mac.capabilities.add("frame.inspect")
    if display:
        mac.displays[1] = {"origin": [0, 0], "width_pt": display[0], "height_pt": display[1], "scale": scale}
    if windows:
        mac.capture_mode, mac.target_app = "app", "FixtureApp"
    meta = dict(meta_received=True, display=1, scale=scale, region=region, windows=windows)

    def push(size):
        return mac.ring.push(Frame(b"", *size, t=1.0, meta=meta.copy()))

    async def reply(kind, **data):
        assert kind == "frame.request" and data == {"max_edge": 2048}
        push(cruise)
        push(inspect)

    async def run():
        agent = qwen_direct.QwenDirectLiveAgent(mac, adapter=_StubAdapter([]), db_path=":memory:")
        monkeypatch.setattr(mac, "emit", reply)
        try:
            frame = await agent._request_inspect_frame(push(previous))
            assert frame is not None and frame.seq == 3
            assert (frame.width, frame.height) == inspect
            assert agent._last_hires_status == "ok"
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("phase", ["queued", "late_metadata", "other_surface", "no_layout"])
def test_inspect_selects_a_new_snapshot_from_the_requested_surface(mac, monkeypatch, phase):
    from test_qwen_direct_session import _StubAdapter

    mac.capabilities.add("frame.inspect")
    mac.capture_mode, mac.target_app = "app", "FixtureApp"
    meta = dict(meta_received=True, display=1, scale=2, region=[8, 8, 400, 300], windows=1)

    def push(size=(800, 600), display=1):
        return mac.ring.push(Frame(b"", *size, t=1.0, meta=dict(meta, display=display)))

    async def run():
        agent = qwen_direct.QwenDirectLiveAgent(mac, adapter=_StubAdapter([]), db_path=":memory:")
        if phase == "no_layout":
            meta.pop("region")
        previous = push()

        def report():
            if phase == "late_metadata":
                previous.meta.update(meta)
                mac.ring.notify()
                push((768, 576))
            elif phase in {"other_surface", "no_layout"}:
                push(display=2)
            if phase != "queued":
                push()

        async def request(*args, **kwargs):
            asyncio.get_running_loop().call_soon(report)

        monkeypatch.setattr(mac, "emit", request)
        if phase == "queued":
            push()  # Already buffered before this request, no later images.
            monkeypatch.setattr(qwen_direct, "INSPECT_FRAME_WAIT_S", 0)
        elif phase == "late_metadata":
            previous.meta.clear()  # JPEG precedes frame.meta on the wire.
        try:
            frame = await agent._request_inspect_frame(previous)
            if phase == "queued":
                assert frame is None and agent._last_hires_status == "timeout"
            else:
                assert frame is not None and frame.seq == 3
                assert agent._last_hires_status == "ok"
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("change", ["hold", "scope"])
def test_inspect_rechecks_authority_before_resizing_the_reply(mac, monkeypatch, change):
    from test_qwen_direct_session import _StubAdapter

    mac.capabilities.add("frame.inspect")
    scaled = []

    def record(*args, **kwargs):
        scaled.append(kwargs["tier"])
        return scale_frame(*args, **kwargs)

    def show(seq, size):
        mac.media(packet(seq, size))
        mac.ring.newest().meta.update(meta_received=True, display=1, scale=2)
        mac.ring.notify()

    async def send(raw):
        if json.loads(raw)["type"] == "frame.request":
            show(2, (2048, 1280))
            if change == "hold":
                mac.note_frames_held("paused")
            else:
                mac.display = 2

    async def run():
        mac.ws.send.side_effect = send
        monkeypatch.setattr(qwen_direct, "scale_frame", record)
        adapter = _StubAdapter(["inspect\n", "done ok\n"])
        agent = mac.live = qwen_direct.QwenDirectLiveAgent(mac, adapter=adapter, db_path=":memory:")
        await agent.start()
        try:
            show(1, (1280, 800))
            await agent._run_utterance(None, "查看右上角的图标", text_input=True)
            assert agent.stats["last_error"] == ("frame_held" if change == "hold" else "scope_changed")
            assert len(adapter.turn_texts) == 1
            assert "inspect" not in scaled
        finally:
            await agent.close()

    asyncio.run(run())


def test_aligned_cruise_after_inspect_preserves_the_same_surface_only(mac):
    mac.media(packet(1, (2048, 1330)))
    mac.ring.newest().meta.update(meta_received=True, scale=2)
    step = LiveStep(mac.ring.newest(), mac.mode)
    mac.media(packet(2))
    mac.ring.newest().meta.update(scale=2)
    assert not step.valid(mac)
    mac.ring.newest().meta.update(meta_received=True)
    assert step.valid(mac)
    mac.ring.newest().meta["display"] = 2
    assert not step.valid(mac)
    mac.media(packet(3, (1088, 736)))
    mac.ring.newest().meta.update(meta_received=True, scale=2)
    assert not step.valid(mac)


@pytest.mark.parametrize(
    "region, scale, inspect, cruise",
    [
        ([100, 100, 1040, 570], 2, (2048, 1122), (1152, 640)),
        ([100, 100, 992, 1170], 2, (1736, 2048), (800, 928)),
        ([100, 100, 2064, 444], 1, (2048, 441), (1824, 384)),
        ([100, 100, 321, 303], 1.5, (482, 455), (576, 544)),
        (None, 2, (2048, 1122), (1152, 640)),
        (None, 2, (1736, 2048), (800, 928)),
        (None, 1, (2048, 441), (1824, 384)),
    ],
)
def test_live_step_accepts_inspect_and_cruise_in_both_directions(mac, region, scale, inspect, cruise):
    if region:
        mac.capture_mode, mac.target_app = "app", "FixtureApp"
    step = None
    for seq, size in enumerate((inspect, cruise, inspect), 1):
        mac.media(packet(seq, size))
        frame = mac.ring.newest()
        frame.meta.update(meta_received=True, scale=scale)
        if region:
            frame.meta.update(region=region, windows=1)
        if step is not None:
            assert step.valid(mac)
        step = LiveStep(frame, mac.mode)


@pytest.mark.parametrize("scale, max_w, max_h, stride", [(2, 1800, 1200, 10), (1, 2560, 1440, 16)])
def test_window_sizes_survive_inspect_rounding_but_not_a_resize(scale, max_w, max_h, stride):
    for w in range(320, max_w + 1, stride):
        for h in range(300, max_h + 1, stride):
            pw, ph = w * scale, h * scale
            k = min(1, 2048 / max(pw, ph))
            meta = dict(meta_received=True, display=1, scale=scale, region=[0, 0, w, h], windows=1)
            inspect = Frame(b"inspect", int(pw * k + 0.5), int(ph * k + 0.5), 0, meta=meta)
            cruise = Frame(b"cruise", *compute_tile_dimensions(pw, ph)[:2], 0, meta=meta.copy())
            for source, latest in ((inspect, cruise), (cruise, inspect)):
                assert _approval_mismatch(source, latest, 0, allow_scaled_surface=True) == "pixels", meta
            cruise.meta["region"] = [0, 0, w + 1, h]
            assert _approval_mismatch(inspect, cruise, 0, allow_scaled_surface=True) == "geometry"


def test_window_metadata_cannot_authorize_an_unrelated_frame():
    meta = dict(meta_received=True, display=1, scale=2, region=[0, 0, 1040, 570], windows=1)
    inspect = Frame(b"inspect", 2048, 1122, 0, meta=meta)
    cruise = Frame(b"cruise", 1152, 640, 0, meta=meta)
    assert _approval_mismatch(inspect, cruise, 0) == "geometry"
    for other in (Frame(b"wrong grid", 1184, 640, 0, meta=meta), Frame(b"unrelated", 800, 600, 0, meta=meta)):
        assert _approval_mismatch(inspect, other, 0, allow_scaled_surface=True) == "geometry"
        assert _approval_mismatch(other, cruise, 0, allow_scaled_surface=True) == "geometry"
    for change in (dict(windows=2), dict(scale=1), dict(region=[1, 0, 1040, 570]), dict(hold_generation=1)):
        cruise.meta = meta | change
        assert _approval_mismatch(inspect, cruise, 0, allow_scaled_surface=True) == "geometry"


def test_live_step_skips_ax_wait_and_planner_setup(mac, monkeypatch, tmp_path):
    mac.capture_mode = "app"
    mac.target_app = "FixtureApp"
    mac.elements.put(ElementTable("old", 1, 1088, 704, {}))
    mac.media(packet(2))
    mac.ring.newest().meta.update(meta_received=True, windows=1, scale=2)
    wait = AsyncMock(wraps=mac.elements.wait_for)
    monkeypatch.setattr(mac.elements, "wait_for", wait)
    loads = Mock(wraps=session.load_instructions)
    provider = Mock(wraps=session.get_provider)
    decider = Mock(wraps=session.get_decider)
    monkeypatch.setattr(session, "load_instructions", loads)
    monkeypatch.setattr(session, "get_provider", provider)
    monkeypatch.setattr(session, "get_decider", decider)

    async def reply(raw):
        msg = json.loads(raw)
        if msg["type"] == "computer.commands":
            for cmd in msg["data"]["cmds"]:
                mac.resolve(cmd["cmd_id"], {"ok": True, "at": mac.clock.now()})

    mac.ws.send.side_effect = reply

    async def run():
        for _ in range(2):
            step = LiveStep(mac.ring.newest(), mac.mode)
            await mac.live_act(["click 120 100"], step=step)
            assert step.sent, step.error

    asyncio.run(run())
    wait.assert_not_awaited()
    loads.assert_not_called()
    provider.assert_not_called()
    decider.assert_not_called()
    for text in ("First", "Updated"):
        (tmp_path / "instructions.md").write_text(text)
        assert mac.brain(planning=True).instructions.lines == (text,)


def test_live_step_without_owner_proof_keeps_risk_checks(mac):
    mac.owner = False
    mac.media(packet(1))
    brain = mac.brain(direct=True, live_step=LiveStep(mac.ring.newest(), mac.mode))
    assert not brain.gate.direct
    assert brain.gate.mode == "mutating"
    assert brain.gate.decider is not None


def test_local_ws_disables_deflate(monkeypatch):
    listen = Mock(side_effect=OSError("stop before bind"))
    monkeypatch.setattr(server, "listen", listen)
    monkeypatch.setattr(server, "take_owner_token", lambda: None)
    with pytest.raises(OSError, match="stop before bind"):
        asyncio.run(server.serve("127.0.0.1", 0, Config(log_sessions=False)))
    assert listen.call_args.kwargs["compression"] is None


def test_jpeg_padding_after_eoi_is_accepted(mac):
    msg = packet(1) + b"\x00 \t\r\n\x00"
    mac.media(msg)
    assert mac.ring.newest().jpeg == msg[HEADER.size :]


def test_invalid_jpeg_never_enters_ring(mac):
    jpeg = packet(1)[HEADER.size :]
    sof = jpeg.index(b"\xff\xc0")
    sos = jpeg.index(b"\xff\xda")
    start = sos + 2 + int.from_bytes(jpeg[sos + 2 : sos + 4], "big")
    png = BytesIO()
    Image.new("RGB", (10, 10)).save(png, "PNG")
    empty_scan = jpeg[:start] + jpeg[-2:]
    for bad in (
        png.getvalue(),
        b"\xff\xd8\xff\xd9",
        jpeg[:-2],
        jpeg[:-10],
        jpeg[:-2] + b"\x00\n",
        jpeg + b"junk\x00",
        empty_scan,
        empty_scan + b"\x00\n",
        jpeg[:start] + b"\xff\x02" * 100 + jpeg[-2:] + b"\x00",
    ):
        with pytest.raises(OSError):
            mac.media(HEADER.pack(1, 1, 1) + bad)
    for edge in (4001, 65535):
        bomb = jpeg[: sof + 5] + edge.to_bytes(2, "big") * 2 + jpeg[sof + 9 :]
        with pytest.raises(ValueError, match="frame too large"):
            mac.media(HEADER.pack(1, 1, 1) + bomb)
    assert mac.ring.newest() is None


def test_socket_validation_never_decodes_full_pixels_on_loop(mac, monkeypatch):
    from PIL import JpegImagePlugin

    msg = packet(1)
    loop_thread = threading.get_ident()
    load = JpegImagePlugin.JpegImageFile.load

    def checked_load(image, *args, **kwargs):
        assert threading.get_ident() != loop_thread
        assert image.size < (1088, 704)
        return load(image, *args, **kwargs)

    monkeypatch.setattr(JpegImagePlugin.JpegImageFile, "load", checked_load)
    asyncio.run(mac.receive(msg))
    assert (mac.ring.newest().width, mac.ring.newest().height) == (1088, 704)


@pytest.mark.parametrize("boundary", ["stop", "hold"])
def test_pending_validation_cannot_resume_an_invalidated_view(mac, monkeypatch, boundary):
    async def run():
        started = asyncio.Event()
        resume = threading.Event()
        loop = asyncio.get_running_loop()
        validate = session._jpeg_size

        def paused(payload):
            loop.call_soon_threadsafe(started.set)
            assert resume.wait(3)
            return validate(payload)

        monkeypatch.setattr(session, "_jpeg_size", paused)
        incoming = asyncio.create_task(mac.receive(packet(1)))
        try:
            await asyncio.wait_for(started.wait(), 3)
            if boundary == "stop":
                await mac.stop(notify=False)
            else:
                mac.note_frames_held("paused")
                mac.note_frames_held(None)
        finally:
            resume.set()
        await incoming
        assert mac.ring.newest() is None
        await mac.receive(packet(2))
        assert mac.ring.newest().seq == 2

    asyncio.run(run())


def _cruise_packet(case):
    msg = packet(0, (1280, 831) if case == "legacy" else (1088, 704))
    if case == "over_cap":
        # Valid JPEG comments push an otherwise aligned frame over the wire limit.
        comment = b"\xff\xfe" + (64002).to_bytes(2, "big") + b"x" * 64000
        offset = HEADER.size + 2
        msg = msg[:offset] + comment * 3 + msg[offset:]
    return msg


@pytest.mark.parametrize("case", ["aligned", "legacy", "over_cap"])
def test_live_scaling_offloads_only_misses(mac, monkeypatch, case):
    from test_qwen_direct_session import _StubAdapter

    msg = _cruise_packet(case)
    workers = []
    loop_thread = threading.get_ident()

    def record_scale(*args, **kwargs):
        workers.append(threading.get_ident())
        result = scale_frame(*args, **kwargs)
        assert len(result.jpeg) <= REALTIME_MAX_IMAGE_BYTES
        return result

    monkeypatch.setattr(qwen_direct, "scale_frame", record_scale)

    async def run():
        adapter = _StubAdapter(["done ok\n"])
        agent = mac.live = qwen_direct.QwenDirectLiveAgent(mac, adapter=adapter, db_path=":memory:")
        await agent.start()
        try:
            await mac.receive(msg)
            await agent._run_utterance(bytes(640))
            assert len(adapter.turn_texts) == 1
        finally:
            await agent.close()

    asyncio.run(run())
    if case == "aligned":
        assert workers == []
    else:
        assert len(workers) == 1 and workers[0] != loop_thread


def _preview_agent(mac, case):
    mac.media(_cruise_packet(case))
    agent = qwen_direct.QwenDirectLiveAgent(mac, adapter=QwenRealtimeAdapter("offline"), db_path=":memory:")
    agent.duplex.transport.commit = AsyncMock()
    agent.duplex.current = Speech(authority=(), key=(0, "1"), onset=0, busy=False)
    return agent


@pytest.mark.parametrize("case", ["aligned", "legacy", "over_cap"])
def test_duplex_preview_reuses_jpeg_or_decodes_off_loop(mac, monkeypatch, case):
    async def run():
        agent = _preview_agent(mac, case)
        duplex = agent.duplex
        speech = duplex.current
        frame = mac.ring.newest()
        opened = []
        image_open = Image.open

        def record_open(*args, **kwargs):
            opened.append(threading.get_ident())
            return image_open(*args, **kwargs)

        try:
            monkeypatch.setattr(Image, "open", record_open)
            duplex.preview(speech)
            await speech.preview
            duplex.transport.commit.assert_awaited_once()
            sent = duplex.transport.commit.await_args.kwargs["frame"]
            assert (sent.seq, sent.frame_ts, sent.tier) == (frame.seq, frame.t, "cruise")
            assert (sent.width, sent.height) == (1088, 704)
            assert len(sent.jpeg) <= REALTIME_MAX_IMAGE_BYTES
            if case == "aligned":
                assert sent.jpeg is frame.jpeg and not opened
            else:
                assert opened and threading.get_ident() not in opened
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("transition", ["cleared", "replaced", "epoch", "cancel", "finalized"])
def test_duplex_preview_rechecks_speech_after_scaling(mac, monkeypatch, transition):
    async def run():
        agent = _preview_agent(mac, "legacy")
        duplex = agent.duplex
        speech = duplex.current
        duplex.owner = speech
        speech.eou.pcm_buf.extend(bytes(640))
        run_vision = agent._run_vision

        async def transition_before_return(*args, **kwargs):
            result = await run_vision(*args, **kwargs)
            if transition == "cleared":
                duplex.current = None
            elif transition == "epoch":
                duplex.wire_epoch += 1
            elif transition == "cancel":
                agent._cancel_event.set()
            else:
                speech.eou.pcm_buf.extend(bytes(640))
                speech.eou.commit()
                duplex.current = None
                if transition == "replaced":
                    duplex.current = Speech(authority=(), key=(0, "2"), onset=1, busy=False)
            return result

        monkeypatch.setattr(agent, "_run_vision", transition_before_return)
        try:
            duplex.preview(speech)
            await speech.preview
            if transition == "finalized":
                duplex.transport.commit.assert_awaited_once()
                assert duplex.transport.commit.await_args.kwargs["audio_pcm"] == bytes(640)
            else:
                duplex.transport.commit.assert_not_awaited()
                assert speech.preview is None
                assert not agent.context.previewing
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize("action", ["cancel_tools", "voice_stop", "revoke_memory"])
def test_duplex_preview_commits_new_speech_after_prior_cancel(mac, action):
    async def run():
        agent = _preview_agent(mac, "aligned")
        await agent.start()
        try:
            if action == "cancel_tools":
                agent.cancel_tools()
            elif action == "voice_stop":
                agent._interrupt_for_voice(stop=True)
            else:
                agent.revoke_memory()
            await asyncio.sleep(0)
            duplex = agent.duplex
            duplex.transport.commit = AsyncMock()
            speech = Speech(agent._capture_authority(), (duplex.epoch, "100"), 10.0, False)
            speech.eou.pcm_buf.extend(bytes(640))
            duplex.current = duplex.owner = speech
            duplex.wire_epoch += 1
            duplex.preview(speech)
            await speech.preview
            duplex.transport.commit.assert_awaited_once()
        finally:
            await agent.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("meta", "hi_size", "cruise_size"),
    [
        ({"display": 1, "scale": 2}, (2048, 1330), (1088, 704)),
        ({"display": 1, "scale": 1}, (1920, 1080), (1152, 640)),
        ({"display": 1, "scale": 2}, (2048, 1280), (1088, 672)),
        ({"display": 1, "scale": 2, "region": [0, 0, 1040, 570], "windows": 1}, (2048, 1122), (1152, 640)),
    ],
)
def test_copy_view_accepts_static_aligned_cruise_after_inspect(meta, hi_size, cruise_size):
    static_grid = base64.b64encode(bytes([100, 120, 140]) * 1024).decode("ascii")
    changed_grid = base64.b64encode(bytes([220, 40, 40]) * 1024).decode("ascii")
    hi = Frame(
        encode_jpeg(Image.new("RGB", hi_size, (100, 120, 140))),
        hi_size[0],
        hi_size[1],
        10.0,
        seq=10,
        meta=dict(meta, tile_grid=static_grid, meta_received=True),
    )
    cruise_static = Frame(
        encode_jpeg(Image.new("RGB", cruise_size, (100, 120, 140))),
        cruise_size[0],
        cruise_size[1],
        11.0,
        seq=11,
        meta=dict(meta, tile_grid=static_grid, meta_received=True),
    )
    cruise_changed = Frame(
        encode_jpeg(Image.new("RGB", cruise_size, (220, 40, 40))),
        cruise_size[0],
        cruise_size[1],
        12.0,
        seq=12,
        meta=dict(meta, tile_grid=changed_grid, meta_received=True),
    )
    assert _copy_view_changed(hi, cruise_static) is False
    assert _copy_view_changed(hi, cruise_changed) is True
