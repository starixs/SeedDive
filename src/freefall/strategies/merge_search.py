"""Bounded expectimax for one 2048 move. No screen, input or session state."""

from collections.abc import Iterator
from functools import lru_cache

Board = tuple[int, ...]
_Rows = tuple[Board, ...]
_DIRECTIONS = ("left", "right", "up", "down")
_LOST = -100_000_000.0
_DEPTH = 5
_WEIGHT = 96


def _valid(board: object) -> bool:
    return (
        isinstance(board, (list, tuple))
        and len(board) == 16
        and all(type(v) is int and (v == 0 or (v >= 2 and v & (v - 1) == 0)) for v in board)
    )


def _rows(board: Board) -> _Rows:
    if not _valid(board):
        raise ValueError("expected 16 cells containing zero or powers of two from 2 upwards")
    return tuple(tuple(board[i : i + 4]) for i in range(0, 16, 4))


def _merge(values: Board) -> tuple[Board, int]:
    """Compact nonempty values once. A newly made tile cannot merge again."""
    output = []
    score = 0
    i = 0
    while i < len(values):
        v = values[i]
        i += 1
        if i < len(values) and values[i] == v:
            v *= 2
            score += v
            i += 1
        output.append(v)
    return tuple(output) + (0,) * (4 - len(output)), score


@lru_cache(maxsize=16384)
def _line(row: Board) -> tuple[Board, Board, int, float]:
    """Both directions have the same score and number of merges."""
    values = tuple(v for v in row if v)
    left, score = _merge(values)
    right, _ = _merge(values[::-1])
    ranks = [max(0, v.bit_length() - 1) for v in row]
    weights = [r**4 for r in ranks]
    # Reward room and pairs. Penalize changes in ordering more heavily at
    # higher ranks, so the largest tiles tend to stay together at the edge.
    rise = fall = 0
    for a, b in zip(weights, weights[1:]):
        if b > a:
            rise += b - a
        else:
            fall += a - b
    empty = 4 - len(values)
    pairs = left.count(0) - empty
    quality = 300 * empty + 1200 * pairs - 42 * min(rise, fall) - 10 * sum(r**3.5 for r in ranks)
    return left, right[::-1], score, quality


def slide(board: Board, direction: str) -> tuple[Board, int]:
    """Expected board and score delta before a new tile appears."""
    rows = _rows(board)
    if direction not in _DIRECTIONS:
        raise ValueError("invalid direction")
    vertical = direction in ("up", "down")
    if vertical:
        rows = tuple(zip(*rows))
    lines = tuple(map(_line, rows))
    reverse = direction in ("right", "down")
    result = tuple(line[1] if reverse else line[0] for line in lines)
    if vertical:
        result = tuple(zip(*result))
    return sum(result, ()), sum(line[2] for line in lines)


def verified(before: Board, direction: str, after: Board) -> bool:
    """Accept exactly one legal move followed by one new 2 or 4."""
    if direction not in _DIRECTIONS or not _valid(before) or not _valid(after):
        return False
    expected, _ = slide(before, direction)
    if expected == tuple(before):
        return False
    changes = [(x, y) for x, y in zip(expected, after) if x != y]
    return changes in ([(0, 2)], [(0, 4)])


def _moves(rows: _Rows) -> Iterator[tuple[str, _Rows]]:
    # A transpose preserves the distribution of spawns, moves and evaluations.
    # Keep the transposed orientation below vertical branches of the search.
    for base, names in ((rows, ("left", "right")), (tuple(zip(*rows)), ("up", "down"))):
        a, b, c, d = map(_line, base)
        for i, direction in enumerate(names):
            moved = (a[1], b[1], c[1], d[1]) if i else (a[0], b[0], c[0], d[0])
            if moved != base:
                yield direction, moved


class _Search:
    """Discard whole-board evaluations as soon as the decision returns."""

    def __init__(self):
        self.leaves: dict[_Rows, float] = {}
        self.branches: dict[tuple[_Rows, int, int], float] = {}

    def expected(self, rows: _Rows, depth: int, weight: int) -> float:
        if not depth or not weight:
            value = self.leaves.get(rows)
            if value is None:
                value = sum(line[3] for line in map(_line, rows + tuple(zip(*rows))))
                self.leaves[rows] = value
            return value

        key = rows, depth, weight
        cached = self.branches.get(key)
        if cached is not None:
            return cached

        # Every legal slide leaves at least one empty cell. Split the probability
        # mass uniformly among them, then 9:1 between a new two and a new four.
        # Integer truncation stops unlikely branches. Depth also bounds a
        # chain of single-empty-cell positions, even if every move merges.
        count = sum(row.count(0) for row in rows)
        two = weight * 9 // (count * 10)
        four = weight // (count * 10)
        total = 0.0
        for i, row in enumerate(rows):
            for j, tile in enumerate(row):
                if tile:
                    continue
                for v, chance, child_weight in ((2, 0.9, two), (4, 0.1, four)):
                    spawned = row[:j] + (v,) + row[j + 1 :]
                    child = rows[:i] + (spawned,) + rows[i + 1 :]
                    best = _LOST
                    for _, move in _moves(child):
                        score = self.expected(move, depth - 1, child_weight)
                        if score > best:
                            best = score
                    total += chance * best
        self.branches[key] = total / count
        return self.branches[key]


def choose(board: Board) -> str | None:
    """Pick one legal direction, or None when no direction changes the board."""
    search = _Search()
    best, action = float("-inf"), None
    for direction, moved in _moves(_rows(board)):
        score = search.expected(moved, _DEPTH - 1, _WEIGHT)
        if score > best:
            best, action = score, direction
    return action
