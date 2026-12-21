import base64
from dataclasses import replace
from io import BytesIO

import pytest
from PIL import Image, ImageDraw

from freefall.live.seed_view import encode_view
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


def test_shared_screen_and_map():
    frame = capture((1920, 1080))
    view = encode_view(frame, DISPLAYS, private=False)
    assert view.frame_id == "frame_17"
    with decode(view) as image:
        assert image.format == "JPEG"
        assert image.width == view.width and view.height < image.height <= 720
        assert image.getpixel((0, 0))[2] > 150
        assert image.getpixel((view.width - 1, view.height - 1))[0] > 190
        footer = image.crop((0, view.height, image.width, image.height))
        assert footer.crop((0, 0, 400, footer.height)).convert("L").getextrema()[1] > 220
        active = (footer.width - 110, footer.height // 2)
        other = (footer.width - 50, footer.height // 2)
        assert footer.getpixel(active)[1] > 180
        assert footer.getpixel(other)[1] < 60
        assert footer.crop((footer.width - 80, 0, footer.width, footer.height)).convert("L").getextrema()[1] > 140


def test_private_has_no_layout_labels_pointer_or_client_clock():
    f = capture()
    expected = encode_view(f, {}, private=True)
    f.label = "OTHER APP"
    f.meta.update(display=9, client_ts=3981234567, pointer=[999, 999], title="SECRET")
    assert encode_view(f, DISPLAYS, private=True).image == expected.image
    assert encode_view(f, DISPLAYS, private=False).image != expected.image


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
        assert image.height > view.height and image.width >= view.width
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


def test_cursor_is_only_added_to_a_shared_screen():
    f = capture((1440, 1800))
    for private in (True, False):
        plain = encode_view(f, DISPLAYS, private=private)
        other = encode_view(f, DISPLAYS, private=private, cursor=(1440, 0))
        here = encode_view(f, DISPLAYS, private=private, cursor=(420, 300))
        assert other.image == plain.image
        assert (here.image == plain.image) is private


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


def test_reused_pixels_still_show_the_new_clock_and_cannot_cross_geometry():
    from freefall.live.seed_view import ViewEncoder

    encoder = ViewEncoder()
    a = capture((1600, 900))
    b = replace(a, seq=18, t=13.275)
    first = encoder.encode(a, DISPLAYS, private=False)
    second = encoder.encode(b, DISPLAYS, private=False)
    assert first.image != second.image
    assert second.frame_id == "frame_18"
    assert second.image == encode_view(b, DISPLAYS, private=False).image
    with pytest.raises(ValueError):
        encoder.encode(replace(b, width=1601), DISPLAYS, private=False)


@pytest.mark.parametrize("width,height", [(1280, 540), (720, 640), (1453, 863), (600, 1300)])
def test_visual_coordinates_use_the_whole_wire_image_and_only_the_shared_area(width, height):
    from freefall.commands import parse_line
    from freefall.live.seed_view import source_line

    view = encode_view(capture((width, height)), {}, private=False)
    with decode(view) as image:
        x, y = image.width * 3 // 4, image.height // 2
    converted = view.grid_line("click 750 500")
    assert converted == f"click {x} {y} left"
    cmd = parse_line(converted, width=view.width, height=view.height)
    sx, sy = map(int, source_line(view, cmd).split()[1:3])
    assert abs(sx - x * width / view.width) <= 1
    assert abs(sy - y * height / view.height) <= 1
    assert view.grid_line("drag 90 100 1000 1000") is None
    assert view.grid_line("scroll 750 500 -12 15") == f"scroll {x} {y} -12 15"


def test_retina_crop_marker_maps_from_full_canvas_to_capture():
    from freefall.commands import parse_line
    from freefall.live.seed_view import source_line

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
    cmd = parse_line(line, width=view.width, height=view.height)
    assert source_line(view, cmd) == "click 320 434 left"
    assert view.grid_line("click 250 950") is None


@pytest.mark.parametrize(
    ("size", "cursor"),
    [
        ((1920, 1080), (960, 540)),
        ((1920, 1080), (1919, 1079)),
        ((1440, 1800), (420, 300)),
        ((400, 900), (350, 800)),
    ],
)
def test_footer_cursor_and_click_area_use_full_canvas_grid_coordinates(monkeypatch, size, cursor):
    import re
    from freefall.commands import parse_line
    from freefall.live.seed_view import source_line

    text = ImageDraw.ImageDraw.text
    lines = []

    def record(self, xy, line, *args, **kw):
        lines.append(line)
        return text(self, xy, line, *args, **kw)

    monkeypatch.setattr(ImageDraw.ImageDraw, "text", record)
    view = encode_view(capture(size), DISPLAYS, private=False, cursor=cursor)

    cursor_match = next(re.search(r"CURSOR (\d+),(\d+)", line) for line in lines if "CURSOR " in line)
    assert cursor_match is not None
    gx, gy = int(cursor_match.group(1)), int(cursor_match.group(2))
    area_match = next(re.search(r"CLICK AREA 0\.\.(\d+) x 0\.\.(\d+)", line) for line in lines if "CLICK AREA" in line)
    assert area_match is not None
    max_gx, max_gy = int(area_match.group(1)), int(area_match.group(2))

    assert 0 <= gx <= max_gx <= 999
    assert 0 <= gy <= max_gy <= 999
    # Exact boundary matches grid_line acceptance/rejection.
    assert view.grid_line(f"click {max_gx} {max_gy}") is not None
    if max_gx < 999:
        assert view.grid_line(f"click {max_gx + 1} 0") is None
    if max_gy < 999:
        assert view.grid_line(f"click 0 {max_gy + 1}") is None

    # CURSOR round-trips through grid_line back to the real source cursor within ~1 grid step.
    converted = view.grid_line(f"click {gx} {gy}")
    assert converted is not None
    cmd = parse_line(converted, width=view.width, height=view.height)
    sx, sy = map(int, source_line(view, cmd).split()[1:3])
    tol_x = max(2, round(size[0] / 500) + 1)
    tol_y = max(2, round(size[1] / 500) + 1)
    assert abs(sx - cursor[0]) <= tol_x
    assert abs(sy - cursor[1]) <= tol_y
