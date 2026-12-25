"""Short-lived, local-only evidence for a Windows desktop click whose pixel mapping aged out."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
from functools import lru_cache
from io import BytesIO
import re
import sys
from typing import TYPE_CHECKING

from PIL import Image, ImageChops

from ..config import RAIXIS_SKYDIVE
from ..live.seed_view import SeedView, same_scene
from ..raixis_auth import is_raixis_provider

if TYPE_CHECKING:
    from ..commands import Command
    from ..types import Frame
    from .dispatch import LiveStep, WireGate
    from .session import Session

# Gateway planning can take longer than a native realtime view. Never extend
# Seed-Realtime's deadline or the Rust client's mapping/approval lifetimes.
MAX_SECONDS = 15
MAX_FRAMES = 48
MAX_BYTES = 32 * 1024 * 1024

PRIVATE_CLICK_MAX_SECONDS = 5.0
PRIVATE_CLICK_MAX_LATEST_AGE = 2.5
PRIVATE_CLICK_MAX_FRAMES = 16
PRIVATE_CLICK_MAX_BYTES = 32 * 1024 * 1024
PRIVATE_CLICK_ROI_RADIUS = 32
# Client runner.rs captures every 300 ms (~360 ms frame-to-frame) and sends
# JPEG -> media.frame.meta -> ax.elements in order on one connection.
PRIVATE_CLICK_ROLLOVER_AGE = 0.22
PRIVATE_CLICK_WAIT_S = 0.45

_UINT32 = 0xFFFFFFFF
_PLAIN_LEFT_CLICK = re.compile(r"click (?:0|[1-9][0-9]*) (?:0|[1-9][0-9]*)")
_FORBIDDEN_PRIVATE_CLICK_FIELDS = ("element", "image", "open_folder", "after_click", "ax_only", "single_window")


def is_plain_left_click_line(line: object) -> bool:
    return isinstance(line, str) and bool(_PLAIN_LEFT_CLICK.fullmatch(line))


def is_single_left_click(cmd: Command) -> bool:
    return cmd.verb == "click" and cmd.args.get("button") == "left" and cmd.args.get("count") == 1


def windows_private_click_session(session: Session) -> bool:
    live = session.live
    cancel_event = getattr(live, "_cancel_event", None)
    return bool(
        session.private_click_negotiated
        and not session.local
        and session.owner
        and session.desktop
        and session.platform == "windows"
        and session.mode == "background"
        and session.private_capture
        and "input.private_click" in session.capabilities
        and not session.direct_live_client
        and live is not None
        and getattr(live, "spec", None) == RAIXIS_SKYDIVE
        and not getattr(live, "_closed", False)
        and not (cancel_event is not None and cancel_event.is_set())
        and is_raixis_provider(session.cfg.provider)
        and not session.stopping
        and not session._closed
        and not session.guard_tripped()
        and session.frames_held is None
    )


def _no_held_input(session: Session, gate: WireGate | None = None) -> bool:
    if session.held:
        return False
    held = session.state.get("held")
    if held is not None and (not isinstance(held, list) or len(held) > 0):
        return False
    return gate is None or not (gate.held_keys() or gate.mouse_held())


def _private_click_source_view(session: Session, source: Frame, now: float) -> SeedView | None:
    if (
        type(source.seq) is not int
        or not (1 <= source.seq <= _UINT32)
        or not (0 <= now - source.t <= PRIVATE_CLICK_MAX_SECONDS)
    ):
        return None
    try:
        view = SeedView.native_size(source)
    except (TypeError, ValueError, OverflowError):
        return None
    if (
        source.meta.get("meta_received") is not True
        or "display" not in source.meta
        or view._source.display is None
        or "region" not in source.meta
        or view._source.region is None
        or "scale" not in source.meta
        or view._source.scale is None
        or "windows" not in source.meta
        or type(source.meta.get("windows")) is not int
        or source.meta["windows"] != 1
        or session.frame_hold(source) is not None
        or not session._frame_ready(source, session._fresh_cutoff)
    ):
        return None
    return view


def _private_click_table(
    session: Session,
    source: Frame,
    needed_seq: int,
    *,
    require_table_seq: int | None = None,
):
    table = session.elements.latest
    span = session.private_table_span
    if (
        table is None
        or table.truncated
        or not table.fits(source.width, source.height)
        or span is None
        or span[0] is not table
        or span[1] > source.seq
        or span[2] < needed_seq
        or (require_table_seq is not None and table.frame_seq < require_table_seq)
    ):
        return None
    return table


def _private_click_chain(session: Session, source: Frame, *, require_latest_table: bool, allow_single: bool = False):
    latest = session.ring.newest()
    if (
        latest is None
        or (latest is source and not allow_single)
        or type(source.seq) is not int
        or type(latest.seq) is not int
        or not (1 <= source.seq <= latest.seq <= _UINT32)
    ):
        return None
    now = session.clock.now()
    view = _private_click_source_view(session, source, now)
    if view is None or not (0 <= now - latest.t <= PRIVATE_CLICK_MAX_LATEST_AGE) or not (source.t <= latest.t):
        return None
    frames = session.ring.latest(PRIVATE_CLICK_MAX_FRAMES)
    chain = [f for f in frames if f.seq >= source.seq]
    if (
        not chain
        or chain[0] is not source
        or chain[-1] is not latest
        or len(chain) != latest.seq - source.seq + 1
        or len(chain) > PRIVATE_CLICK_MAX_FRAMES
        or sum(len(f.jpeg) for f in chain) > PRIVATE_CLICK_MAX_BYTES
    ):
        return None
    tables_from = source.meta.get("tables_from")
    for i, f in enumerate(chain):
        if (
            f.seq != source.seq + i
            or f.meta.get("meta_received") is not True
            or session.frame_hold(f) is not None
            or not session._frame_ready(f, session._fresh_cutoff)
            or f.meta.get("tables_from") != tables_from
            or not view.same_surface(f)
            or not (0 <= now - f.t <= PRIVATE_CLICK_MAX_SECONDS)
        ):
            return None
    needed_seq = latest.seq if require_latest_table else latest.seq - 1
    table = _private_click_table(
        session,
        source,
        needed_seq,
        require_table_seq=latest.seq if require_latest_table else None,
    )
    if table is None:
        return None
    return chain, latest, table


def _rollover_risk(session: Session, source: Frame, latest: Frame) -> bool:
    now = session.clock.now()
    return (
        type(source.seq) is int
        and type(latest.seq) is int
        and 0 <= now - source.t < PRIVATE_CLICK_MAX_SECONDS
        and PRIVATE_CLICK_ROLLOVER_AGE <= now - latest.t < PRIVATE_CLICK_MAX_LATEST_AGE
        and latest.seq - source.seq + 1 < PRIVATE_CLICK_MAX_FRAMES
    )


def private_click_needs_rollover_wait(session: Session, frame: Frame) -> bool:
    """True when a valid same-frame private click is old enough to race client capture rollover."""
    if session.ring.newest() is not frame or not _rollover_risk(session, frame, frame):
        return False
    now = session.clock.now()
    return (
        _private_click_source_view(session, frame, now) is not None
        and _private_click_table(session, frame, frame.seq, require_table_seq=frame.seq) is not None
    )


async def _wait_for_private_table(session: Session, frame: Frame, seq: int, timeout: float) -> bool:
    # A hold wakes the ring, not the element store. Check the source generation
    # even if a resume arrives before this task runs. Never take the ring lock
    # recursively from the predicate.
    table = asyncio.create_task(session.elements.wait_for(seq, frame.width, frame.height, timeout=timeout))
    held = asyncio.create_task(session.ring.wait_for(lambda _: session.frame_hold(frame) is not None, timeout))
    tasks = [table, held]
    cancel = getattr(session.live, "_cancel_event", None)
    if cancel is not None:
        tasks.append(asyncio.create_task(cancel.wait()))
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        return done == {table} and table.result() is not None
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _private_click_pixels_unchanged(source: Frame, chain: list[Frame], x: int, y: int, seen: set[bytes]) -> bool:
    origin = source.jpeg
    w, h = source.width, source.height
    box = (
        max(0, x - PRIVATE_CLICK_ROI_RADIUS),
        max(0, y - PRIVATE_CLICK_ROI_RADIUS),
        min(w, x + PRIVATE_CLICK_ROI_RADIUS),
        min(h, y + PRIVATE_CLICK_ROI_RADIUS),
    )
    if box[2] <= box[0] or box[3] <= box[1]:
        return False
    unique = []
    for frame in chain[1:]:
        if frame.jpeg not in seen:
            seen.add(frame.jpeg)
            unique.append(frame)
    if not unique:
        return True
    with Image.open(BytesIO(origin), formats=["JPEG"]) as base_im:
        if base_im.size != (w, h):
            return False
        base_roi = base_im.crop(box).convert("RGB").tobytes()
    for frame in unique:
        with Image.open(BytesIO(frame.jpeg), formats=["JPEG"]) as cur_im:
            if cur_im.size != (w, h):
                return False
            if cur_im.crop(box).convert("RGB").tobytes() != base_roi:
                return False
        if not same_scene(origin, frame.jpeg):
            return False
    return True


def _step_ready(session: Session, step: LiveStep) -> bool:
    return bool(
        not step.sent
        and step.mode == "background"
        and step.after_click is None
        and (step.target_valid is None or step.target_valid())
        and windows_private_click_session(session)
    )


def can_verify_private_click(session: Session, step: LiveStep) -> bool:
    return (
        _step_ready(session, step)
        and _no_held_input(session)
        and _private_click_chain(session, step.source, require_latest_table=False) is not None
    )


def private_click_candidate(
    session: Session, step: LiveStep, cmd: Command, frame: Frame, gate: WireGate | None, item: dict
) -> bool:
    return (
        frame is step.source
        and _step_ready(session, step)
        and is_single_left_click(cmd)
        and set(cmd.args) == {"x", "y", "button", "count"}
        and type(cmd.args["x"]) is int
        and type(cmd.args["y"]) is int
        and cmd.raw == f"click {cmd.args['x']} {cmd.args['y']}"
        and gate is not None
        and gate.ordinary_allow is cmd
        and _no_held_input(session, gate)
        and not any(k in item for k in _FORBIDDEN_PRIVATE_CLICK_FIELDS)
        and 0 <= cmd.args["x"] < frame.width
        and 0 <= cmd.args["y"] < frame.height
    )


async def verify_private_click(
    session: Session,
    step: LiveStep,
    cmd: Command,
    frame: Frame,
    gate: WireGate | None,
    item: dict,
    *,
    wait_for_next: bool = False,
) -> Frame | None:
    """Verify an unbroken single-window background frame chain without Win32 foreground reads."""
    if not private_click_candidate(session, step, cmd, frame, gate, item):
        return None
    live, desktop, target_app = session.live, session.desktop, session.target_app
    latest = session.ring.newest()
    if latest is None:
        return None

    def authorized() -> bool:
        return (
            session.live is live
            and session.desktop is desktop
            and session.target_app == target_app
            and private_click_candidate(session, step, cmd, frame, gate, item)
        )

    # Only this click may reuse its already checked JPEGs across a table wait.
    seen = {frame.jpeg}

    async def pixels_match(chain: list[Frame]) -> bool:
        try:
            return await asyncio.to_thread(
                _private_click_pixels_unchanged, frame, chain, cmd.args["x"], cmd.args["y"], seen
            )
        except (OSError, ValueError, TypeError, OverflowError, Image.DecompressionBombError):
            return False

    found = None
    target_seq: int | None = None
    if latest is frame:
        if not wait_for_next:
            return None
        target_seq = frame.seq + 1
    else:
        found = _private_click_chain(session, frame, require_latest_table=True)
        if found is None:
            found = _private_click_chain(session, frame, require_latest_table=False)
            if found is None:
                return None
            target_seq = latest.seq
        elif _rollover_risk(session, frame, latest):
            target_seq = latest.seq + 1

    if target_seq is not None:
        # A later good frame cannot repair an existing break in the chain.
        if found is not None and (not await pixels_match(found[0]) or not authorized()):
            return None
        now = session.clock.now()
        wait_s = min(
            PRIVATE_CLICK_WAIT_S,
            PRIVATE_CLICK_MAX_SECONDS - (now - frame.t),
            PRIVATE_CLICK_MAX_LATEST_AGE - (now - latest.t),
        )
        if wait_s <= 0 or not await _wait_for_private_table(session, frame, target_seq, wait_s):
            return None
        if not authorized():
            return None
        found = _private_click_chain(session, frame, require_latest_table=True)
    if found is None or (target_seq is not None and found[1].seq < target_seq):
        return None

    chain, latest, table = found
    if not await pixels_match(chain) or session.ring.newest() is not latest or not authorized():
        return None
    rechecked = _private_click_chain(session, frame, require_latest_table=True)
    if rechecked is None or rechecked[1] is not latest or rechecked[2] is not table:
        return None
    return latest


@dataclass(frozen=True, slots=True)
class WindowsField:
    """Local click reference. Only the command id crosses back into the client."""

    cmd_id: str
    seq: int
    ready_at: float
    caret: tuple[int, int, int, int]
    first_table_seq: int

    @classmethod
    def from_click(
        cls, session: Session, frame: Frame, item: dict, observed: dict, posted: float | None, ready_at: object
    ) -> WindowsField | None:
        rect = observed.get("text_caret")
        if (
            not windows_private_click_session(session)
            or "input.bound_type" not in session.capabilities
            or not is_plain_left_click_line(item["line"])
            or posted is None
            or posted <= 0
            or type(ready_at) not in (int, float)
            or not posted <= ready_at <= sys.float_info.max
            or observed.keys() != {"via", "text_target", "text_caret"}
            or observed["via"] != "pid-events"
            or observed["text_target"] != "bound"
            or not isinstance(rect, list)
            or len(rect) != 4
            or any(type(v) is not int for v in rect)
        ):
            return None
        x, y, w, h = rect
        if not (1 <= w <= 4 and 1 <= h <= 128 and 0 <= x <= frame.width - w and 0 <= y <= frame.height - h):
            return None
        # Session ignores tables received while the click is in flight.
        # Keep the actual click frame for timing and geometry checks.
        table = session.elements.latest
        first = max(frame.seq, table.frame_seq if table is not None else 0) + 1
        return cls(item["cmd_id"], frame.seq, float(ready_at), (x, y, w, h), first)

    def _click_frame(self, session: Session) -> Frame | None:
        return next((f for f in session.ring.latest(PRIVATE_CLICK_MAX_FRAMES) if f.seq == self.seq), None)

    def valid(self, session: Session, source: Frame) -> bool:
        if not windows_private_click_session(session) or "input.bound_type" not in session.capabilities:
            return False
        captured = source.meta.get("captured")
        if not (source.seq > self.seq and isinstance(captured, float) and captured > self.ready_at):
            return False
        # A table reset before the model sees the focused field also
        # invalidates the client's one-shot reference.
        span = session.private_table_span
        if span is not None and span[1] > self.first_table_seq:
            return False
        click = self._click_frame(session)
        if click is None or not _no_held_input(session):
            return False
        view = _private_click_source_view(session, click, session.clock.now())
        return view is not None and view.same_surface(source)

    async def focus_unchanged(self, session: Session, frame: Frame) -> bool:
        """A title repaint need not mean the field has painted. This only affects frame selection."""
        clicked = self._click_frame(session)
        if clicked is None:
            return False
        if clicked.jpeg == frame.jpeg:
            return True
        x, y, w, h = self.caret
        try:
            return await asyncio.to_thread(
                _private_click_pixels_unchanged, clicked, [clicked, frame], x + w // 2, y + h // 2, set()
            )
        except (OSError, ValueError, TypeError, OverflowError, Image.DecompressionBombError):
            return False

    async def only_caret_changes(self, chain: list[Frame]) -> bool:
        try:
            return await asyncio.to_thread(_only_caret_changes, chain, self.caret)
        except (OSError, ValueError, TypeError, OverflowError, Image.DecompressionBombError):
            return False

    async def edit_unpainted(self, before: Frame, after: Frame) -> bool:
        """Prefer a later observation when only the title or caret has repainted."""
        if before.jpeg == after.jpeg:
            return True
        try:
            return await asyncio.to_thread(_edit_unpainted, before, after, self.caret)
        except (OSError, ValueError, TypeError, OverflowError, Image.DecompressionBombError):
            return False


def _edit_unpainted(before: Frame, after: Frame, caret: tuple[int, int, int, int]) -> bool:
    # Only the post-write observation may ignore distant changes. Authorization
    # below still checks the entire frame chain. Align to JPEG chroma blocks.
    x, y, w, h = caret
    r = PRIVATE_CLICK_ROI_RADIUS
    left, top = max(0, x - r) // 16 * 16, max(0, y - r) // 16 * 16
    region = left, top, min(before.width, x + w + r), min(before.height, y + h + r)
    with (
        Image.open(BytesIO(before.jpeg), formats=["JPEG"]) as a,
        Image.open(BytesIO(after.jpeg), formats=["JPEG"]) as b,
    ):
        if a.size != b.size or a.size != (before.width, before.height):
            return False
        diff = ImageChops.difference(a.crop(region).convert("RGB"), b.crop(region).convert("RGB"))
    return _unchanged_or_blink(diff, (x - left, y - top, w, h)) and same_scene(before.jpeg, after.jpeg)


def _only_caret_changes(chain: list[Frame], caret: tuple[int, int, int, int]) -> bool:
    # A blink alternates between at most two images. Reject an intervening
    # edit even when the most recent frame looks like the first one again.
    # A reused WGC frame may have the same timestamp. A backwards jump
    # or an unknown timestamp cannot establish continuity.
    previous = 0.0
    for frame in chain:
        captured = frame.meta.get("captured")
        if not isinstance(captured, float) or captured < previous:
            return False
        previous = captured
    images = {f.jpeg for f in chain}
    if len(images) == 1:
        return True
    if len(images) != 2:
        return False
    a, b = images
    with Image.open(BytesIO(a), formats=["JPEG"]) as before, Image.open(BytesIO(b), formats=["JPEG"]) as after:
        if before.size != after.size or before.size != (chain[0].width, chain[0].height):
            return False
        diff = ImageChops.difference(before.convert("RGB"), after.convert("RGB"))
    return _unchanged_or_blink(diff, caret)


def _unchanged_or_blink(diff: Image.Image, caret: tuple[int, int, int, int]) -> bool:
    box = diff.getbbox()
    if box is None:
        return True
    x, y, w, h = caret
    # Bound even low-amplitude JPEG ringing to the touched 16px chroma
    # blocks and one interpolation pixel. Strong edges must fit the caret.
    if not (
        box[0] >= x // 16 * 16 - 1
        and box[1] >= y // 16 * 16 - 1
        and box[2] <= (x + w + 15) // 16 * 16 + 1
        and box[3] <= (y + h + 15) // 16 * 16 + 1
    ):
        return False
    strong = diff.crop(box).point(lambda v: 255 if v > 48 else 0)
    edges = strong.getbbox()
    if not edges:
        return False
    left, top, right, bottom = edges
    dx, dy = x - box[0], y - box[1]
    _, rows = strong.crop((dx, dy, dx + w, dy + h)).getprojection()
    return (
        dx - 1 <= left < right <= dx + w + 1
        and dy - 1 <= top < bottom <= dy + h + 1
        and 2 * sum(bool(n) for n in rows) >= h
    )


async def verify_bound_type(session: Session, step: LiveStep, cmd: Command, gate: WireGate | None) -> Frame | None:
    field = step.after_click
    if not isinstance(field, WindowsField) or gate is None or cmd.verb != "type":
        return None
    source = step.source
    live, desktop, target_app = session.live, session.desktop, session.target_app

    def ready() -> bool:
        return (
            session.live is live
            and session.desktop is desktop
            and session.target_app == target_app
            and gate.ordinary_allow is cmd
            and _no_held_input(session, gate)
            and step.valid(session, typing=True)
            and not step.sent
        )

    if not ready():
        return None
    latest = session.ring.newest()
    if latest is None:
        return None
    # The client accepts a bound edit only on its current frame. If a
    # capture is imminent, check that frame before sending the one-shot edit.
    target_seq = latest.seq + 1 if _rollover_risk(session, source, latest) else latest.seq
    if session.elements.latest is None or session.elements.latest.frame_seq < target_seq:
        if not await _wait_for_private_table(session, source, target_seq, PRIVATE_CLICK_WAIT_S) or not ready():
            return None
    found = _private_click_chain(session, source, require_latest_table=True, allow_single=True)
    if found is None or found[1].seq < target_seq:
        return None
    chain, latest, table = found
    if not await field.only_caret_changes(chain):
        return None
    if not ready() or session.ring.newest() is not latest:
        return None
    final = _private_click_chain(session, source, require_latest_table=True, allow_single=True)
    return latest if final is not None and final[2] is table else None


class _ClickBaseline:
    """Single-pass full-decode verifier matching `SeedView.unchanged` + `same_scene` exactly.

    PR #280 intentionally keeps full-resolution JPEG decoding for `same_scene` so
    16x12 threshold boundaries never drift; reusing one decoded image per frame
    preserves identical pixel decisions while avoiding decoding `origin` N+1
    times and each intermediate frame twice.
    """

    def __init__(self, source: Frame, x: int, y: int):
        self.origin = source.jpeg
        self.box = (
            max(0, x - 8),
            max(0, y - 8),
            min(source.width, x + 9),
            min(source.height, y + 9),
        )
        self.base_patch: Image.Image | None = None
        self.base_scene: Image.Image | None = None
        self.seen_jpegs: set[bytes] = {self.origin}

    def _ensure_base(self) -> None:
        if self.base_patch is not None:
            return
        with Image.open(BytesIO(self.origin), formats=["JPEG"]) as image:
            self.base_patch = image.crop(self.box).convert("RGB")
            self.base_scene = image.resize((16, 12), Image.Resampling.BOX).convert("RGB")

    def check_frames(self, frames: list[Frame]) -> bool:
        pending = []
        for f in frames:
            if f.jpeg in self.seen_jpegs:
                continue
            pending.append(f.jpeg)
            self.seen_jpegs.add(f.jpeg)
        if not pending:
            return True
        try:
            self._ensure_base()
            assert self.base_patch is not None and self.base_scene is not None
            for jpeg in pending:
                with Image.open(BytesIO(jpeg), formats=["JPEG"]) as image:
                    patch = image.crop(self.box).convert("RGB")
                    patch_delta = ImageChops.difference(self.base_patch, patch)
                    if any(hi > 12 for _, hi in patch_delta.getextrema()):
                        return False
                    scene = image.resize((16, 12), Image.Resampling.BOX).convert("RGB")
                    scene_delta = ImageChops.difference(self.base_scene, scene)
                    raw = scene_delta.tobytes()
                    if (sum(raw) / len(raw)) > 6.0:
                        return False
                    changed = sum(1 for i in range(0, len(raw), 3) if max(raw[i], raw[i + 1], raw[i + 2]) > 24)
                    if changed > 6:
                        return False
        except (OSError, Image.DecompressionBombError, ValueError, TypeError):
            return False
        return True


def _unchanged(view, chain, x, y):
    baseline = _ClickBaseline(chain[0][0], x, y)
    return baseline.check_frames([f for f, _, _ in chain[1:]])


_TASKBAR_CLASSES = frozenset({"Shell_TrayWnd", "Shell_SecondaryTrayWnd"})


def foreground_key(value):
    """Opaque window/process identity from `foreground()`, tolerant of test stubs."""
    if value is None:
        return None
    if isinstance(value, tuple) and len(value) >= 2:
        return value[:2]
    return value


@lru_cache(maxsize=1)
def _user32():
    import ctypes as c
    from ctypes import wintypes as w

    # Private prototypes. Avoid changing any other module's shared ctypes.windll.
    user = c.WinDLL("user32")
    # Match stardive-windows (Per-Monitor V2 DPI-aware) so GetWindowRect and
    # WindowFromPhysicalPoint share the same physical pixel space on scaled displays.
    try:
        user.SetProcessDpiAwarenessContext.argtypes = [c.c_void_p]
        user.SetProcessDpiAwarenessContext.restype = w.BOOL
        user.SetProcessDpiAwarenessContext(c.c_void_p(-4))
    except (AttributeError, OSError):
        try:
            user.SetProcessDPIAware()
        except (AttributeError, OSError):
            pass
    user.GetForegroundWindow.restype = w.HWND
    user.GetShellWindow.restype = w.HWND
    user.WindowFromPhysicalPoint.restype = w.HWND
    user.GetAncestor.restype = w.HWND
    return user


def _is_shell_taskbar(user, root) -> bool:
    """True only when `root` is a taskbar top-level window owned by the live Explorer shell."""
    import ctypes as c
    from ctypes import wintypes as w

    buf = c.create_unicode_buffer(64)
    n = user.GetClassNameW(w.HWND(root), buf, len(buf))
    if n <= 0 or buf.value[:n] not in _TASKBAR_CLASSES:
        return False
    shell = user.GetShellWindow()
    if not shell:
        return False
    shell_pid, root_pid = w.DWORD(), w.DWORD()
    if not user.GetWindowThreadProcessId(w.HWND(shell), c.byref(shell_pid)):
        return False
    if not user.GetWindowThreadProcessId(w.HWND(root), c.byref(root_pid)):
        return False
    return root_pid.value != 0 and root_pid.value == shell_pid.value


def foreground(point=None):
    """Opaque process, root window and bounds. Never read a title or expose handles on the wire."""
    if sys.platform != "win32":
        return None
    import ctypes as c
    from ctypes import wintypes as w

    user = _user32()
    h = user.GetForegroundWindow()
    if not h:
        return None
    if point is not None:
        hit = user.WindowFromPhysicalPoint(w.POINT(*point))
        if not hit:
            return None
        root = user.GetAncestor(w.HWND(hit), 2)  # GA_ROOT
        if root != h and not _is_shell_taskbar(user, root):
            return None
    pid, rect = w.DWORD(), w.RECT()
    if not user.GetWindowThreadProcessId(w.HWND(h), c.byref(pid)) or not user.GetWindowRect(w.HWND(h), c.byref(rect)):
        return None
    if user.GetForegroundWindow() != h:
        return None
    return h, pid.value, rect.left, rect.top, rect.right, rect.bottom


class ClickHistory:
    def __init__(self):
        self.frames = deque()
        self.size = 0

    def record(self, frame, region):
        key = foreground()
        if not key or (self.frames and self.frames[-1][0].seq + 1 != frame.seq):
            self.frames.clear()
            self.size = 0
        if not key:
            return
        self.frames.append((frame, key, tuple(region)))
        self.size += len(frame.jpeg)
        while self.frames and (
            self.size > MAX_BYTES or len(self.frames) > MAX_FRAMES or frame.t - self.frames[0][0].t > MAX_SECONDS
        ):
            self.size -= len(self.frames.popleft()[0].jpeg)

    def same_foreground(self, s, source, latest):
        """Verify continuous foreground identity across frames when only pixels blinked."""
        if latest is None or source is None:
            return False
        chain = [row for row in self.frames if row[0].seq >= source.seq]
        if not chain or chain[0][0] is not source or chain[-1][0] is not latest:
            return False
        _, identity, region = chain[0]
        try:
            view = SeedView.native_size(source)
            for i, (f, key, area) in enumerate(chain):
                if (
                    f.seq != source.seq + i
                    or key != identity
                    or region != area
                    or not f.meta.get("meta_received")
                    or s.frame_hold(f) is not None
                    or not view.same_surface(f)
                ):
                    return False
        except (OSError, ValueError, TypeError, OverflowError):
            return False
        now = s.clock.now()
        return (
            s.ring.newest() is latest
            and 0 <= now - source.t <= MAX_SECONDS
            and 0 <= now - latest.t <= 2.5
            and s.frame_hold(latest) is None
            and foreground() == identity
        )

    async def verify_latest(
        self,
        s,
        source,
        x,
        y,
        *,
        max_catchup: int = 2,
        meta_wait_s: float = 0.05,
    ):
        if not (0 <= x < source.width and 0 <= y < source.height):
            return None
        try:
            view = SeedView.native_size(source)
        except (OSError, ValueError, TypeError, OverflowError):
            return None

        baseline = _ClickBaseline(source, x, y)
        identity = None
        region = None
        point = None
        verified_seq = source.seq

        for _ in range(max_catchup + 1):
            target = s.ring.newest()
            if target is None or target.seq < source.seq:
                return None
            if not target.meta.get("meta_received"):
                wait_for = getattr(s.ring, "wait_for", None)
                if callable(wait_for):
                    await wait_for(
                        lambda f, seq=target.seq: f.seq > seq or (f.seq == seq and bool(f.meta.get("meta_received"))),
                        meta_wait_s,
                    )
                    target = s.ring.newest()
                    if target is None or target.seq < source.seq:
                        return None
            floor = getattr(s, "mapping_floor", None)
            if isinstance(floor, int) and target.seq < floor:
                return None

            chain = [row for row in self.frames if source.seq <= row[0].seq <= target.seq]
            if not chain or chain[0][0] is not source or chain[-1][0] is not target:
                return None
            if identity is None:
                _, identity, region = chain[0]
                left, top, width, height = region
                point = (
                    int(left) + int((x + 0.5) * width / source.width),
                    int(top) + int((y + 0.5) * height / source.height),
                )
            elif chain[0][1] != identity or chain[0][2] != region:
                return None

            try:
                for i, (f, key, area) in enumerate(chain):
                    if (
                        f.seq != source.seq + i
                        or key != identity
                        or area != region
                        or not f.meta.get("meta_received")
                        or s.frame_hold(f) is not None
                        or not view.same_surface(f)
                    ):
                        return None
            except (OSError, ValueError, TypeError, OverflowError):
                return None

            if foreground(point) != identity:
                return None

            new_frames = [f for f, _, _ in chain if f.seq > verified_seq]
            if new_frames:
                # Verify every intervening frame in one full-decode pass per frame;
                # a transient obstruction followed by an identical frame still fails.
                if not await asyncio.to_thread(baseline.check_frames, new_frames):
                    return None
                verified_seq = target.seq

            now = s.clock.now()
            if not (
                0 <= now - source.t <= MAX_SECONDS
                and 0 <= now - target.t <= 2.5
                and s.frame_hold(target) is None
                and foreground(point) == identity
            ):
                return None

            floor_now = getattr(s, "mapping_floor", None)
            if isinstance(floor_now, int) and target.seq < floor_now:
                return None

            if s.ring.newest() is target:
                return target
        return None

    async def verify(self, s, source, latest, x, y):
        if latest is None:
            return False
        verified = await self.verify_latest(s, source, x, y, max_catchup=0, meta_wait_s=0.0)
        return verified is latest
