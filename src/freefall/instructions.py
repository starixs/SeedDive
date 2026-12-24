"""User-level instructions: standing preferences the planner follows everywhere.

A hand-edited file in the data folder (`data_dir/instructions.md`) is read
once per task and added to the planner's system prompt. The user's own words,
capped so they cannot crowd the prompt, and cleaned line by line so they can
only read as the user's preferences: they never change the safety rules, and
the gate, confirmations and modes never read them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

FILE_NAME = "instructions.md"
MAX_LINES = 40  # kept lines across the whole file
MAX_CHARS = 2000  # kept characters across the whole file, newlines included
# A Markdown list marker at the start of a line ("- rule", "* rule", "1. rule"):
# the prompt adds its own "- " so the rule reads once.
_LIST_MARKER = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+")


@dataclass(frozen=True)
class Instructions:
    """What `data_dir/instructions.md` holds, cleaned and capped."""

    lines: tuple[str, ...] = ()
    truncated: bool = False

    def __bool__(self) -> bool:
        return bool(self.lines)


def path_in(data_dir: str | Path) -> Path:
    """The instructions file inside `data_dir`."""
    return Path(data_dir).expanduser() / FILE_NAME


def parse(text: str, *, max_lines: int = MAX_LINES, max_chars: int = MAX_CHARS) -> Instructions:
    """Clean `text` into prompt lines: one plain line per non-empty line of the
    file (through `plain_note`, so it cannot pass for prompt structure), capped
    at `max_lines` lines and `max_chars` characters. Anything left out makes
    `truncated` true."""
    from .brain.prompt import plain_note

    lines: list[str] = []
    used = 0
    truncated = False
    for raw in text.splitlines():
        line = plain_note(_LIST_MARKER.sub("", raw.strip()).strip())
        if not line:
            continue
        if len(lines) >= max_lines:
            truncated = True
            break
        room = max_chars - used
        if room <= 0:
            truncated = True
            break
        if len(line) > room:
            cut = line[:room].rstrip()
            if cut:
                lines.append(cut)
            truncated = True
            break
        lines.append(line)
        used += len(line) + 1  # the newline joining this line to the next
    return Instructions(tuple(lines), truncated)


def load(data_dir: str | Path | None) -> Instructions:
    """The file `data_dir/instructions.md` holds, or none: a missing, unreadable
    or blank file adds nothing and is not an error."""
    if not data_dir:
        return Instructions()
    try:
        raw = path_in(data_dir).read_bytes()
    except OSError:
        return Instructions()
    return parse(raw.decode("utf-8-sig", errors="replace"))
