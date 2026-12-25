"""The planner loop.

Per turn: take the newest frame, build context, stream the model, parse each
complete line and push it onto a dispatch queue while the model keeps
writing. A single dispatcher task runs safety -> executor in order. After the
stream ends, wait for the screen to react, then start the next turn with the
newest frame, held modifiers and confirmed commands.
"""

from __future__ import annotations

import asyncio
import re
import sys
import time
from contextlib import nullcontext, suppress
from dataclasses import dataclass, field, replace
from typing import Awaitable, Callable, TextIO, Protocol

from ..console import pad, truncate
from ..act.events import HeldState, OSEvent
from ..act.executor import ExecResult, type_refusal
from ..act.focus import FrontApp, bring_to_front
from ..act.mapping import Mapping
from ..capture.ring import shows_after
from ..clock import ActionTiming, SessionClock
from .. import draw
from ..commands import (
    GUIDE_VERBS,
    MAX_LABEL_CHARS,
    MAX_STROKE_POINTS,
    MAX_STROKES_PER_TURN,
    MUTATING,
    NORM1000,
    PIXELS,
    SHOW_VERBS,
    Command,
    LineParser,
    Rejected,
    coordinate_space,
    element_name,
    element_describe,
    parse_line,
    quote,
)
from ..decide import base as dq
from ..decide.base import Decider
from ..open_links import SCHEME
from ..providers.base import Message, Provider, ProviderError, blip_delay, next_step, unreadable_reply
from ..redact import error_text
from ..safety.gate import (
    AX_FOCUS_FAILED,
    CHORD_MODIFIERS,
    FOCUS_KEYS,
    MODIFIER_KEYS,
    SafetyGate,
    Verdict,
    leaves_field_at,
)
from ..safety.acting import acting
from ..safety.killswitch import KillSwitch
from ..tasks import TaskStore
from ..telemetry import Telemetry
from ..types import Frame
from ..platforms import resolve_platform
from .completion import FolderGoal, explorer_target, folder_demo, folder_shortcut, navigation_target, unresolved_folder
from .prompt import NAVIGATION_CHECK, build_context, folder_hint, system_prompt
from .stream_guard import StreamGuard

DEICTIC = re.compile(r"\b(this|that|these|those|here|there|it)\b", re.I)
# Scope Portuguese to the selected speech language. Otherwise names such as
# Ali and Dali can trigger a target question for unrelated requests.
DEICTIC_PT = re.compile(r"\b(?:[nd]?(?:isso|isto|aquilo)|[nd]?(?:ess|est|aquel)[ea]s?|d?(?:aqui|ali))\b", re.I)
# How long a run or batch that ends on an error, a cancel or a closed
# connection waits for the move back and release that let go of the mouse.
LET_GO_TIMEOUT_S = 3.0
# The CLI input monitor's interrupt for a key the user pressed. While a
# terminal confirmation is open it is the user's answer, not a takeover.
# The Return (or keypad Enter) that closed the prompt can reach the monitor's
# callback a little late: for ANSWER_GRACE_S after the prompt closes only
# those keys are still the answer; any other key is a takeover.
ANSWER_KEY = "user key_down"
ANSWER_GRACE_S = 0.1
RETURN_KEYCODES = frozenset({0x0D}) if sys.platform == "win32" else frozenset({36, 76})
# The sink saw a stop after its last await before posting the line: the
# line was never sent (server/dispatch.py WireSink.execute).
STOPPED_BEFORE_SEND = "stopped_before_send"
# A keyboard line after a terminal confirmation whose target app could not be
# brought back to the front (issue #236): refused, nothing typed.
TARGET_NOT_IN_FRONT = "target app is not in front; nothing was typed"
# After an approved click while a refocus is due: how long to wait for the
# app it brings forward to read back as frontmost (_retarget).
RETARGET_WAIT_S = 0.5
# Apps a pending click is never typed into, without asking (lower case):
# password, authorization and Touch ID sheets, Gatekeeper and other system
# dialogs, notification alerts. CoreServicesUIAgent's real id is
# com.apple.coreservices.uiagent; both spellings are listed.
ADOPT_NEVER = frozenset(
    {
        "com.apple.securityagent",
        "com.apple.coreservicesuiagent",
        "com.apple.coreservices.uiagent",
        "com.apple.usernotificationcenter",
        "com.apple.localauthentication.uiagent",
    }
)
RETARGET_POLL_S = 0.05
# Turns in a row whose every desktop line was refused before a run stops as stuck
# (public #1226): a refused line never reaches the client, so the screen
# cannot change and more turns only repeat the refusal.
REFUSED_TURNS_LIMIT = 3
# A repeated click whose screen changed after it only where the screen was
# also seen changing on its own, before an action of the task (a clock, a
# spinner, an animated badge), away from where it landed and in an area
# smaller than replan_min_area of the frame, still counts as a repeat (public
# #95). Pixels around each click point, the per-channel level that counts as
# changed, the slack around an area seen changing on its own, and how many
# recent turns' before-action looks are kept:
REPEAT_NEAR_PX = 48
REPEAT_CHANGE_LEVEL = 8
REPEAT_AREA_SLACK_PX = 16
REPEAT_QUIET_TURNS = 4
# Progress-gated turn extension: require enough wall-clock headroom, reject
# state oscillation (A -> B -> A -> B), and never auto-extend after an
# unconfirmed send/submit/pay/delete action.
EXTEND_MIN_REMAINING_S = 15.0
OSCILLATION_DIFF_MAX = 1.5
OSCILLATION_HISTORY_LIMIT = 8
_SEND_SUBMIT = re.compile(
    r"发送|发出|提交|发布|群发|投递|\b(?:send|submit|post|publish|dispatch)\b",
    re.I,
)
# Desktop lines: a task, note or say line in the same turn may have run.
REFUSED_STUCK = "every desktop line was refused"
UNREAD_STUCK = "no line could be read"
MIXED_STUCK = f"{REFUSED_STUCK} or {UNREAD_STUCK}"
# Ends the reason of those stops when an earlier turn of the run did act.
RAN_BEFORE = "ran before that"
# Told after an app opened in Background mode (the client said `open: app`).
BACKGROUND_OPENED = (
    "{line} ran. In Background mode the app opens but stays behind the window in front, so the screenshot "
    "may still show another app in front: that is expected. Keys and typing now go to it. Do not open it "
    "again to bring it forward; carry on with the task, or write done if opening it was the task."
)

# Roles that keep keyboard focus once clicked or pressed (Return there
# submits the field's form or does nothing; it presses no button).
# "field" and "combobox": the roles the Rust clients (Windows, Linux) report.
TEXT_ROLES = {"AXTextField", "AXTextArea", "AXSearchField", "AXComboBox", "field", "combobox"}


def moves_focus(cmd: Command) -> bool:
    """A line after which keyboard focus may be somewhere else: the client's
    last focus report no longer counts until a newer one arrives."""
    v, a = cmd.verb, cmd.args
    if v in ("el_focus", "el_type", "el_press", "click", "double", "drag", "open", "type"):
        return True
    if v in ("hold", "release"):
        # Any key but a lone modifier: arrows, Escape, letters with a held
        # Cmd (a shortcut may open a window) all may move focus.
        return a.get("key") == "all" or a.get("key") not in MODIFIER_KEYS
    # Every press but plain modifiers: arrows move through a list or a
    # dialog's buttons, Escape closes a sheet, Cmd+N opens a window.
    return v == "press" and not set(a["keys"]) <= MODIFIER_KEYS


def keeps_app(
    cmd: Command, hit: dict | None, focus: dict | None, held: frozenset[str], clicks_keep_app: bool = False
) -> bool:
    """A planned line after which keys surely still go to the same app:
    typing text, a move or scroll onto a known element of this turn's table
    (`hit`: the element under its point), a click or `#N` line on a text
    input when clicks cannot move the keys (`clicks_keep_app`), or a plain
    key (no Cmd, Control or Option) while the planned focus (`focus`) is a
    text input. Anything else may send keys elsewhere: open, a click on a
    button or link or on no known element, a shortcut, a held key or button,
    and a move or scroll over no known element. In Background mode the Mac
    client sends keys to the app last pointed at (`Executor.targetPID`), so a
    scroll over Slack makes that Slack even while Notes stays in front. In
    Drive with Screen capture a click is system-wide: on a part of the text
    area another window covers, it lands on that window and brings it
    forward, and keys follow the app in front."""
    v, a = cmd.verb, cmd.args
    if held & CHORD_MODIFIERS:
        return False
    if v in ("move", "scroll"):
        return "x" not in a or isinstance(hit, dict)
    if v in ("wait", "say", "note", "point", "inspect", "type"):
        return True
    if v in ("click", "double", "el_focus", "el_type", "el_press"):
        el = a.get("element") if v.startswith("el_") else hit
        return clicks_keep_app and isinstance(el, dict) and el.get("role") in TEXT_ROLES
    if v == "press":
        return not set(a["keys"]) & CHORD_MODIFIERS and isinstance(focus, dict) and focus.get("role") in TEXT_ROLES
    return False


def sends_keys(cmd: Command) -> bool:
    """A line whose input goes to the app with keyboard focus: type, press
    (key combos included), `type #N`, `press #N` and holding a key. A release
    is left out: letting go must always work."""
    if cmd.verb in ("type", "press", "el_type", "el_press"):
        return True
    return cmd.verb == "hold" and cmd.args.get("key") != "mouse"


@dataclass
class BrainConfig:
    max_turns: int = 6
    # Optional hard ceiling above max_turns. When set higher than max_turns
    # (and not in guide or dry-run mode), turns that make verified local
    # progress may extend one turn at a time up to this hard cap.
    max_turns_hard: int | None = None
    # Early A -> B -> A oscillation breaker for long-horizon runs (when
    # max_turns exceeds the short default budget). 0 disables early halt.
    early_oscillation_limit: int = 3
    extend_min_remaining_s: float = EXTEND_MIN_REMAINING_S
    max_seconds: float = 120.0
    max_tokens: int = 600
    frames_per_turn: int = 1
    app_response_timeout_s: float = 1.5
    dry_run: bool = True
    verify_done: bool = True
    done_threshold: float = 0.5  # step_done below this: keep going, or report unverified
    # After a turn that acted but did not say done, ask step_done about the
    # whole task while the next planner turn starts; at or above this the task
    # ends verified and that turn's commands never run. None disables it.
    early_done_threshold: float | None = 0.8
    replan_check: bool | None = None  # default: on in live mode only
    replan_min_area: float = 0.02  # changes smaller than this share of the frame never trigger needs_replan
    show_events: bool = True
    # How the planner writes X Y: "auto" (the provider's convention), "pixels"
    # or "norm1000" (a 0-1000 grid, converted to the frame's pixels).
    coordinate_space: str = "auto"
    # The user's spoken language (ISO 639-1, "" = not set): a hint in the
    # planner prompt. Command words stay English whatever it is.
    language: str = ""
    # Guide mode: the teaching prompt, and every line outside GUIDE_VERBS is
    # refused here before the safety gate or the client sees it. A turn that
    # does not ask to inspect ends the run: the user acts next.
    guide: bool = False
    # The client's OS from session.create: macos, windows or linux. The
    # planner prompt names ctrl shortcuts instead of cmd off macOS.
    platform: str | None = None  # None: the brain's own OS (platforms.py)
    # The client draws every shape, the answer card and ink (capability
    # `draw`). Off: only point and the four v1 ink lines go out; other draw
    # lines are refused here with feedback.
    draw: bool = True
    # The model sees its own drawings in the screenshots (the client lets
    # the drawing layer into capture). The prompt says which marks are its own.
    draw_visible: bool = False
    # The StarDive app client runs the lines: it can `open "Name"` (prompt.py).
    app_client: bool = False
    # Background mode: input goes to one app's pid, so global shortcuts
    # (Spotlight, Start, the app switcher) never reach the system. They are
    # refused here with feedback, and the rest of that turn is skipped: its
    # typing would land in the target app instead.
    background: bool = False
    # The longest a run waits while the client holds screen frames (it
    # cannot hide a password field, or Accessibility is off) before it stops
    # and names the cause.
    frames_held_max_s: float = 30.0
    # Drive in Private mode (one shared app): keys go to that app's pid, so
    # system shortcuts and screenshot chords would do nothing or, posted to
    # the system, reach another app or copy the whole screen. Refused here
    # like Background's, with the rest of that turn.
    private_drive: bool = False
    private_capture: bool = False


# macOS chords loginwindow handles even when posted to one app's process
# (verified: control+cmd+q sent to a single pid locks the screen): lock,
# log out, Force Quit, sleep, restart and shut down. Never sent in Background
# or Private Drive; the client refuses them in every acting mode too.
SESSION_COMBOS_MACOS = [
    {"control", "cmd", "q"},
    {"cmd", "shift", "q"},
    {"cmd", "option", "shift", "q"},
    {"cmd", "option", "escape"},
    {"cmd", "option", "shift", "escape"},
]

# Also handled by the system on macOS: the Dock, VoiceOver and the keyboard
# focus keys (menu bar, Dock, status menus).
SYSTEM_COMBOS_MACOS = [
    {"cmd", "option", "d"},
    {"cmd", "f5"},
    {"cmd", "option", "f5"},
    {"control", "f2"},
    {"control", "f3"},
    {"control", "f8"},
]

# Shortcuts the system handles, not the app in front, per platform. Key names
# are the parsed ones: win and super are `cmd`, alt is `option`, ctrl is
# `control`. control+space is left out on purpose: in an editor it is the
# app's own completion shortcut.
GLOBAL_COMBOS = {
    "macos": [
        {"cmd", "space"},
        {"cmd", "option", "space"},
        {"cmd", "tab"},
        {"cmd", "shift", "tab"},
        *SESSION_COMBOS_MACOS,
        *SYSTEM_COMBOS_MACOS,
    ],
    "windows": [
        {"cmd"},
        {"cmd", "s"},
        {"cmd", "r"},
        {"cmd", "tab"},
        {"control", "escape"},
        {"option", "tab"},
        {"option", "shift", "tab"},
    ],
    "linux": [
        {"cmd"},
        {"cmd", "space"},
        {"cmd", "tab"},
        {"option", "tab"},
        {"option", "shift", "tab"},
        {"option", "f2"},
    ],
}


# macOS screenshot chords: cmd+shift+3/4/5 save or (with control) copy
# the whole screen or a part of it, outside the shared app.
SCREENSHOT_COMBOS = [{"cmd", "shift", k} | c for k in ("3", "4", "5") for c in (set(), {"control"})]


def chord_keys(keys: list[str]) -> set[str]:
    """The keys of a chord as compared: right-hand modifiers as left, fn and
    globe dropped (only control, cmd, option, shift and the main key count)."""
    out = {k.removeprefix("right") if k.startswith("right") and k != "right" else k for k in keys}
    return out - {"fn", "globe"}


def opens_by_double_click(cmd: Command) -> bool:
    """Both spellings produce the same two left clicks on the client."""
    return cmd.verb == "double" or (
        cmd.verb == "click" and cmd.args.get("button") == "left" and cmd.args.get("count") == 2
    )


def private_drive_shortcut(cmd: Command, platform: str | None = None) -> bool:
    """True for a `press` Private Drive refuses: a system-wide shortcut, or
    on macOS a screenshot chord."""
    if global_shortcut(cmd, platform):
        return True
    if cmd.verb != "press" or resolve_platform(platform) != "macos":
        return False
    keys = chord_keys(cmd.args["keys"])
    return keys in SCREENSHOT_COMBOS


def global_shortcut(cmd: Command, platform: str | None = None) -> bool:
    """True for a `press` of a system-wide shortcut on this platform, such as
    cmd+space on macOS or win or alt+tab on Windows."""
    if cmd.verb != "press":
        return False
    keys = chord_keys(cmd.args["keys"])
    return keys in GLOBAL_COMBOS[resolve_platform(platform)]


def same_app(opened: str, front: str) -> bool:
    """Is `front` (the frontmost app's name) what `open "opened"` asked for?
    Loose: "Chrome" matches "Google Chrome"; a folder opens in Finder."""
    a = opened.strip().lower().removesuffix(".app").strip()
    b = front.strip().lower().removesuffix(".app").strip()
    return bool(a and b) and (a in b or b in a or b == "finder")


@dataclass
class RunResult:
    status: str  # done | asked | unverified | max_turns | timeout | stopped | stuck | error
    summary: str = ""
    turns: int = 0
    commands: int = 0
    timings: list[ActionTiming] = field(default_factory=list)
    error: str | None = None
    verified_p: float | None = None  # step_done probability when the model said done
    # status "error": the provider's name ("openai:gpt-6-luna") when the model
    # call itself failed (bad key, rate limit, network, a reply that could not
    # be read); "" for any other failure.
    failed_model: str = ""
    # Adaptive turn budget telemetry and sanitized continuation context.
    base_max_turns: int = 0
    extensions: int = 0
    stop_detail: str = ""
    progress_actions: list[str] = field(default_factory=list)


class Printer:
    def __init__(self, clock: SessionClock, out: TextIO | None = None):
        self.clock = clock
        self.out = out or sys.stdout

    def __call__(self, msg: str) -> None:
        self.out.write(f"[{self.clock.now():7.3f}] {msg}\n")
        self.out.flush()

    def raw(self, msg: str) -> None:
        self.out.write(msg + "\n")
        self.out.flush()


def _mono_to_session(clock: SessionClock, mono: float | None) -> float | None:
    return None if mono is None else clock.from_mono(mono)


class FrameSource(Protocol):
    def latest(self, n: int = 1) -> list[Frame]: ...
    def newest(self) -> Frame | None: ...
    async def wait_first(self, timeout: float = 5) -> Frame | None: ...
    async def wait_change_after(self, t: float, timeout: float, client_t: float | None = None) -> Frame | None: ...
    async def wait_for(self, predicate, timeout: float, poll: float | None = None) -> Frame | None: ...


class CommandSink(Protocol):
    held: HeldState
    killswitch: KillSwitch

    async def execute(self, cmd: Command, frame: Frame | None) -> ExecResult: ...
    def release_all(self) -> list[OSEvent]: ...


class Brain:
    # A mutating line, or a line a `point` returns, that is denied, declined
    # or fails stops the run (public #296): the lines after it were planned
    # on it having run, and a failed `open` would leave queued typing aimed
    # at the previous app. The server's brain stops or recovers on each line
    # in its own _dispatch.
    stops_on_refused_line = True

    def __init__(
        self,
        *,
        provider: Provider,
        decider: Decider | None,
        ring: FrameSource,
        executor: CommandSink,
        gate: SafetyGate,
        clock: SessionClock,
        telemetry: Telemetry | None = None,
        tasks: TaskStore | None = None,
        killswitch: KillSwitch | None = None,
        config: BrainConfig | None = None,
        printer: Printer | Callable[[str], None] | None = None,
        cursor: Callable[[], tuple[float, float]] | None = None,
        ax_chain: Callable[[float, float], list] | None = None,
        user_idle: Callable[[], float] | None = None,
        pointer=None,
        elements=None,
        app_notes=None,
        instructions=None,
        front_app: FrontApp | None = None,
        frames_held: Callable[[], tuple[str, float] | None] | None = None,
        frame_ready: Callable[[Frame], bool] | None = None,
    ):
        self.completion_trace: Callable[[str], None] | None = None
        self._trace_start = 0.0
        self._trace_turn = 0
        self._demo_lines: list[str] = []
        self._directory_lines: list[str] = []
        self._planned_folder: FolderGoal | None = None
        self._folder_issue = ""
        self._folder_request = False
        self._named_folder = False
        self._navigation = False
        self._observing = False
        self._last_check_seq = -1
        self._folder_goal: FolderGoal | None = None
        self._folder_response_until: float | None = None
        self._verify_only = False
        self.provider = provider
        # (reason, brain time the hold was reported) while the client holds
        # screen frames, else None (server/session.py). No turn plans on, and
        # no done is judged from, a frame that arrived before the hold.
        self.frames_held = frames_held
        self._verify_held: str | None = None  # why the last done check was not judged
        self.frame_ready = frame_ready
        # Reads and activates the frontmost app (act/focus.py); the CLI sets
        # it in live mode. None: keyboard lines are never refocused.
        self.front_app = front_app
        # Issue #236. When a terminal confirmation opens, the app in front
        # (the target) is recorded; when it closes, the app the user answered
        # in. An approved click after it records the app it brought forward
        # (`_retarget`). Until a keyboard line has been refocused,
        # `_refocus_due` is set.
        self._refocus_due = False
        self._refocus_target: int | None = None
        self._answered_in: int | None = None
        # The target this line was refocused to; re-read right before the send.
        self._send_to: int | None = None
        # An approved click left the app the user answered in (the terminal)
        # in front for the whole retarget wait: the app it brings, if any,
        # is not known yet. The next keyboard line adopts an app that is
        # neither the old target nor the terminal, else it is refused.
        self._target_pending = False
        # The user's per-app notes (app_notes.AppNotes); None = none sent.
        self.app_notes = app_notes
        # The user's standing instructions for every task
        # (instructions.Instructions); None = none sent.
        self.instructions = instructions
        # Pointer lane for `point "..."` lines; None = not available here.
        self.pointer = pointer
        # Accessibility element tables from the client (elements.ElementStore);
        # None = no tables here, coordinates only.
        self.elements = elements
        self.table = None  # the table shown to the model this turn
        # Where the pointer and keyboard focus will be once the lines assessed
        # so far have run (safety gate targets, `_plan`), and where the
        # held mouse button went down.
        self._pointer_at: tuple[int, int] | None = None
        self._focus: dict | None = None  # planned keyboard focus, None = unknown
        self._client_stale = False  # a line planned this turn moves focus: the client's report is old
        self._planned_held: set[str] = set()  # keys held once the planned lines have run
        # Bundle id of the app in front when the turn began, until a planned
        # line may bring another forward (`_plan`); None = unknown.
        self._plan_app: str | None = None
        self._hold_points: dict[int, tuple[int, int] | None] = {}  # id(hold mouse line) -> where it presses
        self._held_at: tuple[int, int] | None = None  # where the held mouse button went down
        self._focus_moved_t = 0.0  # monotonic time the last focus-moving line ran
        self._releasing = False  # letting go of a held mouse button as a run ends: the stop checks let it through
        self._moving_back = False  # the let-go move back is out and has not finished
        self.decider = decider
        self.ring = ring
        self.space = coordinate_space(provider, (config or BrainConfig()).coordinate_space)
        self.executor = executor
        self.gate = gate
        self.clock = clock
        self.telemetry = telemetry
        self.tasks = tasks or TaskStore()
        self.note_task_id: int | None = None  # the CLI shares its database with other processes
        self.killswitch = killswitch or executor.killswitch
        self.cfg = config or BrainConfig()
        self.print = printer or Printer(clock)
        self.cursor = cursor
        self.ax_chain = ax_chain
        self.user_idle = user_idle
        self.confirmed: list[str] = []
        self.feedback: list[str] = []
        self.transcript: list[str] = []
        self.guide_selection: Callable[[], tuple[Frame, tuple[tuple[int, int], ...]] | None] | None = None
        self.hints: list[str] = []
        # Hints that go to the model but stay out of run logs (the user's memory).
        self.private_hints: list[str] = []
        self.timings: list[ActionTiming] = []
        self.extra_images: list[Frame] = []
        self._turn_zooms: dict[tuple, Frame] | None = None
        self.agent_trace_sink: Callable[[str], None] | None = None
        self._trace_task_id: str = ""
        self.display_context: Callable[[], Awaitable[list[Frame]]] | None = None
        self.interrupted = asyncio.Event()
        # A terminal confirmation is open, and when the last one opened and
        # closed (time.monotonic): see ANSWER_KEY and _answers_prompt.
        self._answering = False
        self._asked_t = float("inf")
        self._answered_t = float("-inf")
        # User takeovers that were not ignored: the CLI stops a type line
        # when this changes while it types (Executor.user_event_count).
        self.takeovers = 0
        self.task_from_partial = False
        self._done_summary: str | None = None
        self._deadline: float | None = None
        self._last_dispatch_t: float | None = None
        self._last_dispatch_client_t: float | None = None  # the client's own clock (ack `at`)
        self._last_posted_client_t: float | None = None  # same, for _last_mutating_cmd only
        self._last_mutating_cmd: Command | None = None
        self._last_mutation_was_link = False
        self._copied_this_turn = False
        self._changes_at_mutation: int | None = None  # the ring's change count before that command
        self._seq_at_mutation: int | None = None  # the ring's newest frame seq before that command
        self._watchers: list[asyncio.Task] = []  # app-response clocks, outlive their turn
        self._hold: asyncio.Event | None = None  # set = the next turn's commands may run
        self._held_reply = False  # a fully parsed reply with no actions or task changes
        self._turn_mutated = False
        self._model_failed = False  # the last turn ended because the model call failed
        self._turn_commands = 0  # command lines of the current turn handed to the dispatcher
        self._blip_sleep = asyncio.sleep  # the wait before planning a turn again after a model blip; tests replace it
        self.last_point = None  # PointResult of the last `point` line
        self._inspected = False  # guide: this turn asked to inspect, so another turn follows
        self._answer_refused = self._guide_reply = False
        self._showed = False  # guide: this turn had a line that was not refused
        self._refused_turn = False  # background: a global shortcut was refused, skip the rest of the turn
        # Mouse drawing this turn (commands.MAX_STROKES_PER_TURN, MAX_STROKE_POINTS):
        # strokes started, move points in the stroke held now, and whether a
        # line went past a limit (the rest of the turn is skipped).
        self._turn_strokes = 0
        self._stroke_points = 0
        self._stroke_capped = False
        self._opened: str | None = None  # name of the last `open "..."` that ran
        self.said: list[str] = []  # say lines, in order (guide answers, follow-up context)
        # Verbs this turn ran (refused and denied lines included): a turn of
        # only say (and note/task) lines is a question to the user.
        self._turn_verbs: set[str] = set()
        self.draw_budget = draw.DrawBudget()
        # Repeated-step guard: the action lines of this turn and of the last
        # turn that acted, and how many turns in a row repeated them.
        self._turn_actions: list[str] = []
        self._turn_arrows: list[str] = []  # successful plain arrow presses, with aliases normalized
        self._turn_points: list[tuple[float, float] | None] = []  # where each action landed, None: unknown
        # Frames kept during this turn, from the newest when it began, for the
        # repeat check; the last one looked at, and whether any were missed.
        self._turn_frames: list[Frame] = []
        self._turn_anchor: Frame | None = None
        self._turn_gap = False
        self._turn_acted = 0  # index in _turn_frames of the first frame after the turn's first action
        # (newest when a turn began, newest at its first action) of recent
        # turns: what changed there changed while nothing of ours was sent.
        self._quiet_looks: list[tuple[Frame, Frame]] = []
        self._prev_actions: list[str] = []
        self._repeat_streak = 0
        # Turns in a row that ran nothing because every line was refused, or
        # because no line could be read (every line rejected, or prose only),
        # and how many of them were the second kind.
        self._refused_streak = 0
        self._unread_streak = 0
        self._actions_run = 0  # action lines this run ran (not refused, denied, failed or skipped)
        self._no_line_turn = False  # the last turn had no valid line at all
        self.replans_skipped = 0  # stale-plan checks the element table answered without a frame upload
        # Areas (changed_rect) that changed on their own during this task, not
        # right after an action: a video, a ticker, an animated ad.
        self._changing_areas: list[list[int]] = []
        self._repeat_blocked: list[str] = []  # display lines for the stuck result
        self._turn_budget = self.cfg.max_turns
        self._turn_had_error = False
        self._turn_high_risk = False
        self._task_done_count = 0
        self._progress_actions: list[str] = []
        self._state_history: list[tuple[bytes | None, tuple | None, tuple | None]] = []
        self._oscillation_streak = 0
        self._last_early_checked_turn = 0
        self._app_state_wait_s = 0.0

    # ------------------------------------------------------------------ utils
    def _progress(self, **fields: str | int | float | None) -> None:
        # Only call with internal labels and numbers. No command arguments,
        # window text, provider output or screenshots in the desktop log.
        if self.completion_trace is not None:
            ms = round((self.clock.now() - self._trace_start) * 1000)
            details = " ".join(f"{k}={v}" for k, v in fields.items())
            self.completion_trace(f"turn={self._trace_turn} elapsed_ms={ms} {details}")

    def _log(self, type_: str, **fields) -> None:
        if self.telemetry:
            self.telemetry.event(type_, **fields)

    def _answers_prompt(self, keycode: int | None, at: float) -> bool:
        """Was a key pressed at `at` (time.monotonic, on the monitor's
        thread) part of the answer to a terminal confirmation? The loop may
        handle the key's callback long after it was pressed (it is busy
        posting a typed chunk), so the window is judged by when the key was
        pressed, never by when the loop got to it."""
        if at < self._asked_t:
            # Pressed before the last prompt opened, even when the loop
            # handles it only while that prompt is open: a takeover.
            return False
        if self._answering:
            return True
        # Any key pressed while the prompt was open, or a Return or keypad
        # Enter that came up to ANSWER_GRACE_S after it closed (also one that
        # reads the same time as the close on a 15.6 ms Windows clock). Any
        # other key at or after the close is a takeover.
        return at < self._answered_t or (keycode in RETURN_KEYCODES and at - self._answered_t < ANSWER_GRACE_S)

    def interrupt(self, reason: str = "user input", keycode: int | None = None, at: float | None = None) -> None:
        """Called from the input monitor (on the loop) when the user takes
        over. `at`: time.monotonic when the key was pressed (None: now)."""
        if reason == ANSWER_KEY and self._answers_prompt(keycode, time.monotonic() if at is None else at):
            # The user is typing the answer to a terminal confirmation (y,
            # Return), or its Return arrived late: not a takeover. The kill
            # switch (Esc twice) and a mouse takeover still stop the line.
            self._log("interrupt_ignored", reason=reason)
            return
        if reason.startswith("user"):
            self.takeovers += 1
            if self._target_pending:
                # Issue #236: after the user takes over, the app a pending
                # click may bring is never adopted, and the old target is not
                # typed into either: no target until the next prompt records
                # one, so a keyboard line before it is refused (log only).
                self._target_pending = False
                self._refocus_target = None
                self._log("refocus", line="", result="pending_cleared", reason=reason)
        self.interrupted.set()
        self._log("interrupt", reason=reason)

    def add_utterance(self, text: str) -> None:
        """Final transcript. If the task started from a partial, upgrade it."""
        self.transcript.append(text)
        if self.task_from_partial and getattr(self, "task", None):
            self.task_from_partial = False
            if text.strip() != self.task.strip():
                self.feedback.append(f"The user finished speaking; full request: {text!r}")
                self._planned_folder = None
                self._folder_request = self._named_folder = self._navigation = self._observing = False
                self.task = text

    def _cursor_px(self, frame: Frame) -> tuple[int, int] | None:
        if not self.cursor or frame.display is None:
            return None
        try:
            gx, gy = self.cursor()
        except Exception:
            return None
        return Mapping.for_frame(frame).to_shot(gx, gy)

    async def _decide(self, questions, *, text: str, images=()) -> list | None:
        if self.decider is None:
            return None
        t0 = time.perf_counter()
        try:
            # asyncio.timeout, not wait_for: on Python 3.11 wait_for drops a
            # cancel that lands as the answer arrives (tests/test_no_wait_for.py).
            async with asyncio.timeout(8.0):
                answers = await self.decider.decide(questions, text=text, images=list(images))
        except Exception as exc:
            self.print(f"decide {','.join(q.name for q in questions)} failed: {type(exc).__name__}: {str(exc)[:120]}")
            self._log("decision_error", questions=[q.name for q in questions], error=str(exc)[:300])
            return None
        ms = (time.perf_counter() - t0) * 1000
        self._log(
            "decision",
            backend=getattr(self.decider, "name", ""),
            ms=round(ms, 1),
            answers=[{k: v for k, v in a.__dict__.items() if v is not None} for a in answers],
        )
        return answers

    # --------------------------------------------------------------- grounding
    async def ground_target(self, utterance: str, frame: Frame) -> None:
        """Resolve 'this/that' to an AX element near the cursor via `target`."""
        if not self.ax_chain or not self.cursor or frame.display is None:
            return
        if not DEICTIC.search(utterance) and not (self.cfg.language == "pt" and DEICTIC_PT.search(utterance)):
            return
        try:
            gx, gy = self.cursor()
            chain = self.ax_chain(gx, gy)
        except Exception:
            return
        labels, seen = [], set()
        for el in chain:
            lbl = el.label()
            if lbl not in seen:
                seen.add(lbl)
                labels.append((lbl, el))
        if len(labels) < 2:
            if labels:
                self.hints.append(f"Element under the cursor: {labels[0][0]}")
            return
        answers = await self._decide(
            [dq.target([l for l, _ in labels])], text=f"User said: {utterance}", images=[frame]
        )
        if not answers or answers[0].choice is None:
            return
        el = dict(labels)[answers[0].choice]
        m = Mapping.for_frame(frame)
        center = m.to_shot(el.x + el.w / 2, el.y + el.h / 2) if el.w else None
        if center and self.space == NORM1000:
            center = (round(center[0] * 1000 / frame.width), round(center[1] * 1000 / frame.height))
        where = f" at {center[0]} {center[1]}" if center else ""
        self.hints.append(f"User most likely means: {answers[0].choice}{where}")
        self.print(f"target -> {answers[0].choice}{where}")

    # ---------------------------------------------------------------- dispatch
    def refuses(self, cmd: Command) -> bool:
        """Guide mode never acts: True for every line it does not allow.
        Background mode: True for global shortcuts and the rest of their turn,
        but never for the move back and release that let go of the mouse.
        After a refusal skips the rest of a turn, a release line still runs:
        letting go of what is held always does (as `_stroke_limit`), so a
        `hold shift` before the refused line is not left down."""
        if self._refused_turn and not self.cfg.guide and self._lets_go(cmd):
            return False
        if (
            self.cfg.background
            and not self._releasing
            and (self._refused_turn or global_shortcut(cmd, self.cfg.platform))
        ):
            return True
        if (
            self.cfg.private_drive
            and not self._releasing
            and (self._refused_turn or private_drive_shortcut(cmd, self.cfg.platform))
        ):
            return True
        if not self.cfg.guide and not self._releasing and (self._refused_turn or self._type_too_long(cmd)):
            return True  # a type line too long for this backend, and the rest of its turn
        # A done after a refused answer would mark an empty Guide turn as
        # shown. Let the planner see the refusal and try a supported reply.
        if self.cfg.guide and cmd.verb == "done" and self._answer_refused and not self._guide_reply:
            return True
        return self.cfg.guide and cmd.verb not in GUIDE_VERBS

    def _lets_go(self, cmd: Command) -> bool:
        """A release that lets go of something: any key, or the mouse while it is held."""
        if cmd.verb != "release":
            return False
        return cmd.args.get("key") != "mouse" or self._held_at is not None or self.gate.mouse_held()

    def _type_too_long(self, cmd: Command) -> str | None:
        """The refusal for a `type` line longer than the backend types in one
        line (Windows: `max_type_chars`, public #1260), else None. Refused here,
        not by the executor, so the run goes on and the model splits the text."""
        limit = getattr(getattr(self.executor, "backend", None), "max_type_chars", None)
        if cmd.verb != "type" or limit is None:
            return None
        return type_refusal(len(cmd.args.get("text", "")), limit)

    def _not_run(self, cmd: Command) -> None:
        """A line that did not run (refused, skipped, denied or failed) was
        planned at stream time as if it would: drop the focus it planned."""
        if moves_focus(cmd):
            self._focus = None

    def _refuse(self, cmd: Command, timing: ActionTiming, assessment: asyncio.Task | None) -> None:
        self._not_run(cmd)
        if assessment is not None:
            assessment.cancel()
        timing.dispatched_t = self.clock.now()
        timing.extra["verdict"] = "deny"
        if not self.cfg.guide:
            # Background: never a `done` from a turn whose plan could not run.
            if self._refused_turn:
                self.confirmed.append(f"{cmd.as_written} (skipped: an earlier line was refused)")
            else:
                self._refused_turn = True
                if (why := self._type_too_long(cmd)) is not None:
                    n = len(cmd.args.get("text", ""))
                    self.confirmed.append(f"type ({n} characters) (refused: too long for one type line)")
                    self.feedback.append(f"{why} The rest of that turn was skipped.")
                    self.print(f"  REFUSED type of {n} characters: too long for one type line")
                    self._log("type_too_long", chars=n)
                    self._finish_timing(timing)
                    return
                if self.cfg.private_drive:
                    self.confirmed.append(f"{cmd.as_written} (refused: private mode)")
                    if resolve_platform(self.cfg.platform) == "macos":
                        why = (
                            "in Private mode keys go only to the shared app, so system shortcuts (app search, "
                            "the app switcher) and screenshots do nothing"
                        )
                    else:
                        why = "in Private mode system shortcuts and screenshots are not sent"
                    self.feedback.append(
                        f"{cmd.as_written} refused: {why}. Work inside the shared app. "
                        "The rest of that turn was skipped."
                    )
                    self.print(f"  REFUSED {cmd.raw}: private mode")
                    self._log("private_refused", line=cmd.raw)
                    self._finish_timing(timing)
                    return
                self.confirmed.append(f"{cmd.as_written} (refused: background mode)")
                can_open = self.cfg.app_client and resolve_platform(self.cfg.platform) == "macos"
                how = (
                    'To launch or switch to an app write open "App Name".'
                    if can_open
                    else "Work inside the app you are given, or click inside one of its windows."
                )
                self.feedback.append(
                    f"{cmd.as_written} refused: in Background mode keys reach only the app in front, so system "
                    f"shortcuts (app search, the app switcher) do nothing. {how} The rest of that turn was skipped."
                )
                self.print(f"  REFUSED {cmd.raw}: background mode")
                self._log("background_refused", line=cmd.raw)
            self._finish_timing(timing)
            return
        if cmd.verb == "done":
            self.confirmed.append(f"{cmd.as_written} (skipped: the answer was not shown)")
            self._finish_timing(timing)
            return
        self.confirmed.append(f"{cmd.as_written} (refused: guide mode never acts)")
        self.feedback.append(
            f"{cmd.as_written} refused: Guide mode never acts. Show it with point, circle or arrow "
            "and let the user do it."
        )
        self.print(f"  REFUSED {cmd.raw}: guide mode")
        self._log("guide_refused", line=cmd.raw)
        self._finish_timing(timing)

    def refuses_draw(self, cmd: Command, timing: ActionTiming, assessment: asyncio.Task | None) -> bool:
        """Check a draw line once (capability and limits). True: refused here,
        with feedback for the model; the run goes on (a drawing is not an action)."""
        if cmd.verb not in draw.ALL_DRAW_VERBS:
            return False
        timing.extra["draw_checked"] = True
        why = self._draw_refusal(cmd)
        if why is None:
            return False
        if assessment is not None:
            assessment.cancel()
        timing.dispatched_t = self.clock.now()
        timing.extra["verdict"] = "deny"
        timing.extra["soft"] = True
        if cmd.verb in ("answer", "el_answer"):
            self._answer_refused = True
        self.confirmed.append(f"{cmd.as_written} (not drawn: {why})")
        self.feedback.append(f"{cmd.as_written} not drawn: {why}")
        self.print(f"  NOT DRAWN {cmd.raw}: {why}")
        self._log("draw_refused", line=cmd.raw, reason=why)
        self._finish_timing(timing)
        return True

    def skips_past_stroke_limit(self, cmd: Command, timing: ActionTiming, assessment: asyncio.Task | None) -> bool:
        """Count a line against this turn's mouse-drawing limits, once, in
        command order. True: it went past a limit, or an earlier line did, so
        it is skipped. A drawing is otherwise bounded only by the model's
        reply, and the prompt's limit is only text. Not a denial: the run goes
        on, and the model finishes the drawing on the next turn."""
        timing.extra["stroke_checked"] = True
        why = self._stroke_limit(cmd)
        if why is None:
            return False
        first = not self._stroke_capped
        self._stroke_capped = True
        self._not_run(cmd)
        if assessment is not None:
            assessment.cancel()
        if cmd.verb == "hold" and cmd.args.get("key") == "mouse":
            self._hold_points.pop(id(cmd), None)
            self._planned_held.discard("mouse")  # the button never goes down
        timing.dispatched_t = self.clock.now()
        timing.extra["verdict"] = "deny"
        timing.extra["soft"] = True
        timing.extra["stroke_limit"] = True
        self.confirmed.append(f"{cmd.as_written} (skipped: {why})")
        if first:
            self.feedback.append(
                f"{cmd.as_written} and the rest of that turn were skipped: {why}. One turn draws at most "
                f"{MAX_STROKES_PER_TURN} strokes and {MAX_STROKE_POINTS} move points in one stroke; "
                "look at the new screenshot and draw the rest now."
            )
            self.print(f"  SKIPPED {cmd.raw}: {why}")
            self._log("stroke_limit", line=cmd.raw, reason=why)
        self._finish_timing(timing)
        return True

    def _stroke_limit(self, cmd: Command) -> str | None:
        """Why a line may not run under this turn's drawing limits, or None.
        Counts strokes (`drag`, `hold mouse`) and moves while the button is
        held. Once a line went past, every later line of the turn is skipped,
        except a release: letting go of what is held always runs."""
        held = self._held_at is not None or self.gate.mouse_held()
        if self._stroke_capped:
            if cmd.verb == "release" and (cmd.args.get("key") != "mouse" or held):
                return None
            return "an earlier line went past the drawing limit"
        if cmd.verb == "drag" or (cmd.verb == "hold" and cmd.args.get("key") == "mouse"):
            if self._turn_strokes >= MAX_STROKES_PER_TURN:
                return f"more than {MAX_STROKES_PER_TURN} strokes in one turn"
            self._turn_strokes += 1
            if cmd.verb == "hold":
                self._stroke_points = 0
        elif cmd.verb == "move" and held:
            if self._stroke_points >= MAX_STROKE_POINTS:
                return f"more than {MAX_STROKE_POINTS} move points in one stroke"
            self._stroke_points += 1
        return None

    def _draw_refusal(self, cmd: Command) -> str | None:
        """Why a draw line may not go out (capability, limits), or None."""
        if not self.cfg.draw and not draw.is_legacy(cmd):
            return (
                "this client cannot draw that; use say, point, or plain circle, arrow and highlight "
                "lines without labels, ids or options"
            )
        return self.draw_budget.check(cmd, self.clock.now())

    def draw_event(self, kind: str, ids: list[str] | None = None, by: str = "user") -> None:
        """The client reported something about the drawings (`draw.event`)."""
        if kind == "cleared":
            self.draw_budget.cleared()
        elif kind == "dismissed":
            self.draw_budget.dismissed(ids or [])
        line = draw.feedback_line(kind, ids, by)
        # The same news twice tells the model nothing new (a drawing that
        # settled twice, a repeated pause): keep the first copy.
        if line not in self.feedback:
            self.feedback.append(line)

    def _hit(self, x: int, y: int) -> dict | None:
        """The smallest element of this turn's table under a point, or None."""
        table = self.table
        if table is None:
            return None
        hits = [
            (el["w"] * el["h"], n, el)
            for n, el in table.elements.items()
            if el["x"] <= x < el["x"] + el["w"] and el["y"] <= y < el["y"] + el["h"]
        ]
        return min(hits, key=lambda h: (h[0], h[1]))[2] if hits else None

    def _under(self, cmd: Command) -> str:
        """For a pixel click, the smallest element of this turn's table under
        the point (`button "Delete selected"`); "" when there is no table, no
        element there, or the command is not a click."""
        if cmd.verb not in ("click", "double") or "x" not in cmd.args:
            return ""
        el = self._hit(cmd.args["x"], cmd.args["y"])
        return element_describe(el) if el else ""

    def client_focus(self) -> dict | None:
        """The element with keyboard focus as the client last reported it
        (client.state `ax_focus`), as an element dict; None here."""
        return None

    def _note_focus_moved(self) -> None:
        """A line that may have moved keyboard focus just ran: older focus
        reports from the client no longer count."""
        self._focus_moved_t = time.monotonic()

    def _focused(self) -> list[dict]:
        """What Space or Return would press: the brain's planned focus and,
        unless a line planned since may have moved focus, the client's report
        when it is newer than the last line that did. Both are checked: a
        fresh report of button "Delete selected" asks even when an earlier
        turn planned focus on a text field. [] when neither can be named
        (the gate then asks)."""
        out = [self._focus] if self._focus is not None else []
        if not self._client_stale and (f := self.client_focus()):
            out.append(f)
        return out

    def _plan(self, cmd: Command) -> dict:
        """What the safety gate needs about where a line lands, as
        `gate.assess` keywords. Call once per command in command order: it
        also advances the planned pointer, keyboard focus and held keys,
        which streamed lines are assessed against before the earlier lines
        have run.

        targets:
        - click / double: the element under the point; drag: under the drop.
        - hold mouse / release mouse: the element under the pointer (the last
          point a line moved it to), since a button fires where it is
          released.
        - press or hold of Space or Return, and typing a space or line break:
          the focused element (`_focused`).
        held: keys a `hold` line before this one keeps down, so `hold cmd`
        then `press return` is checked as Cmd+Return.
        app: the bundle id of the app keys went to when the turn began
        (`_plan_app`, read by `front_bundle()`), until a line planned before
        this one may have sent keys elsewhere (`keeps_app`); then None for the
        rest of the turn."""
        v, a = cmd.verb, cmd.args
        held = frozenset(self._planned_held)
        app, focus_before = self._plan_app, self._focus
        out: list[dict | None] = []
        focus_key = (v == "press" and bool(set(a["keys"]) & FOCUS_KEYS)) or (v == "hold" and a.get("key") in FOCUS_KEYS)
        if v in ("click", "double") and "x" in a:
            out.append(self._hit(a["x"], a["y"]))
        elif v == "drag":
            out.append(self._hit(a["x2"], a["y2"]))
        elif (
            v in ("hold", "release")
            and (a.get("key") == "mouse" or (a.get("key") == "all" and "mouse" in self._planned_held))
            and self._pointer_at is not None
        ):
            out.append(self._hit(*self._pointer_at))
        elif focus_key or (v == "type" and any(c in a["text"] for c in " \n\r")):
            out += self._focused()
        targets = [e for e in out if e]
        # Planned state after this line.
        if v in ("move", "click", "double", "scroll") and "x" in a:
            self._pointer_at = (a["x"], a["y"])
        elif v == "drag":
            self._pointer_at = (a["x2"], a["y2"])
        if v == "hold" and a.get("key") == "mouse":
            self._hold_points[id(cmd)] = self._pointer_at
            self._planned_held.add("mouse")
        elif v == "hold":
            self._planned_held.add(a["key"])
        elif v == "release" and a.get("key") == "all":
            self._planned_held.clear()
        elif v == "release":
            self._planned_held.discard(a["key"])
        if moves_focus(cmd):
            self._client_stale = True
            if v in ("el_type", "type") and leaves_field_at(a["text"]) >= 0:
                # A typed Tab, backtab or Escape (any control character but a
                # line break) can move focus to a control the brain cannot
                # name: the next Space, Return or spaced text asks.
                self._focus = None
            elif v in ("el_focus", "el_type"):
                self._focus = a.get("element")
            elif v == "type":
                pass  # typing stays in the focused element
            elif v in ("el_press", "click", "double") or focus_key:
                # A text field keeps focus once clicked; a button may open a
                # dialog whose default button takes it.
                el = a.get("element") if v == "el_press" else (targets[0] if targets else None)
                self._focus = el if el and el.get("role") in TEXT_ROLES else None
            else:
                self._focus = None
        if v in ("click", "double"):
            hit = targets[0] if targets else None
        elif v in ("move", "scroll") and "x" in a:
            hit = self._hit(a["x"], a["y"])
        else:
            hit = None
        if not keeps_app(cmd, hit, focus_before, held, self.clicks_keep_app()):
            self._plan_app = None
        return {"targets": targets, "held": held, "app": app}

    async def _let_go_before_exit(self, why: str) -> None:
        """A run is ending (done, early done, max turns, timeout, an
        interrupt, an error or a cancel) with the mouse button still down.
        Letting go where the pointer is would fire the control under it: move
        back to where the button went down and let go there first, even after
        a stop. Best effort: if the move does not run, the button stays down."""
        if self._held_at is None:
            return
        frame = self.ring.newest()
        release = parse_line("release mouse")
        if frame is None or not isinstance(release, Command):
            return
        now = self.clock.now()
        timing = ActionTiming.unplanned(0, 0, f"release mouse  [{why}]", frame.t, now)
        self._releasing = True
        try:
            await self._release_where_pressed(release, timing, frame)
        finally:
            self._releasing = False

    async def _let_go_bounded(self, why: str) -> asyncio.CancelledError | None:
        """`_let_go_before_exit` within LET_GO_TIMEOUT_S, for a run or a
        batch that is ending on an error, a cancel or a closed connection.
        When the move back stalls (a slow client), the release still goes
        out after it: the client runs lines in order, so it lets go where the
        move left the pointer, not over the control the drag ended on.
        Return a caller cancellation so the planner can propagate it after
        releasing the rest of the held input."""
        cancelled = None
        try:
            async with asyncio.timeout(LET_GO_TIMEOUT_S):
                await self._let_go_before_exit(why)
        except asyncio.CancelledError as exc:
            cancelled = exc
        except BaseException:
            pass  # best effort; held input is released after this either way
        if self._moving_back:
            self._moving_back = False
            try:
                async with asyncio.timeout(1):
                    await self._release_after_stalled_move()
            except asyncio.CancelledError as exc:
                cancelled = exc
            except BaseException:
                pass
        return cancelled

    async def _release_after_stalled_move(self) -> None:
        """Send `release mouse` without waiting for it to run. Commands run
        in this process here, so a move back cannot stall: nothing to do."""

    async def _release_where_pressed(self, release: Command, timing: ActionTiming, frame: Frame) -> None:
        """A refused `release mouse` still leaves the button down, and letting
        go where the pointer is (Stop and Esc twice release every held
        button) would fire the control under it. Move back to where the
        button went down and let go there, only once the move ran: dragging
        off a control before letting go cancels it. Both lines skip the gate:
        they undo a press the gate allowed."""
        at, self._held_at = self._held_at, None
        if at is None:
            return
        back = parse_line(f"move {at[0]} {at[1]}", width=frame.width, height=frame.height)
        if not isinstance(back, Command):
            return
        self._pointer_at = at
        for c in (back, release):
            done = asyncio.get_running_loop().create_future()
            done.set_result(Verdict("allow", "release where pressed (the release was refused)"))
            now = self.clock.now()
            t = ActionTiming.unplanned(
                timing.turn, timing.index, f"{c.raw}  [release where pressed]", timing.frame_t, now
            )
            self._moving_back = c is back  # stays set if the move stalls and is cancelled
            await self._dispatch(c, t, frame, done)
            self._moving_back = False
            ran = (
                self.timings
                and self.timings[-1] is t
                and t.extra.get("verdict") == "allow"
                and not t.extra.get("error")
            )
            if not ran:
                # Not let go here, where the drag got to: releasing held
                # input (the executor, or the client's own stop) takes the
                # button back to where it went down first.
                self.print(f"  {c.raw} did not run: held input is let go where the button went down")
                return

    def _snap(self, cmd: Command) -> Command:
        """`point X Y` on an element of this turn's table becomes `point #N`:
        the client then flies to the element's exact frame (re-read when it
        runs) instead of the model's pixel guess. The smallest element under
        the point wins; with none, the pixel point stays."""
        table = self.table
        if table is None or cmd.verb != "point_at":
            return cmd
        x, y = cmd.args["x"], cmd.args["y"]
        hits = [
            (el["w"] * el["h"], n, el)
            for n, el in table.elements.items()
            if el["x"] <= x < el["x"] + el["w"] and el["y"] <= y < el["y"] + el["h"]
        ]
        if not hits:
            return cmd
        _, n, el = min(hits, key=lambda h: (h[0], h[1]))
        label = cmd.args.get("label") or element_name(el)[:MAX_LABEL_CHARS]
        line = f"point #{n}" + (f" {quote(cmd.args['label'])}" if cmd.args.get("label") else "")
        return Command(
            "el_point",
            {"el": n, "element": el, "table": table.table, "label": label},
            line,
            cmd.index,
            source=cmd.as_written,
        )

    def _out_of_time(self) -> bool:
        return self._deadline is not None and self.clock.now() >= self._deadline

    def _stopping(self) -> bool:
        """Also checked by the wire sink after its final label update. A
        callback may finish past the deadline before asyncio can cancel it.
        The move back and release still run after a stop."""
        return not self._releasing and (self.killswitch.stopped or self.interrupted.is_set() or self._out_of_time())

    def _skip_stopped(self, cmd: Command, timing: ActionTiming, held: set[str] | None = None) -> None:
        """The run stopped while this line waited for the gate (the decider,
        or the user's answer): it is not sent. Not a failure or a denial, so
        an interrupt stays an interrupt and does not become a stop. `held` is
        the gate's held keys before this line's finalize."""
        timing.dispatched_t = self.clock.now()
        timing.extra["skipped"] = "interrupted"
        if held is not None and held != self.gate.held:
            # finalize counted a hold (or a release) that never reached the OS.
            self.gate.held.clear()
            self.gate.held.update(held)
        if cmd.verb in MUTATING and self._turn_actions and self._turn_actions[-1] == cmd.as_written:
            self._turn_actions.pop()  # _repeats recorded a line that never ran
            self._turn_points.pop()
        if cmd.verb in draw.ALL_DRAW_VERBS:
            self.draw_budget.release(cmd)
        if cmd.verb == "hold" and cmd.args.get("key") == "mouse":
            self._planned_held.discard("mouse")  # the button never went down
        self._not_run(cmd)
        self.confirmed.append(f"{cmd.as_written} (skipped: interrupted)")
        self.print(f"  SKIPPED {cmd.raw}: stopped before it was sent")
        self._log("stop_skipped", line=cmd.raw)
        self._finish_timing(timing)

    async def _finalize(self, cmd: Command, assessed: Verdict) -> Verdict:
        """gate.finalize. In the CLI the user answers a confirmation at the
        terminal, and the input monitor sees those keys: while the prompt is
        open they are the answer, not a takeover (`interrupt`)."""
        confirm = self.gate.confirm
        if confirm is None or self.cfg.app_client:
            return await self.gate.finalize(cmd, assessed)

        async def answered(c: Command, v: Verdict) -> bool:
            return await self._ask_terminal(confirm, c, v)

        self.gate.confirm = answered
        try:
            return await self.gate.finalize(cmd, assessed)
        finally:
            self.gate.confirm = confirm

    async def _ask_terminal(self, confirm, c: Command, v: Verdict) -> bool:
        """One terminal confirmation (the gate's, or `_ask_to_adopt`'s). While
        it is open the keys the user types are the answer, not a takeover."""
        self._answering = True
        self._asked_t = time.monotonic()
        try:
            if self.front_app is not None:
                # Every prompt records the app in front again (an approved
                # click may have brought another app forward since the
                # last one), unless that is the app the user answered the
                # last prompt in: then the terminal is still in front and
                # the target recorded before stays. Not readable: no
                # target, and the next keyboard line is refused.
                front = await asyncio.to_thread(self.front_app.front_pid)
                if front is None or front != self._answered_in:
                    self._refocus_target = front
                    self._target_pending = False
            ok = await confirm(c, v)
        finally:
            self._answering = False
            self._answered_t = time.monotonic()
            if self.front_app is not None:
                self._refocus_due = True
                self._answered_in = None
        if self.front_app is not None:
            self._answered_in = await asyncio.to_thread(self.front_app.front_pid)
        return ok

    async def _ask_to_adopt(self, cmd: Command, pid: int) -> str | None:
        """A click is pending and an app that is neither the old target nor
        the terminal is in front: it may be the app the click brought, or one
        that came forward on its own (a Gatekeeper or update dialog). Ask the
        user, through the terminal prompt, before typing into it. Returns None
        on a yes (the prompt re-recorded the target and the app answered in,
        as any prompt does), else the reason the line is refused: no terminal
        prompt here, an unreadable bundle id, a system agent on the floor list
        (`ADOPT_NEVER`, refused without asking), or a no."""
        confirm = self.gate.confirm
        if confirm is None or self.cfg.app_client or self.front_app is None:
            return "adopt_cannot_ask"
        bundle = await asyncio.to_thread(self.front_app.bundle_id, pid)
        if bundle is None:
            return "adopt_bundle_unknown"
        if bundle.lower() in ADOPT_NEVER:
            self._log("refocus", line=cmd.verb, result="adopt_never", bundle=bundle)
            return "adopt_never"
        name = await asyncio.to_thread(self.front_app.app_name, pid) or bundle
        verdict = Verdict("confirm", reason=f'the click brought "{name}" ({bundle}) forward; type into it?')
        self._log("refocus", line=cmd.verb, result="adopt_ask", bundle=bundle)
        # The prompt records the app in front when it opens as the target, as
        # every prompt does. Only an explicit yes that still names this app
        # may keep it: on a no, a timeout, EOF, Ctrl+C, an exception, or a
        # yes after the app in front changed (`adopt_changed`), the target
        # is dropped. A refusal can become "skipped: interrupted" (mouse input
        # while answering) and the run goes on: the next keyboard line before
        # a new prompt must then be refused (`no_target`), never sent to it.
        adopted = False
        try:
            if not await self._ask_terminal(confirm, cmd, verdict):
                return "adopt_declined"
            target, answered_in = self._refocus_target, self._answered_in
            if self._target_pending or target != pid or answered_in is None or target == answered_in:
                return "adopt_changed"
            adopted = True
            return None
        finally:
            if not adopted:
                self._refocus_target = None
                self._target_pending = False
                self._log("refocus", line=cmd.verb, result="adopt_target_dropped")

    async def _refocus(self, cmd: Command) -> str | None:
        """Issue #236: before the first keyboard line after a terminal
        confirmation, bring the target app back to the front and check it is
        frontmost. Returns TARGET_NOT_IN_FRONT when it cannot (the line must
        not be sent), else None. Also refused: no target (the frontmost app
        could not be read) and a target that is the app the user answered in
        (the terminal was in front when the prompt opened), since typing
        there is what this guards against; the app the user answered in
        could not be read (the terminal check cannot be made); a third app
        in front, neither the target nor the app the user answered in, when
        no click is pending (a dialog that came forward on its own), or
        unreadable. With a pending target (`_retarget`: a click left the
        terminal in front): the terminal or the old target in front is
        refused (the click brought nothing that can be confirmed), and any
        other app in front is adopted as the target only after the user says
        yes at a terminal prompt (`_ask_to_adopt`; system agents and an
        unreadable bundle id are refused without asking). On success the target is kept in `_send_to`
        for `_still_in_front`."""
        if not self._refocus_due or self.front_app is None or not sends_keys(cmd) or self._stopping():
            return None
        target, answered_in = self._refocus_target, self._answered_in
        if target is None or answered_in is None or target == answered_in:
            if target is None:
                result = "no_target"
            elif answered_in is None:
                result = "answered_in_unknown"
            else:
                result = "target_is_terminal"
            return self._refuse_keys(cmd, result)
        front = await asyncio.to_thread(self.front_app.front_pid)
        if self._target_pending:
            if front is None or front == answered_in:
                return self._refuse_keys(cmd, "pending_terminal_in_front")
            if front == target:
                return self._refuse_keys(cmd, "pending_old_target_in_front")
            why = await self._ask_to_adopt(cmd, front)
            if why is not None:
                return self._refuse_keys(cmd, why)
            if self._stopping():
                return None  # stopped during the ask: the stop check skips the line
            # A yes for this app: the ask recorded it as the target (clearing
            # pending) and the app the user answered in.
            target, answered_in = self._refocus_target, self._answered_in
            front = await asyncio.to_thread(self.front_app.front_pid)
            if front != target and front != answered_in:
                return self._refuse_keys(cmd, "other_app_in_front")
            self._log("refocus", line=cmd.verb, result="adopted")
        elif front != target and front != answered_in:
            return self._refuse_keys(cmd, "other_app_in_front")
        how = await asyncio.to_thread(bring_to_front, self.front_app, target)
        self._log("refocus", line=cmd.verb, result="ok" if how else "not_in_front", via=how)
        if not how:
            return self._refuse_keys(cmd, None)
        self._refocus_due = False
        self._send_to = target
        return None

    async def _still_in_front(self, cmd: Command) -> str | None:
        """Issue #236: right before a refocused keyboard line is sent, read
        the front app once more. Another app may have come forward during or
        after the activation (a late window from an earlier click): refused,
        TARGET_NOT_IN_FRONT. No refocus for this line: None."""
        target = self._send_to
        if target is None or self.front_app is None:
            return None
        front = await asyncio.to_thread(self.front_app.front_pid)
        if front == target:
            return None
        self._refocus_due = True
        return self._refuse_keys(cmd, "moved_before_send")

    def _refuse_keys(self, cmd: Command, result: str | None) -> str:
        if result is not None:
            self._log("refocus", line=cmd.verb, result=result)
        self.print(f"  REFUSED {cmd.verb} line: {TARGET_NOT_IN_FRONT}")
        return TARGET_NOT_IN_FRONT

    async def _retarget(self, cmd: Command) -> None:
        """Issue #236: an approved line that may bring another app forward (a
        click, `open`) ran after a prompt and before any keyboard line. Wait
        briefly for the front app to change from the one the user answered
        in, and record it as the target, so a keyboard line after the user
        goes back to the terminal is sent to that app, not to the app
        recorded at the prompt. Still the terminal when the wait ends: the
        target is pending (the app the click brings may come later; see
        `_refocus`). Not readable: no target (the keyboard line is refused). The app the
        user answered in unknown: nothing to compare with, so no retarget
        (the keyboard line is refused in `_refocus`)."""
        if not self._refocus_due or self.front_app is None or sends_keys(cmd) or not moves_focus(cmd):
            return
        if self._answered_in is None:
            return
        front = await asyncio.to_thread(self._front_after_line)
        if front is None or front != self._answered_in:
            self._refocus_target = front
            self._target_pending = False
            self._log("refocus", line=cmd.verb, result="retarget" if front is not None else "no_target")
        else:
            # A second click that leaves the terminal in front re-arms pending
            # from this click (log only).
            result = "pending_rearmed" if self._target_pending else "pending"
            self._target_pending = True
            self._log("refocus", line=cmd.verb, result=result)

    def _front_after_line(self) -> int | None:
        assert self.front_app is not None
        front = None
        for i in range(max(1, round(RETARGET_WAIT_S / RETARGET_POLL_S))):
            if i:
                time.sleep(RETARGET_POLL_S)
            front = self.front_app.front_pid()
            if front is not None and front != self._answered_in:
                return front
        return front

    async def _dispatch(
        self,
        cmd: Command,
        timing: ActionTiming,
        frame: Frame,
        assessment: asyncio.Task | None = None,
        plan: dict | None = None,
    ) -> None:
        """Gate and run one line. `plan` is the `_plan(cmd)` the caller made
        for `assessment`; a fast line checked again gets the same keywords."""
        if self._stopping():
            self._not_run(cmd)
            self.confirmed.append(f"{cmd.as_written} (skipped: interrupted)")
            if assessment is not None:
                assessment.cancel()
            return
        self._turn_verbs.add(cmd.verb)
        if self.refuses(cmd):
            self._refuse(cmd, timing, assessment)
            return
        if "draw_checked" not in timing.extra and self.refuses_draw(cmd, timing, assessment):
            return
        if "stroke_checked" not in timing.extra and self.skips_past_stroke_limit(cmd, timing, assessment):
            return
        if cmd.verb in MUTATING and self._repeats(cmd):
            self._not_run(cmd)
            if assessment is not None:
                assessment.cancel()
            # Close the client's pending check without asking or posting the action.
            await self.gate.finalize(cmd, Verdict("deny", "repeated action"))
            timing.dispatched_t = self.clock.now()
            timing.extra["verdict"] = "deny"
            timing.extra["repeat_skipped"] = True
            self._repeat_blocked.append("type [redacted]" if cmd.verb in ("type", "el_type") else cmd.as_written)
            self.confirmed.append(f"{cmd.as_written} (skipped: the same action already ran in the last two turns)")
            self.print(f"  SKIPPED {cmd.raw}: repeated")
            self._log("repeat_skipped", line=cmd.raw)
            self._finish_timing(timing)
            return
        self._showed = True
        if self.cfg.guide and (cmd.verb == "say" or (cmd.verb in SHOW_VERBS and cmd.verb != "clear")):
            self._guide_reply = True
        if cmd.verb == "inspect":
            self._inspected = True
        cmd = self._snap(cmd)
        if cmd.verb == "point":
            if assessment is not None:
                assessment.cancel()  # each line the pointer returns is gated on its own
            await self._point(cmd, timing, frame)
            return
        # A note belongs to the task at dispatch, even if the active task
        # changes while we wait for the client to accept the command. A CLI
        # run keeps its notes on its own task (note_task_id).
        note_task_id: int | None = None
        if cmd.verb == "note":
            if self.note_task_id is not None:
                note_task_id = self.note_task_id
            else:
                active = self.tasks.active()
                note_task_id = active.id if active else None
        if cmd.verb == "task":
            self._task_cmd(cmd)
        elif cmd.verb == "say":
            self.print(f'say: "{cmd.args["text"]}"')
            self.said.append(cmd.args["text"])
        elif cmd.verb in ("answer", "el_answer"):
            self.print(f"answer: {len(cmd.args['text'])} chars")
            self.said.append(cmd.args["text"])
        elif cmd.verb == "inspect":
            self._inspect(cmd, frame)
        elif cmd.verb == "done":
            self._done_summary = cmd.args["text"] or "done"

        if assessment is None:
            context = f"Task: {self.task}\nRecent: {'; '.join(self.confirmed[-4:])}"
            plan = self._plan(cmd)
            assessment = asyncio.ensure_future(self.gate.assess(cmd, frame, context, **plan))
        mouse = cmd.verb in ("hold", "release") and cmd.args.get("key") == "mouse"
        hold_at = self._hold_points.pop(id(cmd), None) if mouse and cmd.verb == "hold" else None
        held = set(self.gate.held)  # restored if a stop skips this line after finalize
        if mouse and cmd.verb == "hold" and hold_at is None:
            # With no known point, a refused release could not move back to
            # where the button went down: refuse the hold instead.
            assessment.cancel()
            verdict = Verdict("deny", "hold mouse needs a move or click first, so a refused release can let go safely")
            self.feedback.append(
                f"{cmd.as_written} refused: move the pointer to the start point first (move X Y), then hold mouse."
            )
        else:
            verdict = await self._finalize(cmd, await assessment)
        timing.extra["verdict"] = verdict.action
        if verdict.decision_ms is not None:
            timing.extra["risk_ms"] = round(verdict.decision_ms, 1)
            self._progress(check="safety", risk_ms=timing.extra["risk_ms"], verdict=verdict.action)
        if verdict.fast:
            timing.extra["risk_backend"] = verdict.backend
        if verdict.risk is not None:
            timing.extra["risk"] = round(verdict.risk, 3)
            timing.extra["risk_ms"] = round(verdict.decision_ms or 0, 1)
            timing.extra["risk_backend"] = verdict.backend
        if verdict.action == "deny":
            self._turn_had_error = True
            if cmd.verb in draw.ALL_DRAW_VERBS:
                self.draw_budget.release(cmd)
            timing.dispatched_t = self.clock.now()
            self.confirmed.append(f"{cmd.as_written} (denied: {verdict.reason})")
            self.print(f"  DENIED {cmd.raw}: {verdict.reason}")
            self._finish_timing(timing)
            lets_go = cmd.verb == "release" and (
                cmd.args.get("key") == "mouse" or (cmd.args.get("key") == "all" and self._held_at is not None)
            )
            if lets_go:
                await self._release_where_pressed(cmd, timing, frame)
            elif mouse and cmd.verb == "hold":
                self._planned_held.discard("mouse")  # the button never went down
            self._not_run(cmd)  # the planned focus never happened
            self._stop_on_refused(cmd, f"{cmd.verb} denied")  # after the let-go above, which a stop would skip
            return
        self._send_to = None
        refocus_error = await self._refocus(cmd)
        if self._stopping():
            # Stopped while the gate ran (a decider call, a confirmation):
            # a stopped run sends nothing more.
            self._skip_stopped(cmd, timing, held)
            return
        refocus_error = refocus_error or await self._still_in_front(cmd)
        changes0 = getattr(self.ring, "changes", None)  # counted, not timed: see _settle
        seq0 = getattr(self.ring, "seq", None)
        if refocus_error:
            res = ExecResult(cmd, error=refocus_error)
        else:
            res = await self.executor.execute(
                replace(cmd, args={**cmd.args, "ax_only": True}) if verdict.fast else cmd, frame
            )
        if res.error == STOPPED_BEFORE_SEND:
            self._skip_stopped(cmd, timing, held)  # the sink saw the stop before it posted
            return
        if verdict.fast and res.error and res.error.startswith(AX_FOCUS_FAILED):
            if self._out_of_time():
                self._skip_stopped(cmd, timing, held)
                return
            # The fast path assumed AX focus. The field refused it, and the
            # client did not fall back to a click or keys at the element's
            # centre (`ax_only`). Check the line the normal way (the decider,
            # and the user if it asks), then send it without the flag.
            self.print(f"  {cmd.raw}: AX focus failed, checking it the normal way")
            self._log("fast_path_fallback", line=cmd.raw)
            context = f"Task: {self.task}\nRecent: {'; '.join(self.confirmed[-4:])}"
            again = await self.gate.assess(cmd, frame, context, allow_fast=False, **(plan or {}))
            verdict = await self._finalize(cmd, again)
            timing.extra["verdict"] = verdict.action
            timing.extra["risk_backend"] = verdict.backend
            if verdict.risk is not None:
                timing.extra["risk"] = round(verdict.risk, 3)
            if verdict.action == "deny":
                res = ExecResult(cmd, error=f"denied: {verdict.reason}")
            elif self._stopping():
                self._skip_stopped(cmd, timing, held)  # stopped during the re-check: no re-send
                return
            elif refocus_error := await self._refocus(cmd):  # the re-check may have asked
                res = ExecResult(cmd, error=refocus_error)
            elif self._stopping():
                self._skip_stopped(cmd, timing, held)
                return
            elif refocus_error := await self._still_in_front(cmd):
                res = ExecResult(cmd, error=refocus_error)
            else:
                res = await self.executor.execute(cmd, frame)
                if res.error == STOPPED_BEFORE_SEND:
                    self._skip_stopped(cmd, timing, held)
                    return
        timing.dispatched_t = res.posted_t if res.posted_t is not None else self.clock.now()
        if res.error is None and cmd.verb in MUTATING and not self.cfg.dry_run:
            # Sent, and the client or the OS took it. A line dropped before
            # this point (after an interrupt, a refused draw, a skip) never ran,
            # and in dry-run nothing reaches the desktop (the app's Dry-run
            # client answers ok with no input posted).
            self._actions_run += 1
            safe_line = "type [redacted]" if cmd.verb in ("type", "el_type") else cmd.as_written
            self._progress_actions = (self._progress_actions + [safe_line])[-12:]
            if self._is_irreversible_action(cmd, verdict, frame):
                self._turn_high_risk = True
            keys = cmd.args["keys"] if cmd.verb == "press" else []
            if not held and len(keys) == 1 and keys[0] in {"left", "right", "up", "down"}:
                self._turn_arrows.append(keys[0])
        if moves_focus(cmd):
            self._note_focus_moved()
        if res.error is None:
            await self._retarget(cmd)
        if mouse and res.error is None:
            self._held_at = hold_at if cmd.verb == "hold" else None
        elif cmd.verb == "release" and cmd.args.get("key") == "all" and res.error is None:
            self._held_at = None
        if cmd.verb in MUTATING:
            # Wait for the last dispatch, including any clipboard preview.
            # The no-change check tracks the last successful app input (#263): its
            # post time, seq and change count always describe that one line.
            self._last_dispatch_t = timing.dispatched_t
            self._last_dispatch_client_t = res.posted_client_t
            if res.error is None:
                self._copied_this_turn |= cmd.verb == "copy" and not self.cfg.dry_run
            # A clipboard write cannot confirm an earlier click.
            navigation = self._navigation and (
                opens_by_double_click(cmd) or (cmd.verb == "press" and chord_keys(cmd.args["keys"]) == {"cmd", "o"})
            )
            uncertain = navigation and res.error in ("press_unverified", "folder_unverified", "no acknowledgement")
            if (res.error is None or uncertain) and cmd.verb != "copy":
                self._observing = navigation
                self._folder_goal = (
                    FolderGoal.from_table(self.task, self.table)
                    if self._observing and self.table and self.table.frame_seq >= frame.seq
                    else None
                )
                # A selection highlight can wake _settle before the directory
                # opens. Keep the original response deadline, not a fresh wait.
                self._folder_response_until = (
                    timing.dispatched_t + self.cfg.app_response_timeout_s
                    if self._folder_goal and not uncertain
                    else None
                )
                if self._observing:
                    self._progress(folder_candidate=int(self._folder_goal is not None))
                self._last_mutating_cmd, self._changes_at_mutation = cmd, changes0
                self._seq_at_mutation = seq0
                self._last_posted_client_t = res.posted_client_t
                self._last_mutation_was_link = (
                    cmd.verb == "open"
                    and res.opened_kind == "url"
                    and cmd.args["text"].strip().lower().startswith(("http://", "https://"))
                )
                if uncertain:
                    self._verify_only = True
                    timing.extra["verify_only"] = True
                    timing.extra["error"] = res.error
                    self._progress(check="pending_navigation", baseline=seq0)
                    self._finish_timing(timing)
                    return
        status = "ok" if res.error is None else f"error: {res.error}"
        if self.cfg.dry_run and res.events:
            status = "ok, simulated"
        if verdict.action == "confirm":
            status += ", would ask user" if self.cfg.dry_run else ""
        self.confirmed.append(f"{cmd.as_written} ({status})")
        self._report(cmd, res.events, verdict, timing)
        if cmd.verb == "note" and res.error is None:
            self.tasks.note_for(note_task_id, cmd.args["text"])
        if cmd.verb == "open" and res.error is None:
            # A URL names a resource, not the browser or mail app that handles it.
            if SCHEME.match(cmd.args["text"].strip()):
                self._opened = None
            else:
                self._opened = res.opened_app or cmd.args["text"]
            if self.cfg.background and res.opened_kind == "app" and self._opened is not None:
                # Background never brings an app forward, so the next
                # screenshot still shows the old app in front. Without this a
                # model opened the app again and again ("switch to safari"
                # repeated for 23 s, public benchmark).
                self.feedback.append(BACKGROUND_OPENED.format(line=cmd.as_written))
        if res.error:
            self._turn_had_error = True
            timing.extra["error"] = res.error
            self._not_run(cmd)
            if cmd.verb in draw.ALL_DRAW_VERBS:
                self.draw_budget.release(cmd)  # not on screen: its kept slot is free
            self.feedback.append(f"{cmd.as_written} failed: {res.error}")
            self._stop_on_refused(cmd, f"{cmd.verb} failed: {res.error}")
        self._finish_timing(timing)

    def _stop_on_refused(self, cmd: Command, why: str) -> None:
        # A release counts too: a declined `release mouse` lets go where the
        # button went down, not where the plan dropped it.
        if self.stops_on_refused_line and (cmd.verb in MUTATING or cmd.verb == "release"):
            self.killswitch.trigger(why)

    async def _point(self, cmd: Command, timing: ActionTiming, frame: Frame) -> None:
        """Hand one instruction to the pointer lane; gate and run each line it returns."""
        timing.extra["verdict"] = "allow"
        if self.pointer is None:
            timing.dispatched_t = self.clock.now()
            timing.extra["error"] = "no_pointer"
            self.confirmed.append(f"{cmd.raw} (error: no pointer lane)")
            self.feedback.append(
                "point is unavailable here: it needs FREEFALL_POINTER and a client with a target app. "
                "Use click/move/scroll lines instead."
            )
            self._finish_timing(timing)
            return
        sub_index = 0

        async def dispatch(line: str) -> bool:
            nonlocal sub_index
            if self.killswitch.stopped or self.interrupted.is_set():
                return False
            f = self.ring.newest() or frame
            sub = parse_line(line, width=f.width, height=f.height)
            if not isinstance(sub, Command) or sub.verb == "point":
                return False
            sub_index += 1
            now = self.clock.now()
            t = ActionTiming.unplanned(timing.turn, timing.index, f"{line}  [point {sub_index}]", f.t, now)
            self.print(f"  point -> {line}")
            try:
                await self._dispatch(sub, t, f)
            except Exception:
                # The pointer lane may swallow it (Dexter's sender does): a
                # line that raised is a failed line, so the run stops.
                if self.stops_on_refused_line:
                    self.killswitch.trigger(f"{line} inside {cmd.raw} failed with an error")
                raise
            last = self.timings[-1] if self.timings else None
            ok = last is t and t.extra.get("verdict") != "deny" and not t.extra.get("error")
            if not ok and self.stops_on_refused_line:
                self.killswitch.trigger(f"{line} inside {cmd.raw} was denied or failed")
            return ok

        instruction = cmd.args["text"]
        self.print(f"point: {instruction!r} -> {self.pointer.name}")
        result = await self.pointer.point(
            instruction,
            frames=self.ring,
            dispatch=dispatch,
            should_stop=lambda: self.killswitch.stopped or self.interrupted.is_set(),
            stop_after_press=self.cfg.dry_run,
        )
        timing.dispatched_t = self.clock.now()
        summary = result.summary()
        self.print(f"  {summary}")
        self.confirmed.append(f"{cmd.raw} ({summary})")
        if result.status not in ("done", "pressed"):
            self.feedback.append(f"{cmd.raw} ended: {result.status} {result.detail}".strip())
        if result.status in ("error", "stopped"):
            timing.extra["error"] = f"point_{result.status}"
        self._log(
            "point",
            instruction=instruction,
            status=result.status,
            detail=result.detail,
            steps=result.steps,
            step_ms=[round(v, 1) for v in result.step_ms],
            inference_ms=[round(v, 1) for v in result.inference_ms],
            setup_ms=round(result.setup_ms, 1),
            first_press_ms=result.first_press_ms,
            lines=result.lines,
        )
        self.last_point = result
        self._finish_timing(timing)

    def _report(self, cmd: Command, events: list[OSEvent], verdict: Verdict, timing: ActionTiming) -> None:
        gate = verdict.action
        if verdict.risk is not None:
            gate += f" risk={verdict.risk:.2f} ({verdict.backend}, {verdict.decision_ms:.0f} ms)"
        if verdict.fast or verdict.action == "confirm":
            gate += f" [{verdict.reason}]"
        evs = " ".join(e.describe() for e in events if e.kind != "sleep")
        if self.cfg.show_events and evs:
            prefix = "would post" if self.cfg.dry_run else "posted"
            self.print(f"  {prefix}: {evs}")
        self.print(f"  gate: {gate} | {timing.format()}")

    def _finish_timing(self, timing: ActionTiming) -> None:
        self.timings.append(timing)

    def _task_cmd(self, cmd: Command) -> None:
        op = cmd.args["op"]
        if op == "add":
            t = self.tasks.add(cmd.args["text"])
            if self.note_task_id is not None and t.status == "active":
                self.note_task_id = t.id
            self.feedback.append(f"task #{t.id} added ({t.status})")
        elif op == "activate":
            ok = self.tasks.activate(cmd.args["id"])
            if self.note_task_id is not None and ok:
                self.note_task_id = ok.id
            self.feedback.append(f"task #{cmd.args['id']} {'activated' if ok else 'not found'}")
        elif op == "done":
            ok = self.tasks.done(cmd.args["id"])
            if ok:
                self._task_done_count += 1
            self.feedback.append(f"task #{cmd.args['id']} {'done' if ok else 'not found'}")

    def _inspect(self, cmd: Command, frame: Frame) -> None:
        """Crop the region from this turn's frame and read its AX target each time."""
        from io import BytesIO

        from PIL import Image

        a = cmd.args
        left, top = max(0, a["x"]), max(0, a["y"])
        right, bottom = min(frame.width, a["x"] + a["w"]), min(frame.height, a["y"] + a["h"])
        if right <= left or bottom <= top:
            self.feedback.append("inspect failed: region outside the screenshot")
            return
        box = (left, top, right, bottom)
        # Only the JPEG is reusable. Every inspect still gets its own AX read and receipt.
        cache = self._turn_zooms if type(frame.jpeg) is bytes else None
        key = (frame.jpeg, box, frame.t, frame.seq, frame.meta.get("hold_generation", 0))
        if cache is not None and key in cache:
            self.extra_images.append(cache[key])
            self._inspect_ax(frame, box)
            return
        try:
            img = Image.open(BytesIO(frame.jpeg))
            crop = img.crop(box)
            scale = min(4.0, 640 / max(crop.width, crop.height, 1))
            if scale > 1:
                crop = crop.resize((int(crop.width * scale), int(crop.height * scale)))
            buf = BytesIO()
            crop.convert("RGB").save(buf, "JPEG", quality=80)
            self.extra_images.append(
                Frame(
                    jpeg=buf.getvalue(),
                    width=crop.width,
                    height=crop.height,
                    t=frame.t,
                    seq=frame.seq,
                    label=f"inspect {box}",
                    meta={"hold_generation": frame.meta.get("hold_generation", 0)},
                )
            )
        except Exception as exc:
            self.feedback.append(f"inspect failed: {exc}")
            return
        if cache is not None:
            cache[key] = self.extra_images[-1]
        self._inspect_ax(frame, box)

    def _inspect_ax(self, frame: Frame, box: tuple[int, int, int, int]) -> None:
        if self.ax_chain and frame.display is not None:
            left, top, right, bottom = box
            # The right and bottom edges are exclusive. Mapping uses pixel centers.
            gx, gy = Mapping.for_frame(frame).to_global((left + right - 1) / 2, (top + bottom - 1) / 2)
            try:
                chain = self.ax_chain(gx, gy)
            except Exception:
                chain = []
            if chain:
                self.feedback.append(f"AX at inspect {box} center: " + " < ".join(e.label() for e in chain[:3]))

    # -------------------------------------------------------------- app watch
    async def _watch_app_response(self, timing: ActionTiming) -> None:
        if timing.dispatched_t is None:
            return
        f = await self.ring.wait_change_after(timing.dispatched_t, self.cfg.app_response_timeout_s)
        if f is not None:
            timing.app_response_t = f.t
            timing.extra["app_frame_seq"] = f.seq

    # ------------------------------------------------------------------- turn
    async def _wait_frames(self) -> str | None:
        """While the client holds screen frames, no turn starts: the newest
        frame is from before the hold and may be stale. Once frames flow
        again, wait for one newer than the hold. Returns the reason when the
        run gives up (frames_held_max_s, or a stop)."""
        held = self.frames_held() if self.frames_held else None
        if held is None:
            frame = self.ring.newest()
            if self.frame_ready is None or frame is None or self.frame_ready(frame):
                return None
        reason, since = held or ("waiting for a fresh frame after capture resumed", self.clock.now())
        self.print(f"waiting: the app is holding screen frames ({reason})")
        self._log("frames_held", reason=reason)
        deadline = self.clock.now() + self.cfg.frames_held_max_s
        while self.frames_held and (held := self.frames_held()) is not None:
            reason, since = held
            if self.clock.now() >= deadline or self.killswitch.stopped:
                return reason
            await asyncio.sleep(0.1)
        # A clear just before the deadline still gets a fair wait. A session
        # knows which generation a frame belongs to, even across clock ties
        # or a restarted capture sequence; other callers keep the time check.
        fresh = await self.ring.wait_for(
            lambda f: (
                self.killswitch.stopped
                or (
                    not (self.frames_held and self.frames_held())
                    and (self.frame_ready(f) if self.frame_ready else f.t > since)
                )
            ),
            max(2.0, deadline - self.clock.now()),
            poll=0.1,
        )
        return None if fresh is not None and not self.killswitch.stopped else reason

    def _frames_held_now(self) -> bool:
        frame = self.ring.newest()
        return bool(
            (self.frames_held and self.frames_held() is not None)
            or (self.frame_ready and frame is not None and not self.frame_ready(frame))
        )

    async def _frame_hints(self, frame: Frame) -> list[str]:
        """Optional local landmarks, valid only for this exact planner image."""
        return []

    def _control_question(self, cmd):
        return None

    async def _visible_plan(self, frame, turn):
        return self.table, []

    async def _turn(self, turn: int) -> tuple[int, bool]:
        """Run one planner turn. Returns (#commands, stopped_early)."""
        self.draw_budget.new_turn()
        while True:
            frames = self.ring.latest(self.cfg.frames_per_turn)
            frame = frames[-1]
            self.table = await self.elements.wait_for(frame.seq, frame.width, frame.height) if self.elements else None
            # A new turn: lines that move focus have run, and client_focus() reads
            # their time against the client's reports instead.
            self._client_stale = False
            self._planned_held = set(self.gate.held)
            self._plan_app = await self.front_bundle()
            # A hold can start and clear during the AX read. Reacquire both
            # the screen and its table before giving anything to the planner.
            if self._stopping():
                return 0, True
            if self.frame_ready is None or self.frame_ready(frame):
                break
            if (why := await self._wait_frames()) is not None:
                if not self._stopping():
                    self.killswitch.trigger(f"the app stopped sending the screen: {why}")
                return 0, True
        if ready := self.frame_ready:
            # Apply the same boundary to screenshots, zooms and the element
            # store's fallback to an older table of the same dimensions.
            frames = [f for f in frames if ready(f)]
            self.extra_images = [f for f in self.extra_images if ready(f)]
            if self.table is not None and self.table.frame_seq < frame.meta.get("tables_from", 0):
                self.table = None
        points = None
        if self.cfg.guide and self.guide_selection:
            selection = self.guide_selection()
            self.guide_selection = None
            if selection:
                selected, points = selection
                if selected is not frame:
                    self.table = None  # the current AX table may describe different content
                frame = selected
                frames = [frame]
            else:
                points = ()
        self.table, local_lines = await self._visible_plan(frame, turn)
        table = self.table
        request_t = self.clock.now()
        obs_t = max(frame.t, frame.meta.get("verified_t", frame.t))
        # feedback clock: this request includes the frames that showed earlier effects
        for t in self.timings:
            if (
                t.app_response_t is not None
                and t.feedback_t is None
                and t.extra.get("app_frame_seq", 1 << 30) <= frame.seq
            ):
                t.feedback_t = request_t
        references = await self.display_context() if self.display_context else []
        if self.display_context and (self.killswitch.stopped or (self.frame_ready and not self.frame_ready(frame))):
            return 0, False
        # Transport priority determines which views arrive. Stable screen
        # numbers determine presentation. Do not turn the fastest reference
        # into the first screen when a model counts attachments in order.
        references.sort(key=lambda f: f.meta.get("ordinal", 65))
        coordinate_image = len(frames)
        if self.extra_images:
            if len(self.extra_images) > 1:
                # A reply can inspect A, B, then A again. Keep each exact zoom
                # at its last position: some adapters use the last image's size.
                last = {(f.label, f.t, f.jpeg): i for i, f in enumerate(self.extra_images)}
                self.extra_images = [self.extra_images[i] for i in sorted(last.values())]
            # The number of full screenshots is only known on this turn.
            zooms = ". ".join(
                f"Image {i} shows {crop.label}"
                for i, crop in enumerate(self.extra_images, coordinate_image + len(references) + 1)
            )
            self.feedback.append(
                f"Use image {coordinate_image} for screen coordinates. "
                f"Zooms from the previous turn use pixel bounds (left, top, right, bottom). {zooms}."
            )
        if references:
            labels = ", ".join(
                f"image {i} = thumbnail index for screens {f.meta['overview']}. Ask for the screen number if details are too small"
                if "overview" in f.meta
                else f"image {i} = screen {f.meta['ordinal']} (display {f.meta['display']}, origin {f.meta['origin']})"
                for i, f in enumerate(references, coordinate_image + 1)
            )
            history = (
                f"The first {coordinate_image - 1} images show earlier states of screen 1. "
                if coordinate_image > 1
                else ""
            )
            self.feedback.append(
                history
                + f"Use only image {coordinate_image} (screen 1, display {frame.meta['display']}, origin {frame.meta['origin']}) for input and coordinates. "
                f"Other shared screens are read-only context ({labels}). Never click or type into them. "
                "When comparing screens, report each requested screen with its own number and visible contents. "
                "If the target is on another screen, ask the user to select it for input. "
                "If more than one screen matches, ask which. Screens may have different capture times."
            )
        landmarks = [] if local_lines else await self._frame_hints(frame)
        if landmarks and (self.killswitch.stopped or (self.frame_ready and not self.frame_ready(frame))):
            return 0, False
        cursor_px = self._cursor_px(frame)
        a = self.tasks.get(self.note_task_id) if self.note_task_id is not None else self.tasks.active()
        parts = dict(
            task=self.task,
            frame=frame,
            turn=turn,
            max_turns=self._turn_budget,
            held=self.executor.held.describe(),
            confirmed=self.confirmed,
            feedback=self.feedback,
            tasks_summary=self.tasks.summary(),
            notes=self.tasks.notes(a.id) if a and a.status != "done" else [],  # notes(None) includes every task
            transcript=self.transcript,
            cursor_px=cursor_px,
            hints=[*self.hints, *landmarks],
            dry_run=self.cfg.dry_run,
            space=self.space,
            elements=table.lines(self.space) if table else None,
            elements_truncated=bool(table and table.truncated),
            guide=self.cfg.guide,
            app_notes=self.app_notes.for_app(self.notes_app()) if self.app_notes else None,
        )
        context = build_context(**parts, guide_points=points)
        self._demo_lines = []
        self._folder_issue = ""
        if (
            self._folder_request
            and not self._directory_lines
            and table
            and table.frame_seq >= frame.seq
            and not self._actions_run
        ):
            goal, issue = FolderGoal.resolve(self.task, table)
            if issue and self.cfg.private_capture and unresolved_folder(self.task, table, issue):
                # Do not turn an ambiguous folder request into unbound pixels
                # or let a completion score substitute for a unique source row.
                self._folder_issue = issue
                self._progress(check="folder_unconfirmed", reason=issue)
                return 0, True
            if goal:
                row = goal.row_id(table)
                shortcut = folder_shortcut(self.task)
                self._planned_folder = goal
                point = table.center(row, self.space)
                if self.cfg.guide or self.cfg.dry_run:
                    self._demo_lines = folder_demo(
                        row,
                        point,
                        guide=self.cfg.guide,
                        shortcut=shortcut,
                        chinese=self.cfg.language.startswith("zh") or bool(re.search(r"[一-鿿]", self.task)),
                    )
                else:
                    hint = folder_hint(row, shortcut, point)
                    context = build_context(**{**parts, "hints": [*self.hints, hint]}, guide_points=points)
                self._progress(hint="shortcut" if shortcut else "folder", row=row)
        # Private hints (the user's memory) and per-app notes reach the model but never the run log.
        logged = build_context(
            **{**parts, "hints": [h for h in self.hints if h not in self.private_hints], "app_notes": None}
        )
        self.feedback = []
        zoom_count = len(self.extra_images)
        images = list(frames) + references + self.extra_images
        self.extra_images = []
        prompt = system_prompt(
            self.space,
            pointer=self.pointer is not None and not self.cfg.guide,
            elements=bool(table),
            guide=self.cfg.guide,
            platform=self.cfg.platform,
            language=self.cfg.language,
            app_client=self.cfg.app_client,
            draw=self.cfg.draw,
            draw_visible=self.cfg.draw_visible,
            user_instructions=self.instructions.lines if self.instructions else None,
        )
        if note := getattr(self.provider, "planner_note", ""):
            prompt += "\n" + note
        if self.display_context and not self.cfg.guide and not self.cfg.draw:
            prompt += (
                '\nFor a screen-reading question, put the complete answer in one done "answer" line. '
                'Use say "question" if you need clarification. Do not act to answer a read-only question.'
            )
        messages = [Message("system", prompt), Message("user", context)]
        self.print(
            f"turn {turn}: frame #{frame.seq} age {1000 * (request_t - obs_t):.0f} ms, "
            f"{frame.width}x{frame.height}, {len(frame.jpeg) // 1024} KB -> {self.provider.name}"
        )
        self._log(
            "turn",
            turn=turn,
            frame_seq=frame.seq,
            frame_t=frame.t,
            request_t=request_t,
            context=logged,
            elements=len(table) if table else 0,
        )

        # Use the client's exact pixel hit for local directory lines.
        line_space = PIXELS if self._directory_lines else self.space
        parser = LineParser(width=frame.width, height=frame.height, space=line_space, elements=table if table else None)
        queue: asyncio.Queue = asyncio.Queue()
        self._turn_zooms = {}
        n_cmds = 0
        held_verbs: set[str] = set()
        watchers: list[asyncio.Task] = []
        stream_ended = asyncio.Event()
        last_step = 0
        reader: asyncio.Task[None]
        stopped = False

        async def dispatcher() -> None:
            nonlocal stopped
            while True:
                item = await queue.get()
                if item is None:
                    return
                cmd, timing, assessment, plan = item
                if self._hold is not None:
                    await self._hold.wait()  # an overlapped step_done may still end the task
                # The stream can end before this worker runs. Only normal
                # completion should let a queued line through.
                if reader.done() and (reader.cancelled() or reader.exception() is not None):
                    return
                # A single identified folder has already received its open
                # gesture. Do not act again on the old list while it changes.
                if self._verify_only or (
                    self._observing and (self._folder_goal or self._named_folder) and cmd.verb in MUTATING
                ):
                    assessment.cancel()
                    continue
                if cmd.verb == "wait" and self._observing and not self._stopping():
                    # Only trailing waits may be folded into _settle. A wait
                    # before another action must keep its original ordering.
                    await stream_ended.wait()
                    if timing.index > last_step:
                        assessment.cancel()
                        self._turn_verbs.add("wait")
                        self._progress(wait="observe", requested_ms=cmd.args["ms"])
                        continue
                await self._dispatch(cmd, timing, frame, assessment, plan)
                if self.completion_trace is not None:
                    clocks = timing.clocks()
                    self._progress(
                        action=cmd.verb,
                        frame=frame.seq,
                        transport_ms=clocks["transport"],
                        inference_ms=clocks["inference"],
                        dispatch_ms=clocks["dispatch"],
                        skipped=int(
                            bool(
                                timing.extra.get("skipped")
                                or (timing.extra.get("error") and not timing.extra.get("verify_only"))
                                or timing.extra.get("verdict") == "deny"
                            )
                        ),
                    )
                if (self._refused_turn or self.killswitch.stopped) and not stopped and not reader.done():
                    # The rest of this turn cannot run. A silent provider must
                    # not spend the remaining budget on an abandoned plan.
                    stopped = True
                    reader.cancel()
                    await self._release_input("command refused")
                if self.killswitch.stopped or timing.extra.get("skipped"):
                    continue  # the lines left in the queue are skipped as interrupted
                if cmd.verb in MUTATING and timing.extra.get("verdict") != "deny":
                    self._turn_mutated = True
                # A clipboard preview can matter to verification, but is not an app response.
                if not self.cfg.dry_run and cmd.verb in MUTATING and cmd.verb != "copy":
                    w = asyncio.create_task(self._watch_app_response(timing))
                    watchers.append(w)
                    self._watchers.append(w)

        assessments = []

        # Local demonstrations still pass the ordinary parser, gate, mode
        # restrictions and client receipts. No simulated step may run live.
        async def demonstration():
            yield "\n".join(local_lines or self._directory_lines or self._demo_lines) + "\n"

        stream = (
            demonstration()
            if local_lines or self._directory_lines or self._demo_lines
            else self.provider.stream(messages, images=images, max_tokens=self.cfg.max_tokens)
        )
        replan_task = None
        replan = self.cfg.replan_check if self.cfg.replan_check is not None else not self.cfg.dry_run
        if replan and not self.cfg.guide:
            replan_task = asyncio.create_task(self._replan_watch(request_t))
        text_parts: list[str] = []

        done_queued = False
        cut = ""
        # A rejected line stops the rest of its reply: the lines after it were
        # written on the assumption that it ran (`type #7 "..."` refused, then
        # `press return` submits what the field already held). They are
        # skipped like lines after `done`; the turn goes on.
        rejected = False
        skipped: list[str] = []

        def handle(parsed: list, now: float, ls: float | None) -> None:
            nonlocal n_cmds, done_queued, rejected, last_step
            pt = getattr(self.provider, "timing", None)
            headers_t = _mono_to_session(self.clock, getattr(pt, "headers_at", None))
            for p in parsed:
                if done_queued:
                    # `done` ends the turn: lines the model wrote after it never run.
                    self.print(f"ignored after done: {p.raw}")
                    self._log("after_done", turn=turn, raw=p.raw)
                    continue
                if rejected:
                    self.print(f"skipped after a rejected line: {p.raw}")
                    self._log("after_rejected", turn=turn, raw=p.raw)
                    skipped.append(p.raw)
                    continue
                if isinstance(p, Rejected):
                    self.print(f"rejected: {p.raw!r} ({p.reason})")
                    self.feedback.append(f"rejected {p.raw!r}: {p.reason}")
                    self._log("rejected", raw=p.raw, reason=p.reason)
                    rejected = True
                    continue
                if not n_cmds and (question := self._control_question(p)):
                    p, done_queued = question, True
                n_cmds += 1
                if p.verb not in ("wait", "done"):
                    last_step = n_cmds
                self._turn_commands = n_cmds  # a line went to the dispatcher: this turn is never planned again
                if self._hold is not None:
                    held_verbs.add(p.verb)
                t = ActionTiming(
                    turn=turn,
                    index=n_cmds,
                    command=p.raw,
                    frame_t=obs_t,
                    request_t=request_t,
                    headers_t=headers_t,
                    line_start_t=ls if ls is not None else now,
                    line_done_t=now,
                )
                self.print(f"cmd {turn}.{n_cmds}  {p.raw}")
                plan = self._plan(p)
                assessment = None
                # Guide still reports the refusal in _dispatch. By then a speculative
                # risk check could already have sent the screenshot to a decider.
                if not self.cfg.guide or p.verb in GUIDE_VERBS:
                    context = f"Task: {self.task}\nRecent: {'; '.join(self.confirmed[-4:])}"
                    assessment = asyncio.create_task(self.gate.assess(p, frame, context, **plan))
                    assessments.append(assessment)
                queue.put_nowait((p, t, assessment, plan))
                if p.verb == "done":
                    done_queued = True

        guard = StreamGuard()

        async def read_stream() -> None:
            nonlocal cut, stopped
            line_start: float | None = None
            async for raw_chunk in stream:
                now = self.clock.now()
                if stopped or self.killswitch.stopped or self.interrupted.is_set():
                    stopped = True
                    break
                # Each part of the reply once, in order: a repeated or
                # reordered chunk, or a retried reply, never runs a line twice.
                chunk = guard.feed(raw_chunk)
                if guard.diverged is not None:
                    self.print(f"reply not trusted: {guard.diverged}; stopping this turn")
                    self._log("stream_diverged", turn=turn, why=guard.diverged)
                    self.feedback.append(
                        "Your reply started over with different lines after some had already run. "
                        "Look at the new screenshot and plan from there."
                    )
                    stopped = True
                    break
                if not chunk:
                    continue
                text_parts.append(chunk)
                if line_start is None and chunk.strip():
                    line_start = now
                if "\n" in chunk:
                    parsed = parser.feed(chunk)
                    handle(parsed, now, line_start)
                    line_start = now if parser.buffer.strip() else None
                else:
                    parser.feed(chunk)
            else:
                if stopped:
                    return
                truncated = getattr(getattr(self.provider, "timing", None), "truncated", False)
                if guard.missing:
                    # A gap that was never filled: the lines after it never run.
                    self.print(f"reply incomplete: {guard.missing} chunk(s) arrived after a gap that never filled")
                    self._log("stream_gap", turn=turn, waiting=guard.missing)
                    self.feedback.append("Part of your reply was lost in transit; the lines after it did not run.")
                elif not guard.text.strip() and not self._stopping():
                    # A stream of role or usage events can end normally. Sending
                    # the screen again with command feedback would waste a turn.
                    raise ProviderError("the planner returned no text")
                elif truncated and parser.buffer.strip():
                    # The reply stopped at the token limit in the middle of a
                    # line: `click 640 300` cut to `click 640 3` is a valid
                    # command the model never meant. The finished lines ran.
                    cut = parser.buffer.strip()
                    parser.buffer = ""
                    self.print(f"reply cut at the token limit: {cut[:80]!r} did not run")
                    self._log("reply_cut", turn=turn, raw=cut)
                    self.feedback.append(
                        f"Your reply was cut off at the token limit, so its last line {cut[:80]!r} did not run. "
                        "Resend that command, and keep replies shorter."
                    )
                else:
                    handle(parser.flush(), self.clock.now(), line_start)
                    if self._hold is not None and not truncated and not rejected:
                        # A question needs the user. A final answer needs delivery.
                        # A bare done or any other command can still be discarded.
                        self._held_reply = held_verbs == {"say"} or (
                            "done" in held_verbs
                            and len(held_verbs) > 1
                            and held_verbs <= {"answer", "el_answer", "say", "done"}
                        )

        # Cancelling an async generator can wait for its network cleanup.
        # Let this task cancel both workers and release input before draining.
        reader = asyncio.create_task(read_stream())
        disp_task = asyncio.create_task(dispatcher())
        takeover = asyncio.create_task(self.interrupted.wait())
        try:
            # The kill switch is a thread flag. It can fire without a
            # takeover or a new token, including while a key is held.
            while not self.killswitch.stopped:
                ready, _ = await asyncio.wait(
                    (reader, disp_task, takeover), timeout=0.1, return_when=asyncio.FIRST_COMPLETED
                )
                if ready:
                    break
            if disp_task.done():
                disp_task.result()  # dispatch failed before the end marker
            # A user can take over between tokens, including while Shift is
            # held. Let the dispatcher finish any open confirmation first.
            interrupted = not reader.done()
            if interrupted:
                if not stopped:
                    stopped = True
                    reader.cancel()
            elif not (stopped and reader.cancelled()):
                reader.result()
            stream_ended.set()
            queue.put_nowait(None)
            await asyncio.shield(disp_task)
            if interrupted:
                await self._release_input("interrupted")
                await asyncio.gather(reader, return_exceptions=True)
        except (asyncio.CancelledError, Exception) as exc:
            if isinstance(exc, Exception):
                # The dispatcher re-raises its own failures here too; only the
                # stream's are the model's.
                failed = disp_task.done() and not disp_task.cancelled() and disp_task.exception() is exc
                self._model_failed = not failed
                detail = error_text(exc, limit=500)
                # A dispatcher failure is the computer's (Windows refusing
                # SendInput, say), not the model's: the line says which.
                label, event = ("action failed", "action_error") if failed else ("provider error", "provider_error")
                self.print(f"{label}: {detail[:300]}")
                self._log(event, error=detail)
            stopped = True
            children = [reader, disp_task, *assessments, *watchers]
            for child in children:
                child.cancel()
            try:
                await self._release_input("turn cancelled or failed")
            finally:
                await asyncio.gather(*children, return_exceptions=True)
            raise
        finally:
            takeover.cancel()
            if replan_task:
                replan_task.cancel()
            self._turn_zooms = None
            aclose = getattr(stream, "aclose", None)
            if stopped and aclose:
                try:
                    await aclose()
                except Exception:
                    pass
        pt = getattr(self.provider, "timing", None)
        ttft = None
        if pt is not None and pt.first_token_at is not None:
            ttft = (pt.first_token_at - pt.request_start) * 1000
        self._log(
            "turn_done",
            turn=turn,
            commands=n_cmds,
            text="".join(text_parts),
            prose=parser.prose[-5:],
            ttft_ms=ttft,
            input_tokens=getattr(pt, "input_tokens", None),
            output_tokens=getattr(pt, "output_tokens", None),
            repeated_chunks=guard.repeats,
            reordered_chunks=guard.reordered,
            restarts=guard.restarts,
        )
        if self.agent_trace_sink is not None:
            from ..agent_trace import emit_agent_trace, format_dim

            mode = (
                "guide"
                if self.cfg.guide
                else ("dry-run" if self.cfg.dry_run else ("background" if self.cfg.background else "drive"))
            )
            step_fields: dict[str, object] = {
                "agent": "planner",
                "task": self._trace_task_id or None,
                "turn": turn,
                "ev": "step",
                "mode": mode,
                "model": getattr(self.provider, "name", None),
                "src": format_dim(frame.width, frame.height),
                "zooms": zoom_count,
                "verbs": sorted(self._turn_verbs) if self._turn_verbs else ["none"],
                "cmds": n_cmds,
                "dur_ms": round(max(0.0, (self.clock.now() - request_t) * 1000)),
            }
            if ttft is not None and ttft >= 0:
                step_fields["ttft_ms"] = round(ttft)
            in_tok = getattr(pt, "input_tokens", None)
            out_tok = getattr(pt, "output_tokens", None)
            if isinstance(in_tok, int) and in_tok > 0:
                step_fields["in_tok"] = in_tok
            if isinstance(out_tok, int) and out_tok > 0:
                step_fields["out_tok"] = out_tok
            with suppress(Exception):
                emit_agent_trace(sink=self.agent_trace_sink, **step_fields)
        if skipped:
            shown = "; ".join(repr(raw[:80]) for raw in skipped[:5]) + ("; ..." if len(skipped) > 5 else "")
            self.feedback.append(
                f"The {len(skipped)} line(s) after the rejected line did not run: {shown}. "
                "Look at the new screenshot and plan from there."
            )
        # No valid line at all: every line rejected (and the rest skipped), or
        # prose only. A cut or lost line is not the model's to count.
        self._no_line_turn = n_cmds == 0 and not cut and not guard.missing and not stopped
        if n_cmds == 0 and not cut and not skipped:
            self.feedback.append("Your last reply had no valid command lines. Reply with commands only.")
            if parser.prose:
                self.print(f"model prose (ignored): {parser.prose[-1][:160]!r}")
        # App-response watchers keep running into the next turn: they only
        # fill in clocks, and the loop waits for the screen to react itself.
        # The dispatcher may have stopped after the provider's last chunk.
        return n_cmds, stopped or self.killswitch.stopped

    def _asked(self) -> bool:
        """This turn said something and did nothing else: no action, no wait,
        no pointing or inspecting, no done."""
        return "say" in self._turn_verbs and self._turn_verbs <= {"say", "note", "task"}

    def _repeats(self, cmd: Command) -> bool:
        """Record an action line; True when it should not run: the last two
        turns ran these same actions and this turn is starting a third copy."""
        i = len(self._turn_actions)
        self._turn_actions.append(cmd.as_written)
        a = cmd.args
        point = (
            cmd.verb in ("click", "double")
            and isinstance(a.get("x"), (int, float))
            and isinstance(a.get("y"), (int, float))
        )
        self._turn_points.append((a["x"], a["y"]) if point else None)
        self._watch_turn()
        return self._repeat_streak >= 1 and self._turn_actions == self._prev_actions[: i + 1]

    def _after_repeat(self, changes0: int | None, result: RunResult) -> bool:
        """After a turn: update the repeat streak, warn on the first repeat.
        True when the turn only tried to repeat itself again (every action
        was skipped): the run is stuck. A repeat counts only when the screen
        did not change during the turn: the same click on a wizard's Next, or
        the same scroll down a page, that keeps changing the screen is making
        progress, not stuck."""
        acts = self._turn_actions
        if not acts:
            # A refused line is never recorded as an action, so a planner that
            # keeps writing one (`press win+r` in Background mode) used to burn
            # every turn and end as max_turns with nothing sent (public #1226).
            # A reply whose every line was rejected, or that was prose only,
            # did the same in every mode (#1226 follow-up).
            refused = self._refused_turn and not self.cfg.guide
            if refused or self._no_line_turn:
                self._refused_streak += 1
                self._unread_streak += not refused
                if self._refused_streak >= REFUSED_TURNS_LIMIT:
                    n, unread = self._refused_streak, self._unread_streak
                    cause = REFUSED_STUCK if not unread else UNREAD_STUCK if unread == n else MIXED_STUCK
                    result.status = "stuck"
                    # On the desktop: a task, note or other task-list line may
                    # have run in these turns, and a retry must not repeat it.
                    result.error = f"{cause} in {n} turns in a row, so nothing ran on the desktop"
                    if ran := self._actions_run:
                        # Not for the whole run: a caller deciding whether to
                        # retry needs to know the run did act.
                        unit = "desktop action" if ran == 1 else "desktop actions"
                        result.error = (
                            f"{cause} in the last {n} turns, so nothing ran on the desktop in them; "
                            f"{ran} {unit} {RAN_BEFORE}"
                        )
                    return True
            return False  # a turn without actions (say, wait) neither repeats nor resets
        self._refused_streak = self._unread_streak = 0
        latest = self.ring.newest() if len(self._turn_arrows) == len(acts) else None
        # Counted, not timed: a changed frame pushed during the turn can carry
        # the same clock reading as the turn's start where the clock is coarse.
        moved = changes0 is not None and getattr(self.ring, "changes", changes0) > changes0
        # A different order or number of arrows evades the exact repeat check.
        # Report only an unchanged *whole* turn with evidence after its last
        # press. This is planning feedback, never a reason to reject done.
        if (
            latest is not None
            and changes0 is not None
            and not moved
            and not self._stopping()
            and self._seq_at_mutation is not None
            and latest.seq > self._seq_at_mutation
            and self._last_dispatch_t is not None
            # With a client post time, neither JPEG arrival nor the client's
            # send time proves the pixels were captured after the key press.
            and (self._last_dispatch_client_t is None or type(latest.meta.get("captured")) in (int, float))
            and shows_after(latest, self._last_dispatch_t, self._last_dispatch_client_t)
            and not self._frames_held_now()
        ):
            directions = ", ".join(dict.fromkeys(self._turn_arrows))
            self.feedback.append(
                f"No visible screen change after arrow keys ({directions}). "
                "If you expected movement, avoid repeating those directions on this screen. "
                "Check for a different direction that fits the request, or stop and explain the obstacle."
            )
        if moved and acts == self._prev_actions and self._changed_only_elsewhere():
            moved = False
        if acts == self._prev_actions and not moved:
            self._repeat_streak += 1
        else:
            self._repeat_streak = 0
        self._prev_actions = list(acts)
        if len(self._repeat_blocked) == len(acts):
            result.status = "stuck"
            result.error = ("skipped a third attempt at the same actions: " + "; ".join(self._repeat_blocked))[:300]
            return True
        if self._repeat_streak == 1:
            self.feedback.append(
                "You wrote exactly the same actions as last turn: " + "; ".join(acts) + ". They did not finish "
                "the task. Do something different, or say what is blocking you. The same actions again will be "
                "skipped."
            )
        return False

    def _watch_turn(self) -> None:
        """Keep the frames the ring kept since the last look. The first look,
        before the turn's first action, takes only the newest frame: what the
        planner saw then. From there on every kept frame counts, and a frame
        that left the ring before it was looked at marks the turn as not seen
        whole."""
        if self._turn_gap:
            return
        try:
            kept = self.ring.latest(1 << 20)
        except Exception:
            kept = []
        if not kept:
            self._turn_gap = True
            return
        first = self._turn_anchor is None
        if first:
            new = kept[-1:]
        else:
            at = next((i for i in range(len(kept) - 1, -1, -1) if kept[i] is self._turn_anchor), None)
            if at is None:
                self._turn_gap = True
                return
            new = kept[at + 1 :]
        self._turn_frames += [f for f in new if not any(f is g for g in self._turn_frames)]
        self._turn_anchor = kept[-1]
        if first:
            self._turn_acted = len(self._turn_frames)
            if len(self._turn_frames) == 2:
                self._quiet_looks = (self._quiet_looks + [(self._turn_frames[0], self._turn_frames[1])])[
                    -REPEAT_QUIET_TURNS:
                ]

    def _changed_only_elsewhere(self) -> bool:
        """True when this turn's actions were all clicks at known points and
        every frame kept after the first of them changed, from the frame the
        click acted on, only where the screen was also seen changing on its own
        (between a turn's start and its first action, in this turn or a recent
        one), away from the clicks, in an area too small to be the page moving
        on: an unrelated clock, spinner or badge (public #95). A wizard's Next
        that changes a step counter, the page around it or a large area, a
        button that acknowledges the click, even for a moment, a target that
        changed before the click (a new item to act on) and a page that moved
        on before the click (a load that finished late) stay progress. False whenever it cannot tell:
        nothing seen changing on its own, an action without a point (typing, a
        key, a scroll, an element), a kept frame it did not see, a frame that
        does not decode, a window that opened or closed, a frame of another
        size, or a capture that moved to another display, scale or region (the
        same point lands elsewhere)."""
        points = [p for p in self._turn_points if p is not None]
        if not points or len(points) != len(self._turn_points):
            return False
        self._watch_turn()
        frames = self._turn_frames
        if self._turn_gap or not frames or len(frames) <= self._turn_acted:
            return False
        before = frames[0]

        def same_capture(f: Frame) -> bool:
            return (
                (f.width, f.height) == (before.width, before.height)
                and f.display == before.display
                and all(f.meta.get(k) == before.meta.get(k) for k in ("display", "scale", "region", "windows"))
            )

        if not all(same_capture(f) for f in frames):
            return False
        looks = [(a, b) for a, b in self._quiet_looks if same_capture(a) and same_capture(b)]
        if not looks:
            return False
        from io import BytesIO

        from PIL import Image, ImageChops, ImageFilter, ImageOps

        def decode(f: Frame):
            with Image.open(BytesIO(f.jpeg)) as img:
                return img.convert("RGB")

        def changed(a: Image.Image, b: Image.Image) -> tuple[tuple[int, int, int, int], Image.Image] | None:
            if a.size != b.size:
                raise ValueError("frame size")
            r, g, blue = ImageChops.difference(a, b).split()
            level = ImageChops.lighter(ImageChops.lighter(r, g), blue)
            pixels = level.point(lambda v: 255 if v > REPEAT_CHANGE_LEVEL else 0)
            box = pixels.getbbox()
            return (box, pixels.crop(box)) if box else None

        def covered(pixels, x, y, allowed):
            if x < 0 or y < 0 or x + pixels.width > allowed.width or y + pixels.height > allowed.height:
                return False
            patch = allowed.crop((x, y, x + pixels.width, y + pixels.height))
            return not ImageChops.subtract(pixels, patch).getbbox()

        try:
            base = decode(before)
            limit = self.cfg.replan_min_area * base.width * base.height
            sx, sy = base.width / before.width, base.height / before.height
            slack = int(REPEAT_AREA_SLACK_PX * sx)
            anchor = frames[self._turn_acted - 1]
            pending = decode(anchor) if anchor is not before else base
            initial = changed(base, pending) if pending is not base else None
            first = initial[0] if initial else None
            own = []
            for a, b in looks:
                delta = initial if a is before and b is anchor else changed(decode(a), decode(b))
                if delta is None:
                    continue
                box, mask = delta
                if mask.width * mask.height >= limit:
                    continue
                # Two animated badges can enclose a step number. Apply the same
                # slack to changed pixels, leaving the gap between them alone.
                allowed = ImageOps.expand(mask, border=slack)
                for radius in ((slack, 0), (0, slack)):
                    allowed = allowed.filter(ImageFilter.BoxBlur(radius)).point(lambda v: 255 if v else 0)
                own.append((box[0] - slack, box[1] - slack, allowed))
            if not own:
                return False
            after = []
            for frame in frames[self._turn_acted :]:
                delta = changed(pending, decode(frame))
                if delta is None:
                    continue
                box, mask = delta
                if not any(covered(mask, box[0] - x, box[1] - y, allowed) for x, y, allowed in own):
                    return False
                after.append(box)
        except Exception:
            return False
        near = REPEAT_NEAR_PX * sx

        def at_a_click(box) -> bool:
            left, top, right, bottom = box
            return any(
                left - near <= x * sx <= right + near and top - near <= y * sy <= bottom + near for x, y in points
            )

        if first is not None and at_a_click(first):
            return False  # the target changed before the click: a new item, not the same one
        if first is not None and (first[2] - first[0]) * (first[3] - first[1]) >= limit:
            return False  # the page moved on before the click (a load that finished late)
        boxes = after + ([first] if first is not None else [])
        if not boxes:
            return True  # nothing visible changed
        if any(at_a_click(box) for box in after):
            return False  # the change touched where the click landed
        left, top = min(b[0] for b in boxes), min(b[1] for b in boxes)
        right, bottom = max(b[2] for b in boxes), max(b[3] for b in boxes)
        return (right - left) * (bottom - top) < limit

    def _is_irreversible_action(self, cmd: Command, verdict: Verdict, frame: Frame) -> bool:
        """True when this executed mutating command may send, pay, delete, or
        otherwise perform an irreversible side effect that must never be
        auto-extended without verified completion."""
        if verdict.action == "confirm":
            return True
        from ..commands import element_dialog, element_names
        from ..decide.local import BACKS_OUT, normalize
        from ..server.action_approval import _GENERIC, needs_approval

        keys = chord_keys(cmd.args["keys"]) if cmd.verb == "press" else set()
        elements: list[dict] = []
        if cmd.verb.startswith("el_") and isinstance(cmd.args.get("element"), dict):
            elements = [cmd.args["element"]]
        elif cmd.verb in ("click", "double") and self.table is not None:
            x, y = cmd.args.get("x"), cmd.args.get("y")
            if isinstance(x, (int, float)) and isinstance(y, (int, float)):
                hit = self.table.at(x, y) if hasattr(self.table, "at") else None
                if isinstance(hit, dict):
                    elements = [hit]
        under = ""
        context = f"Task: {self.task}\nRecent: "
        if needs_approval(cmd, context, under, elements, keys):
            return True
        # Plain text typing without a newline does not submit/send by itself.
        if cmd.verb in ("type", "el_type") and not any(c in cmd.args.get("text", "") for c in "\r\n"):
            return False
        if cmd.verb in ("press", "hold", "release") and not (
            keys & {"return", "space"} or cmd.args.get("key") == "mouse"
        ):
            return False
        if cmd.verb not in ("click", "double", "drag", "el_press", "type", "el_type", "press", "hold", "release"):
            return False

        def _is_send(text: str) -> bool:
            return bool(_SEND_SUBMIT.search(normalize(text).replace("_", " ")))

        for el in elements:
            if any(_is_send(n) for n in element_names(el)):
                return True
            if not BACKS_OUT.fullmatch(element_name(el)) and _is_send(element_dialog(el)):
                return True
        names = [element_name(el) for el in elements]
        if names and all(n and not _GENERIC.fullmatch(n) for n in names):
            return False
        return _is_send(self.task)

    def _thumb_bytes(self, frame: Frame | None) -> bytes | None:
        if frame is None or not frame.jpeg:
            return None
        from io import BytesIO

        from PIL import Image

        try:
            with Image.open(BytesIO(frame.jpeg)) as img:
                return img.convert("L").resize((32, 18)).tobytes()
        except Exception:
            return None

    def _element_signature(self, frame: Frame | None, table=None) -> tuple | None:
        if frame is None:
            return None
        if table is not None:
            t = table
        else:
            for_frame = getattr(self.elements, "for_frame", None)
            t = for_frame(frame.width, frame.height) if callable(for_frame) else None
        if t is None or t.frame_seq < frame.seq:
            return None
        return tuple(
            (
                el.get("role"),
                el.get("title"),
                el.get("label"),
                el.get("value"),
                el.get("enabled", True),
                el.get("x"),
                el.get("y"),
                el.get("w"),
                el.get("h"),
            )
            for _, el in sorted(t.elements.items())
        )

    def _app_window_signature(self, frame: Frame | None) -> tuple | None:
        if frame is None:
            return None
        front = self.frontmost_app()
        wins = frame.meta.get("windows")
        if isinstance(wins, list):
            wins = tuple(tuple(w) if isinstance(w, list) else w for w in wins)
        disp = getattr(frame.display, "display_id", None)
        reg = frame.meta.get("region")
        if isinstance(reg, list):
            reg = tuple(reg)
        return (front, wins, frame.width, frame.height, disp, frame.meta.get("scale"), reg)

    def _revisited_earlier_state(
        self,
        thumb: bytes | None,
        elem_sig: tuple | None,
        app_sig: tuple | None,
    ) -> bool:
        """True when the settled screen matches a turn at least two steps back
        (A -> B -> A oscillation), indicating a loop instead of forward progress."""
        earlier = self._state_history[:-1]
        for prev_thumb, prev_elem, prev_app in earlier:
            if elem_sig is not None and prev_elem is not None:
                if elem_sig == prev_elem:
                    return True
            elif thumb is not None and prev_thumb is not None and len(thumb) == len(prev_thumb):
                if app_sig == prev_app:
                    mean_diff = sum(abs(a - b) for a, b in zip(thumb, prev_thumb)) / len(thumb)
                    if mean_diff <= OSCILLATION_DIFF_MAX:
                        return True
        return False

    def _visual_progress(
        self,
        frame_before: Frame | None,
        frame_after: Frame | None,
        changes0: int | None,
    ) -> tuple[bool, str]:
        """Strict local visual progress check for turn extension. Unlike the
        repeat-to-stuck guard (which is permissive to avoid false stops),
        extension is conservative: autonomous small animations and large
        autonomous regions (playing video, live feeds) never justify extra turns."""
        moved = changes0 is not None and getattr(self.ring, "changes", changes0) > changes0
        if not moved or frame_before is None or frame_after is None or frame_after.seq <= frame_before.seq:
            return False, "no_progress"
        self._watch_turn()
        frames = self._turn_frames

        def same_capture(f: Frame) -> bool:
            return (
                (f.width, f.height) == (frame_before.width, frame_before.height)
                and f.display == frame_before.display
                and all(f.meta.get(k) == frame_before.meta.get(k) for k in ("display", "scale", "region", "windows"))
            )

        from io import BytesIO

        from PIL import Image, ImageChops, ImageFilter, ImageOps

        def decode(f: Frame):
            with Image.open(BytesIO(f.jpeg)) as img:
                return img.convert("RGB")

        def changed(a: Image.Image, b: Image.Image) -> tuple[tuple[int, int, int, int], Image.Image] | None:
            if a.size != b.size:
                raise ValueError("frame size")
            r, g, blue = ImageChops.difference(a, b).split()
            level = ImageChops.lighter(ImageChops.lighter(r, g), blue)
            pixels = level.point(lambda v: 255 if v > REPEAT_CHANGE_LEVEL else 0)
            box = pixels.getbbox()
            return (box, pixels.crop(box)) if box else None

        def covered(pixels, x, y, allowed):
            if x < 0 or y < 0 or x + pixels.width > allowed.width or y + pixels.height > allowed.height:
                return False
            patch = allowed.crop((x, y, x + pixels.width, y + pixels.height))
            return not ImageChops.subtract(pixels, patch).getbbox()

        try:
            base = decode(frame_before)
            limit = self.cfg.replan_min_area * base.width * base.height
            sx = base.width / max(1, frame_before.width)
            slack = int(REPEAT_AREA_SLACK_PX * sx)
            looks = [(a, b) for a, b in self._quiet_looks if same_capture(a) and same_capture(b)]
            own = []
            for a, b in looks:
                delta = changed(decode(a), decode(b))
                if delta is None:
                    continue
                box, mask = delta
                if mask.width * mask.height >= limit:
                    # A large region is changing on its own (video, feed, logs).
                    # Without structural progress, never burn extra turns on it.
                    return False, "autonomous_large_change"
                allowed = ImageOps.expand(mask, border=slack)
                for radius in ((slack, 0), (0, slack)):
                    allowed = allowed.filter(ImageFilter.BoxBlur(radius)).point(lambda v: 255 if v else 0)
                own.append((box[0] - slack, box[1] - slack, allowed))

            anchor = (
                frames[self._turn_acted - 1]
                if self._turn_acted > 0 and self._turn_acted <= len(frames)
                else frame_before
            )
            pending = decode(anchor) if anchor is not frame_before else base
            post = list(frames[self._turn_acted :]) if self._turn_acted > 0 else []
            if not any(f is frame_after for f in post):
                post.append(frame_after)
            saw_any_change = False
            for f in post:
                if not same_capture(f):
                    return True, "visual_progress"
                delta = changed(pending, decode(f))
                if delta is None:
                    continue
                saw_any_change = True
                box, mask = delta
                if not own or not any(covered(mask, box[0] - x, box[1] - y, allowed) for x, y, allowed in own):
                    return True, "visual_progress"
            return False, ("unrelated_change_only" if saw_any_change and own else "no_progress")
        except Exception:
            if self._quiet_looks:
                return False, "no_progress"
            return (True, "visual_progress") if frame_after.jpeg != frame_before.jpeg else (False, "no_progress")

    async def _assess_extension(
        self,
        *,
        actions_before: int,
        changes0: int | None,
        frame_before: Frame | None,
        elem_before: tuple | None,
        app_before: tuple | None,
        task_done_before: int,
        thumb_after: bytes | None,
        elem_after: tuple | None,
        app_after: tuple | None,
        frame_after: Frame | None,
    ) -> tuple[bool, str]:
        """Decide locally (0 model cost) whether this turn demonstrated genuine,
        safe forward progress that warrants one extra turn."""
        if self.cfg.dry_run or self.cfg.guide:
            return False, "mode_fixed"
        if self._stopping():
            return False, "stopped"
        if self._deadline is not None and (self._deadline - self.clock.now()) < self.cfg.extend_min_remaining_s:
            return False, "low_time"
        if self._actions_run <= actions_before or not self._turn_mutated:
            return False, "no_action"
        if (
            self._refused_turn
            or self._turn_had_error
            or self._repeat_streak > 0
            or self._repeat_blocked
            or self._verify_only
            or self._copied_this_turn
        ):
            return False, "turn_unclean"
        if self._turn_high_risk:
            return False, "high_risk_action"
        if self._task_done_count > task_done_before:
            return True, "task_progress"
        structural = (app_before is not None and app_after is not None and app_after != app_before) or (
            elem_before is not None and elem_after is not None and elem_after != elem_before
        )
        if structural:
            if self._revisited_earlier_state(thumb_after, elem_after, app_after):
                return False, "oscillation"
            return True, "structural_progress"
        ok, reason = self._visual_progress(frame_before, frame_after, changes0)
        if not ok:
            return False, reason
        if self._revisited_earlier_state(thumb_after, elem_after, app_after):
            return False, "oscillation"
        return True, reason

    async def _replan_watch(self, request_t: float) -> None:
        """Mid-stream stale-plan detection: an unexpected screen change (not
        right after our own action) triggers a `needs_replan` question."""
        checked_seq = 0
        base = self.ring.newest()  # what the planner was shown
        while True:
            await asyncio.sleep(0.1)
            f = self.ring.newest()
            if f is None or not f.changed or f.t <= request_t or f.seq <= checked_seq:
                continue
            if self._last_dispatch_t is not None and f.t - self._last_dispatch_t < 1.0:
                continue
            checked_seq = f.seq
            if self._small_change(f, base):
                continue  # a caret, a counter, the pointer: not a stale plan
            if self._already_changing(f) and await self._same_elements(f, base):
                # The area that changed was already changing (a video, a
                # ticker) and accessibility sees nothing new: the plan still
                # holds, and no frame goes to a model. A change in a new area
                # always gets its frame asked about: a dialog drawn only in
                # pixels, a window of another app or a table past its caps
                # leaves the table as it was.
                self.replans_skipped += 1
                self._log("replan_skipped", frame_seq=f.seq, why="same elements, area already changing")
                continue
            plan = "; ".join(self.confirmed[-6:]) or self.task
            answers = await self._decide(
                [dq.needs_replan()], text=f"Task: {self.task}\nPlan so far: {plan}", images=[f]
            )
            if answers and (answers[0].probability or 0) >= 0.6:
                self.print(f"needs_replan p={answers[0].probability:.2f}: stopping this turn")
                self.feedback.append("The screen changed unexpectedly; re-plan from the new screenshot.")
                self.interrupt("needs_replan")
                return

    def _already_changing(self, f: Frame, margin: int = 8) -> bool:
        """True when the area that changed in `f` lies inside an area that
        already changed on its own earlier in this task. Records the area
        either way. False for a first change anywhere, or when the client
        did not say where the frame changed."""
        rect = f.meta.get("changed_rect")
        if not (isinstance(rect, list) and len(rect) == 4 and all(isinstance(v, (int, float)) for v in rect)):
            return False
        x, y, w, h = rect
        known = any(
            x >= ax - margin and y >= ay - margin and x + w <= ax + aw + margin and y + h <= ay + ah + margin
            for ax, ay, aw, ah in self._changing_areas
        )
        if not known:
            self._changing_areas = (self._changing_areas + [list(rect)])[-16:]
        return known

    async def _same_elements(self, f: Frame, base: Frame | None) -> bool:
        """True when the accessibility table read for frame `f` is the one
        this turn planned on: the same elements, names, values, places and
        states. The client reads the tree again after every frame it sends,
        so this costs a short wait (at most 200 ms), not an upload. False
        whenever it cannot tell: no table this turn (full-screen sessions
        send none), no read for this frame yet, a window that opened or
        closed, or a frame of another size."""
        planned = self.table
        if planned is None or self.elements is None or base is None:
            return False
        if f.meta.get("windows") != base.meta.get("windows") or (f.width, f.height) != (base.width, base.height):
            return False
        now = await self.elements.wait_for(f.seq, f.width, f.height, timeout=0.2)
        if now is None or now.frame_seq < f.seq:
            return False
        return now is planned or now.table == planned.table or now.elements == planned.elements

    def _small_change(self, f: Frame, base: Frame | None = None) -> bool:
        """True when the client says only a small region changed ([] = none).

        Never small when, compared with `base`, a window appeared or closed
        (the client's window count) or the captured area changed size: a
        dialog or sheet matters however few pixels it covers."""
        if base is not None and (
            f.meta.get("windows") != base.meta.get("windows") or (f.width, f.height) != (base.width, base.height)
        ):
            return False
        rect = f.meta.get("changed_rect")
        if not isinstance(rect, list):
            return False
        if not rect:
            return True
        if len(rect) != 4:
            return False
        return rect[2] * rect[3] < self.cfg.replan_min_area * f.width * f.height

    async def _settle(self) -> bool:
        """Wait (bounded) until the screen shows a reaction to our last action.
        True when a click or a Return since the last settle changed nothing on
        screen (public #624): the model is told, and a done written after it
        is not taken as done.

        A client's frame can reach the brain before the action's
        acknowledgement; when the client says when it posted the input and
        when each frame was captured, that frame counts (ring.shows_after)."""
        no_change = False
        if not self.cfg.dry_run and self._last_dispatch_t is not None:
            changed = await self.ring.wait_change_after(
                self._last_dispatch_t, self.cfg.app_response_timeout_s, client_t=self._last_dispatch_client_t
            )
            moved = self._moved_since_mutation(self._last_posted_client_t)
            if self.completion_trace is not None:
                latest = self.ring.newest()
                newer = latest is not None and self._seq_at_mutation is not None and latest.seq > self._seq_at_mutation
                observation = "changed" if changed is not None or moved else "no_change" if newer else "no_frame"
                self._progress(
                    observation=observation, frame=getattr(latest, "seq", None), baseline=self._seq_at_mutation
                )
            if changed is None and not moved and self._last_mutating_cmd is not None:
                cmd = self._last_mutating_cmd
                if self._last_mutation_was_link and not self._refused_turn:
                    # Accepting a link says nothing about which page the shared view shows.
                    self.feedback.append(
                        "The client accepted the link request. The page may still be loading or on another display. "
                        "Avoid reopening it just because it is missing from the screenshot. If the task needs "
                        "the page and you still cannot see it, use say to ask the user to show it in the shared view."
                    )
                elif cmd.verb == "press" and "return" in cmd.args.get("keys", []):
                    no_change = True
                    self.feedback.append(
                        f"No visible screen change after {cmd.as_written}. "
                        "In web browsers or background mode, Return may not submit the form: "
                        "try clicking the Search or Submit button or focusing the field first."
                    )
                elif self._observing or cmd.verb in ("click", "double", "el_press"):
                    no_change = True
                    self.feedback.append(
                        f"No visible screen change after {cmd.as_written}. "
                        "Verify the target position or try a different control."
                    )
            self._last_mutating_cmd = None
        return no_change

    async def screen_moved(self) -> bool | None:
        """After the last action line that ran: True when a changed frame
        shows it (or one was counted since), False when newer frames came and
        none changed, None when no newer frame came at all (cannot tell).
        Waits at most app_response_timeout_s. Used where nothing else checks
        the screen afterwards: an instant scroll (public benchmark, "scroll
        down" reported done while the page stayed still)."""
        if self._last_dispatch_t is None or self._seq_at_mutation is None:
            return None
        changed = await self.ring.wait_change_after(
            self._last_dispatch_t, self.cfg.app_response_timeout_s, client_t=self._last_dispatch_client_t
        )
        if changed is not None or self._moved_since_mutation(self._last_posted_client_t):
            return True
        newest = self.ring.newest()
        return False if newest is not None and newest.seq > self._seq_at_mutation else None

    def _moved_since_mutation(self, client_t: float | None) -> bool:
        """The ring counted a changed frame since the last click or Return.
        Counted, not timed: a coarse clock (Windows) can stamp the frame that
        shows the change with the input's own time, and a client's frame can
        arrive before the input's acknowledgement.

        With the client's post time (the same client clock as each frame's
        `captured`, as in ring.shows_after), a changed frame captured before
        the input does not count, even when it arrived after the input was
        sent; one captured at the input's own time does."""
        c0 = self._changes_at_mutation
        changes = getattr(self.ring, "changes", 0)
        if c0 is None or changes <= c0:
            return False
        if client_t is None or self._seq_at_mutation is None:
            return True
        new = [f for f in self.ring.latest(1 << 16) if f.changed and f.seq > self._seq_at_mutation]
        if len(new) < changes - c0:
            return True  # some fell out of the ring: their capture time is unknown
        for f in new:
            cap = f.meta.get("captured")
            if not isinstance(cap, (int, float)) or isinstance(cap, bool) or cap >= client_t:
                return True
        return False

    async def _wait_elements(self, frame: Frame, timeout: float = 0.2):
        for_frame = getattr(self.elements, "for_frame", None)
        if callable(for_frame):
            current = for_frame(frame.width, frame.height)
            if current is not None and current.frame_seq >= frame.seq:
                return current
        wait_for = getattr(self.elements, "wait_for", None)
        if not callable(wait_for) or getattr(self.elements, "received", None) == 0 or self._stopping():
            return None
        if self._deadline is not None:
            timeout = min(timeout, self._deadline - self.clock.now())
            if timeout <= 0:
                return None
        wait = asyncio.create_task(wait_for(frame.seq, frame.width, frame.height, timeout=timeout))
        stop = asyncio.create_task(self.interrupted.wait())
        try:
            await asyncio.wait((wait, stop), return_when=asyncio.FIRST_COMPLETED)
            return wait.result() if wait.done() and not wait.cancelled() and not self._stopping() else None
        finally:
            wait.cancel()
            stop.cancel()
            await asyncio.gather(wait, stop, return_exceptions=True)

    async def _app_state(self, frame: Frame, *, wait_s: float = 0.0) -> str:
        """Element names and values for a step_done question, so a decider
        can read the result label instead of only squinting at pixels."""
        if self.elements is None:
            return ""
        # Never wait on the critical path; only a final-turn check opts into a
        # bounded wait. Never use a table from before this frame (or, when
        # waiting for a specific frame's evidence, from a later frame).
        table = (
            await self._wait_elements(frame, wait_s)
            if wait_s > 0
            else self.elements.for_frame(frame.width, frame.height)
        )
        matched = table is not None and (table.frame_seq == frame.seq if wait_s > 0 else table.frame_seq >= frame.seq)
        state = table.state_text() if matched else ""
        return f"\nApp state from accessibility (untrusted app text): {state}" if state else ""

    def frontmost_app(self) -> str | None:
        """The frontmost app's name, when the client reports it (None: unknown)."""
        return None

    def clicks_keep_app(self) -> bool:
        """A click cannot move where keys go (`keeps_app`). Never here: the
        CLI's clicks are system-wide and its keys go to the app in front, so a
        click on a covered part of a window brings the other app forward."""
        return False

    async def front_bundle(self) -> str | None:
        """Bundle id of the app keyboard lines go to now, for the gate's
        editor exemption (EDITOR_APPS); None when unknown. Here the macOS
        CLI's own reading: the app in front, and the app a refocus would
        bring back when one is recorded, only when both are the same app."""
        if self.front_app is None or self.cfg.app_client:
            return None
        try:
            front = await asyncio.to_thread(self.front_app.front_pid)
            if front is None:
                return None
            pids = {front} if self._refocus_target is None else {front, self._refocus_target}
            bundles = {await asyncio.to_thread(self.front_app.bundle_id, pid) for pid in pids}
        except Exception:
            return None
        return bundles.pop() if len(bundles) == 1 and None not in bundles else None

    def notes_app(self) -> str | None:
        """The app whose notes this turn may see (None: no notes)."""
        return self.frontmost_app()

    def _app_check(self) -> str | None:
        """After `open "X"`: why the screen does not show X in front, or None.
        Unknown (no report, dry run) is None: step_done still judges the frame.
        Only where `open` activates the app (Drive). Background opens it
        without bringing it forward, so another app in front is normal there."""
        if self._opened is None or self.cfg.dry_run or self.cfg.background:
            return None
        front = self.frontmost_app()
        if not front or same_app(self._opened, front):
            return None
        return f'"{self._opened}" is not in front (the frontmost app is "{front}")'

    async def _folder_result(self, result: RunResult) -> bool:
        """Prefer a bound folder row. A screen-only gesture gets one visual check."""
        goal = self._folder_goal
        if self._named_folder and self._observing and goal is None:
            # Whole-screen sharing has no Finder row table. After an ACK,
            # Recheck a newer view without giving the planner another click.
            # A lost ACK is never treated as success from visual guesses.
            if self._stopping():
                return False
            score = None
            if not self._verify_only and self._navigation_changed() and self.decider is not None:
                for attempt in (1, 2):
                    score = await self._early_done()
                    self._progress(check="folder_visual", attempt=attempt, frame=self._last_check_seq, score=score)
                    if self._stopping() or self._frames_held_now():
                        score = None
                        break
                    # Selection, animations and a completed navigation can be
                    # distinct frames. A changed view invalidates even a high score.
                    if not any(f.changed and f.seq > self._last_check_seq for f in self.ring.latest(16)):
                        break
                    score = None
            if self._stopping():
                return False
            threshold = self.cfg.early_done_threshold
            if score is not None and threshold is not None and score >= max(threshold, self.cfg.done_threshold):
                result.status, result.summary = "done", "已打开目标文件夹"
            else:
                result.status, result.error = "unverified", "Could not verify the folder transition after the gesture."
            self._progress(check="folder_screen", verified=int(result.status == "done"))
            return True
        if not (goal and self._observing and self.elements and self._seq_at_mutation is not None):
            return False
        if self._stopping():
            result.status, result.summary = "stopped", self.killswitch.reason or "interrupted"
            return True
        if self._frames_held_now() or self._refused_turn:
            return False
        frame = self.ring.newest()
        if not frame or (
            not self._verify_only and (frame.seq <= self._seq_at_mutation or not self._navigation_changed())
        ):
            result.status = "unverified"
            result.error = (
                "No new screen frame after the input."
                if not frame or frame.seq <= self._seq_at_mutation
                else "The directory did not visibly change."
            )
            self._progress(check="folder_unconfirmed")
            return True
        # A frame can precede the AX read, and a navigation animation can
        # produce another frame while that read is in flight.
        # Selection may be visible before navigation. Use one observation
        # budget; a heartbeat never renews it.
        deadline = self.clock.now() + (self.cfg.app_response_timeout_s if self._verify_only else 0.6)
        ax_deadline = deadline
        if self._folder_response_until is not None and not self._verify_only:
            deadline = min(max(deadline, self._folder_response_until), self._trace_start + self.cfg.max_seconds)
        while not self._stopping() and not self._frames_held_now():
            remaining = deadline - self.clock.now()
            if remaining <= 0:
                break
            if self._verify_only and (frame.seq <= self._seq_at_mutation or not self._navigation_changed()):
                frame = await self.ring.wait_for(lambda f, seq=frame.seq: f.seq > seq, remaining)
                if frame is None:
                    break
                continue
            table = await self.elements.wait_for(frame.seq, frame.width, frame.height, timeout=remaining)
            latest = self.ring.newest()
            if latest is None or self._stopping() or self._frames_held_now():
                break
            if self.clock.now() > deadline:
                break
            # A newer frame can arrive during the AX read. Inspect it now,
            # even if the window settles and no further frame ever arrives.
            if latest.seq > frame.seq and (not table or table.frame_seq < latest.seq):
                frame = latest
                continue
            if table and table.frame_seq == latest.seq and self._navigation_changed() and goal.matches(table):
                self._progress(check="folder_transition", frame=latest.seq)
                result.status = "done"
                chinese = self.cfg.language.startswith("zh") or re.search(r"[一-鿿]", self.task)
                result.summary = "已打开目标文件夹" if chinese else "Opened the requested folder."
                return True
            # Only a pending AX read or the same source row can use the
            # remaining response time. A different view gets no extra wait.
            if deadline > ax_deadline and not (
                table
                and table.frame_seq == latest.seq
                and self.table
                and FolderGoal.from_table(self.task, table) == goal
                and goal.same_row(self.table, table)
            ):
                deadline = ax_deadline
            frame = await self.ring.wait_for(
                lambda f, seq=latest.seq: f.seq > seq, max(0.0, deadline - self.clock.now())
            )
            if frame is None:
                break
        if self._stopping():
            result.status, result.summary = "stopped", self.killswitch.reason or "interrupted"
            return True
        if self._frames_held_now():
            return False
        # Do not replay or let a model overrule missing evidence after
        # the exact named folder has already received an open command.
        self._progress(check="folder_unconfirmed")
        result.status, result.error = "unverified", "Could not confirm the requested folder opened."
        return True

    def _navigation_changed(self) -> bool:
        return self._moved_since_mutation(self._last_posted_client_t) and not self._frames_held_now()

    async def _turn_outcome(self, result: RunResult) -> bool:
        """Allow a client with a bound receipt to finish before speculative planning."""
        return False

    async def _early_done(self) -> float | None:
        """step_done about the whole task on the settled frame."""
        if self._frames_held_now():
            return None  # the newest frame may be stale; the turn waits for a fresh one
        frame = self.ring.newest()
        if frame is None:
            return None
        if self._app_check():
            return 0.0
        if self._observing:
            if not self._navigation_changed():
                return 0.0
            self._last_check_seq = frame.seq
        state = await self._app_state(frame, wait_s=self._app_state_wait_s)
        if self._stopping() or self._frames_held_now():
            return None
        answers = await self._decide(
            [dq.step_done()],
            text=f"Task: {self.task}\nExpected effect: everything the task asks for is complete."
            + ("\n" + NAVIGATION_CHECK if self._navigation else "")
            + state,
            images=[frame],
        )
        if not answers or answers[0].probability is None:
            return None
        self.print(f"early step_done p={answers[0].probability:.2f} ({answers[0].latency_ms:.0f} ms)")
        return answers[0].probability

    async def _verify_done(self, summary: str) -> float | None:
        # The caller settled: the done turn may have acted, judge the frame that shows it.
        if why := self._app_check():
            self.print(f"done refused: {why}")
            self._log("done_check", ok=False, reason=why)
            self.feedback.append(f"You wrote done, but {why}. Check the screen and continue, or say what went wrong.")
            return 0.0
        self._verify_held = None
        if self._frames_held_now() and (why := await self._wait_frames()) is not None:
            self.print(f"done not judged: the app is holding screen frames ({why})")
            self._verify_held = why
            return None
        frame = self.ring.newest()
        if frame is None:
            return None
        answers = await self._decide(
            [dq.step_done()],
            text=(
                f"Task: {self.task}\n{NAVIGATION_CHECK}\nUnverified planner report: {quote(summary)}"
                if self._navigation
                else f"Task: {self.task}\nExpected effect: {summary}"
            )
            + await self._app_state(frame),
            images=[frame],
        )
        if not answers or answers[0].probability is None:
            return None
        p = answers[0].probability
        self.print(f"step_done p={p:.2f} ({answers[0].backend}, {answers[0].latency_ms:.0f} ms)")
        return p

    # -------------------------------------------------------------------- run
    async def _release_input(self, why: str) -> None:
        """Return a held mouse to its start before releasing any remaining input."""
        cancelled = None
        if self._held_at is not None or self._moving_back:
            cancelled = await self._let_go_bounded(why)
        released = self.executor.release_all()
        if released:
            self.print(f"released held input: {' '.join(e.describe() for e in released)}")
        if cancelled is not None:
            raise cancelled

    async def run(self, task: str) -> RunResult:
        """Run a task. Held keys and buttons are released however it ends,
        including a cancel (user stop, session closed) or an unexpected error.
        A run that acts holds the acting lock (safety/acting.py) throughout:
        through the deadline, the input release and the watcher drain."""
        with self.acting():
            result = RunResult("max_turns")
            # The CLI has no enclosing session deadline. A single turn can stall
            # during streaming, dispatch or verification, before the next check.
            deadline = asyncio.timeout(self.cfg.max_seconds)
            self._trace_start = self.clock.now()
            self._deadline = self._trace_start + self.cfg.max_seconds
            try:
                async with deadline:
                    result = await self._run(task, result)
            except TimeoutError:
                if not deadline.expired():
                    raise
            finally:
                expired = deadline.expired() or self._out_of_time()
                self._deadline = None
                for w in self._watchers:
                    w.cancel()
                try:
                    await self._release_input("timeout" if expired else f"run ended: {result.status}")
                finally:
                    await asyncio.gather(*self._watchers, return_exceptions=True)
                    self._watchers = []
            if expired:
                # Count finished lines even if a turn never returned its count.
                # A pointer line and its substeps share the same turn and index.
                count = len({(t.turn, t.index) for t in self.timings if t.turn > 0 and not t.extra.get("skipped")})
                # A stop can precede the deadline even if the reader is still
                # closing when the timer fires. Keep the original stop reason.
                if self.killswitch.stopped:
                    result = RunResult(
                        "stopped", self.killswitch.reason or "stopped", turns=result.turns, commands=count
                    )
                else:
                    result = RunResult("timeout", turns=result.turns, commands=count)
            self._progress(status=result.status)
            result.timings = self.timings
            result.progress_actions = list(self._progress_actions[-12:])
            for t in self.timings:
                self._log("timing", **t.to_dict())
            self._log(
                "run_done",
                status=result.status,
                summary=result.summary,
                turns=result.turns,
                commands=result.commands,
                error=result.error,
                base_max_turns=result.base_max_turns,
                extensions=result.extensions,
                stop_detail=result.stop_detail,
            )
            if self.agent_trace_sink is not None:
                from ..agent_trace import emit_agent_trace

                mode = (
                    "guide"
                    if self.cfg.guide
                    else ("dry-run" if self.cfg.dry_run else ("background" if self.cfg.background else "drive"))
                )
                end_fields: dict[str, object] = {
                    "agent": "planner",
                    "task": self._trace_task_id or None,
                    "ev": "turn_end",
                    "mode": mode,
                    "model": getattr(self.provider, "name", None),
                    "turns": result.turns,
                    "cmds": result.commands,
                    "outcome": result.status,
                    "dur_ms": round(max(0.0, (self.clock.now() - self._trace_start) * 1000)),
                }
                if result.status in ("error", "timeout", "stuck", "stopped", "unverified"):
                    end_fields["err"] = result.status
                with suppress(Exception):
                    emit_agent_trace(sink=self.agent_trace_sink, **end_fields)
            return result

    def acting(self):
        """The acting lock when this brain posts real input (not Dry-run or
        Guide); AgentActing when another run holds it."""
        return acting() if not self.cfg.dry_run and not self.cfg.guide else nullcontext()

    async def _run(self, task: str, result: RunResult) -> RunResult:
        self.task = task
        self._planned_folder = None
        self._verify_only = False
        self._folder_response_until = None
        self._observing = False
        # Resolving a visible target is independent of permission to operate it.
        requested_target = navigation_target(task)
        self._folder_request = (
            self.cfg.app_client
            and requested_target is not None
            and (
                resolve_platform(self.cfg.platform) == "macos"
                or (resolve_platform(self.cfg.platform) == "windows" and explorer_target(self.notes_app()))
            )
        )
        self._named_folder = bool(
            resolve_platform(self.cfg.platform) == "macos"
            and self._folder_request
            and requested_target
            and requested_target.endswith("文件夹")
            and requested_target != "文件夹"
        )
        self._navigation = (
            self._folder_request
            and (self.cfg.background or self.cfg.private_drive or self._named_folder)
            and not self.cfg.dry_run
            and not self.cfg.guide
        )
        if self.tasks.active() is None:
            if self.note_task_id is None:
                self.tasks.add(task, activate=True)
            else:
                # Another CLI job may have taken and released the active slot.
                self.tasks.activate(self.note_task_id)
        first = await self.ring.wait_first(timeout=5.0)
        if first is None:
            return RunResult(
                "error",
                error="no frames captured (Screen Recording permission? The Mac app also holds frames while Accessibility is off or a focused password field cannot be hidden)",
            )
        utterance = self.transcript[-1] if self.transcript else task
        await self.ground_target(utterance, self.ring.newest() or first)
        hard_limit = (
            self.cfg.max_turns
            if self.cfg.guide or self.cfg.dry_run
            else max(self.cfg.max_turns, self.cfg.max_turns_hard or self.cfg.max_turns)
        )
        can_auto_extend = hard_limit > self.cfg.max_turns
        early_osc_enabled = (
            not self.cfg.guide
            and not self.cfg.dry_run
            and self.cfg.early_oscillation_limit > 0
            and self.cfg.max_turns > 10
        )
        track_state_history = can_auto_extend or early_osc_enabled
        self._turn_budget = self.cfg.max_turns
        result.base_max_turns = self.cfg.max_turns
        result.extensions = 0
        result.stop_detail = ""
        self._progress_actions = []
        self._task_done_count = 0
        self._oscillation_streak = 0
        self._last_early_checked_turn = 0
        if track_state_history:
            initial_frame = self.ring.newest() or first
            self._state_history = [
                (
                    self._thumb_bytes(initial_frame),
                    self._element_signature(initial_frame),
                    self._app_window_signature(initial_frame),
                )
            ]
        else:
            self._state_history = []
        turn = 0
        reread = False  # this turn was already planned again after an unreadable reply (#1060)
        blip_retried = False  # this turn was already planned again after a model blip
        while turn < self._turn_budget:
            if self.killswitch.stopped:
                result.status = "stopped"
                result.summary = self.killswitch.reason or "stopped"
                break
            if self._out_of_time():
                break
            if self.interrupted.is_set():
                await self._let_go_before_exit("interrupted")
                released = self.executor.release_all()
                if released:
                    self.print(f"released held input: {' '.join(e.describe() for e in released)}")
                self.print("interrupted: waiting for the user to be idle for 1.5 s")
                while self.user_idle and self.user_idle() < 1.5 and not self.killswitch.stopped:
                    await asyncio.sleep(0.1)
                self.interrupted.clear()
                self.feedback.append("The user interrupted; re-check the screen before acting.")
            if (why := await self._wait_frames()) is not None:
                result.status, result.error = "error", f"the app stopped sending the screen: {why}"
                self.print(f"stopped: {result.error}")
                break
            turn += 1
            result.turns = turn
            self._trace_turn = turn
            self._progress(phase="plan", frame=getattr(self.ring.newest(), "seq", None))
            early = None
            early_verified_p: float | None = None
            if (
                self._turn_mutated
                and self._last_early_checked_turn != turn - 1
                and not self._refused_turn  # let the planner act on the refusal before judging completion
                and not self._stroke_capped  # a drawing cut at the stroke limit is not finished
                and self.cfg.early_done_threshold is not None
                and self.decider is not None
                and not self.cfg.dry_run
            ):
                # Overlap: the planner starts on the same frame while step_done
                # judges it; the planner's commands wait for the answer.
                self._held_reply = False
                self._hold = asyncio.Event()
                early = asyncio.create_task(self._early_done())
            self._copied_this_turn = False
            self._turn_mutated = False
            self._inspected = self._showed = self._refused_turn = False
            self._answer_refused = self._guide_reply = False
            self._turn_had_error = False
            self._turn_high_risk = False
            self._turn_strokes = self._stroke_points = 0
            self._stroke_capped = False
            self._turn_verbs = set()
            self._turn_actions, self._turn_points, self._repeat_blocked = [], [], []
            first = self.ring.newest()
            elem_before = self._element_signature(first) if can_auto_extend else None
            app_before = self._app_window_signature(first) if can_auto_extend else None
            actions_before = self._actions_run
            task_done_before = self._task_done_count
            self._turn_frames, self._turn_anchor, self._turn_gap = [first] if first else [], None, False
            self._turn_acted = 0
            self._turn_arrows = []
            changes0 = getattr(self.ring, "changes", None)
            self._model_failed = False
            self._turn_commands = 0
            self._no_line_turn = False
            # _turn hands these to the model and clears them; a turn planned
            # again after a model blip gets them back.
            feedback_before, images_before = list(self.feedback), list(self.extra_images)
            turn_task = asyncio.create_task(self._turn(turn))
            if early is not None:
                try:
                    p = await early
                except BaseException:
                    turn_task.cancel()
                    await asyncio.gather(turn_task, return_exceptions=True)
                    raise
                self._progress(check="early", score=p, threshold=self.cfg.early_done_threshold)
                if p is not None and p >= self.cfg.early_done_threshold:
                    if not self._held_reply or self._stopping():
                        turn_task.cancel()
                        await asyncio.gather(turn_task, return_exceptions=True)
                        self._hold = None
                        if self.killswitch.stopped:
                            result.status, result.summary = "stopped", self.killswitch.reason or "stopped"
                            break
                        if self.interrupted.is_set():
                            continue  # let the normal takeover path re-check the screen
                        self._log("early_done", turn=turn, p=p)
                        result.status, result.verified_p = "done", p
                        result.summary = f"verified complete by step_done (p={p:.2f}) without another planner turn"
                        result.turns -= 1  # that planner turn was abandoned before it acted
                        break
                    early_verified_p = p
                self._hold.set()
                self._hold = None
            try:
                n, stopped = await turn_task
            except Exception as exc:
                if self.killswitch.stopped and self._model_failed and isinstance(exc, ProviderError):
                    # A stop can close the stream before its final marker arrives.
                    result.status, result.summary = "stopped", self.killswitch.reason or "stopped"
                    break
                unreadable = self._model_failed and unreadable_reply(exc)
                # Both failures spend the same turn's single retry.
                may_retry = not (reread or blip_retried or self._turn_commands or self.killswitch.stopped)
                if unreadable and may_retry:
                    # Public #1060: the model server could not read the
                    # reply (Ollama's Qwen tool-call parser) and nothing of
                    # this turn ran, so planning it once more is safe. Once
                    # per turn; a second failure ends the run below.
                    reread = True
                    self.print(f"model reply unreadable ({error_text(exc, limit=200)}); planning this turn once more")
                    self._log("turn_retry", turn=turn, error=error_text(exc, limit=500))
                    self.feedback.append(
                        "Your last reply could not be read by the model server. Answer in plain command "
                        "lines only, one per line, with no XML or tool-call markup."
                    )
                    turn -= 1  # the same turn again
                    continue
                wait = blip_delay(exc) if self._model_failed else None
                if wait is not None and may_retry:
                    # A model blip (busy, a 5xx, a timeout, a dropped stream)
                    # before any line of this turn went to the dispatcher:
                    # nothing ran, so planning the turn once more is safe.
                    # Once per turn; a second failure ends the run below.
                    blip_retried = True
                    self.print(
                        f"model call failed ({error_text(exc, limit=200)}); trying this turn once more in {wait:g} s"
                    )
                    self._log("turn_retry", turn=turn, error=error_text(exc, limit=500), wait_s=wait)
                    await self._blip_sleep(wait)
                    if self.killswitch.stopped:
                        result.status, result.summary = "stopped", self.killswitch.reason or "stopped"
                        break
                    # The failed call took the previous turn's feedback and
                    # extra pictures with it: the same turn gets them again.
                    self.feedback = feedback_before + [f for f in self.feedback if f not in feedback_before]
                    self.extra_images = images_before + self.extra_images
                    turn -= 1  # the same turn again
                    continue
                result.status, result.error = "error", error_text(exc)
                if self._model_failed and (step := next_step(exc)):
                    tried = " after one retry" if blip_retried or reread else ""
                    result.error = f"{step} (the model call failed{tried}: {error_text(exc, limit=200)})"
                if unreadable and reread:
                    result.error = (
                        "the model server could not read the model's reply twice in a row, so the task "
                        f"stopped ({error_text(exc, limit=200)}). Try again, or pick another model."
                    )
                if self._model_failed:
                    result.failed_model = str(getattr(self.provider, "name", "") or "the model")[:80]
                break
            reread = blip_retried = False
            result.commands += n
            if self.killswitch.stopped:  # also when a line stopped it after the stream ended
                result.status, result.summary = "stopped", self.killswitch.reason or "stopped"
                break
            if self._folder_issue:
                result.status = "unverified"
                result.error = (
                    "The shared list is incomplete. Narrow the list and try again."
                    if self._folder_issue == "table_truncated"
                    else "More than one folder could match. Show a unique folder and try again."
                )
                break
            if await self._turn_outcome(result):
                break
            if self._navigation and self._planned_folder and not self._observing and not self._stopping():
                # A preliminary click can select a row without entering it.
                # Check any actual effect at the end of the batch so a following
                # Command-O in the same turn is still allowed.
                if self._turn_mutated and self._last_mutating_cmd is not None:
                    self._folder_goal = self._planned_folder
                    self._observing = True
                elif self._done_summary is not None:
                    self._progress(check="folder_no_input")
                    result.status, result.error = "unverified", "No evidence of opening the requested folder."
                    break
            if self._directory_lines and self._asked():
                result.status, result.summary = "asked", self.said[-1]
                break
            if self._directory_lines and self._navigation and not self._observing:
                result.status, result.error = "unverified", "Could not confirm the directory gesture."
                break
            if self._demo_lines or (self._directory_lines and not self._navigation and not self._asked()):
                # A preview is verified by acknowledgement, never by waiting
                # for a change to an app we deliberately did not operate.
                steps = [t for t in self.timings if t.turn == turn]
                if (
                    self._stopping()
                    or len(steps) != len(self._directory_lines or self._demo_lines)
                    or any(
                        t.extra.get("error") or t.extra.get("skipped") or t.extra.get("verdict") == "deny"
                        for t in steps
                    )
                ):
                    result.status, result.error = "unverified", "Could not confirm the folder demonstration."
                else:
                    result.status = "done"
                    result.summary = self._done_summary or " ".join(self.said[-1:])
                    self._progress(check="folder_guide" if self.cfg.guide else "folder_preview")
                break
            if self._verify_only:
                # Never ask the planner to replay an input whose effect is unknown.
                if not await self._folder_result(result):
                    if self._stopping():
                        result.status, result.summary = "stopped", self.killswitch.reason or "interrupted"
                    else:
                        result.status, result.error = "unverified", "Could not verify the requested directory."
                break
            # A note, wait or clear may run even when the answer cannot be shown.
            showed = self._guide_reply if self._answer_refused else self._showed
            if self.cfg.guide and showed and (self._done_summary is not None or not self._inspected):
                # Answered (or nothing more to look at): the user acts next.
                # Nothing changed on screen, so there is nothing to verify.
                # A turn whose lines were all refused gets another turn, with
                # the refusals as feedback.
                result.status = "done"
                result.summary = self._done_summary or " ".join(self.said[-2:]) or "answered"
                break
            if self._done_summary is None and self._asked():
                # The model needs the user (the prompt says: use say). Another
                # turn would only ask again on the same screen; the user
                # answers with a new request.
                result.status, result.summary = "asked", self.said[-1]
                self._log("asked", turn=turn, said=self.said[-1])
                break
            if self._done_summary is not None:
                summary = self._done_summary
                acted = self._last_mutating_cmd is not None
                # A held answer did not change the frame that step_done just verified.
                if self._turn_mutated:
                    early_verified_p = None
                unchanged = early_verified_p is None and (self.cfg.verify_done or acted) and await self._settle()
                if await self._folder_result(result):
                    break
                if unchanged:
                    # The done turn's own action changed nothing on screen
                    # (public #624): that is not done, whatever the summary says.
                    self.print("done refused: the last action changed nothing on screen")
                    self._log("done_check", ok=False, reason="no visible change after the last action")
                    if self._copied_this_turn:
                        # A retry could write the clipboard again, in either command order.
                        result.status, result.summary = "unverified", summary
                        result.error = "the picture was copied, but the last input changed nothing on screen"
                        break
                    self.feedback.append(
                        "You wrote done, but your last action changed nothing on screen, so it did not take "
                        "effect. If the task was already complete before it, reply with done alone; "
                        "otherwise try another way."
                    )
                    if self._after_repeat(changes0, result):
                        break
                    if turn < self._turn_budget:
                        self._done_summary = None
                        continue
                    result.status, result.summary = "unverified", summary
                    result.error = "model said done but its last action changed nothing on screen (no turns left)"
                    break
                p = early_verified_p
                if self._observing and not self._navigation_changed():
                    result.status, result.error = "unverified", "No visible navigation after the input."
                    break
                if p is None and self.cfg.verify_done:
                    p = await self._verify_done(summary)
                    self._progress(check="explicit", score=p, threshold=self.cfg.done_threshold)
                result.verified_p = p
                if self.cfg.verify_done and not self.cfg.dry_run and p is None:
                    # The action may have succeeded. A missing verdict is no reason to repeat it.
                    result.status, result.summary = "unverified", summary
                    result.error = (
                        f"model said done but the app held the screen until the deadline ({self._verify_held}), "
                        "so it was not checked"
                        if self._verify_held
                        else "model said done but step_done returned no verdict"
                    )
                    break
                if p is not None and p < self.cfg.done_threshold:
                    if self._copied_this_turn:
                        result.status, result.summary = "unverified", summary
                        result.error = "the picture was copied, but the task could not be verified"
                        break
                    # Verification already waited for the screen. Count this
                    # attempt before a retry, including a skipped last turn.
                    if not self.cfg.dry_run and self._after_repeat(changes0, result):
                        break
                    if not self.cfg.dry_run and turn < self._turn_budget:
                        self.print(f"not done yet: step_done p={p:.2f} < {self.cfg.done_threshold}, continuing")
                        self.feedback.append(
                            f"Verifier thinks the task is not done yet (p={p:.2f}). Check the screen and continue."
                        )
                        self._done_summary = None
                        continue
                    why = "dry-run: the screen never changes" if self.cfg.dry_run else "no turns left"
                    result.status = "unverified"
                    result.summary = summary
                    result.error = (
                        f"model said done but step_done p={p:.2f} < {self.cfg.done_threshold} "
                        f"(the latest screenshot does not show the claimed effect; {why})"
                    )
                    break
                result.status, result.summary = "done", summary
                break
            # Let the screen react before the next observation.
            await self._settle()
            if await self._folder_result(result):
                break
            if self._observing and self._turn_verbs == {"wait"} and not self._stopping():
                # Recheck a delayed transition even when this turn had no
                # mutating command. Heartbeats do not justify more planning.
                fresh = any(f.changed and f.seq > self._last_check_seq for f in self.ring.latest(16))
                if fresh and self._navigation_changed():
                    self._turn_mutated = True
                else:
                    result.status, result.error = "unverified", "No new evidence of navigation while waiting."
                    break
            if self._after_repeat(changes0, result):
                break
            frame_after = self.ring.newest() if track_state_history else None
            elem_after = None
            app_after = None
            thumb_after = None
            if track_state_history:
                table_after = (
                    await self._wait_elements(frame_after, 0.2)
                    if can_auto_extend and frame_after is not None and turn >= self._turn_budget
                    else None
                )
                if self.killswitch.stopped:
                    result.status, result.summary = "stopped", self.killswitch.reason or "stopped"
                    break
                elem_after = self._element_signature(frame_after, table=table_after)
                app_after = self._app_window_signature(frame_after)
                thumb_after = self._thumb_bytes(frame_after)
            if early_osc_enabled and turn < self._turn_budget and self._turn_mutated:
                if self._task_done_count > task_done_before:
                    self._oscillation_streak = 0
                elif self._revisited_earlier_state(thumb_after, elem_after, app_after):
                    self._oscillation_streak += 1
                    if self._oscillation_streak >= self.cfg.early_oscillation_limit:
                        result.status = "stuck"
                        result.stop_detail = "oscillation"
                        result.error = (
                            f"Stopped after {turn} turns: screen state oscillated between previous views "
                            "without new progress."
                        )
                        self._log("oscillation_halt", turn=turn, streak=self._oscillation_streak)
                        self._progress(stuck="oscillation", streak=self._oscillation_streak)
                        break
                    self.feedback.append(
                        "The screen returned to an earlier state without new progress. "
                        "Do not repeat the same back-and-forth loop; try a different path or ask the user."
                    )
                else:
                    self._oscillation_streak = 0
            if turn >= self._turn_budget:
                # Before terminating with max_turns (or spending an extra turn
                # beyond the soft limit), run one read-only completion check on
                # the settled screen when the final turn acted without `done`.
                if (
                    self._turn_mutated
                    and not self._refused_turn
                    and not self._stroke_capped
                    and not self._stopping()
                    and not self._out_of_time()
                    and self.cfg.early_done_threshold is not None
                    and self.decider is not None
                    and not self.cfg.dry_run
                    and not self.cfg.guide
                ):
                    self._app_state_wait_s = 0.0 if can_auto_extend else 0.2
                    try:
                        p = await self._early_done()
                    finally:
                        self._app_state_wait_s = 0.0
                    self._last_early_checked_turn = turn
                    self._progress(check="last_turn", score=p, threshold=self.cfg.early_done_threshold)
                    if self.killswitch.stopped:
                        result.status, result.summary = "stopped", self.killswitch.reason or "stopped"
                        break
                    if p is not None and p >= self.cfg.early_done_threshold:
                        self._log("last_turn_done", turn=turn, p=p)
                        result.status, result.verified_p = "done", p
                        result.summary = f"verified complete by step_done (p={p:.2f}) after final turn"
                        break
                if self._turn_budget < hard_limit:
                    can_extend, reason = await self._assess_extension(
                        actions_before=actions_before,
                        changes0=changes0,
                        frame_before=first,
                        elem_before=elem_before,
                        app_before=app_before,
                        task_done_before=task_done_before,
                        thumb_after=thumb_after,
                        elem_after=elem_after,
                        app_after=app_after,
                        frame_after=frame_after,
                    )
                    if can_extend:
                        self._turn_budget += 1
                        result.extensions += 1
                        self._log(
                            "turn_extended",
                            turn=turn,
                            budget=self._turn_budget,
                            hard_limit=hard_limit,
                            reason=reason,
                        )
                        self._progress(extended=result.extensions, budget=self._turn_budget, reason=reason)
                    else:
                        result.stop_detail = reason
                        self._log(
                            "turn_extend_denied",
                            turn=turn,
                            budget=self._turn_budget,
                            hard_limit=hard_limit,
                            reason=reason,
                        )
                        self._progress(extend_denied=reason)
                elif hard_limit > self.cfg.max_turns:
                    result.stop_detail = "hard_limit"
            if track_state_history:
                self._state_history = (self._state_history + [(thumb_after, elem_after, app_after)])[
                    -OSCILLATION_HISTORY_LIMIT:
                ]
        return result


def timing_table(timings: list[ActionTiming]) -> str:
    cols = ["observation", "transport", "inference", "line", "dispatch", "app_response", "feedback", "total"]
    short = ["obs", "net", "inf", "line", "disp", "app", "fb", "total"]
    head = pad("#", 5, ">") + "  " + pad("command", 34) + "".join(pad(s, 7, ">") for s in short)
    rows = [head, "-" * len(head)]
    for t in timings:
        if isinstance(t.extra, dict) and t.extra.get("repeat_skipped") is True:
            # The repeat guard timed its refusal. No input went to the client (#2404).
            t = replace(t, command=f"[skipped repeat] {t.command}", dispatched_t=None, app_response_t=None)
        c = t.clocks()
        cells = "".join(pad("-" if c[k] is None else f"{c[k]:.0f}", 7, ">") for k in cols)
        # By columns, not characters: a CJK command is twice as wide as it is
        # long, and cutting it by length pushes every number out of its column.
        cmd = pad(truncate(t.command, 34), 34)
        rows.append(pad(f"{t.turn}.{t.index}", 5) + "  " + cmd + cells)
    return "\n".join(rows)
