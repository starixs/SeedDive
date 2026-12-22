"""Short-lived, local-only evidence for a Windows desktop click whose pixel mapping aged out."""

import asyncio
from collections import deque
from functools import lru_cache
import sys

from ..live.seed_view import SeedView, same_scene

# Gateway planning can take longer than a native realtime view. Never extend
# Seed-Realtime's deadline or the Rust client's mapping/approval lifetimes.
MAX_SECONDS = 15
MAX_FRAMES = 48
MAX_BYTES = 32 * 1024 * 1024


def _unchanged(view, chain, x, y):
    origin = chain[0][0].jpeg
    frames = list({f.jpeg: f for f, _, _ in chain[1:] if f.jpeg != origin}.values())
    return view.unchanged(frames, [(x, y)]) and all(same_scene(origin, f.jpeg) for f in frames)


@lru_cache(maxsize=1)
def _user32():
    import ctypes as c
    from ctypes import wintypes as w

    # Private prototypes. Avoid changing any other module's shared ctypes.windll.
    user = c.WinDLL("user32")
    user.GetForegroundWindow.restype = w.HWND
    user.WindowFromPhysicalPoint.restype = w.HWND
    user.GetAncestor.restype = w.HWND
    return user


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
        if not hit or user.GetAncestor(w.HWND(hit), 2) != h:  # GA_ROOT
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

    async def verify(self, s, source, latest, x, y):
        if not (0 <= x < source.width and 0 <= y < source.height):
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
            left, top, width, height = region
            point = (
                int(left) + int((x + 0.5) * width / source.width),
                int(top) + int((y + 0.5) * height / source.height),
            )
            if foreground(point) != identity:
                return False
            # Use the repository's scene + local-patch verifier for every intervening
            # frame. A transient obstruction followed by an identical frame also matters.
            if not await asyncio.to_thread(_unchanged, view, chain, x, y):
                return False
        except (OSError, ValueError, TypeError, OverflowError):
            return False
        now = s.clock.now()
        return (
            s.ring.newest() is latest
            and 0 <= now - source.t <= MAX_SECONDS
            and 0 <= now - latest.t <= 2.5
            and s.frame_hold(latest) is None
            and foreground(point) == identity
        )
