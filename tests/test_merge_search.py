"""Offline board observations and decisions. No client or model is needed."""

import asyncio

import pytest

from freefall.strategies.merge_search import choose, slide, verified

EMPTY = (0,) * 16
PAIR = (0, 2, 2, 0) + (0,) * 12


def transpose(board):
    return tuple(board[i + 4 * j] for i in range(4) for j in range(4))


@pytest.mark.parametrize(
    "direction,expected",
    [
        ("left", (4, 4, 0, 0, 8, 8, 0, 0, 4, 2, 0, 0, 2, 0, 0, 0)),
        ("right", (0, 0, 4, 4, 0, 0, 8, 8, 0, 0, 2, 4, 0, 0, 0, 2)),
    ],
)
def test_slide_counts_each_tile_once(direction, expected):
    board = (2, 2, 2, 2, 4, 0, 4, 8, 2, 2, 2, 0, 0, 0, 2, 0)
    assert slide(board, direction) == (expected, 20)
    vertical = "up" if direction == "left" else "down"
    assert slide(transpose(board), vertical) == (transpose(expected), 20)


@pytest.mark.parametrize("spawn", [2, 4])
def test_one_spawn_can_reuse_a_vacated_cell(spawn):
    assert verified(PAIR, "left", (4, 0, spawn, 0) + (0,) * 12)
    assert verified(PAIR, "right", (0, 0, spawn, 4) + (0,) * 12)
    assert verified(transpose(PAIR), "down", transpose((0, spawn, 0, 4) + (0,) * 12))


@pytest.mark.parametrize(
    "after",
    [
        PAIR,  # unchanged
        (4,) + (0,) * 15,  # animation before the spawn
        (4, 8) + (0,) * 14,  # impossible spawn
        (4, 2, 2) + (0,) * 13,  # two spawns
        (2, 0, 0, 4) + (0,) * 12,  # wrong direction
        (8, 2) + (0,) * 14,  # changed existing tile
    ],
)
def test_verification_rejects_unexplained_results(after):
    assert not verified(PAIR, "left", after)


def test_noop_is_never_verified_even_if_a_tile_appears():
    assert slide(PAIR, "up") == (PAIR, 0)
    assert not verified(PAIR, "up", (2,) + PAIR[1:])


@pytest.mark.parametrize("bad", [EMPTY[:-1], EMPTY + (0,), None, *[(x,) + EMPTY[1:] for x in (-2, 1, 3, True, 2.0)]])
def test_malformed_observations(bad):
    with pytest.raises(ValueError):
        choose(bad)
    with pytest.raises(ValueError):
        slide(bad, "up")
    assert not verified(bad, "up", PAIR)
    assert not verified(PAIR, "up", bad)


def test_invalid_direction():
    with pytest.raises(ValueError):
        slide(PAIR, "diagonal")
    assert not verified(PAIR, "diagonal", PAIR)


def test_no_legal_move():
    assert choose((2, 4, 2, 4, 4, 2, 4, 2) * 2) is None
    assert choose(EMPTY) is None


def test_search_prefers_a_playable_next_board_over_equal_immediate_points():
    # Left or right both produce a 2048. Only a left move leaves the empty
    # square beside a 2, allowing a further move when the common spawn is 2.
    board = (32, 128, 1024, 1024, 16, 8, 4, 2, 8, 16, 8, 16, 2, 8, 16, 8)
    left, left_score = slide(board, "left")
    right, right_score = slide(board, "right")
    assert left_score == right_score == 2048
    assert choose(tuple(v or 2 for v in right)) is None
    assert choose(tuple(v or 2 for v in left)) in ("up", "down")

    async def decisions():
        cases = (board, board[::-1], transpose(board), transpose(board[::-1]))
        return await asyncio.gather(*(asyncio.to_thread(choose, case) for case in cases))

    assert asyncio.run(decisions()) == ["left", "right", "up", "down"]


def test_search_uses_only_current_observation_and_does_not_modify_it():
    board = list(PAIR)
    direction = choose(board)
    assert direction in ("left", "right", "down")
    assert slide(PAIR, direction)[0] != PAIR
    assert tuple(board) == PAIR
    assert choose(PAIR) == direction
