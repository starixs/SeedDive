"""Raixis speech can request a planner turn, never supply executable actions."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass


def standalone_request(text: str, *, scoped=False) -> bool:
    """Only reclassify an explicit, independent instruction, never an anaphoric fragment."""
    words = text.strip().rstrip("。.!！").strip()
    if re.search(
        r"[？?]|(?:吗|么|呢|了吗|没有|没|了)$|(?:刚才|上次|之前|重试|再试|继续|同样|还是|一次|它|这个|那个|上一个|下一个)",
        words,
    ):
        return False
    if scoped:
        # An explicit location may precede the same standalone action. This
        # check never rewrites the transcript passed to the planner.
        if re.search(
            r"不要|不用|别|不能|不想|禁止|取消|是否|能否|怎么|如何|为什么|可不可以|能不能|如果|假如|或者|[。！？；]",
            words,
        ):
            return False
        words = re.sub(
            r"^((?:(?:请|帮我|麻烦|你|再|然后|现在|接着|，|,|\s))*)"
            r"(?:在|从|用|通过)[\w -]{1,30}?[，,]?\s*(?=打开|进入|双击|单击|点击|搜索|查找|查看|切换到|展示|演示|标注)",
            r"\1",
            words,
        )
    match = re.fullmatch(
        r"(?:(?:请|帮我|麻烦|你|再|然后|现在|接着|，|,|\s)*)"
        r"(?:打开|进入|双击|单击|点击|搜索|查找|查看|切换到|展示|演示|标注|教我|"
        r"(?:please\s+)?(?:open|double[- ]click|click|show|find|search for)\s+)(.+)",
        words,
        re.I,
    )
    if not match:
        return False
    target = match[1].strip().lower()
    return target not in {"", "了", "一下", "文件夹", "它", "it", "this", "that", "again"} and not re.search(
        r"\b(it|that|this|again|same|previous)\b", target
    )


@dataclass(frozen=True)
class Utterance:
    text: str
    mode: str
    scope: tuple
    frame_generation: int
    job: object
    task_id: int | None
    owner: str | None


class HostedTasks:
    """One-shot authority created only by accepted ASR, scoped to one desktop."""

    def __init__(self, agent):
        self.agent = agent
        self.s = agent.s
        self.submitting: Utterance | None = None
        self.pending: Utterance | None = None
        self.ready: Utterance | None = None
        self.responding = False
        self.audio = bytearray()
        self.audio_overflow = False
        self.resume = asyncio.Event()
        self.resume.set()

    def discard_output(self):
        self.audio.clear()
        self.audio_overflow = False
        self.agent.agent_text = ""

    def buffer_audio(self, pcm):
        # A late tool call can invalidate the entire reply. Limit provisional
        # PCM to 90 seconds, falling back to the caption rather than a suffix.
        if self.audio_overflow:
            return
        if len(self.audio) + len(pcm) > 90 * 24000 * 2:
            self.audio.clear()
            self.audio_overflow = True
            return
        self.audio.extend(pcm)

    def clear(self):
        self.discard_output()
        self.pending = self.ready = self.submitting = None
        self.responding = False
        self.resume.set()

    def heard(self, text):
        self.ready = None
        s = self.s
        self.pending = Utterance(
            text, s.mode, self.agent._scope(), s._frame_generation, s.job, s.current, s.voice_context.owner
        )
        if s.turn_busy():
            self.resume.clear()

    def begin(self, from_speech):
        self.discard_output()
        self.ready = self.pending if from_speech else None
        self.pending = None
        self.responding = False

    def current(self, turn):
        s = self.s
        return (
            s.live is self.agent
            and not self.agent.closed
            and not s._closed
            and not s.guard_tripped()
            and not s.stopping
            and s.voice_context.owner == turn.owner
            and s.mode == turn.mode == self.agent._mode
            and self.agent._scope() == turn.scope
            and s._frame_generation == turn.frame_generation
            and s.job is turn.job
        )

    async def submit(self, op: str):
        turn, self.ready = self.ready, None
        if turn is None or op not in ("start", "supplement", "replace") or not self.current(turn):
            return {"ok": False, "error": "no_current_request"}
        s = self.s
        self.responding = True
        try:
            revision = None
            # The UI can already show a terminal state while the final task
            # list is draining. Never cancel that job or steal another turn.
            await s.wait_finishing_job()
            if not self.current(turn):
                return {"ok": False, "error": "no_current_request"}
            if s.turn_busy():
                if op == "start" or turn.task_id is None or turn.task_id != s.current:
                    return {"ok": False, "error": "busy"}
                if op == "supplement":
                    revision = turn.task_id
                # Stop the old planner before admitting the revision. No queued
                # coordinate or pending approval belongs to the next plan.
                await s.emit("live.activity", who="agent", active=True, cancel_actions=True)
                if not self.current(turn) or s.current != turn.task_id:
                    return {"ok": False, "error": "task_changed"}
                unconfirmed = s.sent_cmd_id in s.pending
                await s.stop(notify=unconfirmed)
                if unconfirmed:
                    return {"ok": False, "error": "unconfirmed_input"}
            elif op != "start":
                windows = getattr(s, "platform", "") == "windows" and bool(s.desktop)
                if not standalone_request(turn.text, scoped=windows) or s.sent_cmd_id in s.pending:
                    return {"ok": False, "error": "needs_clarification"}
            if not self.current(turn):
                return {"ok": False, "error": "task_changed"}
            s.request_pointer = None
            self.submitting = turn
            outcome = await s.start(turn.text, key=revision, voice_turn=turn)
            return {"ok": True, "state": "submitted", "task_id": outcome["task_id"]}
        finally:
            self.submitting = None
            self.resume.set()
