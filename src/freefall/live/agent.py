"""The always-on live session: one realtime model hears the user and watches
the screen; its function calls become StarDive line commands.

    mic PCM ──────────────┐
    screen frames (≤fps) ─┼─> LiveBackend (Gemini Live / OpenAI Realtime / Qwen)
                          │         │ tool calls          │ transcripts, audio
                          │         v                     v
                          │   act / find / check / say / task   -> client bubble, speaker
                          │     │      │      │            └─ delegate -> planner loop
                          │     │      │      └─ Decider (Decisions API)
                          │     │      └─ Resolver: AX tree -> grounding model
                          │     └─ Session.live_act -> safety gate -> computer.commands
"""

from __future__ import annotations

import asyncio
from asyncio import Event, to_thread
import json
import re
import sys
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field, replace
from io import BytesIO
from typing import Any, Awaitable, Callable

from PIL import Image, ImageChops

from .. import draw
from ..audio.utterance import is_stop
from ..capture.gate import draft
from ..commands import POINTER, VERB_ALIASES, Command, Rejected, parse_line
from ..decide.base import Question
from ..platforms import PLATFORM_NAMES
from ..types import Frame, ToolSpec
from freefall.ui_surface import CAP_UI_SURFACE, UI_TOOL
from .base import PER_MINUTE, LiveBackend, LiveEvent, Usage
from .resolve import Ambiguous, Found, Resolver

_LIVE_TEMPLATE = """You are StarDive, a voice and screen assistant on the user's {computer}. You hear the user live and see their screen as a video (about one frame per second; the newest frame is the current screen).

Once the request is clear, send ordered desktop commands through act. Group steps that share a stable target. Wait for a new view when the next step depends on a change. The client handles native input and fallback. Never replay an uncertain action. Keep spoken replies brief and never read out coordinates.

Tools:
- act(lines): run StarDive command lines in order, one per item:
    click @"target"    double @"target"    move @"target"    scroll @"target" 0 5
    type "text"        press enter         press {key}       wait 300
  @"target" is a short description of a visible element ("search field", "Search button", "second result"); StarDive locates it. A ref from find (@t1) also works. Never write pixel coordinates.
  To fill a field, click @"the field", verify focus, then type "text". Check the draft before submitting if requested.
- find(target): check whether an element exists and where; returns a ref like t1.
- check(question): yes/no question about the current screen, answered by a fast verifier. Use it to confirm an outcome instead of guessing.
- say(text): show a short message on screen (for things the user must read).
- draw(lines): draw on the user's screen to show where, never acting, one line per item:
    circle @"target" 30    step 1 @"target" "Type here"    label @"target" "This one"    arrow 40 40 @"target"
    answer "a written answer with details"    clear
  @"target" becomes the target's centre. Drawings fade after a few seconds; Esc clears them.
- task(op, text): "delegate" hands long or multi-app jobs to the planner. "add" notes a task for later, "status" lists the last eight tasks, "stop" stops the delegated job. For a needs_input outcome, relay the planner's question and wait for the user's answer.

If a tool returns clarify=true, ask the user which control they mean and wait for their answer. Never guess an ordinal.
On failure, check what changed before continuing or tell the user in a few words. If the user corrects you, follow the correction. Spelled letters ("J E V") mean that exact word."""

ACT_LINE_LIMIT = 12
OUT_RATE = 24_000  # the agent's voice, PCM16 mono, to the client
# Agent voice counts as still playing this long after its estimated end:
# the client starts playing a little after the audio arrives here.
PLAYBACK_SLACK_S = 1.0
NOT_PLAYING = float("-inf")
BARGED_IN = "stopped: the user started talking over you"
HEARD_STOP = "refused: the user said stop; nothing runs until they ask again"


def live_platform(session) -> str | None:
    """Only name an OS the client identified. This hint never affects dispatch."""
    if platform := getattr(session, "platform", None):
        return platform
    if getattr(session, "local", False):
        return {"darwin": "macos", "win32": "windows", "linux": "linux"}.get(sys.platform)
    return "macos" if getattr(session, "live_mac_client", False) else None


def live_prompt(platform: str | None = None) -> str:
    if platform is None:
        return _LIVE_TEMPLATE.format(computer="computer", key="tab")
    computer = "Mac" if platform == "macos" else f"{PLATFORM_NAMES[platform]} computer"
    return _LIVE_TEMPLATE.format(computer=computer, key="cmd+a" if platform == "macos" else "ctrl+a")


def windows_desktop_open(session, mode=None) -> bool:
    """True when a verified Windows desktop full-screen Drive session can run native `open`."""
    return (
        not getattr(session, "local", True)
        and getattr(session, "platform", None) == "windows"
        and (mode or session.mode) == "drive"
        and session.capture_mode == "screen"
        and not session.target_app
        and bool(getattr(session, "owner", False))
        and bool(getattr(session, "owner_proof", None))
        and "input.open_app" in session.capabilities
    )


def windows_app_name(name: str) -> bool:
    """Reject paths, links and switches before the client's exact catalog lookup."""
    return (
        bool(name)
        and name == name.strip()
        and name.isprintable()
        and not name.startswith(("-", ".", "~"))
        and not re.search(r"[\\/:\"<>|?*]|\s-\S", name)
    )


def offers_open(session) -> bool:
    return windows_desktop_open(session) or (
        not getattr(session, "local", True)
        and live_platform(session) == "macos"
        and session.mode in ("background", "drive")
        and session.capture_mode == "screen"
        and not session.target_app
    )


LIVE_PROMPT = live_prompt()

TOOLS = [
    ToolSpec(
        "act",
        'Run StarDive command lines in order (click @"target", type "text", press KEY, scroll, wait). Use @"description" or a find ref instead of coordinates.',
        {
            "type": "object",
            "properties": {
                "lines": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": f"One command per item, at most {ACT_LINE_LIMIT} per call.",
                }
            },
            "required": ["lines"],
        },
    ),
    ToolSpec(
        "find",
        "Locate a visible UI element by description. Returns a ref (t1, t2...) for act, or found=false.",
        {"type": "object", "properties": {"target": {"type": "string"}}, "required": ["target"]},
    ),
    ToolSpec(
        "check",
        "Ask a fast verifier a yes/no question about the current screen, e.g. 'Does the result list show Jev?'.",
        {"type": "object", "properties": {"question": {"type": "string"}}, "required": ["question"]},
    ),
    ToolSpec(
        "say",
        "Show a short message to the user on screen.",
        {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    ),
    ToolSpec(
        "draw",
        'Draw on the user\'s screen to show where (circle, arrow, step badge, label, answer card, clear). Never acts. Use @"description" for a place.',
        {
            "type": "object",
            "properties": {
                "lines": {"type": "array", "items": {"type": "string"}, "description": "One draw line per item."}
            },
            "required": ["lines"],
        },
    ),
    ToolSpec(
        "task",
        "Task list and delegation. op: delegate (planner runs a long job in the background), add, status, stop.",
        {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["delegate", "add", "status", "stop"]},
                "text": {"type": "string"},
            },
            "required": ["op"],
        },
    ),
]

_VERB = re.compile(r"^\s*(?:[-*•>]+\s*|\d+[.)]\s+|`+)?([A-Za-z_]+)\b")
REF = re.compile(r'(?:(?<=^)|(?<=[\s(,]))@(?:"([^"]+)"|\'([^\']+)\'|(t\d+)\b)')
# Lines whose @"target" / @tN become coordinates: pointer actions, and
# Guide's `point` (it shows a place, never acts), whose target is only the
# word right after it: `point "instruction"` is text and stays verbatim.
REF_VERBS = POINTER | {"point"}
RAW_TOLERANCE_PX = 16
TRACE_KEPT = 256
METRICS_KEPT = 100
REFS_KEPT = 512
TRANSCRIPT_CHARS = 400  # the longest tail sent to the client


@dataclass
class LiveMetrics:
    started_t: float = 0.0
    frames_sent: int = 0
    frames_skipped: int = 0
    crops_sent: int = 0
    audio_s: float = 0.0
    tool_calls_total: int = 0
    tool_calls: deque[dict] = field(default_factory=lambda: deque(maxlen=METRICS_KEPT))
    usage: Usage = field(default_factory=Usage)
    decisions: int = 0
    decision_tokens: int = 0
    interrupts: int = 0
    errors: deque[str] = field(default_factory=lambda: deque(maxlen=5))
    speech_events: deque[tuple[float, bool]] = field(default_factory=lambda: deque(maxlen=METRICS_KEPT))


def voiced(pcm: bytes, threshold: float = 0.01) -> bool:
    """Cheap energy check on PCM16LE (RMS over full scale)."""
    import array
    import math

    a = array.array("h")
    a.frombytes(pcm[: len(pcm) // 2 * 2][:4800])  # first 100 ms is plenty
    if not a:
        return False
    return math.sqrt(sum(x * x for x in a[::4]) / len(a[::4])) / 32768 > threshold


def _thumb_size(size: tuple[int, int]) -> tuple[int, int]:
    width, height = size
    return 160, max(1, round(height * 160 / width))


def _thumbnail(
    img: Image.Image, size: tuple[int, int] | None = None, box: tuple[float, float, float, float] | None = None
) -> Image.Image:
    return img.convert("L").resize(size or _thumb_size(img.size), box=box)


def diff_box(
    prev: Image.Image | None, cur: Image.Image, threshold: int = 24
) -> tuple[float, tuple[int, int, int, int] | None]:
    """(changed fraction 0..1, bounding box in `cur` pixels) between frames."""
    if prev is None or prev.size != cur.size:
        return 1.0, (0, 0, cur.width, cur.height)
    return _diff_thumbs(_thumbnail(prev), _thumbnail(cur), cur.size, threshold)


def _diff_thumbs(a: Image.Image, b: Image.Image, size: tuple[int, int], threshold: int = 24):
    w, h = b.size
    d = ImageChops.difference(a, b).point(lambda v: 255 if v > threshold else 0)
    box = d.getbbox()
    if box is None:
        return 0.0, None
    sx, sy = size[0] / w, size[1] / h
    full = (int(box[0] * sx), int(box[1] * sy), int(box[2] * sx) + 1, int(box[3] * sy) + 1)
    frac = (box[2] - box[0]) * (box[3] - box[1]) / (w * h)
    return frac, full


QUEUED_AFTER_DENY = "skipped: an earlier action was denied, so this one did not run"


@dataclass
class _SentScreen:
    jpeg: bytes
    view: tuple
    thumb: Image.Image


# Outcome words that mean the line did not run. They also appear inside text
# the user asked to type, so only the outcome is inspected, never the command.
_ACT_FAIL = ("denied", "error", "skipped", "busy", "refused")


def _escaped(text: str, i: int) -> bool:
    """Whether the quote at text[i] is escaped: an odd run of backslashes
    before it. quote() writes a name ending in a backslash as two backslashes
    and then the closing quote, which is not escaped."""
    n = 0
    while i - n - 1 >= 0 and text[i - n - 1] == "\\":
        n += 1
    return n % 2 == 1


def _trailing_group(text: str) -> str | None:
    """The text inside the last balanced parenthesis group at the end of
    `text`, or None. Parentheses inside double-quoted text (element names,
    typed text; inner quotes are backslash-escaped) do not count."""
    if not text.endswith(")"):
        return None
    depth, quoted = 0, False
    for i in range(len(text) - 1, -1, -1):
        c = text[i]
        if c == '"' and not _escaped(text, i):
            quoted = not quoted
        elif quoted:
            continue
        elif c == ")":
            depth += 1
        elif c == "(":
            depth -= 1
            if depth == 0:
                return text[i + 1 : -1]
    return None


def act_denied(status: str) -> bool:
    """True when one `act` or `draw` result says the safety gate or the user
    denied that line: a bare `denied: ...` or the brain's trailing
    `(denied: ...)` group."""
    text = (status or "").strip()
    if text.startswith("denied"):
        return True
    return (_trailing_group(text) or "").startswith("denied")


def act_failed(status: str) -> bool:
    """True when one `act` result says that line did not run.

    A result is either a bare outcome (`busy: ...`, `denied: ...`) or a command
    plus the outcome the brain appends (`type "busy" (ok)`,
    `click 1 2 (denied: risk 1.00 (not confirmed))`).
    """
    text = (status or "").strip()
    if not text or text == "no result":
        return True
    # Only the brain's own trailing group counts: a reason can quote an
    # element name such as button "Send (ok)", which must never read as ok.
    outcome = _trailing_group(text)
    if outcome is None or not outcome.startswith((*_ACT_FAIL, "ok", "pointer ")):
        # No outcome group the brain wrote (bare "busy: ...", or a status
        # that cannot be read): fail closed, so it never lets a batch go on.
        return not text.endswith("(ok)")
    if outcome.startswith("ok"):
        return False
    if outcome.startswith("pointer "):
        kind = outcome.split()[1].rstrip(",") if len(outcome.split()) > 1 else ""
        return kind not in {"done", "pressed"}
    return outcome.startswith(_ACT_FAIL)


class LiveAgent:
    def __init__(
        self,
        session,
        backend: LiveBackend,
        resolver: Resolver,
        decider,
        *,
        crop_below: float = 0.3,
        keepalive_s: float = 60.0,
        idle_gap_s: float = 3.0,
        busy_hold_s: float = 4.0,
        burst_s: float = 2.0,
        speak: bool = False,
    ):
        self.s = session
        self.backend = backend
        self.resolver = resolver
        self.decider = decider
        self.crop_below = crop_below
        self.keepalive_s = keepalive_s
        # Frame pacing (LiveKit-style): the backend's max fps while the user
        # speaks or the agent acts, one frame per `idle_gap_s` otherwise.
        self.idle_gap_s = idle_gap_s
        self.busy_hold_s = busy_hold_s
        # For `burst_s` after an act line ran, changed frames go out at the
        # backend's `burst_fps` (public #71): the next step usually depends
        # on what the action just changed on screen.
        self.burst_s = burst_s
        # Spoken replies are opt-in: the model's voice goes to the client only
        # when it asked for it (live.start speak: true); transcripts always do.
        self.speak = speak
        self.last_voice_t = -1e9
        self.last_tool_t = -1e9
        # Only bench_live opts in, before the first event can arrive.
        full_trace = getattr(session, "bench_live_trace", False) is True
        self.trace: deque[dict[str, Any]] = deque(maxlen=None if full_trace else TRACE_KEPT)
        self.metrics = LiveMetrics()
        self.refs: OrderedDict[str, tuple[str, Found]] = OrderedDict()
        self._ref_seq = 0
        self._delegated_job: asyncio.Task | None = None
        self._last_action: str | None = None
        self.tasks: set[asyncio.Task] = set()
        # Watchers of delegated tasks, kept out of `tasks`: a stop must not
        # cancel them, or the promised "ended" note never goes out. Closing
        # Live cancels them, and with them the delegated job.
        self.delegates: set[asyncio.Task] = set()
        self._tool_tasks: dict[str, asyncio.Task] = {}
        self._cancelled_calls: set[str] = set()
        # Answers to finished calls by id (the newest 64): a call the
        # server delivers again, after a reconnect, gets its answer again
        # and never runs a second time.
        self._answered: dict[str, dict] = {}
        self.repeated_calls = 0
        self.loops: list[asyncio.Task] = []
        self.audio_q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=500)
        self.act_lock = asyncio.Lock()
        # Bumped when an act or draw line is denied. A call queued behind the
        # denied one (waiting on act_lock) sees it change and does not run.
        self.denials = 0
        self.last_act_t: float | None = None
        self.agent_text = ""
        self.user_text = ""
        self.closed = False
        self.detached_job = False
        self._audio_paused = False
        self._paused_notified = False
        self._retiring = False
        self._awaiting_model = False
        # Full-duplex models (gemini-live-duplex-1) send no `interrupted` and
        # cancel no tool calls: the agent does both when the user talks.
        self.duplex = getattr(backend, "full_duplex", False) is True
        self.playing_until = NOT_PLAYING  # session clock: estimated end of the voice sent
        self._barged: set[str] = set()  # call ids cancelled by a barge-in
        # Set by a spoken "stop" until the user speaks again: the agent's
        # voice is dropped and its tool calls (duplex ones come late) refused.
        self.heard_stop = False

    # ---------------------------------------------------------------- lifecycle
    async def start(self) -> None:
        instructions = live_prompt(live_platform(self.s))
        if offers_open(self.s):
            if live_platform(self.s) == "macos":
                instructions += (
                    '\nTo launch or switch apps, use open "Name" in act(lines), for example open "Safari". '
                    "Avoid Spotlight (cmd+space) and cmd+tab. For a visible file or folder, use its row. "
                    "Check the result before reporting success. A background app may stay behind."
                )
            else:
                instructions += (
                    '\nTo launch or switch installed apps, use open "Name" in act(lines). '
                    "Avoid pressing Win or alt+tab to switch apps. For a visible file or folder, use its row. "
                    "Check the result before reporting success."
                )
        live_context = getattr(self.s, "live_context", None)
        if callable(live_context) and (extra := live_context()):
            instructions = instructions + "\n\n" + extra
        tools = list(TOOLS)
        if CAP_UI_SURFACE in getattr(self.s, "capabilities", ()):
            tools.append(UI_TOOL)
            instructions += (
                '\n- ui(...): render a lightweight native micro-surface on screen (e.g. preset="countdown" with '
                "duration_s and label for a locally ticking pinned countdown, or a concise island card). "
                "Never use ui for high-risk confirmations or permissions."
            )
        await self.backend.connect(instructions, tools)
        self.metrics.started_t = self.s.clock.now()
        self.loops = [
            asyncio.create_task(self._pump("events", self._events)),
            asyncio.create_task(self._pump("frames", self._frames)),
            asyncio.create_task(self._pump("audio", self._audio)),
        ]

    async def _pump(self, name: str, run: Callable[[], Awaitable[None]]) -> None:
        try:
            await run()
        except Exception as exc:
            # Provider errors can include request data. Keep the worker and
            # exception type for diagnostics without recording that data.
            self.metrics.errors.append(f"{name} worker: {type(exc).__name__}")
        if not self.closed and self.s.live is self:
            await self.s.live_stop(disconnected=True)

    @property
    def audio_paused(self) -> bool:
        return self._audio_paused

    def is_running_task(self) -> bool:
        return not self.closed and (self._awaiting_model or any(not t.done() for t in self.tasks) or self.s.acting)

    def _drain_audio_queue(self) -> None:
        while not self.audio_q.empty():
            try:
                item = self.audio_q.get_nowait()
            except asyncio.QueueEmpty:
                break
            if item is None:
                self.audio_q.put_nowait(None)
                break

    def pause_audio(self) -> bool:
        if self.closed or self._retiring or not self.is_running_task():
            return False
        self._audio_paused = True
        self._drain_audio_queue()
        return True

    def resume_audio(self, spec: str, *, record_replay: bool = False) -> bool:
        if self.closed or self._retiring or not self._audio_paused or record_replay:
            return False
        if spec != self.backend.name:
            return False
        self._audio_paused = False
        self._paused_notified = False
        return True

    def _maybe_retire_paused(self) -> None:
        if not self._audio_paused or self.closed or self._retiring or self.is_running_task():
            return
        self._retiring = True
        retire = getattr(self.s, "retire_paused_live", None)
        if callable(retire):
            asyncio.create_task(retire(self))

    async def close(self, *, keep_task: bool = False) -> None:
        if keep_task:
            self.detached_job = True
            if self._delegated_job is not None and self._delegated_job is self.s.job and not self._delegated_job.done():
                detach = getattr(self.s, "detach_voice_job", None)
                if callable(detach):
                    detach(self._delegated_job, self.s.current, self.backend.name)
        for watcher in list(self.delegates):
            watcher.cancel()  # cancels delegated job only when not detached
        self.closed = True
        job = self._delegated_job
        pending = self.cancel_tools()
        # Stop both media pumps before waiting on any delegated operation.
        # A provider disconnect may initiate shutdown from the event task itself.
        others = [t for t in self.loops if t is not asyncio.current_task()]
        for t in others:
            t.cancel()
        if not keep_task and job is not None and not job.done() and job is self.s.job and self.s.live in (None, self):
            await self.s.stop(notify=False)
        if getattr(self.backend, "wait_for_delegate", False) is True:
            await asyncio.gather(*pending, return_exceptions=True)
        await asyncio.gather(*others, return_exceptions=True)
        await self.backend.close()

    def cancel_tools(self) -> list[asyncio.Task]:
        """Cancel the running tool calls and return them, so a caller can wait
        until they have let go of the session. The calling task is left
        alone: `task stop` is itself a tool and has to finish Session.stop
        and send its reply."""
        caller = asyncio.current_task()
        cancelled = [t for t in list(self.tasks) if t is not caller and not t.done()]
        for t in cancelled:
            t.cancel()
        return cancelled

    def feed_audio(self, pcm: bytes) -> None:
        """Client mic PCM16 24 kHz. Never blocks the receive loop."""
        if self.closed or self._audio_paused:
            return
        try:
            self.audio_q.put_nowait(pcm)
        except asyncio.QueueFull:
            pass

    # ------------------------------------------------------------------- pumps
    async def _audio(self) -> None:
        while True:
            pcm = await self.audio_q.get()
            if pcm is None:
                return
            if self._audio_paused:
                continue
            self.metrics.audio_s += len(pcm) / 2 / 24000
            if voiced(pcm):
                self.last_voice_t = self.s.clock.now()
            await self.backend.send_audio(pcm, 24000)

    def frame_gap(self) -> float:
        """Seconds between frames right now (see __init__)."""
        now = self.s.clock.now()
        fast = 1.0 / max(0.05, self.backend.max_fps)
        if self.last_act_t is not None and now - self.last_act_t < self.burst_s:
            burst = getattr(self.backend, "burst_fps", self.backend.max_fps)
            return min(fast, 1.0 / max(0.05, burst))
        busy = (
            now - self.last_voice_t < 1.0
            or now - self.last_tool_t < self.busy_hold_s
            or bool(self.tasks or self.delegates)
        )
        return fast if busy else max(fast, self.idle_gap_s)

    def frame_held(self, f: Frame) -> bool:
        """True while the client holds frames, or for a frame from before the
        hold cleared (Session.frame_hold): such a frame is never sent, at any
        rate. Without a session hold check, nothing counts as held."""
        hold = getattr(self.s, "frame_hold", None)
        return hold is not None and hold(f) is not None

    async def _frames(self) -> None:
        """Change-gated frames at <= the backend's fps (paced by activity);
        crops of small changes for backends that bill each image separately."""
        first_audio = getattr(self.backend, "first_audio", None)
        if isinstance(first_audio, Event):
            await first_audio.wait()
        ring = self.s.ring
        last_seq, last_sent, prev = 0, -1e9, None
        while True:
            f = await ring.wait_for(lambda f, after=last_seq: f.seq > after, timeout=5)
            keepalive = f is None
            if keepalive and (prev is None or getattr(self.backend, "idle_s", 0.0) <= self.keepalive_s):
                continue
            # Wait out the gap, but wake early when the user starts talking.
            while (wait := self.frame_gap() - (time.monotonic() - last_sent)) > 0:
                await asyncio.sleep(min(wait, 0.1))
            f = ring.newest()
            if f is None:
                continue
            last_seq = f.seq
            if self.frame_held(f) or (keepalive and getattr(self.s, "frames_held", None) is not None):
                self.metrics.frames_skipped += 1
                continue
            try:
                update = await self._frame_update(f, prev, keepalive)
            except (OSError, ValueError, Image.DecompressionBombError):
                continue
            if update is None or self.frame_held(f):
                self.metrics.frames_skipped += 1
                continue
            send, note, screen = update
            if await self.backend.send_frame(send, note):
                self.metrics.frames_sent += 1
                if send is not f:
                    self.metrics.crops_sent += 1
                last_sent = time.monotonic()
                prev = screen  # the full source of an accepted crop, never a rejected or gated frame

    def _frame_view(self, f: Frame) -> tuple:
        region = f.meta.get("region")
        return (
            f.width,
            f.height,
            f.display,
            f.meta.get("display"),
            tuple(region) if isinstance(region, list) else region,
            f.meta.get("scale"),
            f.meta.get("hold_generation"),
            getattr(self.backend, "reconnects", 0),
        )

    async def _frame_update(
        self, f: Frame, prev: _SentScreen | None, keepalive: bool
    ) -> tuple[Frame, str, _SentScreen] | None:
        view = self._frame_view(f)
        if prev is not None and prev.view != view:
            prev = None
        if prev is not None and f.jpeg == prev.jpeg:
            return (f, "", prev) if keepalive else None

        # Keep the frame pump sequential. Metadata can arrive while Pillow works.
        baseline = prev.thumb if prev is not None and not keepalive else None
        thumb, changed, crop = await to_thread(
            self._prepare_frame, replace(f, meta=f.meta.copy()), baseline, self.backend.prefers_crops
        )
        current = self._frame_view(f)
        screen = _SentScreen(f.jpeg, current, thumb)
        if current != view:
            # A crop cannot carry over to another display, mapping or connection.
            return f, "", screen
        if not changed:
            return None
        send, note = crop or (f, "")
        return send, note, screen

    def _prepare_frame(
        self, f: Frame, baseline: Image.Image | None, crops: bool
    ) -> tuple[Image.Image, bool, tuple[Frame, str] | None]:
        # Always build the comparison thumbnail from the same reduced decode,
        # even if the backend just toggled crop support: mixing draft and full
        # thumbnails would shift the diff box onto an unchanged region.
        with Image.open(BytesIO(f.jpeg)) as im:
            original = im.size
            size = _thumb_size(original)
            valid = draft(im, size)
            img = im if im.mode == "RGB" else im.convert("RGB")
            thumb = _thumbnail(img, size, valid)
        if baseline is not None:
            frac, box = _diff_thumbs(baseline, thumb, original)
            if box is None:
                return thumb, False, None
            if crops and frac < self.crop_below:
                # A crop needs the full preview pixels, not the reduced thumbnail decode.
                with Image.open(BytesIO(f.jpeg)) as full:
                    img = full if full.mode == "RGB" else full.convert("RGB")
                    return thumb, True, self._crop(f, img, box)
        return thumb, True, None

    def _crop(self, f: Frame, img: Image.Image, box) -> tuple[Frame, str]:
        x0, y0, x1, y1 = box
        pad = 24
        x0, y0 = max(0, x0 - pad), max(0, y0 - pad)
        x1, y1 = min(img.width, x1 + pad), min(img.height, y1 + pad)
        buf = BytesIO()
        img.crop((x0, y0, x1, y1)).save(buf, "JPEG", quality=75)
        note = f"Screen update: only the region x={x0} y={y0} w={x1 - x0} h={y1 - y0} of the {img.width}x{img.height} screen changed; this image is that region."
        return Frame(
            buf.getvalue(), x1 - x0, y1 - y0, f.t, seq=f.seq, meta=dict(f.meta, crop=[x0, y0, x1 - x0, y1 - y0])
        ), note

    async def _events(self) -> None:
        stream = self.backend.events()
        try:
            async for ev in stream:
                try:
                    await self._on_event(ev)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self.metrics.errors.append(f"{type(exc).__name__}: {exc}"[:200])
                if ev.kind == "closed":
                    if self.s.live is self:
                        await self.s.live_stop(disconnected=True)
                    return
        finally:
            close = getattr(stream, "aclose", None)
            if close is not None:
                await close()

    async def _on_event(self, ev: LiveEvent) -> None:
        s = self.s
        if ev.kind == "response_started":
            self._awaiting_model = True
        elif ev.kind == "tool_call":
            if ev.call_id and (ev.call_id in self._tool_tasks or ev.call_id in self._answered):
                # The same call again (a reconnect that resends it): never a
                # second click. A running call answers when it finishes.
                self.repeated_calls += 1
                self.trace.append({"t": round(s.clock.now(), 3), "repeated_call": ev.name})
                if ev.call_id in self._answered:
                    await self._reply(ev, self._answered[ev.call_id])
                return
            if self.heard_stop:
                self.trace.append({"t": round(s.clock.now(), 3), "refused_after_stop": ev.name})
                await self._reply(ev, {"ok": False, "error": HEARD_STOP})
                return
            self._awaiting_model = True
            t = asyncio.create_task(self._tool(ev))
            self.tasks.add(t)
            if ev.call_id:
                self._tool_tasks[ev.call_id] = t

            def _done(task: asyncio.Task, cid: str = ev.call_id) -> None:
                self.tasks.discard(task)
                if cid:
                    self._cancelled_calls.discard(cid)
                    self._barged.discard(cid)
                    # Cancelled before it answered: still never run again.
                    self._answered.setdefault(cid, {"ok": False, "error": "cancelled"})
                    if self._tool_tasks.get(cid) is task:
                        self._tool_tasks.pop(cid, None)
                self._maybe_retire_paused()

            t.add_done_callback(_done)
        elif ev.kind == "tool_cancel":
            for cid in ev.args.get("ids") or ():
                cid_str = str(cid)
                task = self._tool_tasks.get(cid_str)
                if task is not None and not task.done():
                    self._cancelled_calls.add(cid_str)
                    task.cancel()
        elif ev.kind == "transcript_in":
            self.user_text = (ev.text if ev.final or ev.replace else self.user_text + ev.text)[-TRANSCRIPT_CHARS:]
            self.trace.append({"t": round(s.clock.now(), 3), "user": self.user_text[-200:]})
            await s.emit("live.transcript", role="user", text=self.user_text, final=ev.final)
            if ev.final and self.duplex and is_stop(ev.text):
                await self._spoken_stop()
        elif ev.kind == "transcript_out":
            if self.heard_stop:
                return
            self.agent_text = (ev.text if ev.replace else self.agent_text + ev.text)[-TRANSCRIPT_CHARS:]
            await s.emit("live.transcript", role="agent", text=self.agent_text, final=False)
        elif ev.kind == "audio_out":
            if self.speak and not self.heard_stop:
                now = s.clock.now()
                self.playing_until = max(now, self.playing_until) + len(ev.audio) / 2 / OUT_RATE
                await s.emit_media(3, ev.audio)
        elif ev.kind == "activity":
            self.metrics.speech_events.append((s.clock.now(), ev.active))
            self.trace.append({"t": round(s.clock.now(), 3), "vad": "start" if ev.active else "end"})
            if ev.active:
                self.user_text = ""
                self._last_action = None
                if self.duplex:
                    self.heard_stop = False
                    await self._barge_in()
            await s.emit("live.activity", who="user", active=ev.active)
        elif ev.kind == "interrupted":
            cancel = getattr(self.backend, "cancel_on_interrupt", False) is True
            if cancel:
                self.refs.clear()
                job = self._delegated_job
                pending = self.cancel_tools()
            # Flush the speaker before waiting for a tool or planner to unwind.
            self.agent_text = ""
            self.playing_until = NOT_PLAYING
            self.metrics.interrupts += 1
            try:
                await s.emit("live.activity", who="agent", active=False, interrupted=True)
            finally:
                if cancel:
                    if job is not None and job is s.job and not job.done():
                        await s.stop(notify=False)
                    await asyncio.gather(*pending, return_exceptions=True)
        elif ev.kind == "turn_complete":
            if self.agent_text.strip():
                self.trace.append({"t": round(s.clock.now(), 3), "agent": self.agent_text[-200:]})
                await s.emit("live.transcript", role="agent", text=self.agent_text, final=True)
            self.agent_text = ""
            if not any(not t.done() for t in self.tasks) and not self.s.acting:
                self._awaiting_model = False
            self._maybe_retire_paused()
        elif ev.kind == "usage" and ev.usage:
            self.metrics.usage.add(ev.usage)
        elif ev.kind == "error":
            self.metrics.errors.append(ev.text[:200])
            if not any(not t.done() for t in self.tasks) and not self.s.acting:
                self._awaiting_model = False
            self._maybe_retire_paused()

    async def _barge_in(self) -> None:
        """The user started talking on a full-duplex backend, which sends no
        `interrupted` and cancels nothing itself: tool calls still running
        stop before their next line and answer that the user talked over
        them, and while the agent's voice is still playing the client is
        told to drop it (`interrupted`), as the server does on other models."""
        s = self.s
        for cid, task in list(self._tool_tasks.items()):
            if not task.done():
                self._barged.add(cid)
                task.cancel()
        if s.clock.now() < self.playing_until + PLAYBACK_SLACK_S:
            self.playing_until = NOT_PLAYING
            self.agent_text = ""
            self.metrics.interrupts += 1
            self.trace.append({"t": round(s.clock.now(), 3), "barge_in": True})
            await s.emit("live.activity", who="agent", active=False, interrupted=True)

    async def _spoken_stop(self) -> None:
        """The user's whole utterance was a stop word ("stop", "arrête"...):
        stop like Esc twice (tools, a delegated job), drop the agent's queued
        voice, and refuse its tool calls until the user speaks again."""
        s = self.s
        self.heard_stop = True
        self.playing_until = NOT_PLAYING
        self.agent_text = ""
        self.trace.append({"t": round(s.clock.now(), 3), "spoken_stop": True})
        await s.emit("live.activity", who="agent", active=False, interrupted=True)
        await s.stop()

    # ------------------------------------------------------------------- tools
    def _tool_handler(self, name: str):
        return {
            "act": self.tool_act,
            "find": self.tool_find,
            "check": self.tool_check,
            "say": self.tool_say,
            "task": self.tool_task,
            "draw": self.tool_draw,
            "ui": self.tool_ui,
        }.get(name)

    async def _tool(self, ev: LiveEvent) -> None:
        t0 = self.s.clock.now()
        self.last_tool_t = t0
        handler = self._tool_handler(ev.name)
        try:
            result = await handler(**ev.args) if handler else {"ok": False, "error": f"unknown tool {ev.name}"}
        except asyncio.CancelledError:
            if ev.call_id in self._cancelled_calls:
                self._cancelled_calls.discard(ev.call_id)
                raise
            barged = ev.call_id in self._barged
            self._barged.discard(ev.call_id)
            result = {"ok": False, "error": BARGED_IN if barged else "stopped by the user"}
            if not self.closed:
                await self._reply(ev, result)
            raise
        except TypeError as exc:
            result = {"ok": False, "error": f"bad arguments: {exc}"[:200]}
        except Exception as exc:
            result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:200]}
        done = self.s.clock.now()
        self.last_tool_t = done
        self.metrics.tool_calls_total += 1
        self.metrics.tool_calls.append(
            {"t": t0, "done_t": done, "name": ev.name, "args": ev.args, "ok": bool(result.get("ok", True))}
        )
        self.trace.append(
            {"t": round(t0, 3), "ms": round((done - t0) * 1000), "tool": ev.name, "args": ev.args, "result": result}
        )
        reply = asyncio.ensure_future(self._reply(ev, result))
        try:
            await asyncio.shield(reply)
        except asyncio.CancelledError:
            # A stop or barge-in landed while the answer was being sent (the
            # backend waits on its send lock or a reconnect). The call ran,
            # so the send goes on to the end, once: a backend that answers
            # in two sends must not repeat the first. Not when the provider
            # cancelled the call itself or Live is closing, also if that
            # comes while the send is still going on.
            while not reply.done():
                if ev.call_id in self._cancelled_calls or self.closed:
                    reply.cancel()
                    break
                try:
                    await asyncio.shield(reply)
                except asyncio.CancelledError:
                    pass  # look again: a withdrawal or a close stops the send
            raise

    async def _reply(self, ev: LiveEvent, result: dict) -> None:
        if ev.call_id:
            self._answered[ev.call_id] = result
            while len(self._answered) > 64:
                self._answered.pop(next(iter(self._answered)))
        if not self.closed:
            self._awaiting_model = True
        try:
            await self.backend.send_tool_result(ev.call_id, ev.name, result)
        except Exception as exc:
            self.metrics.errors.append(f"tool reply: {exc}"[:200])
            self._awaiting_model = False
            self._maybe_retire_paused()

    def _ref(self, target: str, found: Found) -> str:
        # Evicted refs must fail as unknown, never point at a newer target.
        self._ref_seq += 1
        key = f"t{self._ref_seq}"
        self.refs[key] = target, found
        if len(self.refs) > REFS_KEPT:
            self.refs.popitem(last=False)
        return key

    def _touch_refs(self, line: str) -> None:
        # Resolving one end of a drag or arrow can add a ref. Don't evict
        # the other end before we have resolved and checked both points.
        for m in REF.finditer(line):
            key = m.group(3)
            if key in self.refs:
                self.refs.move_to_end(key)

    def _nearby_ref(self, x: int, y: int) -> tuple[str, Found] | None:
        # Two small controls can both be within the raw-coordinate tolerance.
        # Check the closest one, independent of which was found most recently.
        nearest = None
        best = RAW_TOLERANCE_PX + 1
        for ref in self.refs.values():
            target, f = ref
            distance = max(abs(f.x - x), abs(f.y - y))
            if distance < best:
                nearest, best = ref, distance
            elif distance == best and nearest:
                desc, other = nearest
                if (target, f.x, f.y) != (desc, other.x, other.y):
                    nearest = None  # equally close, use an explicit ref
        return nearest

    @staticmethod
    def _clarify(tie: Ambiguous, **extra) -> dict:
        return dict(ok=False, clarify=True, target=tie.target, error="Ask the user which control they mean.", **extra)

    async def _target(self, m: re.Match) -> Found | Ambiguous | None:
        desc = m.group(1) or m.group(2)
        if not desc:
            saved = self.refs.get(m.group(3))
            return await self.resolver.recheck(*saved) if saved else None
        result = await self.resolver.lookup(desc)
        if isinstance(result, Found):
            self._ref(desc, result)
        return result

    async def tool_find(self, target: str = "") -> dict:
        f = await self.resolver.lookup(target, wait_s=0.6)
        if isinstance(f, Ambiguous):
            return self._clarify(f, found=False)
        if f is None:
            return {"ok": True, "found": False, "target": target}
        await self.s.emit(
            "ink.draw",
            shape="circle",
            params={"x": f.x - 14, "y": f.y - 14, "w": 28, "h": 28},
            color="#4285ff",
            ttl_ms=900,
        )
        return {"ok": True, "found": True, "ref": self._ref(target, f), "label": f.label, "via": f.via}

    async def _resolve_line(self, line: str) -> tuple[str | None, str | Ambiguous | None]:
        """Replace @"target" / @tN with coordinates. Returns (line, error)."""
        m_verb = _VERB.match(line)
        verb = VERB_ALIASES.get(m_verb.group(1).lower(), m_verb.group(1).lower()) if m_verb else ""
        resolved = line
        checked: dict[tuple[int, int], tuple[str, Found]] = {}
        if verb in REF_VERBS and REF.search(resolved):
            self._touch_refs(line)
            parts: list[str] = []
            pos = 0
            target_at = len(line) - len(line[m_verb.end() :].lstrip())
            for m in REF.finditer(resolved):
                if verb == "point" and m.start() != target_at:
                    continue
                parts.append(resolved[pos : m.start()])
                f = await self._target(m)
                if isinstance(f, Ambiguous):
                    return None, f
                if f is None:
                    if m.group(3):
                        if m.group(3) in self.refs:
                            return None, f"stale ref {m.group(3)}, use find again"
                        return None, f"unknown ref {m.group(3)}"
                    return None, f"could not find {m.group(1) or m.group(2)!r} on screen"
                target = m.group(1) or m.group(2) or self.refs[m.group(3)][0]
                checked[f.x, f.y] = target, f
                parts.append(f"{f.x} {f.y}")
                pos = m.end()
            parts.append(resolved[pos:])
            resolved = "".join(parts)
        frame = self.s.ring.newest()
        p = parse_line(resolved, width=frame.width if frame else None, height=frame.height if frame else None)
        if isinstance(p, Rejected):
            return None, f"bad line {line!r}: {p.reason}"
        if p is None:
            return None, f"not a command: {line!r}"
        if p.verb in POINTER:
            pts = (
                [(p.args["x1"], p.args["y1"]), (p.args["x2"], p.args["y2"])]
                if p.verb == "drag"
                else [(p.args["x"], p.args["y"])]
            )
            # The destination lookup can outlive the origin. Recheck both
            # drag endpoints on one fresh reply, without polling single clicks again.
            snapshot = None
            if p.verb == "drag" and self.resolver.ax_query is not None:
                snapshot = await self.resolver.ax_query() or []
            for x, y in pts:
                if (x, y) in checked and snapshot is None:
                    continue
                near = checked.get((x, y)) or self._nearby_ref(x, y)
                current = await self.resolver.recheck(*near, point=(x, y), candidates=snapshot) if near else None
                if isinstance(current, Ambiguous):
                    return None, current
                if current is None:
                    return None, f'{line!r}: use @"description" or a find ref, not raw coordinates'
        return resolved, None

    async def tool_act(self, lines: list[str] | str = ()) -> dict:
        if isinstance(lines, str):
            lines = [l for l in lines.splitlines() if l.strip()]
        if not lines:
            return {"ok": False, "error": "no lines"}
        # Iterating a JSON object would treat its keys as commands.
        if not isinstance(lines, (list, tuple)):
            return {"ok": False, "done": [], "error": "act expects a list of strings or multiline text. No lines ran."}
        # Refuse an oversized batch before taking the turn or sending a line.
        # Running only its first lines and reporting success would make the
        # model retry the whole batch and repeat the part that already ran.
        if len(lines) > ACT_LINE_LIMIT:
            return {"ok": False, "done": [], "error": f"act accepts at most {ACT_LINE_LIMIT} lines. No lines ran."}
        batch = tuple(lines)  # the checked batch, unchanged across awaits
        if not all(isinstance(line, str) for line in batch):
            return {"ok": False, "done": [], "error": "Each act line must be a string. No lines ran."}
        done: list[str] = []
        denials = self.denials
        async with self.act_lock:
            if self.denials != denials:
                return {"ok": False, "done": done, "error": QUEUED_AFTER_DENY}
            # One turn for the whole batch: a typed request, an instant
            # command or a delegated task cannot start between two lines
            # (while the next target is looked up) and act in the middle.
            dispatched = False
            with self.s.live_turn() as held:
                if not held:
                    return {
                        "ok": False,
                        "done": done,
                        "error": "busy: another action is running (task stop to cancel it)",
                    }
                try:
                    for line in batch:
                        resolved, err = await self._resolve_line(line.strip())
                        if isinstance(err, Ambiguous):
                            return self._clarify(err, done=done)
                        if err:
                            return {"ok": False, "done": done, "error": err}
                        guarded = getattr(getattr(self, "backend", None), "guard_retries", False) is True
                        if guarded and resolved == self._last_action:
                            return {
                                "ok": False,
                                "done": done,
                                "not_repeated": True,
                                "error": "Already acknowledged. Check the visible result before trying again.",
                            }
                        dispatched = True
                        out = await self.s.live_act([resolved])
                        status = out[-1] if out else "no result"
                        if guarded and "(ok" in status and not resolved.startswith(("wait ", "move ")):
                            protected = resolved.startswith(("click ", "type ")) or resolved in (
                                "press enter",
                                "press return",
                            )
                            self._last_action = resolved if protected else None
                        done.append(status)
                        failed = act_failed(status)
                        if failed and act_denied(status):
                            # Nothing was posted. A later check still belongs to
                            # the previous action, if any.
                            self.denials += 1
                        else:
                            self.last_act_t = self.s.clock.now()
                        if failed:
                            return {"ok": False, "done": done, "error": status}
                finally:
                    if dispatched and not self.s.stopping and not self.s._closed:
                        await self.s.label("Listening")
        return {"ok": True, "done": done}

    async def tool_draw(self, lines: list[str] | str = ()) -> dict:
        """Draw lines only (draw.py), through the same path as act: the brain's
        draw limits, the client's checks. @"target" becomes its centre."""
        if isinstance(lines, str):
            lines = [l for l in lines.splitlines() if l.strip()]
        if not lines:
            return {"ok": False, "error": "no lines"}
        frame = self.s.ring.newest()
        ready: list[str] = []
        for line in lines[:12]:
            line = line.strip()
            self._touch_refs(line)
            while m := REF.search(line):
                f = await self._target(m)
                if isinstance(f, Ambiguous):
                    return self._clarify(f)
                if f is None:
                    return {"ok": False, "error": f"could not find {m.group(0)!r} on screen"}
                line = line[: m.start()] + f"{f.x} {f.y}" + line[m.end() :]
            p = parse_line(line, width=frame.width if frame else None, height=frame.height if frame else None)
            if not isinstance(p, Command) or p.verb not in draw.ALL_DRAW_VERBS:
                reason = p.reason if isinstance(p, Rejected) else "not a draw line"
                return {"ok": False, "error": f"{line!r}: {reason}"}
            ready.append(p.raw)
        denials = self.denials
        async with self.act_lock:
            if self.denials != denials:
                return {"ok": False, "done": [], "error": QUEUED_AFTER_DENY}
            out = await self.s.live_act(ready)
            if any(act_denied(o) for o in out):
                self.denials += 1
        failed = any(o.startswith("busy") or "denied" in o or "error" in o or "not drawn" in o for o in out)
        return {"ok": not failed, "done": out}

    async def tool_check(self, question: str = "") -> dict:
        if self.last_act_t is not None:
            # look at a frame taken after the last action
            await self.s.ring.wait_for(lambda f: f.t > self.last_act_t + 0.15, timeout=1.2)
        frame = self.s.ring.newest()
        if frame is None:
            return {"ok": False, "error": "no screen frame"}
        q = Question(name="check", kind="predicate", instructions=question or "Is the task done?")
        async with asyncio.timeout(8):
            answers = await self.decider.decide([q], images=[frame])
        self.metrics.decisions += 1
        p = answers[0].probability if answers else None
        if p is None:
            return {"ok": False, "error": "no answer"}
        return {"ok": True, "answer": "yes" if p >= 0.5 else "no", "probability": round(p, 2)}

    async def tool_say(self, text: str = "") -> dict:
        await self.s.emit("say", text=text[:300])
        return {"ok": True}

    async def tool_ui(self, **kwargs) -> dict:
        return await self.s.dispatch_ui_tool(kwargs)

    async def tool_task(self, op: str = "status", text: str = "") -> dict:
        s = self.s
        if op == "delegate":
            if not text.strip():
                return {"ok": False, "error": "delegate needs text"}
            try:
                # The live model wrote this text: never a user task for memory.
                t = await s.start(text, user=False)
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            if getattr(self.backend, "wait_for_delegate", False) is True:
                if s.job is not None:
                    self._delegated_job = s.job
                    try:
                        await asyncio.shield(s.job)
                    finally:
                        self._delegated_job = None
                state = s.describe_mcp(s.tasks.get(t["task_id"]))
                return {
                    "ok": state["outcome"] == "completed",
                    "task_id": t["task_id"],
                    "state": state["state"],
                    "outcome": state["outcome"],
                    "note": (state.get("notes") or [""])[-1][:500] if state["outcome"] else "",
                }
            watcher = asyncio.create_task(self._watch_delegate(t["task_id"]))
            self.delegates.add(watcher)
            watcher.add_done_callback(self.delegates.discard)
            return {
                "ok": True,
                "task_id": t["task_id"],
                "state": t["state"],
                "note": "The planner is working. Task status lists recent outcomes.",
            }
        if op == "add":
            t = s.tasks.add(text)
            await s.publish_tasks()
            return {"ok": True, "task_id": t.id}
        if op == "stop":
            await s.stop()
            return {"ok": True}
        return {"ok": True, "tasks": [s.describe_mcp(t) for t in s.tasks.recent(8)]}

    async def _watch_delegate(self, task_id: int) -> None:
        job = self.s.job
        if job is not None:
            try:
                await asyncio.gather(asyncio.shield(job), return_exceptions=True)
            except asyncio.CancelledError:
                if not self.detached_job and job is self.s.job and not job.done():
                    job.cancel()
                raise
        d = self.s.describe_mcp(self.s.tasks.get(task_id))
        if self.s.stopping and self.s.current == task_id:
            # Stop closes the task just after its planner job returns.
            d["state"] = d["outcome"] = "stopped"
        elif d["outcome"] is None:  # The task was activated again before this watcher woke up.
            return
        note = (d.get("notes") or [""])[-1]
        ending = "needs user input" if d["outcome"] == "needs_input" else f"ended ({d['state']})"
        await self.backend.send_text(f"[StarDive note] Delegated task #{task_id} {ending}: {note}"[:500])

    # ----------------------------------------------------------------- report
    def summary(self) -> dict[str, Any]:
        m = self.metrics
        mins = max(1e-6, (self.s.clock.now() - m.started_t) / 60)
        return {
            "provider": self.backend.name,
            "frames_sent": m.frames_sent,
            "frames_per_min": round(m.frames_sent / mins, 1),
            "crops_sent": m.crops_sent,
            "audio_s": round(m.audio_s, 1),
            "tool_calls": m.tool_calls_total,
            "usage": json.loads(json.dumps(m.usage.__dict__)),
            "cost_usd": round(m.usage.cost(self.backend.model) + mins * PER_MINUTE.get(self.backend.model, 0.0), 5),
            "resolver": dict(self.resolver.stats),
            "decisions": m.decisions,
            "interrupts": m.interrupts,
            "errors": list(m.errors),
        }
