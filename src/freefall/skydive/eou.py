"""Synchronous speech endpoint detection. Callers own ASR and model I/O."""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import Enum, auto
from typing import Any, Literal

from freefall.audio.utterance import clean_transcript, is_stop
from freefall.skydive.mailbox import is_epoch_valid

_log = logging.getLogger(__name__)
PROBE_ASR_WINDOW_BYTES = 16_000 * 2 * 12  # 12s @ 16kHz PCM16 tail window to avoid O(N^2) copy on long speech
EOUActionKind = Literal["probe_asr", "start_speculation", "cancel_speculation_and_merge", "commit_utterance"]


class EOUState(Enum):
    IDLE = auto()
    SPEAKING = auto()
    PAUSE_PROBING = auto()
    PAUSE_EVALUATED = auto()
    SPECULATIVE_RUNNING = auto()
    COMMITTED = auto()


@dataclass(frozen=True)
class SemanticClosure:
    tier: Literal["complete", "default", "extend"]
    target_silence_ms: int
    partial_text: str
    reason: str
    is_stop_fastpath: bool = False


_STOP = re.compile(
    r"(?:(?:停(?:一下)?|住手)[，,。！!\s]*)?(?:请)?(?:先)?(?:别|不要|请勿)(?:再)?"
    r"(?:点击?|动手?|操作)了?(?:[，,\s]*算了)?|"
    r"只看(?:不[动点]|不操作|别动)|光看不动|禁止(?:一切|所有)?操作|住手|取消任务|算了(?:不弄了)?|"
    r"cancel (?:the )?task|(?:don['’]?t|do not) click|stop (?:clicking|typing|sending)"
)
_HANGING = re.compile(
    r"(?:但是|不过|然后|而且|并且|或者|最后|还有|不对|不是|改成|换成|或者说|先别|顺便|如果|因为|所以|那个|就是|帮我把|\b(?:and|but|then|so|because))$"
)
_FRAGMENT = re.compile(
    r"请?(?:帮我)?(?:打开|点一下|点击|关闭|把|点|发给|(?:发送|转发|分享|复制)(?:给|到)?|输入|搜索|删除|选择)?|"
    r"(?:please )?(?:open|close|click|send(?: to)?|type)"
)
_COMMAND = re.compile(
    r"^(?:请)?(?:帮我)?(?:(?:打开|关闭|点|发给|发送|输入|搜索|删除|复制|选择).+|保存|提交|往[上下左右]滑)"
    r"|^(?:please )?(?:open|close|click|send|scroll|type) .+|^(?:save|submit)$"
)
_QUERY = re.compile(r"什么|怎么|哪里|哪个|多少|[吗呢]$|^(?:what|where|how|when|why|who)\b")


def is_abort_phrase(text: str) -> bool:
    return is_stop(text) or bool(_STOP.fullmatch(text.casefold().strip(" ，。！？,.!?")))


def evaluate_semantic_closure(
    text: str, *, complete_ms: int = 300, default_ms: int = 600, extend_ms: int = 900
) -> SemanticClosure:
    partial = clean_transcript(text)
    if is_abort_phrase(partial):
        return SemanticClosure("complete", complete_ms, partial, "stop", True)
    words = partial.casefold().rstrip("。！？!? ")
    unclosed = any(words.count(a) > words.count(b) for a, b in ("()", "（）", "[]", "“”", "‘’", "「」", "《》"))
    if unclosed or words.count('"') % 2 or len(re.findall(r"(?<!\w)'|'(?!\w)", words)) % 2:
        return SemanticClosure("extend", extend_ms, partial, "unclosed_delimiter")
    if words.endswith(("，", ",", "、", "…", "...")) or _HANGING.search(words):
        return SemanticClosure("extend", extend_ms, partial, "trailing_connector")
    if words and _FRAGMENT.fullmatch(words):
        return SemanticClosure("extend", extend_ms, partial, "missing_object")
    if partial.endswith(("。", "！", "？", "!", "?")) or _COMMAND.match(words) or _QUERY.search(words):
        return SemanticClosure("complete", complete_ms, partial, "closed_clause")
    return SemanticClosure("default", default_ms, partial, "uncertain")


@dataclass
class SpeculativeRun:
    epoch: int
    spec_id: int
    utterance_id: int
    speech_start_ts: float
    frame_ts: float
    pcm_prefix_bytes: int
    held_actions: list[Any] = field(default_factory=list)
    status: Literal["running", "committed", "cancelled_for_resume", "aborted"] = "running"


@dataclass(frozen=True)
class EOUAction:
    kind: EOUActionKind
    utterance_id: int
    epoch: int
    spec_id: int | None
    pcm16: bytes
    released_actions: tuple[Any, ...] = ()


class EOUController:
    def __init__(
        self,
        *,
        probe_ms: int = 200,
        speculate_ms: int = 300,
        default_silence_ms: int = 600,
        speculate_without_probe: bool = False,
        max_utterance_ms: int | None = None,
        long_speech_threshold_ms: int = 3500,
        long_default_ms: int = 1100,
        long_extend_ms: int = 1600,
        probe_window_bytes: int = PROBE_ASR_WINDOW_BYTES,
    ):
        self.long_speech_threshold_ms = long_speech_threshold_ms
        self.long_default_ms = long_default_ms
        self.long_extend_ms = long_extend_ms
        self.voiced_ms = 0
        self.probe_ms = probe_ms
        self.speculate_ms = speculate_ms
        self.default_silence_ms = default_silence_ms
        self.speculate_without_probe = speculate_without_probe
        self.max_utterance_ms = max_utterance_ms
        self.probe_window_bytes = max(2, int(probe_window_bytes) - (int(probe_window_bytes) % 2))
        self.state = EOUState.IDLE
        self.epoch = self.utterance_id = self.spec_id = 0
        self.pcm_buf = bytearray()
        self._held: list[Any] = []
        self.run: SpeculativeRun | None = None
        self.closure = evaluate_semantic_closure("", default_ms=self.default_silence_ms)
        self._elapsed = self._silence = 0

    @property
    def long_speech(self) -> bool:
        return self.voiced_ms >= self.long_speech_threshold_ms

    def _adapt(self, closure: SemanticClosure) -> SemanticClosure:
        if not self.long_speech or closure.is_stop_fastpath:
            return closure
        target = self.long_extend_ms if closure.tier == "extend" else self.long_default_ms
        return replace(closure, target_silence_ms=target)

    def _event(self, kind: EOUActionKind, released: tuple[Any, ...] = ()) -> EOUAction:
        spec_id = self.run.spec_id if self.run else None
        if kind == "probe_asr" and len(self.pcm_buf) > self.probe_window_bytes:
            end = len(self.pcm_buf) & ~1
            start = max(0, end - self.probe_window_bytes)
            pcm = bytes(self.pcm_buf[start:end])
        else:
            pcm = bytes(self.pcm_buf)
        return EOUAction(kind, self.utterance_id, self.epoch, spec_id, pcm, released)

    def on_frame(
        self,
        *,
        voiced: bool,
        chunk_ms: int,
        pcm_chunk: bytes,
        now_ts: float,
        epoch: int,
        frame_ts: float,
        preroll_ms: int = 0,
    ) -> list[EOUAction]:
        events = []
        if not is_epoch_valid(epoch, self.epoch):
            return []
        if epoch != self.epoch:
            if self.run and self.run.status == "running":
                self.run.status = "aborted"
            self._held.clear()
            self.epoch = epoch
            self.state = EOUState.IDLE
            self.voiced_ms = 0
            self.run = None
            self.pcm_buf.clear()
        if self.state in (EOUState.IDLE, EOUState.COMMITTED):
            if not voiced:
                return []
            self.pcm_buf.clear()
            self._elapsed = self.voiced_ms = 0
            self.speech_start_ts = now_ts
            self.frame_ts = frame_ts
        if voiced:
            was_long = self.long_speech
            self.voiced_ms += chunk_ms - preroll_ms
            if self.state == EOUState.SPECULATIVE_RUNNING:
                assert self.run
                self.run.status = "cancelled_for_resume"
                self.run.held_actions.clear()
                _log.info(
                    "eou_speculation_cancelled epoch=%d utterance_id=%d spec_id=%d",
                    self.epoch,
                    self.utterance_id,
                    self.run.spec_id,
                )
                events.append(self._event("cancel_speculation_and_merge"))
            if self.state != EOUState.SPEAKING:
                # Rotate the probe token on resume, retaining the original audio and onset.
                self._held = []
                self.utterance_id += 1
                self.run = None
            if self.state != EOUState.SPEAKING or was_long != self.long_speech:
                self.closure = self._adapt(evaluate_semantic_closure("", default_ms=self.default_silence_ms))
            self.state = EOUState.SPEAKING
            self._silence = 0
        else:
            self._silence += chunk_ms
        self.pcm_buf.extend(pcm_chunk)
        self._elapsed += chunk_ms
        if self.max_utterance_ms is not None and self._elapsed >= self.max_utterance_ms:
            _log.warning(
                "eou_commit_limit epoch=%d utterance_id=%d elapsed_ms=%d voiced_ms=%d",
                self.epoch,
                self.utterance_id,
                self._elapsed,
                self.voiced_ms,
            )
            return [*events, self.commit()]
        if self.state == EOUState.SPEAKING and self._silence >= self.probe_ms:
            self.state = EOUState.PAUSE_PROBING
            events.append(self._event("probe_asr"))
        can_speculate = self.state == EOUState.PAUSE_EVALUATED or (
            self.speculate_without_probe and self.state == EOUState.PAUSE_PROBING
        )
        if (
            can_speculate
            and not self.long_speech
            and self._silence >= self.speculate_ms
            and self.closure.tier != "extend"
        ):
            self.spec_id += 1
            self.run = SpeculativeRun(
                epoch,
                self.spec_id,
                self.utterance_id,
                self.speech_start_ts,
                self.frame_ts,
                len(self.pcm_buf),
                self._held,
            )
            self.state = EOUState.SPECULATIVE_RUNNING
            events.append(self._event("start_speculation"))
        if self._silence >= self.closure.target_silence_ms:
            events.append(self.commit())
        return events

    def on_semantic_probe(self, utterance_id: int, closure: SemanticClosure) -> list[EOUAction]:
        if utterance_id != self.utterance_id or self.state in (EOUState.IDLE, EOUState.COMMITTED):
            return []
        if self.state == EOUState.PAUSE_PROBING:
            self.state = EOUState.PAUSE_EVALUATED
        self.closure = self._adapt(closure)
        if closure.is_stop_fastpath or self._silence >= self.closure.target_silence_ms:
            return [self.commit()]
        return []

    def hold_mutating_action(self, action: Any) -> bool:
        """Untagged actions belong to the current stream. Reject late tagged callbacks."""
        run = self.run
        spec_id = run.spec_id if run else None
        for key, expected in (("epoch", self.epoch), ("spec_id", spec_id), ("utterance_id", self.utterance_id)):
            value = action.get(key, expected) if isinstance(action, Mapping) else getattr(action, key, expected)
            if value != expected:
                return True
        if self.state == EOUState.COMMITTED:
            return self.closure.is_stop_fastpath or (run is not None and run.status != "committed")
        if self.state != EOUState.IDLE:
            self._held.append(action)
        return True

    def commit(self) -> EOUAction:
        valid = not self.closure.is_stop_fastpath
        run = self.run
        if run:
            valid = valid and run.status == "running" and (run.epoch, run.spec_id) == (self.epoch, self.spec_id)
            run.status = "committed" if valid else "aborted"
        released = tuple(self._held) if valid else ()
        self._held.clear()
        self.state = EOUState.COMMITTED
        _log.info(
            "eou_commit epoch=%d utterance_id=%d reason=%s tier=%s voiced_ms=%d silence_ms=%d pcm_bytes=%d",
            self.epoch,
            self.utterance_id,
            self.closure.reason,
            self.closure.tier,
            self.voiced_ms,
            self._silence,
            len(self.pcm_buf),
        )
        return self._event("commit_utterance", released)
