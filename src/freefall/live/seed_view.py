import base64
import math
from dataclasses import astuple, dataclass, field
from functools import lru_cache
from io import BytesIO
from typing import cast

from PIL import Image, ImageChops, ImageDraw, ImageFont

from ..commands import GRID, Command, format_command, grid_to_frame, parse_line
from ..types import Frame

_BAR = 56
_MAX_EDGE = 2560
_UINT32 = 0xFFFFFFFF


def _rect(values) -> tuple:
    if not isinstance(values, (list, tuple)) or len(values) != 4:
        raise ValueError("invalid rectangle")
    x, y, w, h = values
    if not all(type(v) in (int, float) and math.isfinite(v) for v in values) or w <= 0 or h <= 0:
        raise ValueError("invalid rectangle")
    return x, y, w, h


@dataclass(frozen=True)
class _Geometry:
    width: int
    height: int
    local: tuple | None
    display: int | None
    region: tuple | None
    scale: float | None
    windows: int | None
    generation: int | None

    @classmethod
    def snapshot(cls, frame: Frame) -> "_Geometry":
        meta = frame.meta.copy()
        local = astuple(frame.display) if frame.display is not None else None
        display = meta.get("display", local[0] if local else None)
        if ("display" in meta or local) and (type(display) is not int or not 0 <= display <= _UINT32):
            raise ValueError("invalid display")
        if local and display != local[0]:
            raise ValueError("conflicting displays")
        scale = meta.get("scale")
        if "scale" in meta and (
            (type(scale) is not float and type(scale) is not int) or not math.isfinite(scale) or scale <= 0
        ):
            raise ValueError("invalid scale")
        for key in ("windows", "hold_generation"):
            if key in meta and (type(meta[key]) is not int or meta[key] < 0):
                raise ValueError("invalid window count or held frame")
        if any(type(d) is not int or d <= 0 for d in (frame.width, frame.height)):
            raise ValueError("invalid frame dimensions")
        region = _rect(meta["region"]) if "region" in meta else None
        return cls(
            frame.width, frame.height, local, display, region, scale, meta.get("windows"), meta.get("hold_generation")
        )


@dataclass(frozen=True, slots=True)
class SeedView:
    seq: int
    width: int
    height: int
    image: str = field(repr=False)
    _source: _Geometry
    _jpeg: bytes = field(repr=False)
    canvas_size: tuple[int, int]

    @property
    def frame_id(self) -> str:
        return f"frame_{self.seq}"

    def grid_line(self, line: str) -> str | None:
        """Grid spans the transmitted JPEG. Only its shared pixels may be targeted."""
        cmd = parse_line(line, width=GRID + 1, height=GRID + 1)
        if not isinstance(cmd, Command):
            return None
        converted = grid_to_frame(cmd, *self.canvas_size)
        if not isinstance(converted, Command):
            return None
        if not isinstance(parse_line(converted.raw, width=self.width, height=self.height), Command):
            return None
        return converted.raw

    def to_source(self, x: int, y: int) -> tuple[int, int]:
        if type(x) is not int or type(y) is not int or not (0 <= x < self.width and 0 <= y < self.height):
            raise ValueError("outside shared pixels")
        return (
            (2 * x + 1) * self._source.width // (2 * self.width),
            (2 * y + 1) * self._source.height // (2 * self.height),
        )

    def matches(self, frame: Frame) -> bool:
        return self.same_surface(frame) and frame.jpeg == self._jpeg

    def same_surface(self, frame: Frame) -> bool:
        try:
            return (
                type(frame.seq) is int
                and self.seq <= frame.seq <= _UINT32
                and _Geometry.snapshot(frame) == self._source
            )
        except (TypeError, ValueError, OverflowError):
            return False

    def unchanged(
        self,
        frames: list[Frame],
        points: list[tuple[int, int]],
        *,
        include_scene: bool = False,
        base_jpeg: bytes | None = None,
    ) -> bool:
        w, h = self._source.width, self._source.height
        boxes = [(max(0, x - 8), max(0, y - 8), min(w, x + 9), min(h, y + 9)) for x, y in points]
        origin = self._jpeg if base_jpeg is None else base_jpeg

        def regions(jpeg):
            with Image.open(BytesIO(jpeg), formats=["JPEG"]) as image:
                patches = [image.crop(box).convert("RGB") for box in boxes]
                if not boxes or include_scene:
                    patches.append(image.resize((16, 12), Image.Resampling.BOX).convert("RGB"))
                return patches

        base = regions(origin)
        prev = origin
        for frame in frames:
            if frame.jpeg == origin or frame.jpeg == prev:
                continue
            prev = frame.jpeg
            for a, b in zip(base, regions(frame.jpeg)):
                delta = ImageChops.difference(a, b)
                # Both inputs are RGB, so Pillow returns one pair per channel.
                extrema = cast(tuple[tuple[int, int], ...], delta.getextrema())
                if any(hi > 12 for _, hi in extrema):
                    return False
        return True


def same_scene(
    a_jpeg: bytes,
    b_jpeg: bytes,
    *,
    mean_limit: float = 6.0,
    cell_threshold: int = 24,
    max_changed_cells: int = 6,
) -> bool:
    """Coarse 16x12 scene check: tolerates cursor blinks, clock ticks, and small badges while catching UI transitions."""
    if a_jpeg == b_jpeg:
        return True
    try:
        with (
            Image.open(BytesIO(a_jpeg), formats=["JPEG"]) as ia,
            Image.open(BytesIO(b_jpeg), formats=["JPEG"]) as ib,
        ):
            ta = ia.resize((16, 12), Image.Resampling.BOX).convert("RGB")
            tb = ib.resize((16, 12), Image.Resampling.BOX).convert("RGB")
    except (OSError, Image.DecompressionBombError):
        return False
    delta = ImageChops.difference(ta, tb)
    raw = delta.tobytes()
    if (sum(raw) / len(raw)) > mean_limit:
        return False
    changed = sum(1 for i in range(0, len(raw), 3) if max(raw[i], raw[i + 1], raw[i + 2]) > cell_threshold)
    return changed <= max_changed_cells


def _topology(draw: ImageDraw.ImageDraw, right: int, top: int, displays: dict, current: int) -> None:
    # Quartz display origins are already in global coordinates.
    try:
        boxes = {key: _rect((*d["origin"], d["width_pt"], d["height_pt"])) for key, d in displays.items()}
        left = min(x for x, _, _, _ in boxes.values())
        upper = min(y for _, y, _, _ in boxes.values())
        width = max(x + w for x, _, w, _ in boxes.values()) - left
        height = max(y + h for _, y, _, h in boxes.values()) - upper
        scale = min(132 / width, 42 / height)
        rects = {}
        for key, (x, y, w, h) in boxes.items():
            x0 = round(right - 8 - width * scale + (x - left) * scale)
            y0 = round(top + (_BAR - height * scale) / 2 + (y - upper) * scale)
            rects[key] = (x0, y0, x0 + max(0, round(w * scale) - 2), y0 + max(0, round(h * scale) - 2))
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return
    active = rects.pop(current)
    for rect in rects.values():
        draw.rectangle(rect, outline="#bac6d4", width=2)
    draw.rectangle(active, fill="#45e4bd")


def _scaled_pixels(jpeg: bytes, source: _Geometry, size: tuple[int, int]) -> Image.Image:
    try:
        with Image.open(BytesIO(jpeg), formats=["JPEG"]) as image:
            if image.size != (source.width, source.height):
                raise ValueError("JPEG dimensions disagree with frame")
            if image.size != size:
                return image.resize(size, Image.Resampling.LANCZOS)
            return image.copy()
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError("invalid JPEG") from exc


class ViewEncoder:
    """One bounded pixel cache per stream. The VIEW and clock are always fresh."""

    def __init__(self):
        self.pixels = lru_cache(maxsize=3)(_scaled_pixels)

    def encode(self, frame, displays, **kwargs):
        return encode_view(frame, displays, pixels=self.pixels, **kwargs)


def encode_view(
    frame: Frame,
    displays: dict,
    *,
    private: bool,
    cursor: tuple[int, int] | None = None,
    context_only: bool = False,
    pixels=_scaled_pixels,
) -> SeedView:
    """Encode one already privacy-filtered capture without covering any shared pixels."""
    seq, jpeg, stamp = frame.seq, frame.jpeg, frame.t
    if type(seq) is not int or not 0 <= seq <= _UINT32:
        raise ValueError("invalid frame sequence")
    if type(stamp) not in (int, float) or not 0 <= stamp * 1000 <= 2**63 - 1:
        raise ValueError("invalid session time")
    source = _Geometry.snapshot(frame)
    w, h = source.width, source.height
    if w * h > 16_000_000:
        raise ValueError("frame exceeds session limit")
    ratio = min(1, max(720 / w, (720 - _BAR) / h), _MAX_EDGE / w, (_MAX_EDGE - _BAR) / h)
    width, height = max(1, round(w * ratio)), max(1, round(h * ratio))
    display = source.display
    layout = not private and display is not None and len(displays) > 1 and display in displays
    screen = "APP" if private else f"DISPLAY {display if display is not None else '?'}"
    # Match the screen numbers the user sees and says. Use the existing
    # footer, outside the clickable capture. Unlinked clients retain IDs.
    ordinal = frame.meta.get("ordinal")
    if layout and type(ordinal) is int and 1 <= ordinal <= len(displays):
        screen = f"SCREEN {ordinal}"
    font = ImageFont.load_default(size=17)
    canvas_h = height + _BAR
    has_cursor = not private and cursor is not None and 0 <= cursor[0] < w and 0 <= cursor[1] < h

    def footer_lines(canvas_w: int) -> tuple[str, str]:
        max_gx = (width * GRID - 1) // canvas_w
        max_gy = (height * GRID - 1) // canvas_h
        pointer = ""
        if has_cursor:
            assert cursor is not None
            gx = min(max_gx, max(0, round((cursor[0] + 0.5) * width * GRID / (w * canvas_w))))
            gy = min(max_gy, max(0, round((cursor[1] + 0.5) * height * GRID / (h * canvas_h))))
            pointer = f"    CURSOR {gx},{gy}"
        return (
            f"VIEW {seq}    {screen}    {round(stamp * 1000)} ms{pointer}",
            "READ ONLY    NO INPUT" if context_only else f"CLICK AREA 0..{max_gx} x 0..{max_gy} (0-1000)",
        )

    canvas_w = width
    lines = footer_lines(canvas_w)
    for _ in range(2):
        minimum = math.ceil(max(map(font.getlength, lines))) + 24 + (148 if layout else 0)
        next_w = max(canvas_w, minimum)
        if next_w == canvas_w:
            break
        canvas_w = next_w
        lines = footer_lines(canvas_w)
    canvas = Image.new("RGB", (canvas_w, canvas_h), "#131c2a")
    canvas.paste(pixels(jpeg, source, (width, height)), (0, 0))
    draw = ImageDraw.Draw(canvas)
    for i, line in enumerate(lines):
        draw.text((10, height + 5 + 23 * i), line, font=font, fill="white")
    if layout and display is not None:
        _topology(draw, canvas.width, height, displays, display)
    out = BytesIO()
    canvas.save(out, "JPEG", quality=75, subsampling=0)
    return SeedView(seq, width, height, base64.b64encode(out.getvalue()).decode("ascii"), source, jpeg, canvas.size)


def source_line(view: SeedView, cmd) -> str:
    """Convert a parsed pixel command once, before the usual gate and wire path."""
    a = cmd.args.copy()
    for x, y in (("x", "y"), ("x1", "y1"), ("x2", "y2")):
        if x in a:
            a[x], a[y] = view.to_source(a[x], a[y])
    if "w" in a:
        right, bottom = view.to_source(cmd.args["x"] + a["w"] - 1, cmd.args["y"] + a["h"] - 1)
        a.update(w=right - a["x"] + 1, h=bottom - a["y"] + 1)
    if "r" in a:
        a["r"] = max(1, round(a["r"] * view._source.width / view.width))
    if "pts" in a:
        a["pts"] = [view.to_source(x, y) for x, y in a["pts"]]
    if "moves" in a:
        a["moves"] = _source_moves(view, cmd.args)
    return format_command(Command(cmd.verb, a, cmd.raw, cmd.index))


def _source_moves(view, args):
    x, y = args["x"], args["y"]
    px, py = view.to_source(x, y)
    moves = []
    for dx, dy in args["moves"]:
        x, y = x + dx, y + dy
        nx, ny = view.to_source(x, y)
        moves.append((nx - px, ny - py))
        px, py = nx, ny
    return moves
