"""Keep the planner's zooms and accessibility hints tied to the same region."""

import asyncio

import pytest

from freefall.types import DisplayGeometry, Frame

from test_annotations import recording_brain
from brain_host import as_brain_host


@pytest.fixture(autouse=True)
def _mac_brain(monkeypatch):
    # The gates here (guide_brain) name macOS: the brain reads key names like a Mac
    # on every runner (tests/conftest.py).
    as_brain_host(monkeypatch, "macos")


def test_repeated_inspect_shares_one_zoom_in_a_request_only():
    a, b = "inspect 4 5 10 8", "inspect 40 20 30 22"
    brain, recorder = recording_brain([f"{a}\n{b}\n{a}\n", f"{a}\n", 'done "OK"\n'])
    asyncio.run(brain.run("Explain the fields"))

    assert recorder.seen[:4] == [a, b, a, a]
    assert [call["images"] for call in brain.provider.calls] == [1, 3, 2]
    context = brain.provider.calls[1]["messages"][1].content
    assert "Image 2 shows inspect (40, 20, 70, 42)" in context
    assert "Image 3 shows inspect (4, 5, 14, 13)" in context
    assert "Image 4 shows" not in context


def test_equal_pixels_at_different_positions_keep_both_labels():
    # The fixture is a solid color, so these equal-sized zooms have identical JPEGs.
    brain, _ = recording_brain(["inspect 4 5 10 8\ninspect 34 5 10 8\n", 'done "OK"\n'])
    asyncio.run(brain.run("Explain the two positions"))

    call = brain.provider.calls[1]
    assert call["images"] == 3
    assert "Image 2 shows inspect (4, 5, 14, 13)" in call["messages"][1].content
    assert "Image 3 shows inspect (34, 5, 44, 13)" in call["messages"][1].content


def test_retry_keeps_the_same_single_zoom_without_repeating_ax():
    from freefall.providers.base import ProviderError

    a = "inspect 4 5 10 8"
    brain, _ = recording_brain([f"{a}\n{a}\n", 'done "OK"\n'])
    brain.ring.newest().display = DisplayGeometry(1, 0, 0, 128, 96)
    seen, attempts = [], []
    brain.ax_chain = lambda x, y: seen.append((x, y)) or []
    original = brain.provider.stream

    async def serve(messages, *, images, **kwargs):
        attempts.append([(image.label, image.jpeg) for image in images])
        if len(attempts) == 2:
            raise ProviderError("HTTP 503 from fixture", status=503)
        async for item in original(messages, images=images, **kwargs):
            yield item

    brain.provider.stream = serve
    brain._blip_sleep = lambda _: asyncio.sleep(0)
    assert asyncio.run(brain.run("Explain this field")).status == "done"
    assert [len(items) for items in attempts] == [1, 2, 2]
    assert attempts[1] == attempts[2]
    assert len(seen) == 2


def test_repeated_zoom_keeps_linked_references_and_numbers_the_crops_after_them():
    a, b = "inspect 4 5 10 8", "inspect 40 20 30 22"
    brain, _ = recording_brain([f"{a}\n{b}\n{a}\n", 'done "OK"\n'])
    screen = brain.ring.newest()
    screen.meta.update(display=7, origin=[0, 0])

    async def references():
        # Identical pixels on two reference screens still represent different displays.
        return [
            Frame(screen.jpeg, 128, 96, screen.t, meta=dict(ordinal=n, display=n, origin=[128 * n, 0])) for n in (3, 2)
        ]

    brain.display_context = references
    asyncio.run(brain.run("Compare the fields"))

    call = brain.provider.calls[1]
    context = call["messages"][1].content
    assert call["images"] == 5
    assert "Use only image 1 (screen 1, display 7" in context
    assert "image 2 = screen 2" in context and "image 3 = screen 3" in context
    assert "Image 4 shows inspect (40, 20, 70, 42)" in context
    assert "Image 5 shows inspect (4, 5, 14, 13)" in context
    assert "Image 6 shows" not in context


@pytest.mark.parametrize("screens", [1, 2, 3])
def test_inspect_numbers_crops_after_the_actual_screen_frames(screens):
    brain, _ = recording_brain(["inspect 96 64 80 70\ninspect 4 5 10 8\n", 'done "OK"\n'])
    brain.cfg.frames_per_turn = 3
    frame = brain.ring.newest()
    for i in range(1, screens):
        brain.ring.push(Frame(frame.jpeg, frame.width, frame.height, 0.1 + i))
    asyncio.run(brain.run("Explain the fields"))

    call = brain.provider.calls[1]
    context = call["messages"][1].content
    assert call["images"] == screens + 2
    assert f"image {screens} for screen coordinates" in context
    assert f"Image {screens + 1} shows inspect (96, 64, 128, 96)" in context
    assert f"Image {screens + 2} shows inspect (4, 5, 14, 13)" in context


@pytest.mark.parametrize(
    ("region", "center"),
    [
        ("96 64 80 70", (112, 80)),  # clipped right and bottom
        ("-8 -4 20 14", (6, 5)),  # clipped left and top
        ("4 5 1 1", (4.5, 5.5)),  # one pixel
    ],
)
def test_inspect_queries_the_center_of_the_visible_pixels(region, center):
    brain, _ = recording_brain([f"inspect {region}\n", 'done "OK"\n'])
    brain.ring.newest().display = DisplayGeometry(1, -300, -50, 256, 192)
    seen = []
    brain.ax_chain = lambda x, y: seen.append((x, y)) or []
    asyncio.run(brain.run("Explain the field"))
    assert seen == [(-300 + 2 * center[0], -50 + 2 * center[1])]
    assert brain.provider.calls[1]["images"] == 2


def test_outside_inspect_does_not_report_an_unrelated_edge_control():
    brain, _ = recording_brain(["inspect 180 120 20 10\n", 'done "OK"\n'])
    brain.ring.newest().display = DisplayGeometry(1, 0, 0, 128, 96)
    seen = []
    brain.ax_chain = lambda x, y: seen.append((x, y)) or []
    asyncio.run(brain.run("Explain the field"))
    assert not seen
    call = brain.provider.calls[1]
    assert call["images"] == 1
    assert "outside the screenshot" in call["messages"][1].content


def test_identical_zoom_encodes_once_per_turn_but_repeats_accessibility_reads(monkeypatch):
    from PIL import Image

    a, b = "inspect 4 5 10 8", "inspect 40 20 30 22"
    brain, recorder = recording_brain([f"{a}\n{b}\n{a}\n", f"{a}\n", 'done "OK"\n'])
    brain.ring.newest().display = DisplayGeometry(1, 0, 0, 128, 96)
    opened, reads = [], []
    original = Image.open

    def track(*args, **kwargs):
        opened.append(True)
        return original(*args, **kwargs)

    monkeypatch.setattr(Image, "open", track)
    brain.ax_chain = lambda x, y: reads.append((x, y)) or []
    try:
        assert asyncio.run(brain.run("Explain these fields")).status == "done"
        assert recorder.seen[:4] == [a, b, a, a]
        assert reads == [(9, 9), (55, 31), (9, 9), (9, 9)]
        assert len(opened) == 3
        assert [call["images"] for call in brain.provider.calls] == [1, 3, 2]
    finally:
        brain.tasks.close()


def test_inspect_rechecks_changed_jpeg_with_the_same_bounds():
    from io import BytesIO

    from PIL import Image

    a = "inspect 4 5 10 8"
    brain, recorder = recording_brain([f"{a}\n{a}\n", 'done "OK"\n'])
    send = recorder.execute

    async def replace_pixels(cmd, frame):
        result = await send(cmd, frame)
        if len(recorder.seen) == 1:
            out = BytesIO()
            Image.new("RGB", (frame.width, frame.height), "black").save(out, "JPEG")
            frame.jpeg = out.getvalue()
        return result

    recorder.execute = replace_pixels
    try:
        assert asyncio.run(brain.run("Explain these fields")).status == "done"
        assert brain.provider.calls[1]["images"] == 3
    finally:
        brain.tasks.close()
