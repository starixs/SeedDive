"""Physical display and executable identities only. Never return window titles."""

import ctypes as c
import os
import subprocess as sp
import threading
import time
import winreg
from contextlib import contextmanager
from ctypes import wintypes as w
from pathlib import Path

u = c.WinDLL("user32")
k = c.WinDLL("kernel32")
_ver = c.WinDLL("version")
_ole32 = c.WinDLL("ole32")
_shell32 = c.WinDLL("shell32")

u.SetProcessDpiAwarenessContext(c.c_void_p(-4))
k.OpenProcess.restype = w.HANDLE
u.GetForegroundWindow.restype = w.HWND
u.WindowFromPoint.restype = w.HWND
u.WindowFromPoint.argtypes = [w.POINT]
u.GetAncestor.restype = w.HWND
u.GetAncestor.argtypes = [w.HWND, w.UINT]
u.GetWindowLongPtrW.restype = c.c_ssize_t
u.GetWindowLongPtrW.argtypes = [w.HWND, c.c_int]
u.ShowWindowAsync.restype = w.BOOL
u.ShowWindowAsync.argtypes = [w.HWND, c.c_int]

_SW_SHOWNOACTIVATE = 4
_SW_SHOW = 5
_SW_RESTORE = 9
_GA_ROOTOWNER = 3
_GWL_STYLE = -16
_WS_CAPTION = 0x00C00000
_WS_SYSMENU = 0x00080000
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_APPWINDOW = 0x00040000
_GWL_EXSTYLE = -20
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_ERROR_ACCESS_DENIED = 5


def spawn_breakaway(args, *, base_flags=None, **kwargs):
    """Spawn a third-party user process outside StarDive's ChildJob.

    Falls back to `base_flags` if a nested host Job disallows breakaway
    (`ERROR_ACCESS_DENIED` / WinError 5).
    """
    if base_flags is None:
        base_flags = getattr(sp, "CREATE_NO_WINDOW", 0)
    try:
        return sp.Popen(args, creationflags=base_flags | CREATE_BREAKAWAY_FROM_JOB, **kwargs)
    except OSError as exc:
        if getattr(exc, "winerror", None) == _ERROR_ACCESS_DENIED:
            return sp.Popen(args, creationflags=base_flags, **kwargs)
        raise


_EXCLUDED_STEMS = {"stardivedesktop", "stardive-windows", "applicationframehost", "windowsterminal"}
_GENERIC_VERSION_NAMES = {
    "microsoft® windows® operating system",
    "microsoft windows operating system",
    "windows operating system",
}
_BENIGN_SHORTCUT_ARGS = {
    "--source-shortcut-location=start-menu",
    "--source-shortcut-location=desktop",
    "--source-shortcut-location=taskbar",
    "--launch-from=startmenu",
    "--launch-from=start-menu",
    "--launch-from=desktop",
    "--launch-from=taskbar",
    "/from=startmenu",
    "/from=desktop",
    "/from=taskbar",
}
_DEFAULT_BROWSER_QUERIES = {"默认浏览器", "系统默认浏览器", "default browser"}
_CACHE_TTL_S = 60.0
_cache_lock = threading.Lock()
_version_cache = {}
_browser_cache = (0.0, None)
_catalog_cache = (0.0, [], {}, {}, {})


class _GUID(c.Structure):
    _fields_ = [
        ("Data1", w.DWORD),
        ("Data2", w.WORD),
        ("Data3", w.WORD),
        ("Data4", c.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, text):
        parts = text.strip("{}").split("-")
        d4 = bytes.fromhex(parts[3] + parts[4])
        return cls(int(parts[0], 16), int(parts[1], 16), int(parts[2], 16), (c.c_ubyte * 8)(*d4))


class _PROPERTYKEY(c.Structure):
    _fields_ = [("fmtid", _GUID), ("pid", w.DWORD)]


_IID_IShellItem = _GUID.from_str("43826d1e-e718-42ee-bc55-a1e261c37bfe")
_IID_IShellItem2 = _GUID.from_str("7e9fb0d3-919f-4307-ab2e-9b1860310c93")
_IID_IEnumShellItems = _GUID.from_str("70629033-e363-4a28-a567-0db78006e6d7")
_BHID_EnumItems = _GUID.from_str("94f60519-2850-4924-aa5a-d15e84868039")
_CLSID_AppActivationMgr = _GUID.from_str("45ba127d-10a8-46ea-8ab7-56ea9078943c")
_IID_IAppActivationMgr = _GUID.from_str("2e941141-7f97-4756-ba1d-9decde894a3d")
_PKEY_APP_ID = _PROPERTYKEY(_GUID.from_str("9f4c2855-9f79-4b39-a8d0-e1d42de1d5f3"), 5)
_PKEY_TARGET = _PROPERTYKEY(_GUID.from_str("b9b4b3fc-2b51-4a42-b5d8-324146afcf25"), 2)
_PKEY_ARGUMENTS = _PROPERTYKEY(_GUID.from_str("436f2667-14e2-4feb-b30a-146c53b5b674"), 100)

_ole32.CoInitializeEx.argtypes = [c.c_void_p, w.DWORD]
_ole32.CoInitializeEx.restype = c.c_long
_ole32.CoUninitialize.argtypes = []
_ole32.CoTaskMemFree.argtypes = [c.c_void_p]
_ole32.CoCreateInstance.argtypes = [c.POINTER(_GUID), c.c_void_p, w.DWORD, c.POINTER(_GUID), c.POINTER(c.c_void_p)]
_ole32.CoCreateInstance.restype = c.c_long
_shell32.SHCreateItemFromParsingName.argtypes = [w.LPCWSTR, c.c_void_p, c.POINTER(_GUID), c.POINTER(c.c_void_p)]
_shell32.SHCreateItemFromParsingName.restype = c.c_long


def _vtable_fn(obj_ptr, index, restype, *argtypes):
    vtbl = c.cast(obj_ptr, c.POINTER(c.POINTER(c.c_void_p))).contents
    return c.WINFUNCTYPE(restype, c.c_void_p, *argtypes)(vtbl[index])


def _com_release(ptr):
    if ptr:
        _vtable_fn(ptr, 2, w.ULONG)(ptr)


def _norm(text):
    s = " ".join(str(text or "").strip().split()).lower()
    if s.endswith(".exe"):
        s = s[:-4]
    return s


def _is_local_exe(path):
    if not path or len(path) <= 6:
        return False
    if not (path[0].isalpha() and path[1:3] == ":\\"):
        return False
    if any(ch in path[3:] for ch in (":", '"', "/", "%")):
        return False
    if not path.lower().endswith(".exe"):
        return False
    return ".." not in path.split("\\")


def _benign_shortcut_args(args):
    trimmed = (args or "").strip()
    if not trimmed:
        return True
    return all(tok.lower() in _BENIGN_SHORTCUT_ARGS for tok in trimmed.split())


def _same_app_image(registered, running):
    if not registered or not running:
        return False
    reg_l = registered.replace("/", "\\").lower()
    run_l = running.replace("/", "\\").lower()
    if reg_l == run_l:
        return True
    sep = reg_l.rfind("\\")
    if sep < 0:
        return False
    return f"{reg_l[:sep]}\\app\\{reg_l[sep + 1 :]}" == run_l


def _index_catalog(entries):
    by_aumid = {}
    by_path = {}
    by_stem = {}
    for entry in entries:
        aumid = entry.get("aumid")
        if aumid:
            by_aumid.setdefault(aumid.lower(), entry)
        exe_path = entry.get("exe_path")
        if exe_path:
            p = exe_path.replace("/", "\\").lower()
            by_path.setdefault(p, entry)
            sep = p.rfind("\\")
            if sep > 0:
                by_path.setdefault(f"{p[:sep]}\\app\\{p[sep + 1 :]}", entry)
        stem = entry.get("exe_stem")
        if stem:
            by_stem.setdefault(stem.lower(), entry)
    return by_aumid, by_path, by_stem


def _parse_command_exe(command):
    s = (command or "").strip()
    if not s:
        return None
    if s.startswith('"'):
        end = s.find('"', 1)
        path = s[1:end].strip() if end > 1 else ""
    else:
        idx = s.lower().find(".exe")
        if idx < 0:
            return None
        end = idx + 4
        if end < len(s) and not s[end].isspace():
            return None
        path = s[:end].strip()
    return path if _is_local_exe(path) else None


def default_browser():
    """System default HTTP browser from Windows Registry http\\UserChoice (cached 60s)."""
    global _browser_cache
    now = time.monotonic()
    with _cache_lock:
        if now - _browser_cache[0] < _CACHE_TTL_S and _browser_cache[0] > 0:
            return _browser_cache[1]
    result = None
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\http\UserChoice",
        ) as key:
            prog_id, _ = winreg.QueryValueEx(key, "ProgId")
        if isinstance(prog_id, str) and prog_id.strip():
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, f"{prog_id.strip()}\\shell\\open\\command") as cmd_key:
                cmd, _ = winreg.QueryValueEx(cmd_key, None)
            exe_path = _parse_command_exe(cmd if isinstance(cmd, str) else "")
            if exe_path:
                result = dict(prog_id=prog_id.strip(), exe_path=exe_path, exe_stem=Path(exe_path).stem.lower())
    except OSError:
        result = None
    with _cache_lock:
        _browser_cache = (now, result)
    return result


def file_version_names(image_path):
    """Read (FileDescription, ProductName) from an executable's version resource (cached)."""
    if not image_path:
        return (None, None)
    key = image_path.lower()
    with _cache_lock:
        if key in _version_cache:
            return _version_cache[key]
    desc = prod = None
    try:
        sz = _ver.GetFileVersionInfoSizeW(image_path, None)
        if 0 < sz <= 4 * 1024 * 1024:
            buf = c.create_string_buffer(sz)
            if _ver.GetFileVersionInfoW(image_path, 0, sz, buf):
                ptr = c.c_void_p()
                ln = w.UINT()
                langs = []
                if _ver.VerQueryValueW(buf, r"\VarFileInfo\Translation", c.byref(ptr), c.byref(ln)) and ln.value >= 4:
                    arr = (w.WORD * (ln.value // 2)).from_address(ptr.value)
                    for i in range(0, len(arr) - 1, 2):
                        langs.append(f"{arr[i]:04x}{arr[i + 1]:04x}")
                for fb in ("080404b0", "040904b0", "040904e4"):
                    if fb not in langs:
                        langs.append(fb)

                def read_field(name):
                    for lang in langs:
                        p = c.c_void_p()
                        n = w.UINT()
                        if (
                            _ver.VerQueryValueW(buf, f"\\StringFileInfo\\{lang}\\{name}", c.byref(p), c.byref(n))
                            and n.value
                        ):
                            val = c.wstring_at(p.value).strip()
                            if val:
                                return val
                    return None

                desc = read_field("FileDescription")
                prod = read_field("ProductName")
    except Exception:
        desc = prod = None
    out = (desc, prod)
    with _cache_lock:
        _version_cache[key] = out
    return out


def _read_shell_pwstr(hr, ptr):
    if hr < 0 or not ptr.value:
        return None
    try:
        return c.wstring_at(ptr.value).strip() or None
    finally:
        _ole32.CoTaskMemFree(ptr.value)


def _catalog_with_index(force=False):
    global _catalog_cache
    now = time.monotonic()
    with _cache_lock:
        if not force and _catalog_cache[0] > 0 and now - _catalog_cache[0] < _CACHE_TTL_S:
            return _catalog_cache[1], _catalog_cache[2], _catalog_cache[3], _catalog_cache[4]
    entries = _scan_apps_folder_com()
    by_aumid, by_path, by_stem = _index_catalog(entries)
    with _cache_lock:
        _catalog_cache = (now, entries, by_aumid, by_path, by_stem)
    return entries, by_aumid, by_path, by_stem


def apps_folder_catalog(force=False):
    """Dynamically enumerate live shell:AppsFolder via COM (cached 60s)."""
    return list(_catalog_with_index(force=force)[0])


def _scan_apps_folder_com():
    entries = []
    co_hr = _ole32.CoInitializeEx(None, 0x0)  # COINIT_MULTITHREADED
    co_init = co_hr in (0, 1)
    root = c.c_void_p()
    enum = c.c_void_p()
    try:
        hr = _shell32.SHCreateItemFromParsingName("shell:AppsFolder", None, c.byref(_IID_IShellItem), c.byref(root))
        if hr >= 0 and root.value:
            bind = _vtable_fn(
                root.value, 3, c.c_long, c.c_void_p, c.POINTER(_GUID), c.POINTER(_GUID), c.POINTER(c.c_void_p)
            )
            hr = bind(root.value, None, c.byref(_BHID_EnumItems), c.byref(_IID_IEnumShellItems), c.byref(enum))
        if hr >= 0 and enum.value:
            nxt = _vtable_fn(enum.value, 3, c.c_long, w.ULONG, c.POINTER(c.c_void_p), c.POINTER(w.ULONG))
            while True:
                item = c.c_void_p()
                fetched = w.ULONG(0)
                if nxt(enum.value, 1, c.byref(item), c.byref(fetched)) < 0 or not fetched.value or not item.value:
                    break
                info = c.c_void_p()
                try:
                    get_name = _vtable_fn(item.value, 5, c.c_long, w.DWORD, c.POINTER(c.c_void_p))
                    name_ptr = c.c_void_p()
                    label = _read_shell_pwstr(get_name(item.value, 0, c.byref(name_ptr)), name_ptr)
                    if not label:
                        continue
                    qi = _vtable_fn(item.value, 0, c.c_long, c.POINTER(_GUID), c.POINTER(c.c_void_p))
                    if qi(item.value, c.byref(_IID_IShellItem2), c.byref(info)) < 0 or not info.value:
                        continue
                    get_str = _vtable_fn(info.value, 17, c.c_long, c.POINTER(_PROPERTYKEY), c.POINTER(c.c_void_p))

                    def prop(pkey, read=get_str, item_ptr=info.value):
                        p = c.c_void_p()
                        return _read_shell_pwstr(read(item_ptr, c.byref(pkey), c.byref(p)), p)

                    app_id = prop(_PKEY_APP_ID) or ""
                    target = prop(_PKEY_TARGET)
                    args = prop(_PKEY_ARGUMENTS)
                    if "!" in app_id and all(ch.isalnum() or ch in ".!_-" for ch in app_id):
                        valid_target = target if _is_local_exe(target) else None
                        entries.append(
                            dict(
                                display_name=label,
                                exe_path=valid_target,
                                exe_stem=Path(valid_target).stem.lower() if valid_target else None,
                                aumid=app_id,
                            )
                        )
                    elif _is_local_exe(target) and _benign_shortcut_args(args):
                        entries.append(
                            dict(
                                display_name=label,
                                exe_path=target,
                                exe_stem=Path(target).stem.lower(),
                                aumid=None,
                            )
                        )
                finally:
                    _com_release(info.value)
                    _com_release(item.value)
    except Exception:
        pass
    finally:
        _com_release(enum.value)
        _com_release(root.value)
        if co_init:
            _ole32.CoUninitialize()
    return entries


def _package_app_id(pid):
    try:
        h = w.HANDLE(k.OpenProcess(0x1000, False, pid))
        if not h:
            return None
        try:
            length = w.UINT(256)
            buf = c.create_unicode_buffer(256)
            if k.GetApplicationUserModelId(h, c.byref(length), buf) == 0 and length.value >= 2:
                return buf.value
        finally:
            k.CloseHandle(h)
    except Exception:
        pass
    return None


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


def _identity_with_path(pid):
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
            path = buf.value
            return Path(path).stem, f"{pid},{created.value}", path
    finally:
        k.CloseHandle(h)


def identity(pid):
    rec = _identity_with_path(pid)
    return (rec[0], rec[1]) if rec else None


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


def _window_identity_with_path(handle):
    """Match Rust probe::owner_of for hosted Store apps; never bind the frame host."""
    pid = _window_pid(handle)
    record = _identity_with_path(pid)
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
    return _identity_with_path(owners.pop())


def _window_identity(handle):
    """Match Rust probe::owner_of for hosted Store apps; never bind the frame host."""
    pid = _window_pid(handle)
    record = identity(pid)
    if not record or record[0].lower() != "applicationframehost":
        return record
    full = _window_identity_with_path(handle)
    return (full[0], full[1]) if full else None


def _is_iconic(handle):
    res = u.IsIconic(w.HWND(handle))
    return isinstance(res, int) and res != 0


def _is_visible(handle):
    res = u.IsWindowVisible(w.HWND(handle))
    return isinstance(res, int) and res != 0


def _is_hidden_main(handle):
    h = w.HWND(handle)
    ex = u.GetWindowLongPtrW(h, _GWL_EXSTYLE)
    if (ex & _WS_EX_TOOLWINDOW) and not (ex & _WS_EX_APPWINDOW):
        return False
    style = u.GetWindowLongPtrW(h, _GWL_STYLE)
    req = _WS_CAPTION | _WS_SYSMENU
    return (style & req) == req and u.GetAncestor(h, _GA_ROOTOWNER) == handle


def _display_name_for(stem, image_path, aumid, by_aumid, by_path, by_stem):
    # 1. Localized display name from live shell:AppsFolder (O(1) index, never window titles).
    if aumid:
        hit = by_aumid.get(aumid.lower())
        if hit:
            return hit["display_name"]
    if image_path:
        hit = by_path.get(image_path.replace("/", "\\").lower())
        if hit:
            return hit["display_name"]
    hit = by_stem.get(stem.lower())
    if hit:
        return hit["display_name"]
    # 2. PE version metadata (FileDescription / ProductName).
    desc, prod = file_version_names(image_path)
    for cand in (desc, prod):
        if cand and cand.lower() not in _GENERIC_VERSION_NAMES:
            return cand
    return stem


_EXCLUDED_TRAY_STEMS = {"cmd", "conhost", "powershell", "pwsh", "explorer"}


def _collect_app_entries():
    """Enumerate visible, minimized taskbar, and tray-hidden single-instance apps."""
    visible_or_min = {}
    hidden_candidates = {}
    pid_cache = {}

    def cached_window_id(handle):
        pid = _window_pid(handle)
        rec = pid_cache.get(pid)
        if rec is None:
            rec = _identity_with_path(pid) or False
            pid_cache[pid] = rec
        if not rec:
            return None
        if rec[0].lower() == "applicationframehost":
            return _window_identity_with_path(handle)
        return rec

    @c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def visit(handle, data):
        h = w.HWND(handle)
        visible = bool(u.IsWindowVisible(h))
        if visible:
            iconic = bool(u.IsIconic(h))
            if not iconic and not u.GetWindowTextLengthW(h):
                return True
            if iconic:
                ex = u.GetWindowLongPtrW(h, _GWL_EXSTYLE)
                if (ex & _WS_EX_TOOLWINDOW) and not (ex & _WS_EX_APPWINDOW):
                    return True
            cloaked = w.DWORD()
            c.windll.dwmapi.DwmGetWindowAttribute(h, 14, c.byref(cloaked), 4)
            if cloaked.value:
                return True
            record = cached_window_id(handle)
            if not record:
                return True
            name, key, path = record
            if name.lower() in _EXCLUDED_STEMS:
                return True
            state = "minimized" if iconic else "visible"
            prev = visible_or_min.get(name)
            # Prefer an active on-screen window over a minimized one for the same app.
            if prev is None or (prev["state"] == "minimized" and state == "visible"):
                visible_or_min[name] = dict(name=name, key=key, hwnd=handle, state=state, image_path=path)
        else:
            # Fast kernel-style pre-filter BEFORE GetWindowTextLengthW (avoids cross-process message cost on ~500 hidden windows).
            style = u.GetWindowLongPtrW(h, _GWL_STYLE)
            req = _WS_CAPTION | _WS_SYSMENU
            if (style & req) != req:
                return True
            ex = u.GetWindowLongPtrW(h, _GWL_EXSTYLE)
            if (ex & _WS_EX_TOOLWINDOW) and not (ex & _WS_EX_APPWINDOW):
                return True
            if not u.GetWindowTextLengthW(h):
                return True
            if u.GetAncestor(h, _GA_ROOTOWNER) != handle:
                return True
            record = cached_window_id(handle)
            if record:
                name, key, path = record
                low = name.lower()
                if low not in _EXCLUDED_STEMS and low not in _EXCLUDED_TRAY_STEMS:
                    hidden_candidates.setdefault(
                        name, dict(name=name, key=key, hwnd=handle, state="tray", image_path=path)
                    )
        return True

    if not u.EnumWindows(visit, 0):
        raise RuntimeError("无法列出应用")

    _, by_aumid, by_path, by_stem = _catalog_with_index()
    # Only promote hidden main windows that match an installed catalog app (real tray apps).
    for name, info in hidden_candidates.items():
        if name in visible_or_min:
            continue
        path_l = info["image_path"].replace("/", "\\").lower()
        if path_l in by_path or name.lower() in by_stem:
            visible_or_min[name] = info

    for info in visible_or_min.values():
        pid = int(info["key"].split(",", 1)[0])
        aumid = _package_app_id(pid)
        info["aumid"] = aumid
        desc, prod = file_version_names(info["image_path"])
        info["file_description"] = desc
        info["product_name"] = prod
        info["display_name"] = _display_name_for(info["name"], info["image_path"], aumid, by_aumid, by_path, by_stem)
    return visible_or_min


def _app_windows():
    """Return {exec_stem: (key, hwnd)} including taskbar-minimized windows."""
    result = {}
    minimized = {}

    @c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def visit(handle, data):
        h = w.HWND(handle)
        if not u.IsWindowVisible(h):
            return True
        iconic = bool(u.IsIconic(h))
        if not iconic and not u.GetWindowTextLengthW(h):
            return True
        if iconic:
            ex = u.GetWindowLongPtrW(h, _GWL_EXSTYLE)
            if (ex & _WS_EX_TOOLWINDOW) and not (ex & _WS_EX_APPWINDOW):
                return True
        cloaked = w.DWORD()
        c.windll.dwmapi.DwmGetWindowAttribute(h, 14, c.byref(cloaked), 4)
        if cloaked.value:
            return True
        record = _window_identity(handle)
        if record:
            name, key = record
            if name.lower() not in _EXCLUDED_STEMS:
                if iconic:
                    minimized.setdefault(name, (key, handle))
                else:
                    result.setdefault(name, (key, handle))
        return True

    if not u.EnumWindows(visit, 0):
        raise RuntimeError("无法列出应用")
    for name, pair in minimized.items():
        result.setdefault(name, pair)
    return result


def apps():
    entries = _collect_app_entries()
    items = []
    for name in sorted(entries, key=lambda n: (entries[n]["display_name"].lower(), n.lower())):
        info = entries[name]
        display = info["display_name"]
        suffix = {"minimized": " · 最小化", "tray": " · 托盘"}.get(info["state"], "")
        items.append(
            dict(
                label=display + suffix,
                key=info["key"],
                exec=name,
                display_name=display,
                file_description=info.get("file_description"),
                product_name=info.get("product_name"),
                state=info["state"],
            )
        )
    return items


def suggest_app(query, app_list=None):
    """Exact case-insensitive match aligned with macOS ApplicationNames.swift.

    - No third-party brand aliases or fuzzy guessing.
    - Identity (process stem / PE ProductName / FileDescription / http\\UserChoice
      default browser) strictly outranks localized display name.
    - A tie (>= 2 distinct apps at the deciding tier) returns None.
    """
    raw = str(query or "").strip()
    q = raw.lower()
    if not q:
        return None
    q_stem = q[:-4] if q.endswith(".exe") else q
    items = apps() if app_list is None else app_list

    # 1. System-level default browser query via Registry http\UserChoice.
    if q in _DEFAULT_BROWSER_QUERIES:
        browser = default_browser()
        if not browser:
            return None
        stem = browser["exe_stem"]
        hits = [item for item in items if _norm(item.get("exec") or item.get("label")) == stem]
        return hits[0] if len(hits) == 1 else None

    # 2. Tier 1 (Identity: process stem / PE ProductName / FileDescription) vs Tier 2 (Localized display name).
    identity_hits = []
    localized_hits = []
    for item in items:
        exec_stem = _norm(item.get("exec") or "")
        ver_names = {
            str(v).strip().lower()
            for v in (item.get("product_name"), item.get("file_description"))
            if isinstance(v, str) and v.strip()
        }
        if exec_stem == q_stem or (exec_stem and f"{exec_stem}.exe" == q) or q in ver_names:
            identity_hits.append(item)
        else:
            disp = str(item.get("display_name") or item.get("label") or "").strip().lower()
            if disp == q:
                localized_hits.append(item)
    winners = identity_hits if identity_hits else localized_hits
    return winners[0] if len(winners) == 1 else None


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


def _activate_aumid(aumid):
    co_hr = _ole32.CoInitializeEx(None, 0x0)
    co_init = co_hr in (0, 1)
    mgr = c.c_void_p()
    try:
        hr = _ole32.CoCreateInstance(
            c.byref(_CLSID_AppActivationMgr), None, 0x4, c.byref(_IID_IAppActivationMgr), c.byref(mgr)
        )
        if hr < 0 or not mgr.value:
            return False
        act = _vtable_fn(mgr.value, 3, c.c_long, w.LPCWSTR, w.LPCWSTR, w.DWORD, c.POINTER(w.DWORD))
        pid_out = w.DWORD(0)
        return act(mgr.value, aumid, None, 0, c.byref(pid_out)) >= 0
    except Exception:
        return False
    finally:
        _com_release(mgr.value)
        if co_init:
            _ole32.CoUninitialize()


def _wake_tray_bound(name, key, mode="background"):
    """Wake a tray-hidden window belonging strictly to the bound (name, key) instance."""
    try:
        pid = int(key.split(",", 1)[0])
    except (ValueError, AttributeError):
        return None
    rec = _identity_with_path(pid)
    if not rec or (rec[0], rec[1]) != (name, key):
        return None
    image_path = rec[2]
    hidden_hwnd = None

    @c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def find_hidden(handle, _):
        nonlocal hidden_hwnd
        if hidden_hwnd or u.IsWindowVisible(w.HWND(handle)):
            return True
        if _is_hidden_main(handle) and _window_identity(handle) == (name, key):
            hidden_hwnd = handle
            return False
        return True

    u.EnumWindows(find_hidden, 0)
    if hidden_hwnd:
        cmd = _SW_SHOWNOACTIVATE if mode != "drive" else _SW_SHOW
        u.ShowWindowAsync(w.HWND(hidden_hwnd), cmd)
        deadline = time.monotonic() + 1.2
        while time.monotonic() < deadline:
            if (
                _is_visible(hidden_hwnd)
                and not _is_iconic(hidden_hwnd)
                and _window_identity(hidden_hwnd) == (name, key)
            ):
                return hidden_hwnd
            time.sleep(0.015)

    # ADR 0003: background mode must never call ActivateApplication(AO_NONE) or
    # re-spawn an executable, both of which steal foreground focus.
    if mode != "drive":
        return None

    # Fallback: single-instance wake via verified catalog AUMID or exact same zero-arg .exe.
    aumid = _package_app_id(pid)
    catalog = apps_folder_catalog()
    matched = None
    if aumid:
        for e in catalog:
            if e.get("aumid") and e["aumid"].lower() == aumid.lower():
                matched = e
                break
    if not matched:
        for e in catalog:
            if e.get("exe_path") and _same_app_image(e["exe_path"], image_path):
                matched = e
                break
    if not matched:
        return None
    woke = False
    if matched.get("aumid"):
        woke = _activate_aumid(matched["aumid"])
    elif matched.get("exe_path") and Path(matched["exe_path"]).is_file():
        try:
            spawn_breakaway(
                [matched["exe_path"]],
                cwd=str(Path(matched["exe_path"]).parent),
                stdin=sp.DEVNULL,
                stdout=sp.DEVNULL,
                stderr=sp.DEVNULL,
                base_flags=getattr(sp, "CREATE_NO_WINDOW", 0),
            )
            woke = True
        except OSError:
            woke = False
    if not woke:
        return None
    deadline = time.monotonic() + 2.5
    while time.monotonic() < deadline:
        binding, handle = _app_windows().get(name, (None, None))
        if binding == key and handle and not _is_iconic(handle) and _window_identity(handle) == (name, key):
            return handle
        time.sleep(0.04)
    return None


def _lookup_app_window(name):
    windows = _app_windows()
    hit = windows.get(name)
    if hit is not None:
        return name, hit
    low = name.lower()
    for actual, pair in windows.items():
        if actual.lower() == low:
            return actual, pair
    return name, (None, None)


def _identity_matches(actual, name, key):
    return actual is not None and actual[1] == key and actual[0].lower() == name.lower()


def prepare_bound_app(name, key, mode="background", display=None):
    """Restore a minimized or tray-hidden bound app before launching stardive-windows.

    In background mode, restores with SW_SHOWNOACTIVATE so the user's
    foreground window focus is never stolen.
    """
    actual_name, (binding, handle) = _lookup_app_window(name)
    if binding != key or not handle or not _identity_matches(_window_identity(handle), actual_name, key):
        woken = _wake_tray_bound(actual_name, key, mode=mode)
        if not woken:
            return "target_changed"
        if not on_display(woken, display):
            return "target_other_display"
        return "target_woken"
    if _is_iconic(handle):
        cmd = _SW_SHOWNOACTIVATE if mode != "drive" else _SW_RESTORE
        u.ShowWindowAsync(w.HWND(handle), cmd)
        deadline = time.monotonic() + 1.2
        while time.monotonic() < deadline:
            if not _is_iconic(handle) and _identity_matches(_window_identity(handle), actual_name, key):
                if not on_display(handle, display):
                    return "target_other_display"
                return "target_restored"
            time.sleep(0.015)
        return "target_changed"
    if not on_display(handle, display):
        return "target_other_display"
    return "target_ready"


def focus_bound_app(name, key, display=None):
    """Return the island's foreground to the selected process before its first frame."""
    actual_name, (binding, handle) = _lookup_app_window(name)
    if binding != key or not handle or not _identity_matches(_window_identity(handle), actual_name, key):
        woken = _wake_tray_bound(actual_name, key, mode="drive")
        if not woken:
            return "target_changed"
        handle = woken
    if _is_iconic(handle):
        u.ShowWindowAsync(w.HWND(handle), _SW_RESTORE)
        deadline = time.monotonic() + 1.2
        while time.monotonic() < deadline:
            if not _is_iconic(handle):
                break
            time.sleep(0.015)
        if _is_iconic(handle) or not _identity_matches(_window_identity(handle), actual_name, key):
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
            and _identity_matches(_window_identity(handle), actual_name, key)
            and on_display(handle, display)
        ):
            return "target_focused"
        time.sleep(0.025)
    return "focus_blocked"
