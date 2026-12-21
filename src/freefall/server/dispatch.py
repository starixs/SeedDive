"""Per-run bridge from the streaming planner to an acknowledging client."""

import base64
import asyncio
import math
import os
import unicodedata
import uuid
from asyncio import CancelledError, current_task
from contextlib import contextmanager, suppress
from io import BytesIO

from PIL import Image
from .. import draw
from ..act.quartz import DryRunBackend
from ..act.executor import Executor, ExecResult
from ..brain.loop import STOPPED_BEFORE_SEND, Brain
from ..clock import ActionTiming
from ..commands import (
    COORD_VERBS,
    ELEMENT_REF_VERBS,
    GUIDE_VERBS,
    MUTATING,
    SHOW_VERBS,
    Command,
    describe_command,
    parse_line,
)
from ..elements import MAX_TEXT, ElementTable, _clean_text
from ..platforms import resolve_platform
from ..act.keys import normalize_key
from ..safety.gate import AX_FOCUS_FAILED, MODIFIER_KEYS, SafetyGate, _unside
from ..tasks.routines import Recording
from .display_stream import AnswerView


def requires_display_target(cmd: Command) -> bool:
    # A plain written answer uses the client's answer card without pointing
    # at any pixels. Positioned answers and element anchors still need a target.
    if cmd.verb == "answer" and "x" not in cmd.args and "y" not in cmd.args:
        return False
    return cmd.verb in MUTATING | COORD_VERBS | SHOW_VERBS | {"inspect"}


def _plain_reply(cmd: Command) -> bool:
    return cmd.verb in {"say", "answer", "done"} and not requires_display_target(cmd)


def target(cmd, frame):
    if cmd.verb in ELEMENT_REF_VERBS:
        el = cmd.args["element"]
        return dict(x=el["x"] + el["w"] // 2, y=el["y"] + el["h"] // 2, display=frame.meta.get("display", 0))
    if cmd.verb not in COORD_VERBS:
        return None
    a = cmd.args
    return dict(
        x=a.get("x", a.get("x1")),
        y=a.get("y", a.get("y1")),
        display=frame.meta.get("display", 0),
    )


CLIPBOARD_NOTICE = "I copied a picture to your clipboard. It replaced what you had copied before."

# Windows Drive types one character per SendInput call with a 15 ms pause
# (keys.rs TYPE_GAP_MS, public #939, #1129): 1,000 characters take about 15 s,
# inside the 30 s the brain waits for a command. A longer line is refused here
# before it gets a command id, and the model is told to split it.
WINDOWS_DRIVE_TYPE_CHARS = 1_000


def type_too_long(cmd: Command, mode: str, platform: str | None) -> str | None:
    """The refusal for a Windows Drive `type` line over
    WINDOWS_DRIVE_TYPE_CHARS characters, else None."""
    if cmd.verb != "type" or mode != "drive" or resolve_platform(platform) != "windows":
        return None
    n = len(cmd.args.get("text", ""))
    if n <= WINDOWS_DRIVE_TYPE_CHARS:
        return None
    return (
        f"type of {n} characters refused: Windows Drive types at most {WINDOWS_DRIVE_TYPE_CHARS} "
        f"characters in one type line. Nothing was typed. Split the text into type lines of at most "
        f"{WINDOWS_DRIVE_TYPE_CHARS} characters each."
    )


def crop_png(frame, a):
    """`copy X Y W H`: that region of `frame` as a base64 PNG with its size,
    clipped to the frame, or None when nothing of it is inside."""
    try:
        img = Image.open(BytesIO(frame.jpeg))
        box = (max(0, a["x"]), max(0, a["y"]), min(img.width, a["x"] + a["w"]), min(img.height, a["y"] + a["h"]))
        if box[2] - box[0] < 2 or box[3] - box[1] < 2:
            return None
        crop = img.crop(box).convert("RGB")
        buf = BytesIO()
        crop.save(buf, "PNG")
    except Exception:
        return None
    return dict(png=base64.b64encode(buf.getvalue()).decode("ascii"), width=crop.width, height=crop.height)


# Coordinate lines that post no input and read the turn's own frame (the
# brain crops inspect's zoom from it before the client runs the line): a
# screen that changed since cannot make them act on the wrong thing.
READS_ITS_FRAME = frozenset({"inspect"})


def stale(cmd, frame, latest, now):
    if cmd.verb in ELEMENT_REF_VERBS:
        return False  # the client re-reads the element itself before acting
    if cmd.verb in READS_ITS_FRAME:
        return False  # posts no input; its zoom comes from the turn's own frame (public #938)
    point = target(cmd, frame)
    if not point or latest is frame or now - frame.t <= 1.5:
        return False
    if (frame.width, frame.height, frame.meta.get("display")) != (
        latest.width,
        latest.height,
        latest.meta.get("display"),
    ):
        return True
    if frame.jpeg == latest.jpeg:
        return False
    x, y = point["x"], point["y"]
    u, v = cmd.args.get("x2", x), cmd.args.get("y2", y)
    box = (min(x, u) - 8, min(y, v) - 8, max(x, u) + 9, max(y, v) + 9)

    def pixels(f):
        with Image.open(BytesIO(f.jpeg)) as im:
            return im.crop(box).tobytes()

    return pixels(frame) != pixels(latest)


def _reported_name(name: str) -> str:
    """A client's held-key name as the gate names it: mouse_left -> mouse,
    ctrl -> control, alt -> option, win -> cmd, rightctrl -> control. A name
    normalize_key does not know stays as sent, lowercased."""
    k = name.strip().lower()
    if k.startswith("mouse"):
        return "mouse"
    return _unside(normalize_key(k) or k)


class WireGate(SafetyGate):
    def __init__(self, session, decider, *, direct=False):
        self.s = session
        self.direct = direct
        cfg = session.cfg
        live = session.mode != "dry-run"
        super().__init__(
            decider,
            live=live,
            confirm=self.ask,
            threshold=cfg.risk_threshold,
            timeout_s=cfg.risk_timeout_s,
            mode="off" if direct else "mutating" if live else cfg.risk_check,
            confirmations=not direct and getattr(session, "confirmations", True),
            platform=getattr(session, "platform", None),
            fast_path=cfg.risk_fast_path,
        )

        self.held = session.held
        self.line = session.typed_line
        self.unverified_target: Command | None = None

    def reported_held(self) -> set[str]:
        """Keys the client says are down (client.state `held`), named as the
        gate names them (mouse_left is the mouse). The Windows and Linux
        clients send ctrl, alt and win, the gate's rules say control, option
        and cmd, so each name goes through normalize_key and loses its side
        (rightctrl is control). A report the gate cannot read counts as every
        modifier held."""
        names = self.s.state.get("held") or []
        if not isinstance(names, list) or not all(isinstance(k, str) for k in names):
            return set(MODIFIER_KEYS)
        return {_reported_name(k) for k in names}

    # The gate's own held set holds only keys it approved; the client
    # reports what is really down. After a desync (a reconnect with cmd
    # still down, the set cleared on Paused or Listening) either can miss a
    # key, so a key either one holds counts: `press delete` under a reported
    # cmd asks like `press cmd+delete`.
    def held_keys(self, held=()):
        return super().held_keys(set(held) | self.reported_held())

    def mouse_held(self, held=()):
        return super().mouse_held(set(held) | self.reported_held())

    async def ask(self, cmd, verdict):
        s = self.s
        key = uuid.uuid4().hex
        await s.label("Waiting for you")
        # A floor on the target names what the line lands on: `press space
        # (button "Delete selected")`, `press #2 (button "OK" in dialog ...)`.
        target = (
            verdict.reason.removeprefix("target is ")
            if verdict.reason.startswith("target is ")
            else (verdict.reason if verdict.reason.startswith("the focused element") else "")
        )
        what = f"{cmd.raw} ({target})" if target else describe_command(cmd)
        approved = await s.request(
            key,
            "confirm.request",
            60,
            confirm_id=key,
            cmd_id=s.cmd_id,
            summary=what + (" (held: " + ", ".join(sorted(self.held)) + ")" if self.held else ""),
            countdown_s=60,
        )
        await s.label("Working")
        return approved is True

    def ordered_verdict(self, cmd, v):
        v = super().ordered_verdict(cmd, v)
        if self.direct and v.action == "confirm":
            v.action = "allow"
        return v

    async def finalize(self, cmd, v):
        v = self.ordered_verdict(cmd, v)
        if self.direct:
            return await super().finalize(cmd, v)
        if cmd is self.unverified_target and self.confirmations and v.action == "allow":
            v.action, v.reason = "confirm", "target is unverified because the app's safety information is out of date"
        s = self.s
        await s.emit(
            "computer.safety.finished",
            cmd_id=s.cmd_id,
            outcome="block" if v.action == "deny" else v.action,
            risk=v.risk,
            reason=v.reason,
        )
        return await super().finalize(cmd, v)


class DryRunOnly(ValueError):
    """A scripted (fake:) planner asked to act outside dry-run."""

    MESSAGE = (
        "The Demo model is scripted and runs in dry-run only. "
        "Switch to Dry-run, or pick a real model for Background or Drive."
    )

    def __init__(self, message: str = MESSAGE):
        super().__init__(message)


# How the apps name each keyed vendor (Settings > Models).
VENDOR_NAMES = {
    "openrouter": "OpenRouter",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "gemini": "Gemini",
    "ark": "Doubao",
    "raixis": "Raixis",
    "deepseek": "DeepSeek",
    "vercel": "Vercel AI Gateway",
    "typesafe": "Typesafe",
}


class MissingKey(ValueError):
    """The chosen model needs an API key (or Raixis sign-in) that is not set (code `missing_key`).

    The message leads with "No key for <provider>." so it survives the Mac
    overlay's 40 characters."""

    def __init__(self, vendor: str, env: str, platform: str | None = None):
        """`platform`: the client's, from session.create (the Mac app sends none)."""
        self.vendor, self.env = vendor, env
        if vendor == "raixis":
            if os.environ.get("FREEFALL_APP_KEYS") is not None:
                super().__init__("Not signed in to Raixis. Sign in in Settings > Models or run `stardive login`.")
            else:
                super().__init__("Not signed in to Raixis. Run `stardive login` to sign in.")
            return
        name = VENDOR_NAMES.get(vendor, vendor)
        if os.environ.get("FREEFALL_APP_KEYS") is not None:
            # StarDive.app started this brain (cli.APP_KEYS_ENV) and strips
            # inherited keys from it: a variable would never reach it.
            super().__init__(f"No key for {name}. Paste it in Settings > Models.")
        elif platform == "windows":
            # The Windows client has no settings screen. The brain keeps the
            # user's environment, and setx keeps the key for every later start.
            super().__init__(f"No key for {name}. Run setx {env} <your key> in a terminal, then start StarDive again.")
        elif platform == "linux":
            super().__init__(f"No key for {name}. Run export {env}=<your key>, then start StarDive from that terminal.")
        else:
            super().__init__(f"No key for {name}. Add it in Settings > Models, or export {env}=<your key>.")


SCRIPTED_VENDORS = {"fake"}


def scripted(spec: str | None) -> bool:
    """True for providers that replay a fixed script instead of looking at the screen."""
    return (spec or "").partition(":")[0].strip().lower() in SCRIPTED_VENDORS


def _field_id(field: dict) -> str | None:
    """Match the table's identifier cleaning. An id at the cap may be truncated."""
    raw = field.get("id")
    if not isinstance(raw, str) or len(raw) >= MAX_TEXT or not raw.isprintable():
        return None
    name = _clean_text(raw)
    return unicodedata.normalize("NFC", name) if name else None


def _type_source(cmd: Command, table: ElementTable | None) -> ElementTable | None:
    """A reused table id cannot bind a missing or replaced field."""
    if table is None or table.truncated or table.table != cmd.args["table"]:
        return None
    target = table.get(cmd.args["el"])
    return table if target is not None and target is cmd.args["element"] else None


def _wrong_typed_field(cmd: Command, table: ElementTable | None, observed: object) -> bool:
    """Only a native AX setter identifies the field it wrote. Never compare values."""
    if table is None:
        return False
    if not isinstance(observed, dict) or observed.get("via") not in ("ax-insert", "ax-value"):
        return False
    target = cmd.args["element"]
    role = target["role"]
    if role not in ("AXTextField", "AXSearchField", "AXTextArea") or observed.get("role") != role:
        return False
    if observed.get("subrole") or observed.get("truncated"):
        return False
    expected, actual = _field_id(target), _field_id(observed)
    if not expected or not actual or expected == actual:
        return False
    ids = [_field_id(el) for el in table.elements.values() if el["role"] == role]
    return ids.count(expected) == ids.count(actual) == 1


class WireSink(Executor):
    def __init__(self, session, scripted=False):
        super().__init__(DryRunBackend(), session.clock)
        self.s = session
        # Set when a scripted planner drives this sink: its lines never leave dry-run.
        self.scripted = scripted
        self.clipboard_said = False
        self._type_retry: tuple[str, int, ElementTable] | None = None
        # The brain's stop check (SessionBrain sets it): asked again after the
        # last await before a line is posted.
        self.stopping = lambda: False
        self.releasing = lambda: False
        self.live_action = None
        self.display_read_only = False
        self.display_request = None
        self.display_versions: dict[int, int] = {}
        self.answer_views: dict[int, AnswerView] = {}
        self.answer_cutoff = None
        self.only_replies = True

    async def execute(self, cmd, frame):
        s = self.s
        # Only a Background field write can use the proof. Even a refused line expires it.
        check_field = cmd.verb == "el_type" and s.mode == "background" and bool(s.target_app)
        retry = self._type_retry if check_field else None
        self._type_retry = None
        if self.scripted and not s.scripted_ok(s.mode):
            return ExecResult(cmd, error="dry_run_only")
        if s.mode == "guide" and cmd.verb not in GUIDE_VERBS:
            # The brain refuses these first; this holds even if a caller skips it.
            return ExecResult(cmd, error="guide_mode: Guide never acts")
        linked = self.display_request is not None
        if linked and not _plain_reply(cmd):
            self.only_replies = False
        if self.display_read_only and requires_display_target(cmd):
            return ExecResult(cmd, error="read_only_display")
        if cmd.verb in MUTATING and cmd.verb != "scroll":
            # "again" repeats a scroll only while nothing else has gone out
            # since: after a click, key or typed text (even one that failed)
            # the old scroll is no longer what the user is looking at.
            s.last_scroll = None
        if cmd.verb == "say" and not linked:
            await s.emit("say", text=cmd.args["text"])
        if cmd.verb == "task":
            await s.publish_tasks()
        if s.local:
            if self.live_action and cmd.verb != "release" and not await self.live_action.check_target(cmd):
                return ExecResult(cmd, error="stale_target")
            s.sent_cmd_id = s.cmd_id  # runs here, in the brain: not withdrawn
            res = await super().execute(cmd, frame)
            if self.live_action and res.error is None:
                self.live_action.acknowledged(cmd)
            if cmd.verb == "scroll" and res.error is None:
                s.last_scroll = (s.clock.now(), cmd.args["dx"], cmd.args["dy"])
            return res
        s.validate_mode(s.mode)
        if stale(cmd, frame, s.ring.newest(), s.clock.now()):
            return ExecResult(cmd, error="stale_target")
        if getattr(s, "desktop", None) and not self.stopping():
            if cmd.verb in draw.ALL_DRAW_VERBS or cmd.verb in {"point_at", "el_point"}:
                shown = await s.desktop.show(s, cmd, frame)
                return ExecResult(cmd, posted_t=s.clock.now(), error=None if shown else "drawing unavailable")
            # Never send typed content, field values or raw command strings to the history.
            s.desktop.send("step", verb=cmd.verb, point=target(cmd, frame), surface=s.desktop.surface(s, frame))
        if cmd.verb == "inspect":
            await s.emit("ink.draw", shape="rect", params=cmd.args, color="#4285ff", ttl_ms=1200)
        item = dict(
            cmd_id=s.cmd_id,
            line=cmd.raw,
            seq=frame.seq,
            frame_seq=frame.seq,
            mode=s.mode,
        )
        if point := target(cmd, frame):
            item["target"] = point
        if cmd.verb == "copy":
            # The picture is cut from the frame the model looked at, so it is
            # exactly what it asked for and nothing the client did not send.
            image = crop_png(frame, cmd.args)
            if image is None:
                return ExecResult(cmd, error="bad_command: nothing to copy in that region")
            item["image"] = image
        if cmd.verb in ELEMENT_REF_VERBS:
            if cmd.args.get("table") is None:
                return ExecResult(cmd, error="no element table")
            # The client resolves #N in this table and re-reads the element.
            item["element"] = dict(table=cmd.args["table"], n=cmd.args["el"])
            if cmd.args.get("ax_only"):
                # The line took the gate's fast path: no click or keys at the
                # element's centre if AX focus fails (ax_focus_failed).
                item["ax_only"] = True
        # A new table can arrive before the acknowledgement. Only the one
        # that supplied this command's element can identify a different field.
        typed_table = None
        if check_field:
            # The AX-only attempt is a shallow copy of the command. Its
            # fallback may have a new wire id but uses the same source element.
            if retry and not item.get("ax_only") and retry[:2] == (s.target_app, frame.seq):
                typed_table = _type_source(cmd, retry[2])
            if typed_table is None:
                typed_table = _type_source(cmd, s.elements.for_frame(frame.width, frame.height))
        decided = s.clock.now()
        await s.label("Working")
        action = self.live_action if cmd.verb != "release" and not self.releasing() else None
        if action and not await action.check_target(cmd):
            return ExecResult(cmd, error="stale_target")
        if action and cmd.verb == "type" and action.after_click:
            item["after_click"] = action.after_click
        if action and "target" in item and action.verified_through is not None:
            # After confirmation, the Mac checks its own 1.5 s dispatch
            # deadline from the last verified mapping. Coordinates and the
            # model's source VIEW never move to an unchecked newer frame.
            item["seq"] = item["frame_seq"] = action.verified_through.seq
        if self.stopping():
            # A stop or interrupt landed while the label went out: post nothing.
            return ExecResult(cmd, error=STOPPED_BEFORE_SEND)
        if cmd.verb != "release" and not self.releasing() and s.frame_hold(frame) is not None:
            # Input never crosses a hold. For an answer-only turn we may
            # verify a fresh set of already masked views for reading only.
            if not (
                linked
                and self.only_replies
                and not action
                and s.display_inbox
                and s.cfg.frames_per_turn == 1
                and -1 not in self.display_versions.values()
            ):
                return ExecResult(
                    cmd, error="display_answer_changed" if linked and self.only_replies else s.held_message()
                )
            fresh = await s.display_inbox.recheck_answer(s, frame, self.answer_views, self.answer_cutoff)
            if self.stopping():
                return ExecResult(cmd, error=STOPPED_BEFORE_SEND)
            if fresh is None:
                return ExecResult(cmd, error="display_answer_changed")
            frame = fresh
            item["seq"] = item["frame_seq"] = fresh.seq
        if (
            self.display_versions
            and cmd.verb in MUTATING
            and (not s.display_inbox or not s.display_inbox.still_current(self.display_versions, s.clock.now()))
        ):
            return ExecResult(cmd, error="stale_target: reread the changed or missing reference screen")
        s.sent_cmd_id = s.cmd_id
        if action:
            sent_at = s.clock.now()
            serial = s.serial
            action.trace_command("dispatch", cmd, serial)
        reply = await s.request(s.cmd_id, "computer.commands", 30, cmds=[item])
        if action:
            if reply:
                action.agent.timing.sample("action_ack", s.clock.now() - sent_at)
            phase = "no_ack" if not reply else "ack" if reply.get("ok") is True else "failed"
            action.trace_command(phase, cmd, serial, reply=reply)
        if not reply or reply.get("ok") is not True:
            error = (reply or {}).get("error") or "no acknowledgement"
            if typed_table and item.get("ax_only") and isinstance(error, str) and error.startswith(AX_FOCUS_FAILED):
                self._type_retry = (s.target_app, frame.seq, typed_table)
            return ExecResult(cmd, error=error)
        if linked and cmd.verb == "say":
            # Do not expose even the first line before the desktop receipt.
            if self.stopping() or s.stopping or s._closed:
                return ExecResult(cmd, error=STOPPED_BEFORE_SEND)
            if s.frame_hold(frame) is not None:
                return ExecResult(cmd, error="display_answer_changed")
            await s.emit("say", text=cmd.args["text"])
        observed = reply.get("observed")
        if _wrong_typed_field(cmd, typed_table, observed):
            # Text may already have landed elsewhere. Never retry as a stale target.
            return ExecResult(cmd, error="type_target_mismatch")
        if cmd.verb in MUTATING:
            acked = s.clock.now()
            s.acted.append((acked, cmd.verb, cmd.raw))
            s.action_times.append(
                dict(
                    line=cmd.raw,
                    frame_t=frame.t,
                    decided_t=decided,
                    posted_t=client_to_session(reply.get("at"), s.ring.newest()),
                    acked_t=acked,
                )
            )
            if (
                getattr(s, "desktop", None)
                and s.mode in {"background", "drive"}
                and cmd.verb not in {"hold", "release"}
            ):
                delay = {"0": 0.65, "1": 0.2}.get(os.getenv("STARDIVE_PACE"), 0)
                if delay:
                    await asyncio.sleep(delay)
        if cmd.verb == "copy" and s.mode != "dry-run" and not self.clipboard_said:
            # The picture replaced whatever the user had copied: say so, once per task.
            self.clipboard_said = True
            await s.emit("say", text=CLIPBOARD_NOTICE)
        if cmd.verb == "scroll":  # "again" / "a little more" repeat it (instant.py)
            s.last_scroll = (s.clock.now(), cmd.args["dx"], cmd.args["dy"])
        at = reply.get("at")
        client_t = (
            float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) and math.isfinite(at) else None
        )
        result = ExecResult(cmd, posted_t=s.clock.now(), posted_client_t=client_t)
        if cmd.verb == "open" and isinstance(observed, dict) and observed.get("open") in OPEN_KINDS:
            result.opened_kind = observed["open"]
        if cmd.verb == "open" and s.mode == "drive" and isinstance(observed, dict):
            display = observed.get("opened_app")
            if isinstance(display, str) and display.isprintable() and len(display) <= 256:
                result.opened_app = display
        if action:
            bound = s.mode == "background" and isinstance(observed, dict) and observed.get("text_target") == "bound"
            bundle = observed.get("opened_bundle") if isinstance(observed, dict) else None
            action.acknowledged(
                cmd,
                opened_app=result.opened_app,
                opened_bundle=bundle if isinstance(bundle, str) and 0 < len(bundle) <= 256 else None,
                text_target=item["cmd_id"] if bound else None,
                posted_client_t=result.posted_client_t,
            )
        return result


# Client refusals the planner can work around. Nothing was posted for any of
# them, so another turn is safe. A safety denial, a failed post or anything
# unknown still stops the task, and so does every refusal in Drive mode, where
# the real pointer and keyboard are in play.
# What a client's `observed.open` may say an `open` opened (docs/PROTOCOL.md).
OPEN_KINDS = frozenset({"app", "folder", "url", "draft"})

RECOVERY_HINTS = {
    "no_target_app": 'no app is receiving input yet. Write open "App name" for the app you need, or click '
    "inside one of its windows first; system-wide shortcuts such as Spotlight do not work here.",
    "open_not_found": "no app or folder has that name on this computer. Use the exact app name, or do the job "
    "in an app that is already open.",
    "off_target_app": "this session is limited to one app, so another app or a folder cannot be opened. Do the "
    "task inside the shared app, or tell the user with say what you need them to share.",
    "element_disabled": "that element is disabled right now. Look at the screenshot for what must happen first.",
    "off_target_element": "that element is not in the app you are working in. Use the elements listed this turn.",
    "background_focus": "focusing that element would bring its app to the front, which Background mode never "
    "does. Click it by its position, or type into it with type #N; if it really needs focus, say so with say "
    "and ask the user to switch to Drive mode.",
}
MAX_RECOVERIES = 2  # refusals in a row before the task stops
FOCUS_REPORT_LAG_S = 1.2  # a client.state this long after a focus move reflects it


def _cmd_serial(cmd_id) -> int:
    """c_000000000012 -> 12; 0 for anything else (no command run yet)."""
    if isinstance(cmd_id, str) and cmd_id.startswith("c_") and cmd_id[2:].isdigit() and len(cmd_id) <= 24:
        return int(cmd_id[2:])
    return 0


def recoverable(error, mode):
    """The planner hint for a client refusal it may recover from, else None."""
    if not isinstance(error, str) or mode not in ("background", "dry-run"):
        return None
    return RECOVERY_HINTS.get(error.split(":")[0].strip())


def client_to_session(at, frame):
    """A client-clock time on the session clock, offset by the newest frame
    (its client timestamp vs when it reached the brain; on loopback the
    upload time, a few ms, is the error). None without both."""
    client_ts = frame.meta.get("client_ts") if frame is not None else None
    if not isinstance(at, (int, float)) or not isinstance(client_ts, (int, float)):
        return None
    return at + (frame.t - client_ts)


class SessionBrain(Brain):
    recording: Recording | None = None
    _recoveries = 0
    stops_on_refused_line = False  # _dispatch below stops or recovers on each line

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if isinstance(self.executor, WireSink):
            self.executor.stopping = self._stopping
            self.executor.releasing = lambda: self._releasing

    @contextmanager
    def _line_receipts(self):
        """The slow check can decline, stop or raise without resending the line."""
        try:
            yield
        finally:
            if isinstance(self.executor, WireSink):
                self.executor._type_retry = None

    def _task_cmd(self, cmd: Command) -> None:
        super()._task_cmd(cmd)
        if cmd.args["op"] == "done":
            # A question already has state "done". Settle that ID before
            # the next await so the app and MCP see the same outcome.
            self.executor.s.asked.discard(cmd.args["id"])

    def frontmost_app(self):
        """The client's last report (client.state); None in Private mode when
        another app is in front, or before the first report."""
        name = self.executor.s.state.get("frontmost_app")
        return name if isinstance(name, str) else None

    def notes_app(self):
        """The target app when the session has one (input goes only there),
        else the app the client reports in front."""
        return self.executor.s.target_app or self.frontmost_app()

    def clicks_keep_app(self):
        """Keys go to the target's process whatever a click hits: Background
        mode with a target app, or Private capture (Drive posts keys to the
        target's pid there). In Drive with Screen capture, or without a
        target, keys follow the app in front or the app last pointed at, and a
        click on a covered part of a window moves them."""
        s = self.executor.s
        return bool(s.target_app) and (s.mode == "background" or bool(s.private_capture))

    async def front_bundle(self):
        """The bundle id the client reports for the app input goes to
        (client.state `frontmost_bundle`: in Private mode the target's, only
        while it is in front). Trusted only from a report whose focus was read
        after the last command this session sent finished (`after_cmd` is that
        command): an older one may name Notes while a scroll since sent keys
        to Slack (a move or scroll does not mark focus as moved). No report
        that fresh: None, and Return asks."""
        s = self.executor.s
        bundle = s.state.get("frontmost_bundle")
        if not isinstance(bundle, str) or len(bundle) > 255 or self.client_focus() is None:
            return None
        focus = s.state.get("ax_focus")
        if not isinstance(focus, dict) or _cmd_serial(focus.get("after_cmd")) != s.serial:
            return None
        return bundle

    def _note_focus_moved(self):
        # Kept on the session, not this brain: each task (and each Insert)
        # gets a new brain, and the client's report may predate any of them.
        super()._note_focus_moved()
        s = self.executor.s
        s.focus_moved_t = self._focus_moved_t
        s.focus_moved_serial = s.serial

    def client_focus(self):
        """The focused element of the target app (the frontmost app without
        one) from the client's last client.state `ax_focus`: {role, title,
        context?}, where context is the title and text of the dialog around
        it. Untrusted app text, read only by the safety gate.

        None when the report may predate the last line that moved focus.
        `after_cmd` names the last command the client had run when it started
        reading focus; a focus-moving line with a later id makes the report
        stale however recently it arrived (a slow read reports old focus).
        A report without `after_cmd` counts only before any line moved focus.
        Also, a report counts only once it arrived FOCUS_REPORT_LAG_S after
        that line ran."""
        s = self.executor.s
        if getattr(s, "state_t", 0.0) < getattr(s, "focus_moved_t", 0.0) + FOCUS_REPORT_LAG_S:
            return None
        f = s.state.get("ax_focus")
        if not isinstance(f, dict):
            return None
        after = _cmd_serial(f.get("after_cmd"))
        if after < getattr(s, "focus_moved_serial", 0) or after > s.serial:
            # Older than the last focus move, or naming a command this
            # session never sent (c_999999999999): not a report to trust.
            return None
        role, title, context = (_clean_text(f.get(k)) for k in ("role", "title", "context"))
        if not role:
            return None
        el = {"role": role[:64]}
        if title:
            el["title"] = title
        if context:
            el["dialog"] = context
        return el

    async def _dispatch(self, cmd, timing, frame, assessment=None, plan=None):
        if cmd.verb == "point" or self.refuses(cmd):
            # Not sent to the client: the pointer lane returns lines, and each
            # one comes back through this method (cmd id, gate, client ack).
            # Guide mode refuses acting lines before they get a command id.
            return await Brain._dispatch(self, cmd, timing, frame, assessment, plan)
        s = self.executor.s
        if (self.interrupted.is_set() or self.killswitch.stopped) and not self._releasing:
            self._not_run(cmd)
            if assessment:
                assessment.cancel()
            return
        if self.refuses_draw(cmd, timing, assessment):
            return  # over a limit or not drawable on this client: no command id, the run goes on
        if self.skips_past_stroke_limit(cmd, timing, assessment):
            return  # past this turn's mouse-drawing limit: no command id, the run goes on next turn
        if self.refuses_long_type(cmd, timing, assessment):
            return  # too long for Windows Drive: no command id, the model splits it next turn
        if (
            getattr(self.executor, "display_request", None) is not None
            and self.executor.only_replies
            and _plain_reply(cmd)
            and self._frames_held_now()
        ):
            # Wait on the session's normal privacy barrier first. The short
            # packet deadline is only for receiving new images after recovery.
            reason = await self._wait_frames()
            if reason or self._stopping():
                if assessment:
                    assessment.cancel()
                if not self._stopping():
                    self.killswitch.trigger("display_answer_changed")
                self._not_run(cmd)
                return
        if not s.local:
            self.executor.held.keys = list(s.state.get("held", []))
        s.serial += 1
        s.cmd_id = f"c_{s.serial:012d}"
        # Where the line will act, so the overlay can fly there while the gate
        # decides (feedback only: nothing is posted before the gate allows it,
        # and a denied or stopped line never reaches the client).
        preview = target(cmd, frame) if cmd.verb in MUTATING and cmd.verb != "copy" and s.mode != "guide" else None
        cmd_id = s.cmd_id
        if self.gate.direct:
            preview = None
        elif preview:
            await s.emit("computer.safety.started", cmd_id=cmd_id, target=preview, frame_seq=frame.seq)
        else:
            await s.emit("computer.safety.started", cmd_id=cmd_id)
        try:
            with self._line_receipts():
                await super()._dispatch(cmd, timing, frame, assessment, plan)
        finally:
            if preview and s.sent_cmd_id != cmd_id:
                # It showed where it would act but never went out (blocked,
                # declined, stale target, repeat guard, stopped): the client
                # takes the overlay back instead of leaving it on that target.
                with suppress(Exception):
                    await s.emit("computer.safety.finished", cmd_id=cmd_id, withdrawn=True)
        timing.extra["cmd_id"] = s.cmd_id
        await self.report(timing)
        if timing.extra.get("repeat_skipped") or timing.extra.get("skipped"):
            # The repeat guard skipped it, or a stop landed while it was gated
            # and it was never sent: the stop or interrupt already in force
            # decides what happens next.
            return
        error = timing.extra.get("error")
        if error == "display_answer_changed" and getattr(s, "display_inbox", None):
            # Brain records say/answer before asking its executor. A rejected
            # reply must not become a spoken result or a remembered answer.
            if cmd.verb in {"say", "answer"} and self.said and self.said[-1] == cmd.args.get("text"):
                self.said.pop()
            self._done_summary = None
            self._refused_turn = True
            self.interrupt("screen changed during reply")
            self.killswitch.trigger("display_answer_changed")
            return
        if error == "read_only_display" and getattr(s, "display_inbox", None):
            # No input went out. Do not let the model retry a different
            # coordinate on the wrong screen or finish this as a success.
            self._done_summary = None
            self._refused_turn = True
            self.interrupt("display choice required")
            self.killswitch.trigger("read_only_display")
            return
        if error and (cmd.verb in draw.ALL_DRAW_VERBS or cmd.verb in READS_ITS_FRAME):
            # A drawing the client could not show (over a password field, too
            # many on screen, drawing paused), or an inspect the client failed:
            # the model gets the feedback line, nothing was acted on, the run
            # goes on. Interrupting here dropped the turn's `done` (public #938).
            return
        if error or timing.extra.get("verdict") == "deny":
            self._done_summary = None
            # A previous click may have succeeded. Its screen cannot verify the refused step.
            self._refused_turn = True
            self.interrupt("command rejected")
            if error == "stale_target":
                if self.executor.live_action:
                    return
                if not await s.ring.wait_for(lambda f: f.seq > frame.seq, 5):
                    self.killswitch.trigger("no fresh frame")
            elif error == "type_target_mismatch":
                self.killswitch.trigger("the client reported typing into another field")
            elif (
                error == "bad_command: element takes no text"
                and cmd.verb == "el_type"
                and s.platform == "windows"
                and s.mode == "background"
                and self._recoveries < MAX_RECOVERIES
            ):
                await self._replan_refused_insert(frame)
            elif (hint := recoverable(error, s.mode)) and self._recoveries < MAX_RECOVERIES:
                # The client refused the line and posted nothing: tell the
                # planner why and let it try another way on the next turn.
                self._recoveries += 1
                self.feedback.append(f"{cmd.raw} did not run ({error.split(':')[0]}): {hint}")
            else:
                self.killswitch.trigger("command failed or denied")
        elif cmd.verb == "note":
            await s.publish_tasks()
        elif cmd.verb in MUTATING:
            self._recoveries = 0
            if self.recording is not None and timing.extra.get("verdict") in ("allow", "confirm"):
                hit = None
                if cmd.verb in COORD_VERBS:
                    x, y = ("x1", "y1") if cmd.verb == "drag" else ("x", "y")
                    hit = self._hit(cmd.args[x], cmd.args[y])
                self.recording.acknowledge(cmd, hit)

    async def _replan_refused_insert(self, frame):
        """Windows plan_act refused this insert before SetValue. Never replay a failed write."""
        s = self.executor.s
        self._recoveries += 1
        self.feedback.append(
            "The element took no text. Check the new screen and list for an editable field. "
            "Do not repeat the same element command."
        )
        deadline = s.clock.now() + 5
        fresh = await s.ring.wait_for(lambda f: f.seq > frame.seq, 5)
        if fresh is None:
            self.killswitch.trigger("no fresh frame")
            return
        # wait_for can return an older same-size table on timeout.
        table = await s.elements.wait_for(
            fresh.seq, fresh.width, fresh.height, timeout=max(0, deadline - s.clock.now())
        )
        if table is None or table.frame_seq < fresh.seq:
            self.killswitch.trigger("no fresh element list")

    def refuses_long_type(self, cmd, timing, assessment) -> bool:
        """A Windows Drive `type` line over WINDOWS_DRIVE_TYPE_CHARS is refused
        before it gets a command id or reaches the gate. The rest of the turn
        is skipped (a Return after it must not submit half a text) and the
        model is told to split the line; refused too often in a row, the task
        stops, as for a client refusal."""
        s = self.executor.s
        why = type_too_long(cmd, s.mode, s.platform)
        if why is None:
            return False
        self._not_run(cmd)
        if assessment is not None:
            assessment.cancel()
        timing.dispatched_t = self.clock.now()
        timing.extra["verdict"] = "deny"
        timing.extra["type_too_long"] = True
        self.confirmed.append(f"type ({len(cmd.args['text'])} characters) (refused: too long for Windows Drive)")
        self.print(f"  REFUSED type of {len(cmd.args['text'])} characters: over {WINDOWS_DRIVE_TYPE_CHARS}")
        self._log("type_too_long", chars=len(cmd.args["text"]))
        self._finish_timing(timing)
        self._done_summary = None
        self._refused_turn = True
        self.interrupt("command rejected")
        if self._recoveries < MAX_RECOVERIES:
            self._recoveries += 1
            self.feedback.append(why)
        else:
            self.killswitch.trigger("command failed or denied")
        return True

    async def report(self, timing):
        cmd_id = timing.extra.get("cmd_id")
        if cmd_id is None:
            # Refused in the brain before it got a command id (a system
            # shortcut in Background mode, guide mode, a drawing past its
            # limit): the client never ran it, so there is nothing to time.
            # Outside dry-run such a line still gets an app-response watcher,
            # and report_updates used to crash the task here (public #1226).
            return
        c = timing.clocks()
        await self.executor.s.emit(
            "clock.report",
            cmd_id=cmd_id,
            obs=c["observation"],
            net=c["transport"],
            inf=c["inference"],
            line=c["line"],
            disp=c["dispatch"],
            app=c["app_response"],
            fb=c["feedback"],
        )

    async def report_updates(self):
        """Re-send clocks that gained app response or feedback since."""
        for t in self.timings:
            if t.app_response_t is not None and t.extra.get("reported") != (
                t.app_response_t,
                t.feedback_t,
            ):
                await self.report(t)
                t.extra["reported"] = (t.app_response_t, t.feedback_t)

    async def _turn(self, turn):
        result = await super()._turn(turn)
        await self.report_updates()
        return result

    async def run(self, task):
        result = await super().run(task)
        await self.report_updates()
        return result

    async def raw(self, lines):
        frame = self.ring.newest()
        if not frame or not lines:
            raise ValueError("need a frame and at least one command")
        # Seed has already mapped view pixels into source pixels. No element
        # IDs to parse. Only a real click or drop needs a table for the gate.
        direct = self.executor.live_action is not None
        table = None
        if self.elements and not direct:
            table = await self.elements.wait_for(frame.seq, frame.width, frame.height)
        commands = [parse_line(line, width=frame.width, height=frame.height, elements=table) for line in lines]
        if any(not isinstance(c, Command) or "\n" in line or "\r" in line for c, line in zip(commands, lines)):
            raise ValueError("invalid command batch")
        self.task = "Direct commands"
        # Keys an earlier act holds down turn these lines into chords, as in a turn.
        self._planned_held = set(self.gate.held)
        with self.acting():
            try:
                for i, cmd in enumerate(commands, 1):
                    if (
                        self.elements
                        and not self.gate.direct
                        and (
                            not direct
                            or (
                                self.executor.s.mode in ("drive", "background")
                                and cmd.verb in ("click", "double", "drag")
                            )
                        )
                    ):
                        # The gate names what a pixel click lands on from this
                        # table (`_plan`, then the name and dialog floors). A
                        # direct command has no task words for the offline
                        # decider to score, so without it a click on Send ran
                        # as an ordinary click (public #1573). Each line reads
                        # the table for the newest frame: an earlier line of
                        # the batch may have opened a dialog.
                        newest = self.ring.newest() or frame
                        self.table = await self.elements.wait_for(newest.seq, frame.width, frame.height)
                        # On timeout wait_for may return the previous table.
                        # Never clear a potential Send click using an old label.
                        # A canvas that never provided tables still uses pixels.
                        if (
                            direct
                            and self.elements.received
                            and (self.table is None or self.table.frame_seq < newest.seq)
                        ):
                            self.table = None
                            self.gate.unverified_target = cmd
                    t = self.clock.now()
                    await self._dispatch(cmd, ActionTiming.unplanned(1, i, cmd.raw, frame.t, t), frame)
                    last = self.timings[-1].extra
                    if self.interrupted.is_set() or last["verdict"] == "deny" and not last.get("soft"):
                        break
            finally:
                # MCP act, Live act and Insert end here, and the caller then goes
                # back to Listening: never leave the mouse button down.
                task = current_task()
                before = task.cancelling() if task is not None else 0
                await self._let_go_bounded("direct commands ended")
            # Cleanup catches cancellation to finish releasing input. Only a
            # new cancellation during cleanup should turn success into Stop.
            if task is not None and task.cancelling() > before:
                raise CancelledError
        return self.confirmed

    async def _release_after_stalled_move(self):
        """The move back stalled: send `release mouse` without waiting for
        its acknowledgement. The client runs lines in order, so the button
        goes up after the move, where it went down."""
        s = self.executor.s
        frame = self.ring.newest()
        if s.local or frame is None:
            return
        s.serial += 1
        s.cmd_id = f"c_{s.serial:012d}"
        item = dict(cmd_id=s.cmd_id, line="release mouse", seq=frame.seq, frame_seq=frame.seq, mode=s.mode)
        await s.emit("computer.commands", cmds=[item])
