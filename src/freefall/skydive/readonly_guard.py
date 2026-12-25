"""Control-plane read-only dual-defense policy (Lane C / G7).

Enforces two independent layers for read-only turns:
1. Server pre-block: mutating verbs are intercepted before OS dispatch.
2. Client hard lock: any non-mutating command dispatched during a read-only
   turn still carries `readonly_mode=True` on the wire so the client's
   `FinalReviewGate` Gate 2 enforces read-only independently.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..commands import MUTATING

# All OS input verbs blocked server-side during read-only turns (mutating actions
# plus pointer movement and key/button releases). Non-input verbs such as `wait`
# and overlays stay permitted while still carrying `readonly_mode=True` on wire.
READONLY_BLOCKED_VERBS = frozenset(MUTATING | {"move", "release"})


@dataclass(frozen=True)
class ReadonlyDecision:
    """Result of evaluating a parsed command verb under turn readonly state."""

    blocked: bool
    receipt: str
    control: str
    wire_readonly_mode: bool | None


def evaluate_readonly_dispatch(
    verb: str,
    *,
    readonly: bool,
) -> ReadonlyDecision:
    """Evaluate server-side pre-block and client-side wire `readonly_mode` flag."""
    is_blocked_input = verb in READONLY_BLOCKED_VERBS

    if readonly:
        if is_blocked_input:
            return ReadonlyDecision(
                blocked=True,
                receipt="blocked_readonly",
                control="blocked",
                wire_readonly_mode=True,
            )
        return ReadonlyDecision(
            blocked=False,
            receipt="",
            control="continue",
            wire_readonly_mode=True,
        )
    return ReadonlyDecision(
        blocked=False,
        receipt="",
        control="continue",
        wire_readonly_mode=None,
    )
