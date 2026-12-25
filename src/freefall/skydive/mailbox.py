"""Pending speech only. The single consumer owns each step once popped."""

from collections import deque
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class TemporalAnchor:
    frame_ts: float
    speech_ts: float
    epoch: int
    utterance_id: int


@dataclass
class QueuedIntent:
    anchor: TemporalAnchor
    text: str
    pcm16: bytes
    slot_key: str | None
    branch: str
    nack_rebound: bool = False


def is_epoch_valid(epoch: int, current_epoch: int) -> bool:
    return epoch >= current_epoch


class IntentMailbox:
    def __init__(self) -> None:
        self._pending: deque[QueuedIntent] = deque()
        self._min_epoch = 0

    def enqueue(self, intent: QueuedIntent) -> None:
        if not is_epoch_valid(intent.anchor.epoch, self._min_epoch):
            return
        if intent.slot_key:
            for i, old in enumerate(self._pending):
                if old.slot_key == intent.slot_key:
                    if (intent.anchor.epoch, intent.anchor.speech_ts) >= (old.anchor.epoch, old.anchor.speech_ts):
                        self._pending[i] = intent
                    return
        self._pending.append(intent)

    def pop_next(self, current_epoch: int) -> QueuedIntent | None:
        self.clear_stale(current_epoch)
        return self._pending.popleft() if self._pending else None

    def clear_stale(self, min_valid_epoch: int) -> None:
        if min_valid_epoch > self._min_epoch:
            self._min_epoch = min_valid_epoch
            self._pending = deque(q for q in self._pending if is_epoch_valid(q.anchor.epoch, min_valid_epoch))

    def clear_all(self) -> None:
        self._pending.clear()

    def rebind_after_nack(self, new_frame_ts: float, new_epoch: int) -> None:
        if new_epoch < self._min_epoch:
            return
        self._min_epoch = new_epoch
        for intent in self._pending:
            if intent.anchor.epoch <= new_epoch:
                intent.anchor = replace(intent.anchor, frame_ts=new_frame_ts, epoch=new_epoch)
                intent.nack_rebound = True
