import base64
from dataclasses import replace
from io import BytesIO

import pytest
from PIL import Image, ImageDraw

from freefall.live.seed_view import encode_view, majority_rgb, visible_change
from freefall.types import DisplayGeometry, Frame

DISPLAYS = {
    7: {"id": 7, "origin": [-1440, -100], "width_pt": 1440, "height_pt": 900, "scale": 2},
    9: {"id": 9, "origin": [0, 0], "width_pt": 1920, "height_pt": 1080, "scale": 1},
}


def capture(size=(800, 500), background="#f0f4f7"):
    image = Image.new("RGB", size, background)
    draw = ImageDraw.Draw(image)
    w, h = size
    draw.rectangle((0, 0, w // 4, h // 4), fill="#2755b0")
    draw.rectangle((3 * w // 4, 3 * h // 4, w - 1, h - 1), fill="#ee3322")
    buf = BytesIO()
    image.save(buf, "JPEG")
    return Frame(
        buf.getvalue(),
        w,
        h,
        12.345,
        seq=17,
        meta={"display": 7, "region": [-1440, -100, 800, 500], "scale": 2, "windows": 1, "hold_generation": 3},
    )


def decode(view):
    return Image.open(BytesIO(base64.b64decode(view.image, validate=True)))


def test_visible_change_is_only_a_comparison_of_shared_pixels():
    before = encode_view(capture(), DISPLAYS, private=True)
    after = encode_view(capture(background="#10df22"), DISPLAYS, private=True)
    assert visible_change(before, before) == {"changed_percent": 0}
    change = visible_change(before, after)
    assert 75 < change["changed_percent"] < 95
    red, green, blue = change["new_majority_rgb"]
    assert green > 200 and red < 50 and blue < 50
    assert majority_rgb(base64.b64decode(after.image)) == [red, green, blue]
    assert majority_rgb(b"invalid") is None
    assert not visible_change(before, replace(after, context_only=True))
    assert not visible_change(before, replace(after, image="not-a-jpeg"))
    assert not visible_change(before, encode_view(capture((320, 240)), DISPLAYS, private=True))


def test_shared_screen_has_only_desktop_pixels():
    frame = capture((1920, 1080))
    view = encode_view(frame, DISPLAYS, private=False)
    assert view.frame_id == "frame_17"
    with decode(view) as image:
        assert image.format == "JPEG"
        assert image.size == (view.width, view.height) == (1280, 720)
        assert image.getpixel((0, 0))[2] > 150
        assert image.getpixel((view.width - 1, view.height - 1))[0] > 190


def test_private_has_no_layout_labels_pointer_or_client_clock():
    f = capture()
    expected = encode_view(f, {}, private=True)
    f.label = "OTHER APP"
    f.meta.update(display=9, client_ts=3981234567, pointer=[999, 999], title="SECRET")
    assert encode_view(f, DISPLAYS, private=True).image == expected.image
    assert encode_view(f, DISPLAYS, private=False).image == expected.image


def test_scaled_crop_maps_to_source_jpeg():
    f = capture((1440, 1800))
    f.meta["region"] = [-1000, 0, 720, 900]
    view = encode_view(f, DISPLAYS, private=True)
    assert (view.width, view.height) == (720, 900)
    assert view.to_source(120, 300) == (241, 601)
    assert view.to_source(719, 899) == (1439, 1799)
    for x, y in [(0, 900), (720, 0), (-1, 0), (0, -1), (True, 0), (0, 1.0)]:
        with pytest.raises(ValueError):
            view.to_source(x, y)


@pytest.mark.parametrize("size", [(1, 1), (1, 60000), (60000, 1)])
def test_narrow_frames_have_bounded_output_and_no_clickable_padding(size):
    view = encode_view(capture(size), DISPLAYS, private=False)
    with decode(view) as image:
        assert min(image.size) <= 720 and max(image.size) <= 2560
        assert image.size == (view.width, view.height)
        with pytest.raises(ValueError):
            view.to_source(view.width, 0)
        assert all(0 <= v < n for v, n in zip(view.to_source(view.width - 1, view.height - 1), size))


def test_heartbeat_and_mutable_capture_metadata():
    f = capture()
    view = encode_view(f, DISPLAYS, private=False)
    assert view.to_source(799, 499) == (799, 499)
    assert view.matches(f)
    assert view.matches(replace(f, seq=18, t=14, changed=False, meta=dict(f.meta, captured=13)))
    for seq in (16, -1, 2**32, True, 17.0):
        assert not view.matches(replace(f, seq=seq))
    assert not view.matches(replace(f, jpeg=capture(background="black").jpeg))
    assert not view.matches(replace(f, width=799))
    for k, v in dict(display=9, scale=1, windows=2, hold_generation=4).items():
        assert not view.matches(replace(f, meta={**f.meta, k: v}))
    f.meta["region"][0] += 1
    assert not view.matches(f)
    f.display = DisplayGeometry(7, -1440, -100, 1440, 900)
    local = encode_view(f, {}, private=False)
    f.display.x = 0
    assert not local.matches(f)


@pytest.mark.parametrize(
    "changes",
    [
        {"seq": True},
        {"seq": -1},
        {"t": 1e308},
        {"display": DisplayGeometry(9, 0, 0, 1920, 1080)},
        {"meta": {"display": True}},
        {"jpeg": b"bad"},
        {"width": 799},
        {"meta": {"scale": float("nan")}},
        {"meta": {"region": [0, 0, 0, 1]}},
        {"meta": {"hold_generation": -1}},
    ],
)
def test_invalid_frame(changes):
    with pytest.raises(ValueError):
        encode_view(replace(capture(), **changes), {}, private=False)


def test_cursor_never_changes_action_pixels():
    f = capture((1440, 1800))
    for private in (True, False):
        plain = encode_view(f, DISPLAYS, private=private)
        other = encode_view(f, DISPLAYS, private=private, cursor=(1440, 0))
        here = encode_view(f, DISPLAYS, private=private, cursor=(420, 300))
        assert other.image == plain.image
        assert here.image == plain.image


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("click 30 40", "click 61 81 left"),
        ("drag 30 40 55 65", "drag 61 81 111 131"),
        ("scroll 30 40 0 -3", "scroll 61 81 0 -3"),
        ("pen 12 14 20 21 15 17", "pen 25 29 40 42 30 34"),
        ("stroke 1 2 3 4 5 6", "stroke 3 5 7 9 11 13"),
        ("circle 30 40 10", "circle 61 81 20"),
        ("arrow 3 5 300 500", "arrow 7 11 601 1001"),
    ],
)
def test_scaled_lines(line, expected):
    from freefall.commands import parse_line
    from freefall.live.seed_view import source_line

    view = encode_view(capture((1440, 1800)), DISPLAYS, private=True)
    cmd = parse_line(line, width=view.width, height=view.height)
    assert source_line(view, cmd) == expected


def test_reused_pixels_keep_distinct_frame_ids_and_cannot_cross_geometry():
    from freefall.live.seed_view import ViewEncoder

    encoder = ViewEncoder()
    a = capture((1600, 900))
    b = replace(a, seq=18, t=13.275)
    first = encoder.encode(a, DISPLAYS, private=False)
    second = encoder.encode(b, DISPLAYS, private=False)
    assert first.image == second.image
    assert second.frame_id == "frame_18"
    assert second.image == encode_view(b, DISPLAYS, private=False).image
    with pytest.raises(ValueError):
        encoder.encode(replace(b, width=1601), DISPLAYS, private=False)


@pytest.mark.parametrize("width,height", [(1280, 540), (720, 640), (1453, 863), (600, 1300)])
def test_visual_coordinates_use_the_whole_wire_image_and_only_the_shared_area(width, height):
    view = encode_view(capture((width, height)), {}, private=False)
    with decode(view) as image:
        assert image.size == (view.width, view.height)
    x, y = width * 3 // 4, height // 2
    assert view.grid_line("click 750 500") == f"click {x} {y} left"
    assert view.grid_line("drag 90 100 1000 1000").endswith(f" {999 * width // 1000} {999 * height // 1000}")
    assert view.grid_line("scroll 750 500 -12 15") == f"scroll {x} {y} -12 15"


def test_retina_crop_marker_maps_from_full_canvas_to_capture():
    # Same fixture as BackgroundMouseTests.retinaCropMarkerHitsWindowLocalPoint.
    image = Image.new("RGB", (1280, 800), "black")
    ImageDraw.Draw(image).rectangle((310, 424, 330, 444), fill="white")
    buf = BytesIO()
    image.save(buf, "JPEG")
    frame = Frame(
        buf.getvalue(),
        1280,
        800,
        1.0,
        seq=17,
        meta={"display": 7, "region": [-750, 50, 800, 500], "scale": 2, "windows": 1},
    )
    view = encode_view(frame, DISPLAYS, private=True)
    with decode(view) as wire:
        # Locate the marker independently of the encoder's coordinate math.
        area = wire.crop((0, 0, wire.width, view.height)).convert("L")
        bounds = area.point(lambda p: 255 if p > 200 else 0).getbbox()
        assert bounds is not None
        left, top, right, bottom = bounds
        x = round(500 * (left + right) / wire.width)
        y = round(500 * (top + bottom) / wire.height)
    line = view.grid_line(f"click {x} {y}")
    sx, sy = map(int, line.split()[1:3])
    assert abs(sx - 320) <= 1 and abs(sy - 434) <= 1
    assert view.grid_line("click 250 950") == "click 320 760 left"


@pytest.mark.parametrize("y", [1784, 180, 982])
def test_desktop_grid_hits_retina_marker(y):
    image = Image.new("RGB", (3024, 1964), "black")
    ImageDraw.Draw(image).rectangle((1502, y - 10, 1522, y + 10), fill="white")
    buf = BytesIO()
    image.save(buf, "JPEG")
    view = encode_view(Frame(buf.getvalue(), *image.size, 1.0, seq=17), {}, private=False)
    line = view.grid_line(f"click 500 {round(y * 1000 / image.height)}")
    x_hit, y_hit = map(int, line.split()[1:3])
    assert abs(y_hit - y) <= 2 and abs(x_hit - 1512) <= 2
    with decode(view) as wire:
        assert wire.size == (view.width, view.height)
        assert wire.getpixel((wire.width // 2, round(y * wire.height / image.height)))[0] > 200


def test_foreground_payload_reuse_is_bounded_to_one_stream_and_sharing_mode(monkeypatch):
    from freefall.live.seed_view import ViewEncoder

    frame = capture((640, 400))
    copy = replace(frame, seq=18, t=14, jpeg=bytes(bytearray(frame.jpeg)), changed=False)
    encoder = ViewEncoder()
    packed = []
    save = Image.Image.save

    def count(image, *args, **kwargs):
        packed.append(image.size)
        return save(image, *args, **kwargs)

    monkeypatch.setattr(Image.Image, "save", count)
    first = encoder.encode(frame, DISPLAYS, private=False)
    next_view = encoder.encode(copy, DISPLAYS, private=False, cursor=(80, 40))
    assert next_view.image == first.image and next_view.frame_id == "frame_18"
    assert next_view._jpeg is copy.jpeg and not next_view.matches(frame)
    assert len(packed) == 1
    for invalid in (replace(copy, t=-1), replace(copy, seq=True), replace(copy, width=639)):
        with pytest.raises(ValueError):
            encoder.encode(invalid, DISPLAYS, private=False)

    encoder.encode(copy, DISPLAYS, private=True)
    for generation in (4, 5):
        changed = replace(copy, meta=dict(copy.meta, hold_generation=generation))
        encoder.encode(changed, DISPLAYS, private=False)
    assert len(packed) == 4
    encoder.encode(copy, DISPLAYS, private=False)  # the first of four keys was evicted
    ViewEncoder().encode(copy, DISPLAYS, private=False)
    assert len(packed) == 6


def test_reference_headers_are_redrawn_even_when_the_scaled_size_matches():
    from freefall.live.seed_view import ViewEncoder

    frame = capture((640, 400))
    encoder = ViewEncoder()
    foreground = encoder.encode(frame, DISPLAYS, private=False)
    shifted = {**DISPLAYS, 9: dict(DISPLAYS[9], origin=[0, 350])}
    seen = set()
    for f, displays, private, cursor in [
        (frame, DISPLAYS, False, (20, 30)),
        (replace(frame, t=21), DISPLAYS, False, (20, 30)),
        (frame, DISPLAYS, False, (400, 320)),
        (frame, shifted, False, (20, 30)),
        (frame, DISPLAYS, True, (20, 30)),
    ]:
        ref = encoder.encode(f, displays, private=private, cursor=cursor, context_only=True)
        assert ref.image == encode_view(f, displays, private=private, cursor=cursor, context_only=True).image
        assert ref.context_only and ref.image not in seen and ref.image != foreground.image
        seen.add(ref.image)
    assert encode_view(frame, DISPLAYS, private=False, pixels=encoder.pixels).image == foreground.image
