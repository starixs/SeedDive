"""Live frame gating, with synthetic inputs only."""

import asyncio
import threading
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image, ImageDraw

from freefall.capture.gate import encode_jpeg
from freefall.config import Config
from freefall.live import agent as live
from freefall.live.fake import FakeLiveBackend
from freefall.live.resolve import Resolver
from freefall.server.session import Session
from freefall.types import Frame


def session():
    return Session(Config(provider="fake:scripted", decider="local", grounder="", live_provider="fake:fixture"))


def make_agent():
    s = session()
    return live.LiveAgent(s, FakeLiveBackend(), Resolver(None, None, s.ring.newest), None)


def pump(frames, *, crops=False, replies=None, idle_s=0):
    """One push per wake, None for a timeout. Leave the latest frame in the ring."""
    a = make_agent()
    ring = a.s.ring
    ring.wait_for = AsyncMock(side_effect=(ring.push(f) if f is not None else None for f in frames))
    a.frame_gap = lambda: 0
    a.backend.prefers_crops = crops
    a.backend.idle_s = idle_s
    a.backend.send_frame = AsyncMock(side_effect=replies, return_value=True)
    with pytest.raises(StopAsyncIteration):
        asyncio.run(a._frames())
    return a, [c.args for c in a.backend.send_frame.await_args_list]


def test_exact_duplicates_avoid_decode_and_thumbnail_but_keep_fresh_keepalive(monkeypatch):
    jpeg = encode_jpeg(Image.new("RGB", (320, 160)))
    frames = [Frame(bytes(bytearray(jpeg)), 320, 160, i, meta={"captured": i}) for i in range(101)]
    opened = Mock(wraps=Image.open)
    thumbs = Mock(wraps=live._thumbnail)
    monkeypatch.setattr(Image, "open", opened)
    monkeypatch.setattr(live, "_thumbnail", thumbs)
    a, sent = pump([*frames, None], idle_s=61)
    assert opened.call_count == thumbs.call_count == 1
    assert sent == [(frames[0], ""), (frames[-1], "")]
    assert (sent[-1][0].seq, sent[-1][0].t, sent[-1][0].meta["captured"]) == (101, 100, 100)
    assert a.metrics.frames_skipped == 100 and a.summary()["frames_sent"] == 2


def test_rejected_full_and_crop_retry_and_only_accepted_source_is_cached(monkeypatch):
    screen = Image.new("RGB", (320, 160))
    base = encode_jpeg(screen)
    screen.paste("white", (64, 48, 96, 80))
    patch = encode_jpeg(screen)
    thumbs = Mock(wraps=live._thumbnail)
    monkeypatch.setattr(live, "_thumbnail", thumbs)
    frames = [Frame(j, 320, 160, t, changed=False) for t, j in enumerate([base, base, patch, patch, patch, base])]
    a, sent = pump(frames, crops=True, replies=[False, True, False, True, True])
    assert thumbs.call_count == 5  # one per non-duplicate, never re-thumbnail the prior screen
    assert [f.t for f, _ in sent] == [0, 1, 2, 3, 5]
    assert [bool(note) for _, note in sent] == [False, False, True, True, True]
    assert sent[2][0].meta["crop"] == sent[3][0].meta["crop"]
    assert sent[3][0].seq == 4
    assert a.summary()["crops_sent"] == 2 and a.metrics.frames_sent == 3 and a.metrics.frames_skipped == 1


def test_full_keepalive_after_rejected_crop_replaces_the_baseline():
    screen = Image.new("RGB", (320, 160))
    base = encode_jpeg(screen)
    screen.paste("white", (64, 48, 96, 80))
    patch = encode_jpeg(screen)
    frames = [Frame(j, 320, 160, t) for t, j in enumerate([base, patch, patch, base])]
    a, sent = pump([*frames[:2], None, *frames[2:]], crops=True, replies=[True, False, True, True], idle_s=61)
    assert [(f.seq, bool(note)) for f, note in sent] == [(1, False), (2, True), (2, False), (4, True)]
    assert a.metrics.frames_sent == 3 and a.metrics.crops_sent == 1 and a.metrics.frames_skipped == 1


def test_crop_region_stays_on_the_changed_area_after_backend_enables_crops():
    def frame(left):
        image = Image.new("RGB", (1280, 720), "white")
        draw = ImageDraw.Draw(image)
        draw.rectangle((900, 400, 904, 480), fill="black")
        draw.rectangle((left, 80, left + 8, 160), fill="black")
        return encode_jpeg(image)

    agent = live.LiveAgent.__new__(live.LiveAgent)
    agent.crop_below = 0.3
    agent.backend = Mock(prefers_crops=False, reconnects=0)
    first = Frame(frame(98), 1280, 720, 0.0, seq=1)
    second = Frame(frame(97), 1280, 720, 1.0, seq=2)

    async def run():
        accepted = await agent._frame_update(first, None, False)
        assert accepted is not None
        agent.backend.prefers_crops = True
        return await agent._frame_update(second, accepted[2], False)

    result = asyncio.run(run())
    assert result is not None
    sent, _, _ = result
    assert sent is not second
    x, y, w, h = sent.meta["crop"]
    assert x <= 97 and x + w >= 105 and y <= 80 and y + h >= 160
    assert x + w < 900


def test_large_frame_thumbnail_keeps_its_exact_size_and_crop_sees_full_pixels(monkeypatch):
    screen = Image.new("RGB", (999, 777), "white")
    screen.paste("black", (100, 100, 140, 140))
    base = Frame(encode_jpeg(Image.new("RGB", (999, 777), "white")), 999, 777, 0)
    patch = Frame(encode_jpeg(screen), 999, 777, 1)
    agent = live.LiveAgent.__new__(live.LiveAgent)
    agent.crop_below = 0.5
    seen = []

    def crop(f, img, box):
        seen.append((img.size, box))
        return f, "note"

    monkeypatch.setattr(agent, "_crop", crop)
    thumb, changed, result = agent._prepare_frame(base, None, True)
    assert thumb.size == (160, 124) and changed and result is None
    thumb, changed, result = agent._prepare_frame(patch, thumb, True)
    assert changed and result is not None
    assert seen and seen[0][0] == (999, 777)


def test_small_gated_differences_do_not_move_the_baseline():
    frames = [Frame(encode_jpeg(Image.new("RGB", (64, 64), (v, v, v))), 64, 64, t) for t, v in enumerate([0, 17, 34])]
    a, sent = pump(frames)
    assert sent == [(frames[0], ""), (frames[2], "")]
    assert a.metrics.frames_skipped == 1


def test_view_changes_require_a_full_frame_even_for_identical_pixels():
    jpeg = encode_jpeg(Image.new("RGB", (320, 160)))
    frames = [
        Frame(jpeg, 320, 160, 0, meta={"display": 1}),
        Frame(jpeg, 320, 160, 1, meta={"display": 2}),
        Frame(encode_jpeg(Image.new("RGB", (640, 320))), 640, 320, 2, meta={"display": 2}),
    ]
    _, sent = pump(frames, crops=True)
    assert sent == [(f, "") for f in frames]


@pytest.mark.parametrize("edge", ["audio", "hold", "restore", "reconnect", "display", "cancel"])
def test_frame_work_yields_to_audio_and_rechecks_the_current_view(monkeypatch, edge):
    async def run():
        agent = make_agent()
        ring = agent.s.ring
        screen = Image.new("RGB", (320, 160))
        first = Frame(encode_jpeg(screen), 320, 160, 0, meta={"display": 1})
        screen.paste("white", (64, 48, 96, 80))
        second = Frame(encode_jpeg(screen), 320, 160, 1, meta={"display": 1})
        ring.wait_for = AsyncMock(side_effect=(ring.push(f) for f in [first, second]))
        agent.frame_gap = lambda: 0
        agent.backend.prefers_crops = True
        agent.backend.send_frame = AsyncMock(return_value=True)
        agent.backend.send_audio = AsyncMock()
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        entered = asyncio.Event()
        resume = threading.Event()
        crop = agent._crop

        def pause(*args):
            # Do not block the event loop if this regresses to synchronous work.
            assert threading.get_ident() != loop_thread
            loop.call_soon_threadsafe(entered.set)
            assert resume.wait(timeout=5)
            return crop(*args)

        monkeypatch.setattr(agent, "_crop", pause)
        frames = asyncio.create_task(agent._frames())
        started = asyncio.create_task(entered.wait())
        try:
            ready, _ = await asyncio.wait({frames, started}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
            if frames in ready:
                await frames
            assert started in ready
            if edge in ("hold", "restore"):
                agent.s.note_frames_held("paused")
                if edge == "restore":
                    agent.s.note_frames_held(None)
            elif edge == "reconnect":
                agent.backend.reconnects += 1
            elif edge == "display":
                second.meta["display"] = 2
            elif edge == "cancel":
                frames.cancel()
            else:
                agent.feed_audio(b"\x01\x00" * 480)
                agent.audio_q.put_nowait(None)
                await asyncio.wait_for(agent._audio(), timeout=2)
                agent.backend.send_audio.assert_awaited_once()
            resume.set()
            with pytest.raises(asyncio.CancelledError if edge == "cancel" else StopAsyncIteration):
                await frames
            sent = [c.args for c in agent.backend.send_frame.await_args_list]
            if edge in ("hold", "restore", "cancel"):
                assert sent == [(first, "")]
            elif edge == "audio":
                assert len(sent) == 2 and sent[1][0].meta["crop"]
            else:
                assert sent == [(first, ""), (second, "")]
            assert agent.metrics.crops_sent == int(edge == "audio")
            assert agent.metrics.frames_sent == len(sent)
        finally:
            resume.set()
            started.cancel()
            frames.cancel()
            await asyncio.gather(started, frames, return_exceptions=True)
            await agent.s.close()

    asyncio.run(run())
