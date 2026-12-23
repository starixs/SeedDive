"""Reduced-scale JPEG decoding for the realtime views, without changing scene checks."""

import base64
import io

import pytest
from PIL import Image, ImageDraw

from freefall.capture.gate import draft
from freefall.live import seed_realtime
from freefall.live.seed_view import encode_view, same_scene
from freefall.types import Frame


def jpeg(image: Image.Image, quality: int = 85) -> bytes:
    buf = io.BytesIO()
    image.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


@pytest.mark.parametrize(
    "source,size",
    [
        ((2880, 1800), (1152, 720)),
        ((2881, 1801), (720, 450)),
        ((2560, 1600), (720, 450)),
        ((1440, 900), (1152, 720)),
    ],
)
def test_draft_reduces_a_jpeg_but_never_below_the_requested_size(source, size):
    with Image.open(io.BytesIO(jpeg(Image.new("RGB", source, "#204080"))), formats=["JPEG"]) as image:
        draft(image, size)
        assert image.size[0] >= size[0] and image.size[1] >= size[1]
        if source[0] >= 2 * size[0] and source[1] >= 2 * size[1]:
            assert image.size < source
        else:
            assert image.size == source
        image.load()
        assert image.mode == "RGB"


def test_draft_keeps_orientation_and_colour():
    image = Image.new("RGB", (2880, 1800), "#204080")
    image.paste((220, 40, 40), (0, 0, 1440, 900))
    with Image.open(io.BytesIO(jpeg(image)), formats=["JPEG"]) as decoded:
        draft(decoded, (1152, 720))
        assert decoded.size == (1440, 900)
        r, g, b = decoded.getpixel((100, 100))
        assert r > 180 and g < 90 and b < 90
        r, g, b = decoded.getpixel((1300, 800))
        assert b > 90 and r < 80


def test_draft_is_only_a_jpeg_hint():
    buf = io.BytesIO()
    Image.new("RGB", (1000, 800), "#204080").save(buf, "PNG")
    with Image.open(io.BytesIO(buf.getvalue())) as image:
        draft(image, (100, 100))
        assert image.size == (1000, 800)


@pytest.mark.parametrize(
    "size,expected",
    [
        ((2880, 1800), (1152, 720)),
        ((2881, 1801), (1152, 720)),
        ((2880, 2880), (720, 720)),
        ((1440, 900), (1152, 720)),
    ],
)
def test_large_views_keep_their_size_and_orientation(size, expected):
    image = Image.new("RGB", size, "#f0f4f7")
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, size[0] // 2, size[1] // 2), fill="#cc2244")
    draw.rectangle((size[0] // 2, size[1] // 2, size[0], size[1]), fill="#2255cc")
    frame = Frame(jpeg(image), *size, 1.0, seq=17, meta={"display": 7, "windows": 1})
    view = encode_view(frame, {}, private=True)
    assert (view.width, view.height) == expected
    with Image.open(io.BytesIO(base64.b64decode(view.image)), formats=["JPEG"]) as wire:
        assert wire.size == expected
        assert wire.getpixel((expected[0] // 4, expected[1] // 4))[0] > 150
        assert wire.getpixel((3 * expected[0] // 4, 3 * expected[1] // 4))[2] > 150


def screen_jpeg(size, marks=()):
    image = Image.new("RGB", size, "#f0f4f7")
    draw = ImageDraw.Draw(image)
    for i in range(size[1] // 60):
        draw.rectangle((40, 30 + i * 60, size[0] - 40, 64 + i * 60), fill="#dde3ee")
    for box, colour in marks:
        draw.rectangle(box, fill=colour)
    return jpeg(image)


def test_same_scene_tolerates_a_small_mark_and_reports_an_overlay():
    size = (2880, 1800)
    base = screen_jpeg(size)
    cursor = screen_jpeg(size, [((900, 700, 904, 712), "#111111")])
    dialog = screen_jpeg(size, [((700, 500, 2100, 1300), "#ffffff"), ((900, 850, 1500, 920), "#333333")])
    assert same_scene(base, cursor)
    assert not same_scene(base, dialog)


def test_same_scene_keeps_full_decode_decisions_in_both_directions():
    def frame(panel):
        image = Image.new("RGB", (1280, 720), "white")
        if panel:
            image.paste((61, 65, 73), (350, 120, 510, 248))
        return jpeg(image, quality=70)

    plain, marked = frame(False), frame(True)
    assert not same_scene(plain, marked)
    assert not same_scene(marked, plain)


def test_draft_preserves_the_valid_source_box_for_odd_dimensions():
    image = Image.new("RGB", (2881, 2881), "white")
    ImageDraw.Draw(image).rectangle((2800, 1440, 2804, 1600), fill="black")
    with Image.open(io.BytesIO(jpeg(image)), formats=["JPEG"]) as decoded:
        box = draft(decoded, (720, 720))
        assert box == (0, 0, 720.25, 720.25)


def test_large_odd_view_keeps_its_edge_coordinates():
    image = Image.new("RGB", (2881, 2881), "white")
    ImageDraw.Draw(image).rectangle((2800, 1440, 2804, 1600), fill="black")
    frame = Frame(jpeg(image), 2881, 2881, 1.0, seq=1, meta={"display": 1, "windows": 1})
    view = encode_view(frame, {}, private=True)
    assert (view.width, view.height) == (720, 720)
    with Image.open(io.BytesIO(base64.b64decode(view.image)), formats=["JPEG"]) as decoded:
        row = 380
        values = [decoded.getpixel((x, row))[0] for x in range(decoded.width)]
        darkest = min(range(decoded.width), key=values.__getitem__)
        source_x, _ = view.to_source(darkest, row)
    assert 2800 <= source_x < 2804


def test_realtime_jpeg_odd_size_keeps_its_edge_coordinates():
    image = Image.new("RGB", (2881, 2881), "white")
    ImageDraw.Draw(image).rectangle((2800, 1440, 2804, 1600), fill="black")
    encoded = seed_realtime._jpeg(jpeg(image))
    with Image.open(io.BytesIO(base64.b64decode(encoded)), formats=["JPEG"]) as decoded:
        assert (decoded.width, decoded.height) == (720, 720)
        row = round(1520 * decoded.height / 2881)
        values = [decoded.getpixel((x, row))[0] for x in range(decoded.width)]
        darkest = min(range(decoded.width), key=values.__getitem__)
    source_x = (darkest + 0.5) * 2881 / 720
    assert 2800 <= source_x < 2804
