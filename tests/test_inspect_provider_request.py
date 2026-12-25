"""Check the images a planner actually receives after an inspect turn (#1864)."""

import asyncio
import base64
from contextlib import closing
from io import BytesIO

import pytest
from PIL import Image

from brain_host import as_brain_host
from freefall.capture.ring import FrameRing
from freefall.providers.openai_responses import inputs
from freefall.types import DisplayGeometry, Frame
from test_annotations import recording_brain


def screen(t, gray, display=11, *, targets=False):
    image = Image.new("L", (128, 96), gray)
    if targets:
        # Give equal-sized crops different pixels so swapping them is observable.
        image.paste(0, (16, 16, 40, 40))
        image.paste(255, (80, 16, 104, 40))
    buf = BytesIO()
    image.save(buf, "JPEG")
    return Frame(buf.getvalue(), *image.size, t, display=DisplayGeometry(display, 0, 0, *image.size, scale=1))


def jpeg(part):
    assert part["type"] == "input_image"
    prefix, data = part["image_url"].split(",", 1)
    assert prefix == "data:image/jpeg;base64"
    return base64.b64decode(data, validate=True)


@pytest.mark.parametrize(("screens", "display"), [(1, 22), (4, 11)], ids=["switch-and-evict", "four-screens"])
def test_inspect_pixels_follow_the_numbered_screens_in_the_responses_input(monkeypatch, screens, display):
    as_brain_host(monkeypatch, "macos")
    brain, _ = recording_brain(["inspect 16 16 24 24\ninspect 80 16 24 24\n", 'done "OK"\n'])
    monkeypatch.setattr(brain.clock, "now", lambda: 0.5)
    brain.cfg.frames_per_turn = 4
    brain.ring = FrameRing(screens)
    original = screen(0.3, 128, targets=True)
    current = screen(0.4, 192, display)
    frames = [screen(0.1, 48), screen(0.2, 96), original]
    for frame in frames:
        brain.ring.push(frame)

    requests = []
    stream = brain.provider.stream

    def capture(messages, *, images, **options):
        requests.append(inputs(messages, images)[-1]["content"])
        if len(requests) == 1:
            # The inspect commands refer to the screen already sent, even if the ring advances.
            brain.ring.push(current)
        return stream(messages, images=images, **options)

    brain.provider.stream = capture
    with closing(brain.tasks):
        asyncio.run(brain.run("Explain the two regions"))
    first, second = requests
    assert jpeg(first[-1]) == original.jpeg
    text, *parts = second
    assert text["type"] == "input_text"
    assert len(parts) == screens + 2
    assert [jpeg(p) for p in parts[:screens]] == [f.jpeg for f in (frames + [current])[-screens:]]
    assert f"image {screens} for screen coordinates" in text["text"]
    assert f"Image {screens + 1} shows inspect (16, 16, 40, 40)" in text["text"]
    assert f"Image {screens + 2} shows inspect (80, 16, 104, 40)" in text["text"]
    with Image.open(BytesIO(jpeg(parts[-2]))) as left, Image.open(BytesIO(jpeg(parts[-1]))) as right:
        assert left.convert("L").getextrema()[1] < 32
        assert right.convert("L").getextrema()[0] > 223
