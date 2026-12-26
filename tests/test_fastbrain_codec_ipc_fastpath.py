"""Offline checks at the Mac cruise, media ingress and live dispatch boundaries."""

import asyncio
import threading
from unittest.mock import AsyncMock

import brain_host
import pytest
from PIL import Image

from freefall.capture import encode_jpeg
from freefall.config import Config
from freefall.live import qwen_direct
from freefall.server.dispatch import LiveStep
from freefall.server.session import HEADER, Session
from freefall.skydive.vision import REALTIME_MAX_IMAGE_BYTES, scale_frame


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


def test_cruise_jpeg_passes_through_unchanged():
    for seq in range(1, 9):
        jpeg = encode_jpeg(Image.new("RGB", (1088, 704), (seq * 20, 30, 40)))
        result = scale_frame(jpeg, frame_ts=seq / 4, seq=seq, max_bytes=REALTIME_MAX_IMAGE_BYTES)
        assert result.jpeg is jpeg and result.jpeg_quality == 0 and result.tiles == 748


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


@pytest.mark.parametrize("case", ["aligned", "legacy", "over_cap"])
def test_live_scaling_offloads_only_misses(mac, monkeypatch, case):
    from test_qwen_direct_session import _StubAdapter

    msg = packet(0, (1280, 831) if case == "legacy" else (1088, 704))
    if case == "over_cap":
        # Valid JPEG comments push an otherwise aligned frame over the wire limit.
        comment = b"\xff\xfe" + (64002).to_bytes(2, "big") + b"x" * 64000
        offset = HEADER.size + 2
        msg = msg[:offset] + comment * 3 + msg[offset:]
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
