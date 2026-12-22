"""Synthetic JPEG patches and matching AX elements. No app, network, or saved screenshots."""

from io import BytesIO

import pytest
from PIL import Image, ImageDraw

from freefall.elements import parse_table
from freefall.strategies.merge_board import Board, read_board
from freefall.types import Frame


TITLE = "2048 Classic · classic.play2048.co"
PAGE = "2048 Classic Edition by Gabriele Cirulli"
PAIR = (0, 2, 2, 0) + (0,) * 12
PALETTE = {0: "#cdc1b5", 2: "#eee4da", 4: "#ede1c9", 8: "#f3b27a", 1024: "#edc53f", 2048: "#edc22e"}


def sample(cells=PAIR, *, side=500, left=84, score=0, overlay=False, duplicate=False, hide_score=False):
    top = round(side * 0.55)
    width = left + side + 40
    image = Image.new("RGB", (width * (2 if duplicate else 1), top + side + 20), "#faf8ef")
    draw = ImageDraw.Draw(image)
    entries = []

    def label(text, x, y):
        entries.append(dict(n=len(entries) + 1, role="AXStaticText", value=str(text), x=x - 5, y=y - 5, w=10, h=10))

    label(TITLE, left + 20, 14)
    label(2048, left + round(0.17 * side), top - round(0.28 * side))
    for number, offset in ((score, 0.6 if score > 999 else 0.75), (max(108, score), 0.91)):
        x, y = left + round(offset * side), top - round(0.29 * side)
        label(number, x, y)
        r = round(0.04 * side)
        draw.rectangle((x - r, y - r, x + r, y + r), "#bbada0")
        if not hide_score:
            draw.rectangle((x - r // 4, y - r // 2, x + r // 4, y + r // 2), "white")

    draw.rectangle((left, top, left + side - 1, top + side - 1), "#bbada0")
    gap = round(side * 0.03)
    step = (side - gap) / 4
    for i, n in enumerate(cells):
        row, col = divmod(i, 4)
        x, y = left + gap + col * step, top + gap + row * step
        size = step - gap
        draw.rectangle((x, y, x + size, y + size), PALETTE[n])
        if n:
            label(n, round(x + size / 2), round(y + size / 2))
    if overlay:
        region = (left, top, left + side, top + side)
        gold = Image.new("RGB", (side, side), PALETTE[2048])
        image.paste(Image.blend(image.crop(region), gold, 0.5), region)
        label("You win!", left + side // 2, top + round(side * 0.4))
    if duplicate:
        image.paste(image.crop((0, 0, width, image.height)), (width, 0))
    stream = BytesIO()
    image.save(stream, "JPEG", quality=80)
    table = parse_table(dict(table="test", frame_seq=7, frame=list(image.size), elements=entries))
    return Frame(stream.getvalue(), *image.size, t=1.0, seq=7), table


@pytest.mark.parametrize("side,left", [(280, 14), (413, 201), (750, 50)])
def test_scale_and_position_come_from_the_pixels(side, left):
    frame, table = sample(side=side, left=left)
    assert read_board(frame, table) == Board(PAIR, 0, False, (left, round(side * 0.55), side))


@pytest.mark.parametrize("role,url", [("AXTextField", "https://classic.play2048.co/"), ("AXComboBox", "play2048.co")])
def test_browser_identity_uses_the_address_bar(role, url):
    frame, table = sample()
    table.elements[1]["value"] = PAGE
    table.elements[7] = dict(role=role, x=120, y=40, w=200, h=20, value=url)
    assert read_board(frame, table).cells == PAIR


@pytest.mark.parametrize("address", ["classic.play2048.co.example.org", "https://example.org/classic.play2048.co"])
def test_a_page_title_or_text_alone_does_not_identify_the_site(address):
    frame, table = sample()
    table.elements[1]["value"] = PAGE
    table.elements[7] = dict(role="AXTextField", x=120, y=40, w=200, h=20, value=address)
    table.elements[8] = dict(role="AXStaticText", x=120, y=70, w=200, h=20, value=TITLE)
    assert read_board(frame, table) is None


def test_an_unrelated_address_bar_cannot_be_overridden_by_static_text():
    frame, table = sample()
    table.elements[7] = dict(role="AXTextField", x=120, y=40, w=200, h=20, value="https://example.org")
    assert read_board(frame, table) is None


def test_merged_tile_requires_visible_result_and_matching_summands():
    cells = (4, 0, 0, 0, 0, 0, 2) + (0,) * 9
    frame, table = sample(cells, score=4)
    for i in (7, 8):
        table.elements[i] = dict(table.elements[5], value="2")
    board = read_board(frame, table)
    assert board.cells == cells and board.score == 4
    table.elements[7]["value"] = "8"
    assert read_board(frame, table) is None


def test_win_requires_visible_overlay_and_result():
    cells = (2048, 2, 2, 0, 0, 4, 8) + (0,) * 9
    frame, table = sample(cells, score=20032, overlay=True)
    board = read_board(frame, table)
    assert board.won and board.cells == cells and board.score == 20032
    no_tint, _ = sample(cells, score=20032)
    assert read_board(no_tint, table) is None
    table.elements[5]["value"] = "1024"
    assert read_board(frame, table) is None


def test_unconfirmed_frame_or_changed_capture_is_not_a_board():
    frame, table = sample()
    assert read_board(frame, None) is None
    frame.seq += 1
    assert read_board(frame, table) is None
    table.frame_seq = frame.seq
    table.truncated = True
    assert read_board(frame, table) is None
    table.truncated = False
    frame.width += 1
    assert read_board(frame, table) is None
    frame.width = table.width
    frame.jpeg = b"bad image"
    assert read_board(frame, table) is None


@pytest.mark.parametrize("fault", ["hidden_score", "second_board", "offset", "wrong_fill", "missing", "dialog"])
def test_ambiguous_views_are_rejected(fault):
    frame, table = sample(duplicate=fault == "second_board", hide_score=fault == "hidden_score")
    if fault == "offset":
        table.elements[5]["x"] += 25
    elif fault == "wrong_fill":
        table.elements[5]["value"] = "4"
    elif fault == "missing":
        del table.elements[6]
    elif fault == "dialog":
        table.elements[5]["layer"] = "dialog"
    assert read_board(frame, table) is None
