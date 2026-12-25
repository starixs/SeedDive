"""Canonical execution mode domain model.

Only two execution modes exist across the entire StarDive stack:
- ``drive``: foreground control (default), uses real mouse/keyboard with user takeover.
- ``background``: acts inside the shared/bound app without moving the user's pointer.

All wire, config, and session boundaries parse raw mode strings through
``parse_mode`` so invalid or removed legacy modes cannot enter internal logic.
"""

from __future__ import annotations

from enum import StrEnum


class ExecutionMode(StrEnum):
    DRIVE = "drive"
    BACKGROUND = "background"

    @property
    def is_drive(self) -> bool:
        return self is ExecutionMode.DRIVE

    @property
    def is_background(self) -> bool:
        return self is ExecutionMode.BACKGROUND


DEFAULT_MODE = ExecutionMode.DRIVE
VALID_MODES: frozenset[str] = frozenset(mode.value for mode in ExecutionMode)


def parse_mode(value: str | ExecutionMode | None, *, default: ExecutionMode = DEFAULT_MODE) -> ExecutionMode:
    """Parse an optional raw mode value strictly at a system boundary."""
    if value is None:
        return default
    if isinstance(value, ExecutionMode):
        return value
    if isinstance(value, str):
        try:
            return ExecutionMode(value)
        except ValueError:
            pass
    raise ValueError(f"unsupported mode: {value!r} (expected 'drive' or 'background')")
