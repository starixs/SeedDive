"""Read the classic 2048 board from a shared frame and its accessibility table."""

import re
from collections import Counter
from dataclasses import dataclass
from io import BytesIO
from statistics import median

from PIL import Image

from ..commands import element_role
from ..elements import ElementTable
from ..types import Frame


@dataclass(frozen=True)
class Board:
    cells: tuple[int, ...]
    score: int
    won: bool
    geometry: tuple[int, ...]  # left, top, side in the shared image


# Classic tile fills, including the empty wells. The win message adds a
# translucent gold layer over the entire grid, including its gutters.
_GRID = (187, 173, 160)
_FILLS = {
    0: (205, 193, 181),
    2: (238, 228, 218),
    4: (238, 225, 201),
    8: (243, 178, 122),
    16: (246, 150, 100),
    32: (247, 124, 95),
    64: (247, 95, 59),
    128: (237, 208, 115),
    256: (237, 204, 98),
    512: (237, 201, 80),
    1024: (237, 197, 63),
    2048: (237, 194, 46),
}


def _gold(color, opacity=0.5):
    return tuple(round(a + (b - a) * opacity) for a, b in zip(color, _FILLS[2048]))


def _distance(a, b):
    return abs(a[0] - b[0]) + abs(a[1] - b[1]) + abs(a[2] - b[2])


def _identity(table: ElementTable) -> bool:
    # A browser's address field takes precedence over any page text.
    # Safari can shorten the hostname; in that case also require the title.
    title = standalone = False
    addresses = []
    for key, el in table.elements.items():
        y = table.center(key, "pixels")[1]
        if y > table.height * 0.2:
            continue
        role = element_role(el)
        text = " ".join((el.get("value") or el.get("title") or el.get("label") or "").casefold().split())
        if role in ("textfield", "searchfield", "combobox", "field"):
            addresses.append(text)
        elif role in ("window", "statictext", "text", "tab", "radiobutton", "radio", "button"):
            title |= text == "2048 classic edition by gabriele cirulli"
            standalone |= text == "2048 classic · classic.play2048.co" and y < table.height * 0.06
    if not addresses:
        return standalone
    if len(addresses) != 1:
        return False
    host = addresses[0].removeprefix("https://").removesuffix("/")
    return host == "classic.play2048.co" or (title and host == "play2048.co")


# Both the regular and tinted outer rims have a mid-tone green channel.
# Intersect continuous horizontal and vertical runs along the rim. Then
# verify the internal lattice, ignoring the variable glow around large tiles.
_RUN = re.compile(rb"[\x50-\xd6]{128,}")


def _gutters(im, left, top, side):
    offsets = [round(side * (0.015 + i * 0.2425)) for i in range(5)]
    return [im.getpixel((left + x, top + y)) for x in offsets for y in offsets]


def _squares(im: Image.Image) -> tuple[int, int, int] | None:
    width, height = im.size
    pixels = im.getchannel("G").tobytes()
    spans = Counter(m.span() for y in range(0, height, 3) for m in _RUN.finditer(pixels[y * width : (y + 1) * width]))
    found: list[tuple[int, int, int]] = []
    for (left, right), count in spans.most_common():
        side = right - left
        if count < 2 or side > height:
            continue
        pad = round(side * 0.015)
        for match in _RUN.finditer(pixels[left + pad :: width]):
            top, bottom = match.span()
            if abs(bottom - top - side) > 3 or top + side > height:
                continue
            if any(abs(x - left) <= 3 and abs(y - top) <= 3 and abs(s - side) <= 4 for x, y, s in found):
                continue
            samples = _gutters(im, left, top, side)
            if any(sum(_distance(p, color) < 40 for p in samples) >= 19 for color in (_GRID, _gold(_GRID))):
                found.append((left, top, side))
                if len(found) > 1:
                    return None
    return found[0] if found else None


def _score(im, numbers, left, top, side):
    # The left-hand counter moves as digits are added to either score.
    header = sorted((x, y, n) for x, y, n in numbers if left <= x < left + side and top - side * 0.8 < y < top)
    if len(header) != 3:
        return None
    (tx, ty, title), (x, y, score), (bx, by, best) = header
    if not (
        title == 2048
        and tx < left + side * 0.34 < x
        and bx > left + side * 0.72
        and abs(by - y) <= side * 0.01
        and abs(ty - y) <= side * 0.13
        and score <= best
        and score % 4 == 0
    ):
        return None
    # White numerals must actually be visible against both taupe counters.
    for cx in (x, bx):
        area = round(side * 0.03)
        patch = im.crop((cx - area, y - area, cx + area, y + area)).resize((12, 12))
        samples = list(patch.get_flattened_data())
        if sum(min(p) >= 229 for p in samples) < 3 or sum(_distance(p, _GRID) < 26 for p in samples) < 8:
            return None
    return score


def _read_grid(im, numbers, geometry, won):
    left, top, side = geometry
    # The desktop and narrow layouts use slightly different spacing.
    step = side * 0.242
    values: list[list[int]] = [[] for _ in range(16)]
    for x, y, n in numbers:
        if not (left <= x < left + side and top <= y < top + side):
            continue
        col = (x - left) * 4 // side
        row = (y - top) * 4 // side
        dx, dy = x - left - side / 2, y - top - side / 2
        if max(abs(dx - (col - 1.5) * step), abs(dy - (row - 1.5) * step)) > max(3, step * 0.06):
            return None
        if n not in _FILLS or n == 0:
            return None
        values[4 * row + col].append(n)

    palette = _FILLS
    if won:
        # The overlay fades in. Estimate its current opacity from the gutters.
        blue = median(p[2] for p in _gutters(im, left, top, side))
        opacity = (_GRID[2] - blue) / (_GRID[2] - _FILLS[2048][2])
        if not 0.35 <= opacity <= 0.55:
            return None
        palette = {k: _gold(v, opacity) for k, v in _FILLS.items()}
    cells = []
    for i, stack in enumerate(values):
        # A completed merge can retain both old text nodes beneath the result.
        n = max(stack, default=0)
        if len(stack) > 1 and sorted(stack) != [n // 2, n // 2, n]:
            return None
        row, col = divmod(i, 4)
        x, y = left + side / 2 + (col - 1.5) * step, top + side / 2 + (row - 1.5) * step
        matches = 0
        for u in (-0.065, 0.065):
            for v in (-0.075, 0.075):
                pixel = im.getpixel((round(x + side * u), round(y + side * v)))
                distance, value = min((_distance(pixel, color), k) for k, color in palette.items())
                matches += distance <= (16 if n else 25) and value == n
        # The win caption and buttons can cover some of the corners.
        if matches < (2 if won else 4):
            return None
        if not n and not won and _distance(im.getpixel((round(x), round(y))), palette[0]) > 16:
            return None
        cells.append(n)
    if sum(bool(n) for n in cells) < 2 or won != (2048 in cells):
        return None
    return tuple(cells)


def read_board(frame: Frame, table: ElementTable | None) -> Board | None:
    """Return one visually confirmed board. Ambiguous or moving frames are unusable."""
    if (
        not table
        or table.truncated
        or table.frame_seq != frame.seq
        or not table.fits(frame.width, frame.height)
        or not _identity(table)
        or any(el.get("layer") for el in table.elements.values())
    ):
        return None
    try:
        with Image.open(BytesIO(frame.jpeg), formats=["JPEG"]) as src:
            if src.size != (frame.width, frame.height) or src.width * src.height > 16_000_000:
                return None
            im = src.convert("RGB")
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    geometry = _squares(im)
    if geometry is None:
        return None
    left, top, side = geometry
    numbers = []
    won = False
    for key, el in table.elements.items():
        if element_role(el) not in ("statictext", "text"):
            continue
        text = el.get("value") or el.get("title") or el.get("label") or ""
        x, y = table.center(key, "pixels")
        if re.fullmatch(r"[0-9]{1,8}", text):
            numbers.append((x, y, int(text)))
        elif left <= x < left + side and top <= y < top + side:
            if text.casefold() in ("you win!", "you win"):
                won = True
            elif not re.fullmatch(r"(?i:keep going|try again)", text):
                return None
    score = _score(im, numbers, left, top, side)
    if score is None:
        return None
    cells = _read_grid(im, numbers, geometry, won)
    return Board(cells, score, won, geometry) if cells is not None else None
