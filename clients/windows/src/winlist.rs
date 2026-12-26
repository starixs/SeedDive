//! Top-level windows and process identity, pure: the real backend reads the
//! raw values with EnumWindows, GetWindowThreadProcessId, IsWindowVisible,
//! IsIconic, DwmGetWindowAttribute (DWMWA_CLOAKED, DWMWA_EXTENDED_FRAME_BOUNDS),
//! GetClassNameW, EnumChildWindows (Store app frames only) and the process
//! image path, and hands them here. Process identity is pid plus creation
//! time (GetProcessTimes); a process counts as alive only while a zero-timeout
//! wait on its handle times out (win/probe.rs), never from its exit time.

use std::collections::VecDeque;
use std::num::NonZeroIsize;
use std::time::Duration;

use freefall_client_core::lines::Button;
use freefall_client_core::plan::PlannedEvent;
use freefall_client_core::privacy::{TargetBinding, WindowInfo};

/// Which monitor streams a re-enumerated layout invalidates (#748), pure:
/// a stream (keyed by -(display index + 1)) survives only when its monitor
/// still exists at the same index with the same handle and rect. Handles
/// and rects arrive as plain values so this runs on any OS; the Windows
/// backend maps its HMONITOR/RECT pairs in and drops the returned keys.
pub fn stale_monitor_keys(old: &[(isize, [i32; 4])], new: &[(isize, [i32; 4])]) -> Vec<isize> {
    let mut stale = Vec::new();
    for (i, (handle, rect)) in old.iter().enumerate() {
        let survives = new.get(i).is_some_and(|(h, r)| h == handle && r == rect);
        if !survives {
            stale.push(-((i as isize) + 1));
        }
    }
    stale
}

/// A FILETIME (100 ns ticks since 1601) as one number: the process creation
/// time that pins a pid to one process instance.
pub fn filetime(low: u32, high: u32) -> u64 {
    ((high as u64) << 32) | low as u64
}

/// One top-level window as EnumWindows reports it, in z-order (topmost first).
#[derive(Debug, Clone, Default, PartialEq)]
pub struct RawWindow {
    /// HWND as an integer, so this stays OS-neutral.
    pub hwnd: isize,
    pub pid: u32,
    pub visible: bool,
    /// DWMWA_CLOAKED: on another virtual desktop, or a suspended UWP frame.
    pub cloaked: bool,
    pub iconic: bool,
    /// WS_EX_TOOLWINDOW without WS_EX_APPWINDOW (tooltips, floating palettes
    /// still count: they are the app's pixels; only invisible ones are dropped).
    pub tool: bool,
    /// DWMWA_EXTENDED_FRAME_BOUNDS: `[left, top, right, bottom]` in physical
    /// pixels, without the invisible resize borders.
    pub bounds: [i32; 4],
    /// GetClassNameW.
    pub class: String,
    /// A Store app frame's child windows as (class, pid, hwnd); empty otherwise.
    pub hosted: Vec<(String, u32, isize)>,
    /// The window's own process image is ApplicationFrameHost.exe (read only
    /// for windows of FRAME_HOST_CLASS).
    pub frame_host: bool,
}

/// The frame every Store (UWP) app is drawn in. It belongs to
/// ApplicationFrameHost.exe, which all Store apps share.
pub const FRAME_HOST_CLASS: &str = "ApplicationFrameWindow";
/// The Store app's own window inside that frame, owned by the app's process.
pub const CORE_WINDOW_CLASS: &str = "Windows.UI.Core.CoreWindow";
/// The process that draws every Store app frame.
pub const FRAME_HOST_IMAGE: &str = "ApplicationFrameHost.exe";

/// Extended window style bits used to distinguish floating tool windows from
/// taskbar-owning app windows (`WS_EX_TOOLWINDOW` without `WS_EX_APPWINDOW`).
/// Verified against the Windows SDK constants in `win/probe.rs`.
pub const WS_EX_TOOLWINDOW_BIT: u32 = 0x0000_0080;
pub const WS_EX_APPWINDOW_BIT: u32 = 0x0004_0000;

/// True when `ex_style` marks a floating tool window that is not an app window.
pub fn is_tool_ex_style(ex_style: u32) -> bool {
    ex_style & WS_EX_TOOLWINDOW_BIT != 0 && ex_style & WS_EX_APPWINDOW_BIT == 0
}

/// Known auxiliary IME tool overlay classes observed in WinLab that can share
/// a target app's PID while visible, uncloaked, non-minimized and marked as a
/// tool window (`WS_EX_TOOLWINDOW` without `WS_EX_APPWINDOW`).
pub const IME_TOOL_OVERLAY_CLASSES: [&str; 5] =
    ["SoPY_Status", "MSCTFIME UI", "IME", "Default IME", "CiceroUIWndFrame"];

/// True when `w` is a provable non-interactive auxiliary IME tool overlay
/// rather than a business UIA/Proof window root.
pub fn is_ime_tool_overlay(w: &RawWindow) -> bool {
    w.on_screen() && w.tool && IME_TOOL_OVERLAY_CLASSES.contains(&w.class.as_str())
}

/// The target's on-screen candidate windows for UIA inspection and guarded-key
/// receiver proof, bottom first (paint order), excluding provable auxiliary IME
/// tool overlays.
///
/// Physical occlusion, pixel capture and sharing-scope checks still use
/// [`window_infos`] and [`paint_order`] so no visible pixels are hidden.
pub fn uia_candidate_windows<'a>(
    raws: &'a [RawWindow],
    binding: TargetBinding,
    start_time: &dyn Fn(u32) -> Option<u64>,
) -> Vec<&'a RawWindow> {
    raws.iter()
        .rev()
        .filter(|w| w.on_screen() && !is_ime_tool_overlay(w))
        .filter(|w| {
            let (pid, _) = owner(w);
            pid == binding.pid && start_time(pid) == Some(binding.start_time)
        })
        .collect()
}

/// The unique on-screen business root for guarded background key delivery,
/// returning `(hwnd, rect)` only when exactly one non-IME, non-shell window
/// of `binding` exists on screen.
pub fn unique_proof_window(
    raws: &[RawWindow],
    binding: TargetBinding,
    start_time: &dyn Fn(u32) -> Option<u64>,
) -> Option<(isize, [f64; 4])> {
    let candidates = uia_candidate_windows(raws, binding, start_time);
    let [win] = candidates.as_slice() else {
        return None;
    };
    if is_shell_window(&win.class) {
        return None;
    }
    Some((win.hwnd, win.rect()))
}

/// Resolve the foreground target for full-screen `inspect`, ignoring provable
/// auxiliary IME tool overlays.
pub fn inspect_foreground_target(
    raws: &[RawWindow],
    foreground: isize,
    start_time: &dyn Fn(u32) -> Option<u64>,
) -> Option<TargetBinding> {
    let w = raws
        .iter()
        .find(|w| w.hwnd == foreground && w.on_screen() && !is_ime_tool_overlay(w))?;
    let (pid, _) = owner(w);
    Some(TargetBinding {
        pid,
        start_time: start_time(pid)?,
    })
}

/// True when `w` is our own process's native DirectComposition zero-focus
/// overlay popup whose `GWLP_USERDATA` matches `active_indicator`.
pub fn is_same_process_native_ink(
    self_pid: u32,
    active_indicator: Option<NonZeroIsize>,
    w: &RawWindow,
    tag: isize,
    style: isize,
) -> bool {
    let Some(expected) = active_indicator else {
        return false;
    };
    w.pid == self_pid
        && tag == expected.get()
        && w.tool
        && w.class == crate::draw::OVERLAY_CLASS
        && crate::draw::overlay_ex_style_has_zero_focus(style)
}

/// Top-level windows of the Windows shell that explorer.exe owns besides its
/// folder windows: the desktop (Progman, WorkerW), the taskbars, and the
/// desktop window's own class.
pub const SHELL_CLASSES: [&str; 5] = [
    "Progman",
    "WorkerW",
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "#32769",
];

/// The window class is one of the shell's desktop or taskbar windows.
pub fn is_shell_window(class: &str) -> bool {
    SHELL_CLASSES.contains(&class)
}

/// Window classes of a File Explorer folder window.
pub const FOLDER_CLASSES: [&str; 2] = ["CabinetWClass", "ExploreWClass"];

/// The windows UI Automation reads for a target, from its windows as
/// (hwnd, class) in the order given. File Explorer owns the desktop and the
/// taskbars too; reading those returns the desktop icons instead of the open
/// folder, so while the target has a folder window the shell's windows (and
/// any window whose class could not be read) are left out. Without a folder
/// window nothing changes, for File Explorer and every other app.
pub fn ax_windows(windows: &[(isize, &str)]) -> Vec<isize> {
    let folder = windows.iter().any(|(_, class)| FOLDER_CLASSES.contains(class));
    windows
        .iter()
        .filter(|(_, class)| !folder || !(class.is_empty() || is_shell_window(class)))
        .map(|(h, _)| *h)
        .collect()
}

/// The image path names the Store frame host (any folder, any case).
pub fn is_frame_host_image(image_path: &str) -> bool {
    image_path
        .rsplit(['\\', '/'])
        .next()
        .is_some_and(|f| f.eq_ignore_ascii_case(FRAME_HOST_IMAGE))
}

/// The app process a top-level window belongs to, and the window UI
/// Automation starts from. A Store app frame is attributed to the app's own
/// process through its CoreWindow child, so binding Calculator never binds
/// the frame host that draws every Store app. Only a window whose class is
/// the frame's *and* whose process is ApplicationFrameHost.exe is
/// re-attributed: any other program can register that class name. A frame
/// without that child (the app is suspended) stays with the frame host and
/// never matches a Store app target. (From public #75 by Kaviraj19.)
pub fn owner(w: &RawWindow) -> (u32, isize) {
    if w.class == FRAME_HOST_CLASS
        && w.frame_host
        && let Some((_, pid, hwnd)) = w
            .hosted
            .iter()
            .find(|(class, pid, _)| class == CORE_WINDOW_CLASS && *pid != w.pid)
    {
        return (*pid, *hwnd);
    }
    (w.pid, w.hwnd)
}

impl RawWindow {
    pub fn on_screen(&self) -> bool {
        self.visible
            && !self.cloaked
            && !self.iconic
            && self.bounds[2] > self.bounds[0]
            && self.bounds[3] > self.bounds[1]
    }
    /// A taskbar-minimized top-level window that can be restored before capture.
    pub fn minimized_candidate(&self) -> bool {
        self.visible && !self.cloaked && self.iconic && !self.tool
    }
    pub fn rect(&self) -> [f64; 4] {
        let [l, t, r, b] = self.bounds;
        [l as f64, t as f64, (r - l) as f64, (b - t) as f64]
    }
}

/// A matched target window for `--private`, including whether it is minimized
/// and needs restoration before capture/UIA starts.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct TargetMatch {
    pub binding: TargetBinding,
    pub hwnd: isize,
    pub iconic: bool,
}

/// Local, sub-millisecond classification of a bound target's window placement
/// on the desktop (computed purely from `EnumWindows` Z-order + foreground HWND).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum WindowPlacement {
    /// Target has an on-screen window that currently holds foreground focus.
    Foreground,
    /// Target has an on-screen window in the background with no overlapping window above it.
    BackgroundVisible,
    /// Target has an on-screen window in the background partially or fully covered by another process.
    BackgroundOccluded,
    /// Target has a visible top-level window minimized to the taskbar (`IsIconic`).
    Minimized,
    /// Target only has cloaked windows (another virtual desktop or suspended Store app).
    Cloaked,
    /// Process is alive, but has no visible/minimized/cloaked top-level window (e.g. tray-hidden).
    Hidden,
    /// Target process is no longer running (or its PID was reused).
    NotRunning,
}

fn rects_overlap(a: [i32; 4], b: [i32; 4]) -> bool {
    a[0] < b[2] && a[2] > b[0] && a[1] < b[3] && a[3] > b[1]
}

/// Classify a bound target's placement from `EnumWindows` (topmost first) and
/// `GetForegroundWindow`, without touching any model or UIA tree.
pub fn classify_placement(
    raws: &[RawWindow],
    target: TargetBinding,
    foreground_hwnd: isize,
    start_time: &dyn Fn(u32) -> Option<u64>,
) -> WindowPlacement {
    if start_time(target.pid) != Some(target.start_time) {
        return WindowPlacement::NotRunning;
    }
    let mut above_other: Vec<[i32; 4]> = Vec::new();
    let mut best_background: Option<WindowPlacement> = None;
    let mut saw_minimized = false;
    let mut saw_cloaked = false;

    for w in raws {
        let (pid, core_hwnd) = owner(w);
        let is_mine = pid == target.pid && start_time(pid) == Some(target.start_time);
        if is_mine {
            if w.on_screen() {
                if foreground_hwnd != 0 && (w.hwnd == foreground_hwnd || core_hwnd == foreground_hwnd) {
                    return WindowPlacement::Foreground;
                }
                let occluded = above_other.iter().any(|r| rects_overlap(*r, w.bounds));
                let state = if occluded {
                    WindowPlacement::BackgroundOccluded
                } else {
                    WindowPlacement::BackgroundVisible
                };
                if best_background.is_none() || state == WindowPlacement::BackgroundVisible {
                    best_background = Some(state);
                }
            } else if w.iconic && w.visible && !w.cloaked {
                saw_minimized = true;
            } else if w.cloaked {
                saw_cloaked = true;
            }
        } else if w.on_screen() && !w.tool && !is_shell_window(&w.class) {
            above_other.push(w.bounds);
        }
    }

    if let Some(bg) = best_background {
        bg
    } else if saw_minimized {
        WindowPlacement::Minimized
    } else if saw_cloaked {
        WindowPlacement::Cloaked
    } else {
        WindowPlacement::Hidden
    }
}

/// Visible windows (not cloaked, not minimized) with their owning app
/// instance; windows whose process start time cannot be read are left out
/// (they can never match a binding). Order kept: topmost first.
pub fn window_infos(raws: &[RawWindow], start_time: &dyn Fn(u32) -> Option<u64>) -> Vec<(isize, WindowInfo)> {
    raws.iter()
        .filter(|w| w.visible)
        .filter_map(|w| {
            let (pid, _) = owner(w);
            let start_time = start_time(pid)?;
            Some((
                w.hwnd,
                WindowInfo {
                    owner: TargetBinding { pid, start_time },
                    rect: w.rect(),
                    on_screen: w.on_screen(),
                },
            ))
        })
        .collect()
}

/// Count the windows selected for this frame, in paint order. A window
/// can contribute several clips where the target's windows overlap.
#[cfg(any(windows, test))]
pub(crate) fn window_item_error(
    live: &[isize],
    failed: isize,
    foreground: isize,
    error: impl std::fmt::Display,
) -> String {
    let mut seen = std::collections::HashSet::new();
    let mut position = None;
    for &window in live {
        if seen.insert(window) && window == failed {
            position = Some(seen.len());
        }
    }
    let foreground = match foreground {
        0 => "unknown",
        h if h == failed => "yes",
        _ => "no",
    };
    let window = match position {
        Some(i) => format!("target window {i} of {} for this frame, back to front", seen.len()),
        None => "target window".into(),
    };
    format!("capture: window item: {error} ({window}, foreground just after failure={foreground})")
}

/// The target's windows to capture in Private mode, bottom first (paint
/// order), so where two of its windows overlap the upper one wins.
pub fn paint_order(windows: &[(isize, WindowInfo)], binding: TargetBinding) -> Vec<(isize, [f64; 4])> {
    windows
        .iter()
        .rev()
        .filter(|(_, w)| w.owner == binding && w.on_screen)
        .map(|(h, w)| (*h, w.rect))
        .collect()
}

/// The first non-null window of `candidates` (focus, caret, active), else
/// `fallback` (the target's topmost window). Background keys go there.
pub fn first_window(candidates: &[isize], fallback: isize) -> isize {
    candidates.iter().copied().find(|h| *h != 0).unwrap_or(fallback)
}

/// `--private NAME`: the executable's file stem, case-insensitive
/// (`notepad`, `Notepad.exe` and a full path all match notepad.exe).
pub fn exe_matches(image_path: &str, name: &str) -> bool {
    let file = image_path.rsplit(['\\', '/']).next().unwrap_or(image_path);
    let stem = file
        .strip_suffix(".exe")
        .or_else(|| file.strip_suffix(".EXE"))
        .unwrap_or(file);
    let want = name.rsplit(['\\', '/']).next().unwrap_or(name);
    let want = want
        .strip_suffix(".exe")
        .or_else(|| want.strip_suffix(".EXE"))
        .unwrap_or(want);
    !want.is_empty() && stem.eq_ignore_ascii_case(want)
}

/// Pick the app instance for `--private NAME`: the process of the topmost
/// visible window whose executable matches. `image` answers the image path
/// of a pid (QueryFullProcessImageNameW).
pub fn find_target(
    windows: &[(isize, WindowInfo)],
    name: &str,
    image: &dyn Fn(u32) -> Option<String>,
) -> Result<TargetBinding, String> {
    if let Some(refused) = refusal(name) {
        return Err(refused);
    }
    windows
        .iter()
        .filter(|(_, w)| w.on_screen)
        .find(|(_, w)| image(w.owner.pid).is_some_and(|p| exe_matches(&p, name)))
        .map(|(_, w)| w.owner)
        .ok_or_else(|| {
            let missing = format!("no visible window of an app named {name:?}; start it first");
            // Windows Terminal draws cmd, PowerShell and every other console
            // program it hosts, so those have no window of their own and
            // `--private cmd` finds nothing (public #919). Binding Windows
            // Terminal instead would share every Terminal window and every
            // tab, other programs' included, so Private mode never does that
            // and the hint does not suggest it.
            let terminal = windows
                .iter()
                .any(|(_, w)| w.on_screen && image(w.owner.pid).is_some_and(|p| exe_matches(&p, TERMINAL)));
            if terminal && !exe_matches(name, TERMINAL) {
                let stem = name.rsplit(['\\', '/']).next().unwrap_or(name);
                format!(
                    "{missing}. If it runs in Windows Terminal, Private mode cannot share it: Windows \
                     Terminal shows it inside a window whose tabs can hold other programs. Start it in \
                     a console window of its own (conhost.exe {stem}) and try again"
                )
            } else {
                missing
            }
        })
}

/// The executable that hosts console programs on Windows 11 (public #919).
const TERMINAL: &str = "WindowsTerminal";

/// Names Private mode never binds, whatever is on screen: each one draws
/// windows that belong to other programs.
pub fn refusal(name: &str) -> Option<String> {
    // Windows Terminal holds many tabs, each running its own program, so
    // binding it could show or type into the wrong tab (public #919).
    if exe_matches(name, TERMINAL) {
        return Some(
            "Private mode cannot share Windows Terminal: its tabs can hold other programs, so \
             the agent could see or type into the wrong one. Start the shell in a console window \
             of its own (for example conhost.exe powershell) and name the shell instead (--private \
             powershell)"
                .to_string(),
        );
    }
    // ApplicationFrameHost draws the frame of every Store app. A frame whose
    // app cannot be read (suspended, starting) stays with it, so binding it
    // could share another Store app's window (public #1240).
    if exe_matches(name, FRAME_HOST_IMAGE) {
        return Some(
            "Private mode cannot share ApplicationFrameHost: it draws the frame of every Store \
             app, so the agent could see another app. Name the Store app itself instead (for \
             example Notepad or CalculatorApp)"
                .to_string(),
        );
    }
    None
}

/// The most windows a no-match report lists.
const MAX_CONSIDERED: usize = 40;
/// The most characters of a window title a no-match report shows.
const MAX_TITLE: usize = 60;

/// Find the best matching on-screen or taskbar-minimized window for `--private`.
///
/// Prefers on-screen windows over minimized ones, and when `expected` is set
/// (`STARDIVE_BOUND_INSTANCE`), prefers that exact process instance. Refuses
/// `WindowsTerminal` and `ApplicationFrameHost` both by requested name and by
/// resolved executable path so localized aliases can never bypass the boundary.
pub fn find_target_candidate(
    raws: &[RawWindow],
    name: &str,
    expected: Option<TargetBinding>,
    start_time: &dyn Fn(u32) -> Option<u64>,
    image: &dyn Fn(u32) -> Option<String>,
    matches: &dyn Fn(u32, &str) -> bool,
) -> Result<Option<TargetMatch>, String> {
    if let Some(refused) = refusal(name) {
        return Err(refused);
    }
    let mut best_on_screen: Option<TargetMatch> = None;
    let mut best_minimized: Option<TargetMatch> = None;
    for w in raws {
        if !w.on_screen() && !w.minimized_candidate() {
            continue;
        }
        let (pid, _) = owner(w);
        let Some(st) = start_time(pid) else { continue };
        let Some(path) = image(pid) else { continue };
        if !matches(pid, &path) {
            continue;
        }
        if let Some(refused) = refusal(&path) {
            return Err(refused);
        }
        let binding = TargetBinding { pid, start_time: st };
        let candidate = TargetMatch {
            binding,
            hwnd: w.hwnd,
            iconic: w.iconic,
        };
        if expected == Some(binding) {
            if !w.iconic {
                return Ok(Some(candidate));
            }
            if best_minimized.is_none_or(|b| b.binding != binding) {
                best_minimized = Some(candidate);
            }
            continue;
        }
        if !w.iconic {
            best_on_screen.get_or_insert(candidate);
        } else {
            best_minimized.get_or_insert(candidate);
        }
    }
    if let Some(exp) = expected
        && let Some(min_match) = best_minimized
        && min_match.binding == exp
    {
        return Ok(Some(min_match));
    }
    Ok(best_on_screen.or(best_minimized))
}

/// Format the diagnostic no-match report for `--private NAME`.
pub fn format_no_target(
    raws: &[RawWindow],
    name: &str,
    start_time: &dyn Fn(u32) -> Option<u64>,
    image: &dyn Fn(u32) -> Option<String>,
    title: &dyn Fn(isize) -> String,
) -> String {
    let missing = format!("no visible window of an app named {name:?}; start it first");
    let terminal = raws.iter().any(|w| {
        if !w.on_screen() {
            return false;
        }
        let (pid, _) = owner(w);
        start_time(pid).is_some() && image(pid).is_some_and(|p| exe_matches(&p, TERMINAL))
    });
    let base = if terminal && !exe_matches(name, TERMINAL) {
        let stem = name.rsplit(['\\', '/']).next().unwrap_or(name);
        format!(
            "{missing}. If it runs in Windows Terminal, Private mode cannot share it: Windows \
             Terminal shows it inside a window whose tabs can hold other programs. Start it in \
             a console window of its own (conhost.exe {stem}) and try again"
        )
    } else {
        missing
    };
    let lines = considered(raws, start_time, image, title);
    if lines.is_empty() {
        return format!("{base}. No visible window was found at all");
    }
    format!(
        "{base}. Windows considered (titles can name your files; edit them before sharing this):\n{}",
        lines.join("\n")
    )
}

/// [`find_target`] over the raw window list. When no window matches, the
/// error lists the visible top-level windows that were considered (title,
/// process file name, and why each does not count), so a user can report
/// what StarDive saw (public #1240, #863). `title` reads a window's title
/// (GetWindowTextW); it is only called on that failure path.
pub fn find_target_in(
    raws: &[RawWindow],
    name: &str,
    start_time: &dyn Fn(u32) -> Option<u64>,
    image: &dyn Fn(u32) -> Option<String>,
    title: &dyn Fn(isize) -> String,
) -> Result<TargetBinding, String> {
    if let Some(refused) = refusal(name) {
        return Err(refused);
    }
    find_target(&window_infos(raws, start_time), name, image).map_err(|missing| {
        let lines = considered(raws, start_time, image, title);
        if lines.is_empty() {
            return format!("{missing}. No visible window was found at all");
        }
        format!(
            "{missing}. Windows considered (titles can name your files; edit them before sharing \
             this):\n{}",
            lines.join("\n")
        )
    })
}

/// One line per visible top-level window, topmost first: title, process
/// file name (never the folder), pid, and why it counts or not.
fn considered(
    raws: &[RawWindow],
    start_time: &dyn Fn(u32) -> Option<u64>,
    image: &dyn Fn(u32) -> Option<String>,
    title: &dyn Fn(isize) -> String,
) -> Vec<String> {
    let visible: Vec<&RawWindow> = raws.iter().filter(|w| w.visible).collect();
    let mut lines: Vec<String> = visible
        .iter()
        .take(MAX_CONSIDERED)
        .map(|w| {
            let (pid, _) = owner(w);
            let path = image(pid);
            let file = path
                .as_deref()
                .map(|p| p.rsplit(['\\', '/']).next().unwrap_or(p).to_string())
                .unwrap_or_else(|| "(process not readable)".to_string());
            let state = if start_time(pid).is_none() {
                "process not readable, so never matched"
            } else if w.class == FRAME_HOST_CLASS && w.frame_host && pid == w.pid {
                "Store app frame whose app was not found (suspended or starting)"
            } else if w.cloaked {
                "cloaked (another desktop, or a suspended Store app)"
            } else if w.iconic {
                "minimized"
            } else if !w.on_screen() {
                "zero size"
            } else {
                "on screen"
            };
            let t = title(w.hwnd);
            let mut shown: String = t.chars().take(MAX_TITLE).collect();
            if t.chars().count() > MAX_TITLE {
                shown.push('…');
            }
            format!("  {shown:?} {file} (pid {pid}): {state}")
        })
        .collect();
    if visible.len() > MAX_CONSIDERED {
        lines.push(format!("  … and {} more", visible.len() - MAX_CONSIDERED));
    }
    lines
}

#[cfg(test)]
mod tests {
    use super::*;

    fn raw(hwnd: isize, pid: u32, bounds: [i32; 4]) -> RawWindow {
        RawWindow {
            hwnd,
            pid,
            visible: true,
            bounds,
            ..Default::default()
        }
    }

    #[test]
    fn filetime_joins_the_halves() {
        assert_eq!(filetime(0x0000_0001, 0x01DB_0000), 0x01DB_0000_0000_0001);
    }

    #[test]
    fn lists_visible_uncloaked_windows_with_their_instance() {
        let mut cloaked = raw(3, 20, [0, 0, 100, 100]);
        cloaked.cloaked = true;
        let mut minimized = raw(4, 10, [0, 0, 100, 100]);
        minimized.iconic = true;
        let mut hidden = raw(5, 10, [0, 0, 100, 100]);
        hidden.visible = false;
        let raws = [
            raw(1, 10, [100, 50, 500, 350]),
            raw(2, 99, [0, 0, 10, 10]),
            cloaked,
            minimized,
            hidden,
        ];
        let start = |pid: u32| (pid != 99).then_some(pid as u64 * 1000);
        let list = window_infos(&raws, &start);
        assert_eq!(list.len(), 3, "hidden and unreadable processes dropped: {list:?}");
        assert_eq!(
            list[0].1,
            WindowInfo {
                owner: TargetBinding {
                    pid: 10,
                    start_time: 10000
                },
                rect: [100.0, 50.0, 400.0, 300.0],
                on_screen: true
            }
        );
        assert!(!list[1].1.on_screen, "cloaked is not on screen");
        assert!(!list[2].1.on_screen, "minimized is not on screen");
    }

    #[test]
    fn a_store_app_frame_belongs_to_the_app_not_the_frame_host() {
        let mut frame = raw(1, 500, [0, 0, 300, 400]);
        frame.class = FRAME_HOST_CLASS.into();
        frame.frame_host = true;
        frame.hosted = vec![
            ("ApplicationFrameTitleBarWindow".into(), 500, 11),
            (CORE_WINDOW_CLASS.into(), 42, 12),
        ];
        assert_eq!(owner(&frame), (42, 12), "the app's process, read from its CoreWindow");
        // The class name alone is not enough: any program can register it.
        let mut imposter = frame.clone();
        imposter.frame_host = false;
        assert_eq!(
            owner(&imposter),
            (500, 1),
            "not ApplicationFrameHost.exe: never re-attributed"
        );
        let list = window_infos(&[frame.clone()], &|pid| Some(pid as u64));
        assert_eq!(
            (list[0].0, list[0].1.owner.pid),
            (1, 42),
            "the frame is listed (captured) as the app's window"
        );
        // Suspended: the CoreWindow is gone, the frame stays with the host.
        frame.hosted.truncate(1);
        assert_eq!(owner(&frame), (500, 1));
        // Only the frame class is re-attributed, never an ordinary window.
        let mut other = raw(2, 7, [0, 0, 1, 1]);
        other.hosted = vec![(CORE_WINDOW_CLASS.into(), 42, 12)];
        assert_eq!(owner(&other), (7, 2));
    }

    #[test]
    fn names_the_frame_host_image_in_any_folder_and_case() {
        assert!(is_frame_host_image(r"C:\Windows\System32\ApplicationFrameHost.exe"));
        assert!(is_frame_host_image(r"C:\WINDOWS\system32\applicationframehost.EXE"));
        // A look-alike name in a writable folder (not a user profile path, which the leak scan refuses).
        assert!(!is_frame_host_image(r"C:\Windows\Temp\ApplicationFrameHost.exe.evil"));
        assert!(!is_frame_host_image(r"C:\x\NotApplicationFrameHost.exe"));
        assert!(!is_frame_host_image(""));
    }

    #[test]
    fn binding_one_store_app_never_captures_another() {
        let frame = |hwnd, app_pid, core| RawWindow {
            class: FRAME_HOST_CLASS.into(),
            frame_host: true,
            hosted: vec![(CORE_WINDOW_CLASS.into(), app_pid, core)],
            ..raw(hwnd, 500, [0, 0, 100, 100])
        };
        let list = window_infos(&[frame(1, 42, 11), frame(2, 43, 12)], &|pid| Some(pid as u64));
        let calculator = TargetBinding {
            pid: 42,
            start_time: 42,
        };
        let order = paint_order(&list, calculator);
        assert_eq!(
            order.iter().map(|(h, _)| *h).collect::<Vec<_>>(),
            vec![1],
            "only Calculator's frame, not every Store app"
        );
        let host = TargetBinding {
            pid: 500,
            start_time: 500,
        };
        assert!(
            paint_order(&list, host).is_empty(),
            "the frame host owns no attributed frame"
        );
    }

    /// The desktop from public #1240: Store Notepad and Store Calculator,
    /// both drawn in frames that belong to ApplicationFrameHost (pid 500),
    /// a frame whose app is suspended, and a program that registers the
    /// frame's class name to pass for a Store app.
    fn store_desktop() -> Vec<RawWindow> {
        let frame = |hwnd, hosted: Vec<(String, u32, isize)>| RawWindow {
            class: FRAME_HOST_CLASS.into(),
            frame_host: true,
            hosted,
            ..raw(hwnd, 500, [0, 0, 400, 300])
        };
        let title_bar = ("ApplicationFrameTitleBarWindow".to_string(), 500, 90);
        vec![
            frame(1, vec![title_bar.clone(), (CORE_WINDOW_CLASS.into(), 42, 11)]),
            frame(2, vec![title_bar.clone(), (CORE_WINDOW_CLASS.into(), 43, 12)]),
            frame(3, vec![title_bar]),
            RawWindow {
                class: FRAME_HOST_CLASS.into(),
                hosted: vec![(CORE_WINDOW_CLASS.into(), 42, 11)],
                ..raw(4, 600, [0, 0, 400, 300])
            },
        ]
    }

    fn store_image(pid: u32) -> Option<String> {
        Some(
            match pid {
                500 => r"C:\Windows\System32\ApplicationFrameHost.exe",
                42 => r"C:\Program Files\WindowsApps\Microsoft.WindowsNotepad_8wekyb3d8bbwe\Notepad\Notepad.exe",
                43 => r"C:\Program Files\WindowsApps\Microsoft.WindowsCalculator_8wekyb3d8bbwe\CalculatorApp.exe",
                600 => r"C:\Tools\lookalike.exe",
                _ => return None,
            }
            .to_string(),
        )
    }

    #[test]
    fn store_notepad_is_found_through_the_frame_host_and_shares_only_its_frame() {
        let raws = store_desktop();
        let start = |pid: u32| Some(pid as u64 * 10);
        let notitle = |_| String::new();
        let notepad = find_target_in(&raws, "Notepad", &start, &store_image, &notitle).unwrap();
        assert_eq!(
            notepad,
            TargetBinding {
                pid: 42,
                start_time: 420
            },
            "the app, not the frame host"
        );
        // What Private mode captures: Notepad's frame only. Calculator's
        // frame, the suspended frame and the look-alike all belong to other
        // processes, although the look-alike hosts a CoreWindow of pid 42.
        let list = window_infos(&raws, &start);
        let shared: Vec<isize> = paint_order(&list, notepad).iter().map(|(h, _)| *h).collect();
        assert_eq!(shared, vec![1]);
        let calculator = find_target_in(&raws, "calculatorapp.exe", &start, &store_image, &notitle).unwrap();
        assert_eq!(calculator.pid, 43);
        let shared: Vec<isize> = paint_order(&list, calculator).iter().map(|(h, _)| *h).collect();
        assert_eq!(shared, vec![2]);
    }

    #[test]
    fn the_frame_host_itself_is_never_bound() {
        // Binding ApplicationFrameHost would share every frame it still
        // owns, such as another Store app's suspended or starting frame
        // (here window 3). Refused in any spelling, on screen or not.
        let raws = store_desktop();
        let start = |pid: u32| Some(pid as u64);
        for name in [
            "ApplicationFrameHost",
            "applicationframehost.EXE",
            r"C:\Windows\System32\ApplicationFrameHost.exe",
        ] {
            let e = find_target_in(&raws, name, &start, &store_image, &|_| String::new()).unwrap_err();
            assert!(e.contains("cannot share ApplicationFrameHost"), "{name}: {e}");
            assert!(!e.contains("Windows considered"), "a refusal lists nothing: {e}");
            let e = find_target(&window_infos(&raws, &start), name, &store_image).unwrap_err();
            assert!(e.contains("cannot share ApplicationFrameHost"), "{name}: {e}");
        }
    }

    #[test]
    fn no_match_lists_the_windows_considered() {
        let mut minimized = raw(5, 42, [0, 0, 400, 300]);
        minimized.iconic = true;
        let mut elsewhere = raw(6, 43, [0, 0, 400, 300]);
        elsewhere.cloaked = true;
        let mut hidden = raw(7, 44, [0, 0, 400, 300]);
        hidden.visible = false;
        let mut raws = store_desktop();
        raws.extend([minimized, elsewhere, hidden, raw(8, 77, [0, 0, 400, 300])]);
        // pid 77 (an elevated app, say) cannot be opened.
        let start = |pid: u32| (pid != 77).then_some(pid as u64);
        let title = |h: isize| match h {
            1 => "Untitled - Notepad".to_string(),
            5 => "notes.txt - Notepad".to_string(),
            8 => "x".repeat(100),
            _ => format!("window {h}"),
        };
        let e = find_target_in(&raws, "Word", &start, &store_image, &title).unwrap_err();
        assert!(
            e.starts_with("no visible window of an app named \"Word\"; start it first."),
            "{e}"
        );
        for line in [
            "  \"Untitled - Notepad\" Notepad.exe (pid 42): on screen",
            "  \"window 2\" CalculatorApp.exe (pid 43): on screen",
            "  \"window 3\" ApplicationFrameHost.exe (pid 500): Store app frame whose app was not found",
            "  \"window 4\" lookalike.exe (pid 600): on screen",
            "  \"notes.txt - Notepad\" Notepad.exe (pid 42): minimized",
            "  \"window 6\" CalculatorApp.exe (pid 43): cloaked",
        ] {
            assert!(e.contains(line), "missing {line:?} in:\n{e}");
        }
        assert!(!e.contains("window 7"), "hidden windows are not listed: {e}");
        assert!(
            e.contains(&format!(
                "  \"{}…\" (process not readable) (pid 77): process not readable",
                "x".repeat(60)
            )),
            "{e}"
        );
        assert!(!e.contains("WindowsApps"), "file names only, never folders: {e}");
        // Long lists are cut.
        let many: Vec<RawWindow> = (1..=50).map(|h| raw(h, 9, [0, 0, 1, 1])).collect();
        let e = find_target_in(&many, "Word", &start, &|_| None, &|_| String::new()).unwrap_err();
        assert_eq!(e.lines().count(), 1 + MAX_CONSIDERED + 1, "{e}");
        assert!(e.ends_with("  … and 10 more"), "{e}");
        let e = find_target_in(&[], "Word", &start, &store_image, &title).unwrap_err();
        assert!(e.ends_with("No visible window was found at all"), "{e}");
    }

    #[test]
    fn private_mode_paints_only_the_target_bottom_first() {
        let me = TargetBinding { pid: 10, start_time: 1 };
        let other = TargetBinding { pid: 11, start_time: 1 };
        let reused = TargetBinding { pid: 10, start_time: 2 };
        let w = |owner, x| WindowInfo {
            owner,
            rect: [x, 0.0, 10.0, 10.0],
            on_screen: true,
        };
        let list = vec![
            (1, w(me, 1.0)),
            (2, w(other, 2.0)),
            (3, w(reused, 3.0)),
            (4, w(me, 4.0)),
        ];
        assert_eq!(
            paint_order(&list, me),
            vec![(4, [4.0, 0.0, 10.0, 10.0]), (1, [1.0, 0.0, 10.0, 10.0])]
        );
    }

    #[test]
    fn window_item_failure_counts_windows_and_checks_the_exact_foreground_window() {
        let clips = [301, 301, 514, 514, 818];
        let error = "参数错误。 (0x80070057)";
        // A different window of the same target still means "no".
        for (foreground, status) in [(514, "yes"), (301, "no"), (0, "unknown")] {
            assert_eq!(
                window_item_error(&clips, 514, foreground, error),
                format!(
                    "capture: window item: {error} (target window 2 of 3 for this frame, back to front, \
                     foreground just after failure={status})"
                )
            );
        }
        assert!(window_item_error(&[301, 301], 301, 0, error).contains("target window 1 of 1"));
        assert_eq!(
            window_item_error(&clips, 999, 0, error),
            format!("capture: window item: {error} (target window, foreground just after failure=unknown)")
        );
    }

    #[test]
    fn keys_go_to_the_focus_then_caret_then_active_window() {
        assert_eq!(first_window(&[7, 8, 9], 1), 7);
        assert_eq!(
            first_window(&[0, 8, 9], 1),
            8,
            "no focus (app in the background): the caret's window"
        );
        assert_eq!(first_window(&[0, 0, 9], 1), 9);
        assert_eq!(first_window(&[0, 0, 0], 1), 1, "the topmost window last");
    }

    #[test]
    fn finds_the_target_by_executable_name() {
        assert!(exe_matches(r"C:\Windows\System32\notepad.exe", "Notepad"));
        assert!(exe_matches(r"C:\x\stardive-fixture.exe", "stardive-fixture.exe"));
        assert!(!exe_matches(r"C:\x\notepad++.exe", "notepad"));
        assert!(!exe_matches(r"C:\x\a.exe", ""));
        let a = TargetBinding { pid: 1, start_time: 5 };
        let b = TargetBinding { pid: 2, start_time: 6 };
        let w = |owner, on_screen| WindowInfo {
            owner,
            rect: [0.0, 0.0, 1.0, 1.0],
            on_screen,
        };
        let list = vec![(1, w(a, false)), (2, w(b, true)), (3, w(a, true))];
        let image = |pid: u32| {
            Some(if pid == 1 {
                r"C:\a\notepad.exe".to_string()
            } else {
                r"C:\b\calc.exe".to_string()
            })
        };
        assert_eq!(find_target(&list, "notepad", &image).unwrap(), a);
        assert!(
            find_target(&list, "word", &image)
                .unwrap_err()
                .ends_with("start it first")
        );
    }

    #[test]
    fn a_console_program_in_windows_terminal_is_never_bound_to_the_terminal() {
        // public #919, Windows 11: `--private cmd` and `--private powershell`
        // found nothing while both ran, because Windows Terminal owns their
        // windows. Private mode must never fall back to the Terminal (it
        // would share every Terminal window and every tab), and the hint
        // must not tell the user to bind it either.
        let terminal = TargetBinding { pid: 1, start_time: 5 };
        let w = |on_screen| WindowInfo {
            owner: terminal,
            rect: [0.0, 0.0, 1.0, 1.0],
            on_screen,
        };
        let list = vec![(1, w(true)), (2, w(true))];
        let image = |_| Some(r"C:\Program Files\WindowsApps\Terminal\WindowsTerminal.exe".to_string());
        for (name, stem) in [
            ("cmd", "cmd"),
            ("powershell.exe", "powershell.exe"),
            (r"C:\x\pwsh", "pwsh"),
        ] {
            let e = find_target(&list, name, &image).unwrap_err();
            assert!(e.contains("Private mode cannot share it"), "{e}");
            assert!(e.contains(&format!("(conhost.exe {stem})")), "{e}");
            assert!(!e.contains("--private"), "never points at the Terminal: {e}");
        }
        // Naming the Terminal itself is refused (see the test below).
        assert!(find_target(&list, "windowsterminal", &image).is_err());
        // No Terminal on screen: the plain message.
        let hidden = vec![(1, w(false))];
        assert!(
            find_target(&hidden, "cmd", &image)
                .unwrap_err()
                .ends_with("start it first")
        );
    }

    #[test]
    fn windows_terminal_itself_is_refused_in_any_case() {
        // Windows Terminal holds many tabs, so binding it could show or type
        // into the wrong one: `--private WindowsTerminal` is refused even
        // when a Terminal window is on screen, and no window is bound.
        let terminal = TargetBinding { pid: 1, start_time: 5 };
        let w = WindowInfo {
            owner: terminal,
            rect: [0.0, 0.0, 1.0, 1.0],
            on_screen: true,
        };
        let list = vec![(1, w.clone())];
        let image = |_| Some(r"C:\Program Files\WindowsApps\Terminal\WindowsTerminal.exe".to_string());
        for name in [
            "WindowsTerminal",
            "windowsterminal",
            "WINDOWSTERMINAL",
            "WindowsTerminal.exe",
            "windowsterminal.EXE",
            r"C:\Program Files\WindowsApps\Terminal\WindowsTerminal.exe",
        ] {
            let e = find_target(&list, name, &image).unwrap_err();
            assert!(e.contains("cannot share Windows Terminal"), "{name}: {e}");
            assert!(e.contains("console window of its own"), "{name}: {e}");
            assert!(!e.contains("--private WindowsTerminal"), "{name}: {e}");
        }
        // Refused with no Terminal on screen too.
        assert!(
            find_target(&[], "WindowsTerminal", &image)
                .unwrap_err()
                .contains("cannot share Windows Terminal")
        );
        // The shell's own console window (conhost) is still accepted.
        let shell = TargetBinding { pid: 2, start_time: 7 };
        let list = vec![(1, w.clone()), (2, WindowInfo { owner: shell, ..w })];
        let image = |pid: u32| {
            Some(if pid == 1 {
                r"C:\Program Files\WindowsApps\Terminal\WindowsTerminal.exe".to_string()
            } else {
                r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe".to_string()
            })
        };
        assert_eq!(find_target(&list, "powershell", &image).unwrap(), shell);
        assert_eq!(find_target(&list, "PowerShell.exe", &image).unwrap(), shell);
    }
}

#[cfg(test)]
mod shell_tests {
    use super::{ax_windows, is_shell_window};

    #[test]
    fn desktop_taskbar_and_desktop_window_classes_are_the_shell() {
        for class in [
            "Progman",
            "WorkerW",
            "Shell_TrayWnd",
            "Shell_SecondaryTrayWnd",
            "#32769",
        ] {
            assert!(is_shell_window(class), "{class}");
        }
        for class in [
            "CabinetWClass",
            "ExploreWClass",
            "Notepad",
            "Chrome_WidgetWin_1",
            "progman",
            "",
        ] {
            assert!(!is_shell_window(class), "{class}");
        }
    }

    #[test]
    fn file_explorer_reads_its_folder_window_not_the_desktop_icons() {
        // explorer.exe owns the desktop and the taskbars as well as the open
        // folder; the element table must come from the folder window.
        let explorer = [
            (1, "Progman"),
            (2, "Shell_TrayWnd"),
            (3, "CabinetWClass"),
            (4, "WorkerW"),
            (5, "Shell_SecondaryTrayWnd"),
            (6, "CabinetWClass"),
        ];
        assert_eq!(ax_windows(&explorer), vec![3, 6]);
    }

    #[test]
    fn without_a_folder_window_explorer_keeps_every_window() {
        // Windows 11 explorer.exe also owns XAML helper windows; with no folder
        // open, the desktop is still the thing to read, not a helper window.
        let no_folder = [
            (1, "Progman"),
            (2, "Shell_TrayWnd"),
            (3, "XamlExplorerHostIslandWindow"),
        ];
        assert_eq!(ax_windows(&no_folder), vec![1, 2, 3]);
    }

    #[test]
    fn with_a_folder_window_an_unnamed_window_is_left_out_too() {
        // A class that could not be read may be one of the shell's windows.
        let explorer = [(1, "Progman"), (2, ""), (3, "CabinetWClass"), (4, "ExploreWClass")];
        assert_eq!(ax_windows(&explorer), vec![3, 4]);
    }

    #[test]
    fn other_apps_and_a_shell_only_target_are_unchanged() {
        let notepad = [(7, "Notepad"), (8, "#32770")];
        assert_eq!(ax_windows(&notepad), vec![7, 8]);
        // Nothing but the desktop: still read it rather than nothing.
        let desktop = [(1, "Progman"), (2, "Shell_TrayWnd")];
        assert_eq!(ax_windows(&desktop), vec![1, 2]);
        assert!(ax_windows(&[]).is_empty());
    }

    #[test]
    fn find_target_candidate_includes_minimized_and_enforces_refusal() {
        use super::*;
        let make_raw = |hwnd: isize, pid: u32, bounds: [i32; 4]| RawWindow {
            hwnd,
            pid,
            visible: true,
            bounds,
            ..Default::default()
        };
        let mut min_notepad = make_raw(10, 100, [-32000, -32000, -31840, -31972]);
        min_notepad.iconic = true;
        let vis_other = make_raw(11, 200, [0, 0, 800, 600]);
        let start = |pid: u32| Some(pid as u64 * 10);
        let image = |pid: u32| {
            Some(match pid {
                100 => r"C:\Windows\System32\notepad.exe".to_string(),
                200 => r"C:\Program Files\Other\other.exe".to_string(),
                300 => r"C:\Program Files\WindowsApps\Terminal\WindowsTerminal.exe".to_string(),
                _ => return None,
            })
        };
        let found = find_target_candidate(
            &[vis_other.clone(), min_notepad.clone()],
            "记事本",
            None,
            &start,
            &image,
            &|_, p| exe_matches(p, "notepad"),
        )
        .unwrap();
        assert_eq!(
            found,
            Some(TargetMatch {
                binding: TargetBinding {
                    pid: 100,
                    start_time: 1000
                },
                hwnd: 10,
                iconic: true,
            })
        );
        // On-screen window of the same app beats a minimized one.
        let vis_notepad = make_raw(12, 100, [10, 10, 500, 400]);
        let found = find_target_candidate(
            &[min_notepad.clone(), vis_notepad.clone()],
            "记事本",
            None,
            &start,
            &image,
            &|_, p| exe_matches(p, "notepad"),
        )
        .unwrap();
        assert_eq!(found.map(|m| (m.hwnd, m.iconic)), Some((12, false)));
        // Even a localized alias that resolves to WindowsTerminal.exe is refused.
        let term = make_raw(30, 300, [0, 0, 800, 600]);
        let err = find_target_candidate(&[term], "终端", None, &start, &image, &|pid, _| pid == 300).unwrap_err();
        assert!(err.contains("cannot share Windows Terminal"), "{err}");
    }
}

#[cfg(test)]
mod layout_tests {
    use super::stale_monitor_keys;

    fn m(handle: isize, rect: [i32; 4]) -> (isize, [i32; 4]) {
        (handle, rect)
    }

    #[test]
    fn unchanged_layout_keeps_every_stream() {
        let a = vec![m(1, [0, 0, 100, 100]), m(2, [100, 0, 100, 100])];
        assert!(stale_monitor_keys(&a, &a).is_empty());
    }

    #[test]
    fn moved_monitor_drops_only_its_stream() {
        let old = vec![m(1, [0, 0, 100, 100]), m(2, [100, 156, 200, 200])];
        let new = vec![m(1, [0, 0, 100, 100]), m(2, [100, 0, 200, 200])];
        assert_eq!(stale_monitor_keys(&old, &new), vec![-2]);
    }

    #[test]
    fn replugged_or_reordered_monitors_drop_their_streams() {
        let old = vec![m(1, [0, 0, 100, 100]), m(2, [100, 0, 100, 100])];
        let new = vec![m(7, [0, 0, 100, 100]), m(8, [100, 0, 100, 100])];
        assert_eq!(stale_monitor_keys(&old, &new), vec![-1, -2]);
        let shorter = vec![m(1, [0, 0, 100, 100])];
        assert_eq!(stale_monitor_keys(&old, &shorter), vec![-2]);
    }
}

/// Maximum frames retained for guarded private-mode clicks.
pub const MAX_PRIVATE_FRAMES: usize = 16;
/// Maximum age of the source frame for a guarded private-mode click.
pub const MAX_PRIVATE_FRAME_AGE: Duration = Duration::from_secs(5);

/// Minimal OS window proof for one private-mode frame (local memory only:
/// no titles, pixels, control text, or external process identities).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PrivateWindowSnapshot {
    pub target: TargetBinding,
    pub hwnd: isize,
    pub bounds: [i32; 4],
    pub monitor: (isize, [i32; 4]),
    pub epoch: (u64, u64),
    pub occluders: Vec<[i32; 4]>,
}

impl PrivateWindowSnapshot {
    pub fn same_identity(&self, other: &Self) -> bool {
        self.target == other.target
            && self.hwnd == other.hwnd
            && self.bounds == other.bounds
            && self.monitor == other.monitor
            && self.epoch == other.epoch
    }
}

#[derive(Debug, Clone, PartialEq)]
struct PrivateFrameEntry {
    seq: u32,
    snapshot: PrivateWindowSnapshot,
    region: [f64; 4],
    observed_at: Duration,
}

/// Bounded in-memory ring of consecutive private-frame window proofs.
#[derive(Debug, Default, Clone)]
pub struct PrivateFrameHistory {
    frames: VecDeque<PrivateFrameEntry>,
}

impl PrivateFrameHistory {
    pub fn clear(&mut self) {
        self.frames.clear();
    }

    /// Elapsed time on the tracker's clock, including the last OS recheck.
    pub fn deadline(&self, source: u32) -> Option<Duration> {
        let index = source.checked_sub(self.frames.front()?.seq)?;
        self.frames
            .get(index as usize)?
            .observed_at
            .checked_add(MAX_PRIVATE_FRAME_AGE)
    }

    pub fn record(&mut self, seq: u32, snapshot: PrivateWindowSnapshot, region: [f64; 4], observed_at: Duration) {
        if seq == 0 || !bounds_intersect_region(snapshot.bounds, region) {
            self.frames.clear();
            return;
        }
        if let Some(last) = self.frames.back() {
            let consecutive = last.seq.checked_add(1) == Some(seq)
                && observed_at >= last.observed_at
                && last.snapshot.same_identity(&snapshot);
            if !consecutive {
                self.frames.clear();
            }
        }
        while let Some(front) = self.frames.front() {
            let expired = observed_at
                .checked_sub(front.observed_at)
                .is_none_or(|age| age > MAX_PRIVATE_FRAME_AGE);
            if expired {
                self.frames.pop_front();
            } else {
                break;
            }
        }
        self.frames.push_back(PrivateFrameEntry {
            seq,
            snapshot,
            region,
            observed_at,
        });
        while self.frames.len() > MAX_PRIVATE_FRAMES {
            self.frames.pop_front();
        }
    }

    #[allow(clippy::too_many_arguments)]
    pub fn verify(
        &self,
        target: TargetBinding,
        source: u32,
        latest: u32,
        point: (f64, f64),
        pixel: (i32, i32),
        live: &PrivateWindowSnapshot,
        now: Duration,
    ) -> bool {
        if source == 0 || latest <= source || live.target != target {
            return false;
        }
        if !rect_contains_point(live.bounds, pixel.0, pixel.1) || is_occluded(&live.occluders, pixel.0, pixel.1) {
            return false;
        }
        let (Some(first), Some(last)) = (self.frames.front(), self.frames.back()) else {
            return false;
        };
        // `record` guarantees consecutive seqs, monotonic observed_at, and identical
        // window identity across `self.frames`, so `latest` must equal the final entry.
        if last.seq != latest || source < first.seq || !last.snapshot.same_identity(live) {
            return false;
        }
        let start_idx = (source - first.seq) as usize;
        if now < last.observed_at || self.deadline(source).is_none_or(|end| now > end) {
            return false;
        }
        self.frames.iter().skip(start_idx).all(|frame| {
            region_contains_point(frame.region, point.0, point.1)
                && !is_occluded(&frame.snapshot.occluders, pixel.0, pixel.1)
        })
    }
}

/// Parse a plain unmodified single left click into `(x, y, floor_x, floor_y)`.
pub fn private_click_point(events: &[PlannedEvent]) -> Option<(f64, f64, i32, i32)> {
    let [
        PlannedEvent::MouseMove { x, y },
        PlannedEvent::MouseDown { button: Button::Left },
        PlannedEvent::MouseUp { button: Button::Left },
    ] = events
    else {
        return None;
    };
    if !x.is_finite() || !y.is_finite() {
        return None;
    }
    let (fx, fy) = (x.floor(), y.floor());
    let range = i32::MIN as f64..=i32::MAX as f64;
    if !range.contains(&fx) || !range.contains(&fy) {
        return None;
    }
    Some((*x, *y, fx as i32, fy as i32))
}

/// Unique standard on-screen window of `binding`, returning `(hwnd, bounds)`.
/// Reuses [`unique_proof_window`] and rejects floating tool windows.
pub fn private_proof_window(
    raws: &[RawWindow],
    binding: TargetBinding,
    start_time: &dyn Fn(u32) -> Option<u64>,
) -> Option<(isize, [i32; 4])> {
    let (hwnd, _) = unique_proof_window(raws, binding, start_time)?;
    let raw = raws.iter().find(|w| w.hwnd == hwnd)?;
    if raw.tool || !raw.on_screen() {
        return None;
    }
    Some((hwnd, raw.bounds))
}

/// A detached IME status tool can appear when an edit gains focus. It must
/// not expand the crop of a proven single business window. This narrows only
/// the capture plan. Painting, occlusion and hit testing still see every HWND.
#[cfg(any(windows, test))]
pub(crate) fn bound_capture_windows(
    mut raws: Vec<RawWindow>,
    binding: TargetBinding,
    start_time: &dyn Fn(u32) -> Option<u64>,
) -> Vec<WindowInfo> {
    if let Some((_, root)) = private_proof_window(&raws, binding, start_time) {
        raws.retain(|w| w.pid != binding.pid || !is_ime_tool_overlay(w) || rects_overlap(w.bounds, root));
    }
    window_infos(&raws, start_time).into_iter().map(|(_, w)| w).collect()
}

/// The indicator explicitly identified by the desktop process launching this session.
#[derive(Clone, Copy)]
pub struct BoundInk {
    pub hwnd: isize,
    pub owner: TargetBinding,
}

impl BoundInk {
    pub fn matches(self, window: &RawWindow, start: Option<u64>, style: u32) -> bool {
        // WS_EX_NOACTIVATE | WS_EX_LAYERED | WS_EX_TRANSPARENT.
        const REQUIRED: u32 = 0x0800_0000 | 0x0008_0000 | 0x20;
        self.hwnd == window.hwnd
            && self.owner.pid == window.pid
            && Some(self.owner.start_time) == start
            && style & REQUIRED == REQUIRED
    }
}

/// Clipped rectangles of every on-screen window above `target_hwnd` in z-order.
pub fn occluder_rects(raws: &[RawWindow], target_hwnd: isize, target_bounds: [i32; 4]) -> Option<Vec<[i32; 4]>> {
    let idx = raws.iter().position(|w| w.hwnd == target_hwnd)?;
    let mut out = Vec::new();
    for w in &raws[..idx] {
        if !w.on_screen() {
            continue;
        }
        let l = w.bounds[0].max(target_bounds[0]);
        let t = w.bounds[1].max(target_bounds[1]);
        let r = w.bounds[2].min(target_bounds[2]);
        let b = w.bounds[3].min(target_bounds[3]);
        if r > l && b > t {
            out.push([l, t, r, b]);
        }
    }
    Some(out)
}

fn rect_contains_point(rect: [i32; 4], x: i32, y: i32) -> bool {
    rect[0] <= x && x < rect[2] && rect[1] <= y && y < rect[3]
}

/// True when any recorded occluder covers `(x, y)`.
pub fn is_occluded(occluders: &[[i32; 4]], x: i32, y: i32) -> bool {
    occluders.iter().any(|&r| rect_contains_point(r, x, y))
}

fn valid_region(region: [f64; 4]) -> bool {
    region.iter().all(|v| v.is_finite()) && region[2] > 0.0 && region[3] > 0.0
}

fn region_contains_point(region: [f64; 4], x: f64, y: f64) -> bool {
    valid_region(region) && x >= region[0] && x < region[0] + region[2] && y >= region[1] && y < region[1] + region[3]
}

fn bounds_intersect_region(bounds: [i32; 4], region: [f64; 4]) -> bool {
    bounds[2] > bounds[0]
        && bounds[3] > bounds[1]
        && valid_region(region)
        && (bounds[0] as f64) < region[0] + region[2]
        && (bounds[2] as f64) > region[0]
        && (bounds[1] as f64) < region[1] + region[3]
        && (bounds[3] as f64) > region[1]
}

/// True when `monitor` is valid and matches optional `STARDIVE_DISPLAY` spec.
pub fn monitor_matches_spec(monitor: (isize, [i32; 4]), spec: Option<&str>) -> bool {
    if monitor.0 == 0 || monitor.1[2] <= monitor.1[0] || monitor.1[3] <= monitor.1[1] {
        return false;
    }
    let Some(spec) = spec else {
        return true;
    };
    let parts: Vec<&str> = spec.split(',').collect();
    match parts.as_slice() {
        [h] => h.parse::<isize>().ok() == Some(monitor.0),
        [h, l, t, r, b] => {
            h.parse::<isize>().ok() == Some(monitor.0)
                && l.parse::<i32>().ok() == Some(monitor.1[0])
                && t.parse::<i32>().ok() == Some(monitor.1[1])
                && r.parse::<i32>().ok() == Some(monitor.1[2])
                && b.parse::<i32>().ok() == Some(monitor.1[3])
        }
        _ => false,
    }
}

#[cfg(test)]
mod ime_overlay_tests {
    use super::*;

    fn fixture_win(hwnd: isize, pid: u32, class: &str, tool: bool, bounds: [i32; 4]) -> RawWindow {
        RawWindow {
            hwnd,
            pid,
            visible: true,
            cloaked: false,
            iconic: false,
            tool,
            bounds,
            class: class.into(),
            ..Default::default()
        }
    }

    #[test]
    fn known_ime_tool_overlay_is_excluded_from_uia_and_proof_but_kept_for_capture() {
        let target = TargetBinding {
            pid: 42,
            start_time: 4200,
        };
        let start = |pid: u32| (pid == 42).then_some(4200);
        // WinLab observation: FreefallFixture + same-PID SoPY_Status visible tool window.
        let main = fixture_win(100, 42, "FreefallFixture", false, [120, 120, 560, 320]);
        for class in IME_TOOL_OVERLAY_CLASSES {
            let ime = fixture_win(200, 42, class, true, [2363, 1312, 2561, 1393]);
            assert!(is_ime_tool_overlay(&ime), "{class} should be an IME tool overlay");
            let raws = [ime.clone(), main.clone()];

            // UIA / Proof candidate list sees only the business root.
            let candidates = uia_candidate_windows(&raws, target, &start);
            assert_eq!(
                candidates.iter().map(|w| w.hwnd).collect::<Vec<_>>(),
                vec![100],
                "{class}: UIA candidates must exclude IME overlay"
            );
            assert_eq!(
                unique_proof_window(&raws, target, &start),
                Some((100, [120.0, 120.0, 440.0, 200.0])),
                "{class}: receiver proof must keep unique business root"
            );

            // Physical occlusion, pixel capture and sharing scope MUST keep both windows.
            let infos = window_infos(&raws, &start);
            let painted: Vec<isize> = paint_order(&infos, target).into_iter().map(|(h, _)| h).collect();
            assert_eq!(
                painted,
                vec![100, 200],
                "{class}: capture/occlusion paint_order must still keep the IME overlay"
            );
        }

        // An IME overlay alone is never a business root or foreground inspect target.
        let ime_only = [fixture_win(200, 42, "SoPY_Status", true, [2363, 1312, 2561, 1393])];
        assert!(uia_candidate_windows(&ime_only, target, &start).is_empty());
        assert_eq!(unique_proof_window(&ime_only, target, &start), None);
        assert_eq!(inspect_foreground_target(&ime_only, 200, &start), None);

        // Non-visible, cloaked, iconic or empty-bounds windows do not match the
        // visible IME tool overlay predicate, nor do case/prefix variants.
        let mut hidden = ime_only[0].clone();
        hidden.visible = false;
        assert!(!is_ime_tool_overlay(&hidden));
        let mut cloaked = ime_only[0].clone();
        cloaked.cloaked = true;
        assert!(!is_ime_tool_overlay(&cloaked));
        let mut iconic = ime_only[0].clone();
        iconic.iconic = true;
        assert!(!is_ime_tool_overlay(&iconic));
        let mut empty = ime_only[0].clone();
        empty.bounds = [10, 10, 10, 10];
        assert!(!is_ime_tool_overlay(&empty));
        let mut wrong_case = ime_only[0].clone();
        wrong_case.class = "sopy_status".into();
        assert!(!is_ime_tool_overlay(&wrong_case));
    }

    #[test]
    fn bound_capture_keeps_the_root_stable_only_for_a_detached_ime_tool() {
        let target = TargetBinding {
            pid: 42,
            start_time: 4200,
        };
        let start = |pid| Some(u64::from(pid) * 100);
        let main = fixture_win(100, 42, "Editor", false, [4, 732, 1268, 1376]);
        let ime = fixture_win(200, 42, "SoPY_Status", true, [2363, 1312, 2561, 1393]);
        let plan = |raws| bound_capture_windows(raws, target, &start);
        let root = plan(vec![main.clone()]);
        assert_eq!(root.len(), 1);
        for class in IME_TOOL_OVERLAY_CLASSES {
            let aux = RawWindow {
                class: class.into(),
                ..ime.clone()
            };
            assert_eq!(plan(vec![aux, main.clone()]), root);
        }
        let overlapping = RawWindow {
            bounds: [1267, 740, 1300, 880],
            ..ime.clone()
        };
        let pair = vec![overlapping, main.clone()];
        assert_eq!(
            occluder_rects(&pair, main.hwnd, main.bounds),
            Some(vec![[1267, 740, 1268, 880]])
        );
        let mut mixed = pair.clone();
        mixed.push(fixture_win(300, 42, "MSCTFIME UI", true, ime.bounds));
        let both = plan(pair);
        assert_eq!(both.len(), 2);
        assert_eq!(plan(mixed), both);
        for other in [
            RawWindow {
                tool: false,
                ..ime.clone()
            },
            RawWindow {
                class: "Palette".into(),
                ..ime.clone()
            },
            RawWindow { pid: 24, ..ime.clone() },
        ] {
            assert_eq!(plan(vec![other, main.clone()]).len(), 2);
        }
        let popup = fixture_win(300, 42, "Dialog", false, [300, 800, 500, 900]);
        assert_eq!(plan(vec![ime.clone(), popup, main.clone()]).len(), 3);
        assert_eq!(plan(vec![ime.clone()]).len(), 1);
        let stale = TargetBinding {
            start_time: 1,
            ..target
        };
        assert_eq!(bound_capture_windows(vec![ime, main], stale, &start).len(), 2);
    }

    #[test]
    fn real_popup_coexisting_with_main_and_ime_stays_ambiguous() {
        let target = TargetBinding {
            pid: 42,
            start_time: 4200,
        };
        let start = |pid: u32| (pid == 42).then_some(4200);
        let main = fixture_win(100, 42, "FreefallFixture", false, [120, 120, 560, 320]);
        let popup = fixture_win(101, 42, "#32770", false, [200, 160, 480, 300]);
        let ime = fixture_win(200, 42, "SoPY_Status", true, [2363, 1312, 2561, 1393]);
        let raws = [ime, popup, main];

        let candidates = uia_candidate_windows(&raws, target, &start);
        assert_eq!(
            candidates.iter().map(|w| w.hwnd).collect::<Vec<_>>(),
            vec![100, 101],
            "real popup must remain in UIA candidates while IME overlay is dropped"
        );
        assert_eq!(
            unique_proof_window(&raws, target, &start),
            None,
            "real popup alongside main window must still reject guarded-key uniqueness"
        );
    }

    #[test]
    fn unknown_floating_tool_window_is_never_excluded() {
        let target = TargetBinding {
            pid: 42,
            start_time: 4200,
        };
        let start = |pid: u32| (pid == 42).then_some(4200);
        let main = fixture_win(100, 42, "FreefallFixture", false, [120, 120, 560, 320]);
        let palette = fixture_win(201, 42, "FloatingToolPalette", true, [600, 120, 760, 320]);
        assert!(!is_ime_tool_overlay(&palette));
        let raws = [palette, main];

        let candidates = uia_candidate_windows(&raws, target, &start);
        assert_eq!(candidates.iter().map(|w| w.hwnd).collect::<Vec<_>>(), vec![100, 201]);
        assert_eq!(unique_proof_window(&raws, target, &start), None);
    }

    #[test]
    fn ordinary_or_appwindow_with_ime_class_name_is_never_excluded() {
        assert!(is_tool_ex_style(WS_EX_TOOLWINDOW_BIT));
        assert!(!is_tool_ex_style(0));
        assert!(!is_tool_ex_style(WS_EX_APPWINDOW_BIT));
        assert!(!is_tool_ex_style(WS_EX_TOOLWINDOW_BIT | WS_EX_APPWINDOW_BIT));

        let target = TargetBinding {
            pid: 42,
            start_time: 4200,
        };
        let start = |pid: u32| (pid == 42).then_some(4200);
        let main = fixture_win(100, 42, "FreefallFixture", false, [120, 120, 560, 320]);

        for (label, ex_style) in [
            ("ordinary window", 0),
            ("WS_EX_APPWINDOW only", WS_EX_APPWINDOW_BIT),
            (
                "WS_EX_TOOLWINDOW + WS_EX_APPWINDOW",
                WS_EX_TOOLWINDOW_BIT | WS_EX_APPWINDOW_BIT,
            ),
        ] {
            for class in IME_TOOL_OVERLAY_CLASSES {
                let same_class = fixture_win(202, 42, class, is_tool_ex_style(ex_style), [700, 120, 960, 320]);
                assert!(
                    !is_ime_tool_overlay(&same_class),
                    "{label} with class {class} must not be excluded"
                );
                let raws = [same_class, main.clone()];
                let candidates = uia_candidate_windows(&raws, target, &start);
                assert_eq!(
                    candidates.iter().map(|w| w.hwnd).collect::<Vec<_>>(),
                    vec![100, 202],
                    "{label} with class {class} must stay in UIA candidates"
                );
                assert_eq!(
                    unique_proof_window(&raws, target, &start),
                    None,
                    "{label} with class {class} must preserve multi-window refusal"
                );
            }
        }
    }

    #[test]
    fn multiple_business_windows_and_shell_only_remain_rejected() {
        let target = TargetBinding {
            pid: 42,
            start_time: 4200,
        };
        let start = |pid: u32| (pid == 42).then_some(4200);
        let win1 = fixture_win(100, 42, "FreefallFixture", false, [120, 120, 560, 320]);
        let win2 = fixture_win(102, 42, "FreefallFixture", false, [600, 120, 1040, 320]);
        let raws = [win2, win1];

        assert_eq!(
            uia_candidate_windows(&raws, target, &start)
                .iter()
                .map(|w| w.hwnd)
                .collect::<Vec<_>>(),
            vec![100, 102]
        );
        assert_eq!(unique_proof_window(&raws, target, &start), None);

        // A shell window alone is still rejected by receiver proof.
        let shell_only = [fixture_win(300, 42, "Progman", false, [0, 0, 1920, 1080])];
        assert_eq!(unique_proof_window(&shell_only, target, &start), None);
    }

    #[test]
    fn store_app_frame_plus_ime_overlay_keeps_frame_unique() {
        let target = TargetBinding {
            pid: 42,
            start_time: 4200,
        };
        let start = |pid: u32| Some(pid as u64 * 100);
        let frame = RawWindow {
            hwnd: 500,
            pid: 900,
            visible: true,
            bounds: [100, 100, 600, 500],
            class: FRAME_HOST_CLASS.into(),
            frame_host: true,
            hosted: vec![(CORE_WINDOW_CLASS.into(), 42, 501)],
            ..Default::default()
        };
        let ime = fixture_win(200, 42, "MSCTFIME UI", true, [2363, 1312, 2561, 1393]);
        let raws = [ime, frame];

        assert_eq!(
            unique_proof_window(&raws, target, &start),
            Some((500, [100.0, 100.0, 500.0, 400.0]))
        );
        let infos = window_infos(&raws, &start);
        assert_eq!(
            paint_order(&infos, target)
                .into_iter()
                .map(|(h, _)| h)
                .collect::<Vec<_>>(),
            vec![500, 200]
        );
    }
}

#[cfg(test)]
mod private_click_tests {
    use super::*;

    const REGION: [f64; 4] = [92.0, 92.0, 416.0, 316.0];
    const PT: (f64, f64) = (250.5, 250.5);
    const PX: (i32, i32) = (250, 250);

    fn target() -> TargetBinding {
        TargetBinding {
            pid: 42,
            start_time: 4200,
        }
    }

    fn raw(hwnd: isize, pid: u32, class: &str, tool: bool, bounds: [i32; 4]) -> RawWindow {
        RawWindow {
            hwnd,
            pid,
            visible: true,
            cloaked: false,
            iconic: false,
            tool,
            bounds,
            class: class.into(),
            ..Default::default()
        }
    }

    fn snap(occluders: Vec<[i32; 4]>) -> PrivateWindowSnapshot {
        PrivateWindowSnapshot {
            target: target(),
            hwnd: 100,
            bounds: [100, 100, 500, 400],
            monitor: (7, [0, 0, 1920, 1080]),
            epoch: (3, 9),
            occluders,
        }
    }

    fn history(entries: &[(u32, u64, Vec<[i32; 4]>)]) -> PrivateFrameHistory {
        let mut hist = PrivateFrameHistory::default();
        for (seq, ms, occluders) in entries {
            hist.record(*seq, snap(occluders.clone()), REGION, Duration::from_millis(*ms));
        }
        hist
    }

    fn verify_at(
        hist: &PrivateFrameHistory,
        source: u32,
        latest: u32,
        live: &PrivateWindowSnapshot,
        now_ms: u64,
    ) -> bool {
        hist.verify(target(), source, latest, PT, PX, live, Duration::from_millis(now_ms))
    }

    fn left_click(x: f64, y: f64) -> Vec<PlannedEvent> {
        vec![
            PlannedEvent::MouseMove { x, y },
            PlannedEvent::MouseDown { button: Button::Left },
            PlannedEvent::MouseUp { button: Button::Left },
        ]
    }

    #[test]
    fn private_click_point_accepts_only_plain_single_left_click() {
        assert_eq!(
            private_click_point(&left_click(250.5, 200.25)),
            Some((250.5, 200.25, 250, 200))
        );
        assert_eq!(
            private_click_point(&left_click(-120.2, -0.1)),
            Some((-120.2, -0.1, -121, -1))
        );
        let rejected = [
            left_click(f64::NAN, 10.0),
            left_click(f64::INFINITY, 10.0),
            left_click(1e20, 10.0),
            vec![],
            vec![
                PlannedEvent::MouseMove { x: 10.0, y: 10.0 },
                PlannedEvent::MouseDown { button: Button::Right },
                PlannedEvent::MouseUp { button: Button::Right },
            ],
            vec![
                PlannedEvent::MouseMove { x: 10.0, y: 10.0 },
                PlannedEvent::MouseDown { button: Button::Middle },
                PlannedEvent::MouseUp { button: Button::Middle },
            ],
            vec![
                PlannedEvent::MouseMove { x: 10.0, y: 10.0 },
                PlannedEvent::MouseDown { button: Button::Left },
                PlannedEvent::MouseUp { button: Button::Left },
                PlannedEvent::MouseDown { button: Button::Left },
                PlannedEvent::MouseUp { button: Button::Left },
            ],
            vec![
                PlannedEvent::MouseMove { x: 10.0, y: 10.0 },
                PlannedEvent::MouseDown { button: Button::Left },
                PlannedEvent::MouseMove { x: 20.0, y: 20.0 },
                PlannedEvent::MouseUp { button: Button::Left },
            ],
            vec![
                PlannedEvent::KeyDown { key: "alt".into() },
                PlannedEvent::MouseMove { x: 10.0, y: 10.0 },
                PlannedEvent::MouseDown { button: Button::Left },
                PlannedEvent::MouseUp { button: Button::Left },
                PlannedEvent::KeyUp { key: "alt".into() },
            ],
        ];
        for events in rejected {
            assert_eq!(private_click_point(&events), None, "must reject {events:?}");
        }
    }

    #[test]
    fn private_proof_window_rejects_multi_window_tool_and_shell() {
        let t = target();
        let start = |pid: u32| (pid == 42).then_some(4200);
        let main = raw(100, 42, "Fixture", false, [100, 100, 500, 400]);
        let second = raw(101, 42, "Fixture", false, [520, 100, 920, 400]);
        let ime = raw(200, 42, "SoPY_Status", true, [1700, 1000, 1900, 1060]);
        let tool_only = raw(201, 42, "FloatingPalette", true, [100, 100, 300, 200]);
        let shell = raw(300, 42, "Shell_TrayWnd", false, [0, 1040, 1920, 1080]);

        assert_eq!(
            private_proof_window(&[ime, main.clone()], t, &start),
            Some((100, [100, 100, 500, 400]))
        );
        assert_eq!(private_proof_window(&[second, main.clone()], t, &start), None);
        assert_eq!(private_proof_window(&[tool_only], t, &start), None);
        assert_eq!(private_proof_window(&[shell], t, &start), None);
        let replaced = |pid: u32| (pid == 42).then_some(9999);
        assert_eq!(private_proof_window(&[main], t, &replaced), None);
    }

    #[test]
    fn valid_chain_requires_latest_after_source_and_equal_to_last_frame() {
        let live = snap(vec![]);
        // External window only touches corner away from PX.
        let hist = history(&[
            (10, 1000, vec![[100, 100, 150, 150]]),
            (11, 1500, vec![]),
            (12, 2000, vec![]),
        ]);

        assert!(verify_at(&hist, 10, 12, &live, 2100));
        assert!(verify_at(&hist, 10, 12, &live, 6000)); // exact 5000ms from source=10

        // A newer observed frame (12) must reject latest=11 even when stable.
        assert!(!verify_at(&hist, 10, 11, &live, 2100));
        // latest must be strictly greater than source (single-frame proof rejected).
        assert!(!verify_at(&hist, 12, 12, &live, 2100));
        let single = history(&[(10, 1000, vec![])]);
        assert!(!verify_at(&single, 10, 10, &live, 1100));

        // Half-open right/bottom edges are outside bounds.
        assert!(!hist.verify(
            target(),
            10,
            12,
            (500.0, 250.0),
            (500, 250),
            &live,
            Duration::from_millis(2100)
        ));
        assert!(!hist.verify(
            target(),
            10,
            12,
            (250.0, 400.0),
            (250, 400),
            &live,
            Duration::from_millis(2100)
        ));
    }

    #[test]
    fn rejects_source_intermediate_latest_and_live_occlusion() {
        let cover = vec![[200, 200, 300, 300]];
        let clean = snap(vec![]);

        let source_occ = history(&[(10, 1000, cover.clone()), (11, 1500, vec![])]);
        assert!(!verify_at(&source_occ, 10, 11, &clean, 1600));

        let mid_occ = history(&[(10, 1000, vec![]), (11, 1500, cover.clone()), (12, 2000, vec![])]);
        assert!(!verify_at(&mid_occ, 10, 12, &clean, 2100));

        let latest_occ = history(&[(10, 1000, vec![]), (11, 1500, cover.clone())]);
        assert!(!verify_at(&latest_occ, 10, 11, &clean, 1600));

        let live_occ = history(&[(10, 1000, vec![]), (11, 1500, vec![])]);
        assert!(!verify_at(&live_occ, 10, 11, &snap(cover), 1600));
    }

    #[test]
    fn only_the_bound_click_through_indicator_can_be_ignored() {
        let ink = BoundInk {
            hwnd: 205,
            owner: target(),
        };
        let mut w = raw(205, 42, "Tauri Window", false, [100, 100, 500, 400]);
        let flags = 0x080c_0138;
        assert!(ink.matches(&w, Some(4200), flags));
        for missing in [0x20, 0x80000, 0x8000000] {
            assert!(!ink.matches(&w, Some(4200), flags & !missing));
        }
        assert!(!ink.matches(&w, None, flags));
        assert!(!ink.matches(&w, Some(4201), flags));
        w.hwnd += 1;
        assert!(!ink.matches(&w, Some(4200), flags));
        w.hwnd -= 1;
        w.pid += 1;
        assert!(!ink.matches(&w, Some(4200), flags));
    }

    #[test]
    fn private_deadline_follows_the_source_not_the_newest_frame() {
        let h = history(&[(10, 40, vec![]), (11, 2000, vec![]), (12, 4000, vec![])]);
        assert_eq!(h.deadline(9), None);
        assert_eq!(h.deadline(13), None);
        assert_eq!(h.deadline(10), Some(Duration::from_millis(5040)));
        assert_eq!(h.deadline(11), Some(Duration::from_millis(7000)));
        assert!(verify_at(&h, 10, 12, &snap(vec![]), 5040));
        assert!(!verify_at(&h, 10, 12, &snap(vec![]), 5041));
    }

    #[test]
    fn occluder_rects_blocks_every_on_screen_window_above_target() {
        let target_win = raw(100, 42, "Fixture", false, [100, 100, 500, 400]);
        let above_ext = raw(200, 99, "Notepad", false, [50, 150, 300, 300]);
        let above_overlay = raw(201, 88, "Overlay", true, [320, 150, 420, 300]);
        let above_ime = raw(205, 42, "SoPY_Status", true, [420, 300, 520, 420]);
        let mut above_hidden = raw(202, 99, "Hidden", false, [100, 100, 500, 400]);
        above_hidden.visible = false;
        let mut above_cloaked = raw(203, 99, "Cloaked", false, [100, 100, 500, 400]);
        above_cloaked.cloaked = true;
        let below_ext = raw(204, 99, "Behind", false, [100, 100, 500, 400]);
        let raws = [
            above_overlay,
            above_hidden,
            above_cloaked,
            above_ime,
            above_ext,
            target_win,
            below_ext,
        ];

        let rects = occluder_rects(&raws, 100, [100, 100, 500, 400]).unwrap();
        assert_eq!(
            rects,
            vec![[320, 150, 420, 300], [420, 300, 500, 400], [100, 150, 300, 300]]
        );
        assert!(is_occluded(&rects, 250, 250));
        assert!(is_occluded(&rects, 350, 200));
        assert!(is_occluded(&rects, 450, 350));
        assert!(!is_occluded(&rects, 310, 250));
        assert_eq!(occluder_rects(&raws, 999, [100, 100, 500, 400]), None);
    }

    #[test]
    fn rejects_skipped_frames_mutations_expiry_capacity_and_region_drift() {
        let clean = snap(vec![]);

        // Skipped frame 11 breaks chain 10..=12.
        let skipped = history(&[(10, 1000, vec![]), (12, 1500, vec![])]);
        assert!(!verify_at(&skipped, 10, 12, &clean, 1600));

        // Clear drops prior frames.
        let mut cleared = history(&[(10, 1000, vec![]), (11, 1500, vec![])]);
        cleared.clear();
        assert!(!verify_at(&cleared, 10, 11, &clean, 1600));

        // Duplicate seq resets prior chain 10; fresh consecutive 11..=12 succeeds.
        let mut dup = history(&[(10, 1000, vec![]), (11, 1500, vec![]), (11, 1600, vec![])]);
        assert!(!verify_at(&dup, 10, 11, &clean, 1700));
        assert!(!verify_at(&dup, 11, 11, &clean, 1700));
        dup.record(12, clean.clone(), REGION, Duration::from_millis(1800));
        assert!(verify_at(&dup, 11, 12, &clean, 1900));

        // Mutations in bounds, hwnd, monitor handle/rect, input/motion epoch, or process identity.
        let hist = history(&[(10, 1000, vec![]), (11, 1500, vec![])]);
        let mut mutations = Vec::new();
        for mutator in [
            (|s: &mut PrivateWindowSnapshot| s.bounds = [101, 100, 501, 400]) as fn(&mut _),
            |s| s.hwnd = 101,
            |s| s.monitor = (8, [0, 0, 1920, 1080]),
            |s| s.monitor = (7, [0, 0, 2560, 1440]),
            |s| s.epoch = (4, 9),
            |s| s.epoch = (3, 10),
        ] {
            let mut s = snap(vec![]);
            mutator(&mut s);
            mutations.push(s);
        }
        for mutated in &mutations {
            assert!(!verify_at(&hist, 10, 11, mutated, 1600));
        }
        let replaced = TargetBinding {
            pid: 42,
            start_time: 9999,
        };
        assert!(!hist.verify(replaced, 10, 11, PT, PX, &clean, Duration::from_millis(1600)));

        // Invalid seq order, zero seq, future latest, expiry (> 5s), and backwards clock.
        for (source, latest, now_ms) in [
            (0, 11, 1600),
            (11, 10, 1600),
            (10, 12, 1600),
            (10, 11, 6001),
            (10, 11, 1499),
            (10, 11, 999),
        ] {
            assert!(!verify_at(&hist, source, latest, &clean, now_ms));
        }

        // Intermediate frame whose shared region no longer covers the click point fails.
        let mut reg = history(&[(10, 1000, vec![])]);
        reg.record(
            11,
            clean.clone(),
            [100.0, 100.0, 100.0, 100.0],
            Duration::from_millis(1500),
        );
        assert!(!verify_at(&reg, 10, 11, &clean, 1600));

        // Capacity cap: 16 frames max (17th evicts 1st).
        let mut cap = PrivateFrameHistory::default();
        for seq in 1..=17u32 {
            cap.record(seq, clean.clone(), REGION, Duration::from_millis(seq as u64 * 100));
        }
        assert!(!verify_at(&cap, 1, 17, &clean, 1800));
        assert!(verify_at(&cap, 2, 17, &clean, 1800));
    }

    #[test]
    fn monitor_matches_spec_enforces_selected_display() {
        let m = (12345, [0, 0, 1920, 1080]);
        assert!(monitor_matches_spec(m, None));
        assert!(monitor_matches_spec(m, Some("12345")));
        assert!(monitor_matches_spec(m, Some("12345,0,0,1920,1080")));
        for bad in [Some("99999"), Some("12345,0,0,2560,1440"), Some("bad"), Some("")] {
            assert!(!monitor_matches_spec(m, bad));
        }
        assert!(!monitor_matches_spec((0, [0, 0, 1920, 1080]), None));
        assert!(!monitor_matches_spec((12345, [0, 0, 0, 1080]), None));
    }
}

#[cfg(test)]
mod placement_tests {
    use super::*;

    fn raw(hwnd: isize, pid: u32, bounds: [i32; 4]) -> RawWindow {
        RawWindow {
            hwnd,
            pid,
            visible: true,
            bounds,
            ..Default::default()
        }
    }

    #[test]
    fn classifies_all_local_window_states_from_z_order_and_foreground() {
        let target = TargetBinding {
            pid: 10,
            start_time: 100,
        };
        let start = |pid: u32| Some(pid as u64 * 10);
        let other = raw(1, 20, [0, 0, 500, 500]);
        let mine = raw(2, 10, [100, 100, 600, 600]);
        let aside = raw(3, 10, [600, 0, 1000, 500]);

        // Foreground
        assert_eq!(
            classify_placement(&[mine.clone(), other.clone()], target, 2, &start),
            WindowPlacement::Foreground
        );
        // Background occluded (other overlaps mine in Z-order)
        assert_eq!(
            classify_placement(&[other.clone(), mine.clone()], target, 1, &start),
            WindowPlacement::BackgroundOccluded
        );
        // Background visible (no overlap with higher window)
        assert_eq!(
            classify_placement(&[other.clone(), aside.clone()], target, 1, &start),
            WindowPlacement::BackgroundVisible
        );
        // Minimized in taskbar
        let mut min = mine.clone();
        min.iconic = true;
        assert_eq!(
            classify_placement(&[other.clone(), min], target, 1, &start),
            WindowPlacement::Minimized
        );
        // Cloaked (other virtual desktop / suspended UWP)
        let mut cloaked = mine.clone();
        cloaked.cloaked = true;
        assert_eq!(
            classify_placement(&[other.clone(), cloaked], target, 1, &start),
            WindowPlacement::Cloaked
        );
        // Tray-hidden (process alive, no visible window)
        let mut hidden = mine.clone();
        hidden.visible = false;
        assert_eq!(
            classify_placement(&[other.clone(), hidden], target, 1, &start),
            WindowPlacement::Hidden
        );
        assert_eq!(
            classify_placement(std::slice::from_ref(&other), target, 1, &start),
            WindowPlacement::Hidden
        );
        // Not running / PID reused
        let reused = TargetBinding {
            pid: 10,
            start_time: 999,
        };
        assert_eq!(
            classify_placement(std::slice::from_ref(&mine), reused, 2, &start),
            WindowPlacement::NotRunning
        );
        // Store app CoreWindow foreground matches too
        let mut frame = raw(50, 500, [0, 0, 400, 300]);
        frame.class = FRAME_HOST_CLASS.into();
        frame.frame_host = true;
        frame.hosted = vec![(CORE_WINDOW_CLASS.into(), 10, 51)];
        assert_eq!(
            classify_placement(&[frame], target, 51, &start),
            WindowPlacement::Foreground
        );
    }

    #[test]
    fn same_process_native_ink_requires_pid_class_tool_zero_focus_and_active_indicator() {
        let indicator = NonZeroIsize::new(98765).unwrap();
        let flags = crate::draw::OVERLAY_EX_STYLE_BITS as isize;
        let mut popup = RawWindow {
            hwnd: 501,
            pid: 42,
            tool: true,
            class: crate::draw::OVERLAY_CLASS.into(),
            ..Default::default()
        };
        assert!(is_same_process_native_ink(42, Some(indicator), &popup, 98765, flags));
        assert!(!is_same_process_native_ink(42, None, &popup, 98765, flags));
        assert!(!is_same_process_native_ink(42, Some(indicator), &popup, 0, flags));
        assert!(!is_same_process_native_ink(42, Some(indicator), &popup, 11111, flags));
        assert!(!is_same_process_native_ink(99, Some(indicator), &popup, 98765, flags));
        assert!(!is_same_process_native_ink(
            42,
            Some(indicator),
            &popup,
            98765,
            flags & !0x0800_0000
        ));
        popup.tool = false;
        assert!(!is_same_process_native_ink(42, Some(indicator), &popup, 98765, flags));
        popup.tool = true;
        popup.class = "OtherOverlay".into();
        assert!(!is_same_process_native_ink(42, Some(indicator), &popup, 98765, flags));
    }
}
