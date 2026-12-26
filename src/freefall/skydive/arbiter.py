"""Classify speech without touching the live connection or execution lane."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from freefall.audio.utterance import clean_transcript
from freefall.skydive.audio import is_filler_transcript
from freefall.skydive.context import classify_utterance
from freefall.skydive.eou import is_abort_phrase
from freefall.skydive.intent import _NEGATED_OR_HOWTO, _NO_TOUCH, _WAIT_FOR_USER, is_readonly_intent
from freefall.skydive.mailbox import TemporalAnchor

_log = logging.getLogger(__name__)
ArbitrationBranch = Literal["abort", "steer", "follow_up", "absorb"]


@dataclass(frozen=True)
class ArbitrationDecision:
    branch: ArbitrationBranch
    anchor: TemporalAnchor
    slot_key: str | None
    reason: str
    cancel_inflight_step: bool
    clear_mailbox: bool
    keep_live_connection: bool
    observer_reply_hint: str | None
    enqueue_mailbox: bool
    force_steering: bool


_FEEDBACK = re.compile(
    r"(?:嗯+[，, ]*)?(?:好[的啊]?|干得不错|挺快的|(?:可以|好的?)[，, ]*继续|真棒|不错|谢谢|原来如此)[啊呀哦呢]?|嗯+|"
    r"uh+|um+|hmm*|ok(?:ay)?|nice|great|good job|well done|keep going|go ahead|thanks"
)
_PROGRESS = re.compile(
    r"(?:那个[，, ]*)?你?(?:现在)?(?:做到哪[里儿]?了|在干嘛|(?:大概)?还要多久|进度怎么样了?|进度如何)[啊呀呢]?|"
    r"屏幕上写了什么|"
    r"how(?:'s| is) it going|how much longer|what are you doing(?: (?:right )?now)?|"
    r"where are you (?:at|up to)|status(?: update)?|any (?:progress|updates?)"
)
_CHANGE = re.compile(
    r"不对|不是|(?:点|发|选|弄)错|停(?:一下)?(?=[，, ]|别|不要)|"
    r"改[成为发用到]|换|等一下|点(?:一下)?[上下左右](?:边|面|侧)|"
    r"(?:no|actually|wrong|instead|wait|not that|switch to|change to|click (?:the )?(?:left|right))\b"
)
_APPEND = re.compile(r"顺便|待会|弄完|然后|接着|另外|再帮我|(?:also|then|after that|next|when you're done)\b")
_SLOTS = {
    "recipient": re.compile(r"发给|发送给|\bsend\b.*\bto\b"),
    "save": re.compile(r"保存|\bsave\b"),
    "open": re.compile(r"打开|\bopen\b"),
}


def _matches_option(words: str, options: Sequence[str]) -> bool:
    for i, option in enumerate(options, 1):
        if words in (option.strip().casefold(), str(i)):
            return True
        if i <= 4:
            han = "一二三四"[i - 1]
            ordinal = ("first", "second", "third", "fourth")[i - 1]
            if re.fullmatch(rf"选?第?[{han}{i}]个?|(?:the )?{ordinal}(?: one)?", words):
                return True
    return False


def matches_option(text: str, options: Sequence[str]) -> bool:
    words = clean_transcript(text).casefold().replace("’", "'").strip(" ，。！？,.!?…")
    return _matches_option(words, options)


def _restricts_action(words: str) -> bool:
    # Planning treats both constraints and how-to questions as read-only.
    # Only constraints revoke permission for the step already in flight.
    return bool(
        _NO_TOUCH.search(words)
        or any(not wait["skip"] for wait in _WAIT_FOR_USER.finditer(words))
        or any(not match[0].startswith(("怎么", "如何", "how ")) for match in _NEGATED_OR_HOWTO.finditer(words))
    )


class BargeInArbiter:
    def __init__(self) -> None:
        self._utterance_id = 0

    def decide(
        self,
        text: str,
        *,
        is_busy: bool,
        has_active_goal: bool,
        pending_ask_options: Sequence[str] = (),
        epoch: int,
        speech_ts: float,
        frame_ts: float,
    ) -> ArbitrationDecision:
        self._utterance_id += 1
        anchor = TemporalAnchor(frame_ts, speech_ts, epoch, self._utterance_id)
        words = clean_transcript(text).casefold().replace("’", "'").strip(" ，。！？,.!?…")
        branch: ArbitrationBranch
        hint = slot = None
        if is_abort_phrase(words):
            branch, reason = "abort", "stop"
        elif is_filler_transcript(words) or words in ("uh", "um", "hmm"):
            branch, reason = "absorb", "filler"
        elif _matches_option(words, pending_ask_options):
            branch, reason = "steer", "option"
        elif is_busy and _FEEDBACK.fullmatch(words):
            branch, reason = "absorb", "feedback"
        elif not is_busy:
            branch, reason = "follow_up", "new_turn"
        elif _restricts_action(words) or _CHANGE.match(words) or words.endswith(" instead"):
            branch, reason = "steer", "change"
        elif _APPEND.match(words):
            branch, reason = "follow_up", "append"
        elif _PROGRESS.fullmatch(words) or is_readonly_intent(words):
            branch, reason = "absorb", "observer"
            hint = "status_progress"
        else:
            reason = classify_utterance(words, has_active_goal=has_active_goal)
            branch = "follow_up" if reason == "new_goal" else "steer"

        enqueue = is_busy and branch == "follow_up"
        if enqueue:
            slots = [key for key, pattern in _SLOTS.items() if pattern.search(words)]
            if len(slots) == 1:
                slot = slots[0]
        decision = ArbitrationDecision(
            branch,
            anchor,
            slot,
            reason,
            cancel_inflight_step=is_busy and branch in ("abort", "steer"),
            clear_mailbox=branch == "abort",
            keep_live_connection=branch != "abort",
            observer_reply_hint=hint,
            enqueue_mailbox=enqueue,
            force_steering=branch == "steer",
        )
        _log.info(
            "arbiter_decision epoch=%d utterance_id=%d branch=%s reason=%s busy=%s cancel=%s enqueue=%s slot=%s",
            epoch,
            self._utterance_id,
            decision.branch,
            decision.reason,
            is_busy,
            decision.cancel_inflight_step,
            decision.enqueue_mailbox,
            decision.slot_key or "none",
        )
        return decision
