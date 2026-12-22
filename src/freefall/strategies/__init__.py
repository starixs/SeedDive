"""Local, observation-driven strategies. Only a registered policy can suggest a move."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

from ..elements import ElementTable
from ..types import Frame

State = TypeVar("State")


@dataclass(frozen=True)
class Strategy(Generic[State]):
    name: str
    requested: Callable[[str], bool]
    read: Callable[[Frame, ElementTable | None], State | None]
    choose: Callable[[State], str | None]
    verified: Callable[[State, str, State], bool]
    result: Callable[[State], str | None]
    instructions: str
    max_steps: int
    max_seconds: int


def candidates(text: str) -> dict[str, Strategy]:
    from .merge import MERGE

    return {item.name: item for item in (MERGE,) if item.requested(text)}
