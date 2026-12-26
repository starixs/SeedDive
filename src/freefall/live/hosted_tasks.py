"""Raixis speech can request a planner turn, never supply executable actions."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass


def interaction(text: str) -> str:
    """Recognise bounded read-only requests and unresolved references, never grant an action."""
    words = re.sub(r"[，,。！？?!、…\s]", "", text)
    if re.fullmatch(
        r"(?:请问|告诉我)?(?:你|任务|当前任务)?(?:现在|目前)?(?:做到哪(?:里|一步)?了|进展如何|进度怎么样了?|什么进度了?|完成了吗|做完了吗)",
        words,
    ):
        return "progress"
    if re.fullmatch(
        r"(?:(?:不是|不对|不要)(?:这个|那个)?)?(?:是|要|换成|打开|进入|帮我打开)?(?:刚才|之前|旁边|隔壁|另外|另一个)(?:的)?(?:那个|这个|一个)?(?:文件夹|目录|窗口)?",
        words,
    ):
        return "clarify_target"
    return ""


def explicit_switch(text: str) -> bool:
    return bool(
        re.match(
            r"^(?:请|帮我|麻烦|先|现在|你|[，,\s])*(?:停(?:止|下|一下)|取消|别做了|不用做了|改(?:为|成|做)|换成|stop\b|cancel\b|instead\b)",
            text.strip(),
            re.I,
        )
    )


_STANDALONE_VERBS_ZH = (
    "打开",
    "进入",
    "双击",
    "单击",
    "点击",
    "点一下",
    "点开",
    "轻点",
    "点",
    "搜索",
    "查找",
    "查看",
    "切换到",
    "切换",
    "展示",
    "演示",
    "标注",
    "教我",
    "输入",
    "打字",
    "填写",
    "填入",
    "写入",
    "键入",
    "发送",
    "回复",
    "按下",
    "按",
    "滚动",
    "滑动",
    "选择",
    "勾选",
    "新建",
    "创建",
    "关闭",
    "刷新",
    "复制",
    "粘贴",
)
# Longest first, without regex backtracking: "点击" alone must not fall back
# to verb "点" with target "击" (same for 点开, 按下, 切换到).
_ZH_VERBS_BY_LENGTH = tuple(sorted(_STANDALONE_VERBS_ZH, key=len, reverse=True))
_ZH_VERBS_PATTERN = "|".join(_STANDALONE_VERBS_ZH)
_STANDALONE_VERBS_EN = (
    r"(?:please\s+)?(?:open|double[- ]click|click|show|find|search for|"
    r"type|enter|write|input|send|reply|press|scroll|select|create|close|copy|paste)\s+"
)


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
            rf"(?:在|从|用|通过|往|向)[\w -]{{1,30}}?[，,]?\s*(?={_ZH_VERBS_PATTERN})",
            r"\1",
            words,
        )
    prefix = re.match(r"(?:(?:请|帮我|麻烦|你|再|然后|现在|接着|，|,|\s)*)", words)
    after = words[prefix.end() :]
    zh_target = next((after[len(v) :] for v in _ZH_VERBS_BY_LENGTH if after.startswith(v)), None)
    if zh_target is not None:
        target = zh_target.strip().lower()
    else:
        match = re.fullmatch(rf"{_STANDALONE_VERBS_EN}(.+)", after, re.I)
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
    serial: int


class HostedTasks:
    """One-shot authority created only by accepted ASR, scoped to one desktop."""

    def __init__(self, agent):
        self.serial = 0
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
        self.serial += 1
        self.discard_output()
        self.pending = self.ready = self.submitting = None
        self.responding = False
        self.resume.set()

    def heard(self, text):
        self.serial += 1
        self.ready = None
        s = self.s
        self.pending = Utterance(
            text, s.mode, self.agent._scope(), s._frame_generation, s.job, s.current, s.voice_context.owner, self.serial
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
            turn.serial == self.serial
            and s.live is self.agent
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
        if turn is None or op not in ("start", "supplement", "replace"):
            return {"ok": False, "error": "no_current_request"}
        s = self.s
        self.responding = True
        try:
            if not self.current(turn):
                return {"ok": False, "error": "task_changed" if turn.serial == self.serial else "no_current_request"}
            if local := interaction(turn.text):
                return {"ok": False, "error": local}
            revision = None
            # The UI can already show a terminal state while the final task
            # list is draining. Never cancel that job or steal another turn.
            await s.wait_finishing_job()
            if not self.current(turn):
                return {"ok": False, "error": "task_changed" if turn.serial == self.serial else "no_current_request"}
            if s.turn_busy():
                if (
                    op == "start"
                    or (op == "replace" and not explicit_switch(turn.text))
                    or turn.task_id is None
                    or turn.task_id != s.current
                ):
                    return {"ok": False, "error": "busy"}
                if op == "supplement":
                    revision = turn.task_id
                # Stop the old planner before admitting the revision. No queued
                # coordinate or pending approval belongs to the next plan.
                await s.emit("live.activity", who="agent", active=True, cancel_actions=True)
                if not self.current(turn) or s.current != turn.task_id:
                    return {"ok": False, "error": "task_changed"}
                unconfirmed = s.sent_cmd_id in s.pending
                if s.job and not s.job.done():
                    s.job.voice_cause = op
                await s.stop(notify=unconfirmed)
                if unconfirmed:
                    return {"ok": False, "error": "unconfirmed_input"}
            elif op != "start":
                if not standalone_request(turn.text, scoped=True) or s.sent_cmd_id in s.pending:
                    return {"ok": False, "error": "needs_clarification"}
            if not self.current(turn):
                return {"ok": False, "error": "task_changed"}
            s.request_pointer = None
            self.submitting = turn
            outcome = await s.start(turn.text, key=revision, voice_turn=turn)
            return {"ok": True, "state": "submitted", "task_id": outcome["task_id"]}
        finally:
            if self.submitting is turn:
                self.submitting = None
            if turn.serial == self.serial:
                self.resume.set()
