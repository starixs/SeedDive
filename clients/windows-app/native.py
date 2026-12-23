"""Physical display and executable identities only. Never return window titles."""

import ctypes as c
import os
import time
from contextlib import contextmanager
from ctypes import wintypes as w
from pathlib import Path

u = c.WinDLL("user32")
k = c.WinDLL("kernel32")
u.SetProcessDpiAwarenessContext(c.c_void_p(-4))
k.OpenProcess.restype = w.HANDLE
u.GetForegroundWindow.restype = w.HWND
u.WindowFromPoint.restype = w.HWND
u.WindowFromPoint.argtypes = [w.POINT]


@contextmanager
def dismissible_dialog(cancel):
    """On the dialog's own worker, close a withdrawn request as No."""
    # MessageBox pumps timers. Never target a foreground window in another
    # thread, or use a remembered handle after its dialog has gone away.
    timer_proc = c.WINFUNCTYPE(None, w.HWND, w.UINT, c.c_size_t, w.DWORD)
    u.SetTimer.restype = c.c_size_t

    @c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def close_dialog(handle, _data):
        hwnd = w.HWND(handle)
        name = c.create_unicode_buffer(32)
        if u.GetClassNameW(hwnd, name, len(name)) and name.value == "#32770":
            u.EndDialog(hwnd, 7)  # IDNO
            return False
        return True

    @timer_proc
    def tick(_hwnd, _msg, _id, _time):
        if cancel.is_set():
            u.EnumThreadWindows(k.GetCurrentThreadId(), close_dialog, 0)

    timer = u.SetTimer(None, 0, 100, tick)
    if not timer:
        raise OSError("无法跟踪确认窗口")
    try:
        yield
    finally:
        u.KillTimer(None, c.c_size_t(timer))


def identity(pid):
    h = w.HANDLE(k.OpenProcess(0x1000, False, pid))
    if not h:
        return None
    try:
        created, exit_time, kernel, user = (c.c_uint64() for _ in range(4))
        if not k.GetProcessTimes(h, c.byref(created), c.byref(exit_time), c.byref(kernel), c.byref(user)):
            return None
        buf = c.create_unicode_buffer(32768)
        size = w.DWORD(len(buf))
        if k.QueryFullProcessImageNameW(h, 0, buf, c.byref(size)):
            return Path(buf.value).stem, f"{pid},{created.value}"
    finally:
        k.CloseHandle(h)


def screens():
    result = []
    pointer = w.POINT()
    known = u.GetCursorPos(c.byref(pointer))

    @c.WINFUNCTYPE(w.BOOL, w.HANDLE, w.HDC, c.POINTER(w.RECT), w.LPARAM)
    def visit(handle, dc, rect, data):
        r = rect.contents
        bounds = (r.left, r.top, r.right, r.bottom)
        result.append(
            dict(
                key=",".join(map(str, [handle, *bounds])),
                bounds=bounds,
                pointer=bool(known and r.left <= pointer.x < r.right and r.top <= pointer.y < r.bottom),
            )
        )
        return True

    if not u.EnumDisplayMonitors(None, None, visit, 0):
        raise RuntimeError("无法读取显示器")
    result.sort(key=lambda s: (s["bounds"][:2] != (0, 0), s["bounds"]))
    for i, screen in enumerate(result, 1):
        x, y, r, b = screen["bounds"]
        screen["label"] = f"显示器 {i} · {r - x} × {b - y}"
    return result


def _window_identity(handle):
    """Match Rust probe::owner_of for hosted Store apps; never bind the frame host."""
    pid = _window_pid(handle)
    record = identity(pid)
    if not record or record[0].lower() != "applicationframehost":
        return record

    def window_class(h):
        name = c.create_unicode_buffer(128)
        u.GetClassNameW(w.HWND(h), name, len(name))
        return name.value

    if window_class(handle) != "ApplicationFrameWindow":
        return None
    owners = set()

    @c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def child(h, _):
        if window_class(h) == "Windows.UI.Core.CoreWindow":
            owners.add(_window_pid(h))
        return True

    u.EnumChildWindows(w.HWND(handle), child, 0)
    owners.discard(pid)
    if len(owners) != 1 or _window_pid(handle) != pid:
        return None
    return identity(owners.pop())


def _app_windows():
    result = {}

    @c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def visit(handle, data):
        h = w.HWND(handle)
        if not u.IsWindowVisible(h) or u.IsIconic(h) or not u.GetWindowTextLengthW(h):
            return True
        cloaked = w.DWORD()
        c.windll.dwmapi.DwmGetWindowAttribute(h, 14, c.byref(cloaked), 4)
        if cloaked.value:
            return True
        record = _window_identity(handle)
        if record:
            name, key = record
            if name.lower() not in {"stardivedesktop", "stardive-windows", "applicationframehost"}:
                result.setdefault(name, (key, handle))
        return True

    if not u.EnumWindows(visit, 0):
        raise RuntimeError("无法列出应用")
    return result


def apps():
    windows = _app_windows()
    return [dict(label=name, key=windows[name][0]) for name in sorted(windows, key=str.lower)]


def _window_pid(hwnd):
    pid = w.DWORD()
    if hwnd:
        u.GetWindowThreadProcessId(w.HWND(hwnd), c.byref(pid))
    return pid.value


def on_display(hwnd, display):
    if not display:
        return True
    u.MonitorFromWindow.restype = w.HANDLE
    return u.MonitorFromWindow(w.HWND(hwnd), 0) == int(display.split(",")[0])


def focus_bound_app(name, key, display=None):
    """Return the island's foreground to the selected process before its first frame."""
    binding, handle = _app_windows().get(name, (None, None))
    if binding != key or not handle or _window_identity(handle) != (name, key):
        return "target_changed"
    if not on_display(handle, display):
        return "target_other_display"
    front = u.GetForegroundWindow()
    if front == handle:
        return "target_ready"
    # A switch to a different application during startup is a takeover.
    if not front or _window_pid(front) != os.getppid():
        return "focus_changed"
    if not u.SetForegroundWindow(w.HWND(handle)):
        return "focus_blocked"
    for _ in range(12):
        if (
            u.GetForegroundWindow() == handle
            and _window_identity(handle) == (name, key)
            and on_display(handle, display)
        ):
            return "target_focused"
        time.sleep(0.025)
    return "focus_blocked"
