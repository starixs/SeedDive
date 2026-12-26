//! Input. Background mode: window messages posted to the bound target only
//! (the window under the point, or the target's focused window), checked
//! against the target's pid and start time; the pointer never moves.
//! Drive mode: SendInput records tagged with EVENT_TAG in dwExtraInfo,
//! refused while the user holds a modifier (keys the agent holds aside), kept
//! on the target's window in Private mode; what the agent holds is tracked
//! and released (`keys::drive`, `Input::release_all`).

use std::time::{Duration, Instant};

use freefall_client_core::backend::Input;
use freefall_client_core::plan::{Held, PlannedEvent};
use freefall_client_core::privacy::TargetBinding;
use freefall_client_core::protocol::Mode;
use windows::Win32::Foundation::{HWND, LPARAM, POINT, WPARAM};
use windows::Win32::Graphics::Gdi::ScreenToClient;
use windows::Win32::System::Threading::{AttachThreadInput, GetCurrentThreadId};
use windows::Win32::UI::Input::KeyboardAndMouse::{
    GetAsyncKeyState, GetKeyboardLayout, GetKeyboardState, HKL, INPUT, INPUT_0, INPUT_KEYBOARD, INPUT_MOUSE,
    KEYBD_EVENT_FLAGS, KEYBDINPUT, MAPVK_VK_TO_VSC, MOUSE_EVENT_FLAGS, MOUSEINPUT, MapVirtualKeyW, SendInput,
    SetKeyboardState, VIRTUAL_KEY, VkKeyScanExW,
};
use windows::Win32::UI::WindowsAndMessaging::{
    GUITHREADINFO, GetCursorPos, GetForegroundWindow, GetGUIThreadInfo, GetSystemMetrics, GetWindowThreadProcessId,
    PostMessageW, SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN, SM_SWAPBUTTON, SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN,
    SMTO_ABORTIFHUNG, SMTO_NORMAL, SendMessageTimeoutW, WM_NULL, WindowFromPoint,
};

use super::{landing, monitor, probe};
use crate::background::{self, Msg};
use crate::keys::{self, EXTRA_INFO, Record};
use crate::winlist;
use windows::Win32::UI::HiDpi::{
    DPI_AWARENESS_CONTEXT, DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2, SetThreadDpiAwarenessContext,
};
use windows::Win32::UI::WindowsAndMessaging::{GetPhysicalCursorPos, WindowFromPhysicalPoint};

/// Holds what the agent holds down in drive mode, so the modifier guard
/// skips it and `release_all` lets go of it.
#[derive(Default)]
pub struct WinInput {
    held: Held,
    landing: landing::Probe,
    receiver: Option<super::receiver::Proof>,
    private_frames: super::private_click::Tracker,
    activated: Option<super::launch::Activation>,
    // Full-screen background typing stays bound to the last successful click.
    clicked: Option<(TargetBinding, isize)>,
    /// The layout the keys in `held` went down with (public #1561).
    held_layout: keys::HeldLayout<HKL>,
    /// The button mapping for any presses still held in drive mode.
    swapped: bool,
    posted_at: Option<Instant>,
}

fn err(what: &'static str) -> impl Fn(windows::core::Error) -> String {
    move |e| format!("input: {what}: {e}")
}

/// The window is the bound instance's (same pid, same start time).
pub(super) fn owned_by(h: HWND, target: TargetBinding) -> bool {
    !h.0.is_null() && probe::pid_of(h) == target.pid && probe::start_time(target.pid) == Some(target.start_time)
}

/// The target's control that takes keys: the thread's focus window; when
/// that is null (the app is in the background, so Windows reports no
/// focus), the caret's window, then the thread's active window, then the
/// topmost window. Each candidate must belong to the target.
fn focus_window(target: TargetBinding) -> Result<HWND, String> {
    let windows = probe::windows();
    let top = winlist::paint_order(&windows, target)
        .last()
        .map(|(h, _)| probe::hwnd(*h))
        .ok_or("off_target_window")?;
    // A Store app's input thread is its CoreWindow's, not the frame host's.
    let top = probe::hwnd(probe::owner_of(top).1);
    // SAFETY: plain queries on a window of the target.
    unsafe {
        let thread = GetWindowThreadProcessId(top, None);
        let mut gui = GUITHREADINFO {
            cbSize: size_of::<GUITHREADINFO>() as u32,
            ..Default::default()
        };
        let candidates = if GetGUIThreadInfo(thread, &mut gui).is_ok() {
            [gui.hwndFocus, gui.hwndCaret, gui.hwndActive].map(|h| h.0 as isize)
        } else {
            [0; 3]
        };
        let h = probe::hwnd(winlist::first_window(&candidates, top.0 as isize));
        if !owned_by(h, target) {
            return Err("off_target_window".into());
        }
        Ok(h)
    }
}

fn post(target: TargetBinding, h: HWND, msg: u32, wparam: usize, lparam: isize) -> Result<Instant, String> {
    super::interrupt::post(target, h, msg, wparam, lparam, || post_raw(h, msg, wparam, lparam))
}

pub(super) fn post_raw(h: HWND, msg: u32, wparam: usize, lparam: isize) -> Result<Instant, String> {
    let at = Instant::now();
    // SAFETY: PostMessageW copies the values; the window was checked to be the target's.
    unsafe { PostMessageW(Some(h), msg, WPARAM(wparam), LPARAM(lparam)) }.map_err(err("post"))?;
    Ok(at)
}

pub(super) fn in_scope(h: HWND) -> bool {
    scoped(h, None)
}

// For clicks check the actual pixel. MonitorFromWindow only identifies the
// largest intersection, which can be on the other side of a monitor seam.
pub(super) fn scoped(h: HWND, point: Option<POINT>) -> bool {
    use windows::Win32::UI::WindowsAndMessaging::{GA_ROOT, GetAncestor, IsWindowVisible};
    // SAFETY: read-only window queries. A destroyed window fails closed.
    let root = unsafe { GetAncestor(h, GA_ROOT) };
    if root.0.is_null() || !unsafe { IsWindowVisible(h) }.as_bool() {
        return false;
    }
    let pid = probe::pid_of(root);
    if pid == std::process::id()
        || probe::image_path(pid).is_none_or(|path| path.to_ascii_lowercase().ends_with("\\stardivedesktop.exe"))
    {
        return false;
    }
    on_selected_display(root, point)
}

pub(super) fn selected_monitor(root: HWND, point: Option<POINT>) -> Option<(isize, [i32; 4])> {
    use windows::Win32::Graphics::Gdi::{
        GetMonitorInfoW, MONITOR_DEFAULTTONULL, MONITORINFO, MonitorFromPoint, MonitorFromWindow,
    };
    // SAFETY: read-only monitor lookup and sized MONITORINFO buffer.
    let actual = unsafe {
        match point {
            Some(p) => MonitorFromPoint(p, MONITOR_DEFAULTTONULL),
            None => MonitorFromWindow(root, MONITOR_DEFAULTTONULL),
        }
    };
    if actual.0.is_null() {
        return None;
    }
    let mut info = MONITORINFO {
        cbSize: size_of::<MONITORINFO>() as u32,
        ..Default::default()
    };
    // SAFETY: valid monitor handle and properly sized MONITORINFO buffer.
    if !unsafe { GetMonitorInfoW(actual, &mut info) }.as_bool() {
        return None;
    }
    let r = info.rcMonitor;
    let monitor = (actual.0 as isize, [r.left, r.top, r.right, r.bottom]);
    let spec = std::env::var("STARDIVE_DISPLAY").ok();
    winlist::monitor_matches_spec(monitor, spec.as_deref()).then_some(monitor)
}

pub(super) fn on_selected_display(root: HWND, point: Option<POINT>) -> bool {
    std::env::var_os("STARDIVE_DISPLAY").is_none() || selected_monitor(root, point).is_some()
}

// Keep the sender in physical pixels all the way to PostMessageW. Windows
// virtualizes mouse messages for legacy receivers. Pre-scaling the point
// as well moves it twice on a scaled display.
fn message_point(h: HWND, mut point: POINT, client: bool) -> Result<isize, String> {
    // SAFETY: hit-tested HWND and writable stack storage.
    if client && !unsafe { ScreenToClient(h, &mut point) }.as_bool() {
        return Err("off_target_window".into());
    }
    background::checked_point(point.x, point.y)
}

/// Temporarily applies `mods` to the bound target window's thread keyboard
/// state, posts the chord key transitions, waits briefly for the target
/// message loop to dequeue them while the modifier state is active, and
/// unconditionally restores the prior 256-byte keyboard state and detaches
/// via an RAII guard (including on error or panic unwind).
/// Never falls back to foreground `SendInput`.
fn post_background_chord(
    h: HWND,
    target: TargetBinding,
    mods: background::Modifiers,
    steps: &[background::ChordStep],
) -> Result<Option<Instant>, String> {
    if !owned_by(h, target) {
        return Err("off_target_window".into());
    }
    if let Some(path) = probe::image_path(target.pid)
        && let Some(refused) = winlist::refusal(&path)
    {
        return Err(format!("background_shortcut_refused: {refused}"));
    }
    // SAFETY: read-only thread ID queries on a verified target HWND.
    let target_tid = unsafe { GetWindowThreadProcessId(h, None) };
    let current_tid = unsafe { GetCurrentThreadId() };
    if target_tid == 0 || target_tid == current_tid {
        return Err("background_shortcut_failed: target input thread unavailable".into());
    }
    // Probe responsiveness before attaching so we do not block on a hung window.
    let mut probe_result = 0usize;
    // SAFETY: WM_NULL is a no-op with bounded timeout.
    let alive = unsafe {
        SendMessageTimeoutW(
            h,
            WM_NULL,
            WPARAM(0),
            LPARAM(0),
            SMTO_ABORTIFHUNG | SMTO_NORMAL,
            200,
            Some(&mut probe_result),
        )
    };
    if alive.0 == 0 {
        return Err("background_shortcut_failed: target window is unresponsive".into());
    }

    super::interrupt::check()?;
    // SAFETY: attaches only this background thread to the verified target
    // thread; never touches unrelated foreground windows or steals focus.
    if !unsafe { AttachThreadInput(current_tid, target_tid, true) }.as_bool() {
        return Err("background_shortcut_failed: cannot attach target input thread".into());
    }
    let mut saved = [0u8; 256];
    // SAFETY: stack buffer of 256 bytes, attached to target_tid.
    if let Err(e) = unsafe { GetKeyboardState(&mut saved) } {
        // SAFETY: always detach on failure before returning.
        unsafe {
            let _ = AttachThreadInput(current_tid, target_tid, false);
        }
        return Err(format!("background_shortcut_failed: read keyboard state: {e}"));
    }

    let mut next = saved;
    mods.apply_to_keyboard_state(&mut next);
    if let Err(e) = super::interrupt::check() {
        // SAFETY: detach the two threads attached above.
        unsafe {
            let _ = AttachThreadInput(current_tid, target_tid, false);
        }
        return Err(e);
    }
    // SAFETY: applies modifier mask only while attached; unconditionally
    // restored by `_guard` on every exit path.
    if let Err(e) = unsafe { SetKeyboardState(&next) } {
        unsafe {
            let _ = AttachThreadInput(current_tid, target_tid, false);
        }
        return Err(format!("background_shortcut_failed: set keyboard state: {e}"));
    }
    let _guard = background::KeyboardStateGuard::new(saved, move |orig| {
        // SAFETY: best-effort restoration + detach on drop (including unwind).
        unsafe {
            let _ = SetKeyboardState(orig);
            let _ = AttachThreadInput(current_tid, target_tid, false);
        }
    });

    let mut posted_at = None;
    let mod_vks = mods.non_alt_vks();
    for &mvk in &mod_vks {
        // SAFETY: pure virtual-key scan mapping.
        let scan = unsafe { MapVirtualKeyW(mvk as u32, MAPVK_VK_TO_VSC) };
        let extended = keys::EXTENDED_VKS.contains(&mvk);
        posted_at = Some(post(
            target,
            h,
            background::WM_KEYDOWN,
            mvk as usize,
            background::key_lparam(background::WM_KEYDOWN, scan, extended),
        )?);
    }
    for step in steps {
        // SAFETY: pure virtual-key scan mapping.
        let scan = unsafe { MapVirtualKeyW(step.vk as u32, MAPVK_VK_TO_VSC) };
        let extended = keys::EXTENDED_VKS.contains(&step.vk);
        posted_at = Some(post(
            target,
            h,
            step.msg,
            step.vk as usize,
            background::chord_key_lparam(step.msg, scan, extended, step.alt_down),
        )?);
    }
    for &mvk in mod_vks.iter().rev() {
        // SAFETY: pure virtual-key scan mapping.
        let scan = unsafe { MapVirtualKeyW(mvk as u32, MAPVK_VK_TO_VSC) };
        let extended = keys::EXTENDED_VKS.contains(&mvk);
        posted_at = Some(post(
            target,
            h,
            background::WM_KEYUP,
            mvk as usize,
            background::key_lparam(background::WM_KEYUP, scan, extended),
        )?);
    }

    // Give the target thread's message loop a short bounded window to dequeue
    // the posted WM_KEYDOWN / TranslateAccelerator / TranslateMessage while
    // `SetKeyboardState` holds the chord modifiers active, before `_guard`
    // restores the keyboard state and detaches.
    super::interrupt::pause(Duration::from_millis(25));
    super::interrupt::check()?;
    Ok(posted_at)
}

fn background(
    events: &[PlannedEvent],
    target: TargetBinding,
    clicked: Option<isize>,
) -> Result<(&'static str, Option<Instant>), String> {
    background_with_guard(events, target, clicked, None)
}

fn background_with_guard(
    events: &[PlannedEvent],
    target: TargetBinding,
    clicked: Option<isize>,
    before_dispatch: Option<&dyn Fn() -> Result<(), String>>,
) -> Result<(&'static str, Option<Instant>), String> {
    // An optional, restrictive allow-list for local fixture runs. It cannot
    // authorize input, change a binding or relax the normal ownership checks.
    if let Some(allowed) = std::env::var_os("STARDIVE_BACKGROUND_LIMIT") {
        let id = format!("{}:{}", target.pid, target.start_time);
        if !allowed.to_string_lossy().split(',').any(|item| item == id) {
            return Err("off_target_window".into());
        }
    }
    if let [
        PlannedEvent::MouseMove { x, y },
        PlannedEvent::MouseDown {
            button: freefall_client_core::lines::Button::Left,
        },
        PlannedEvent::MouseUp {
            button: freefall_client_core::lines::Button::Left,
        },
    ] = events
    {
        let point = POINT {
            x: x.floor() as i32,
            y: y.floor() as i32,
        };
        // SAFETY: read-only hit test. Revalidate the exact receiver before Invoke.
        let receiver = unsafe { WindowFromPoint(point) };
        let base_matches = || {
            (unsafe { WindowFromPoint(point) } == receiver)
                && owned_by(receiver, target)
                && clicked.is_none_or(|id| receiver.0 as isize == id && scoped(receiver, Some(point)))
        };
        if !base_matches() {
            return Err("off_target_window".into());
        }
        if let Some(guard) = before_dispatch {
            guard()?;
        }
        if let Some((via, posted_at)) = super::ax::background_press(point, target, || {
            base_matches() && before_dispatch.is_none_or(|guard| guard().is_ok())
        })? {
            return Ok((via, Some(posted_at)));
        }
    }
    let mut focus = clicked.map(probe::hwnd);
    if let Some(h) = focus
        && (!owned_by(h, target) || !in_scope(h))
    {
        return Err("off_target_window".into());
    }
    let needs_key_layout = events
        .iter()
        .any(|e| matches!(e, PlannedEvent::KeyDown { .. } | PlannedEvent::KeyUp { .. }));
    let msgs = if needs_key_layout {
        let h = match focus {
            Some(h) => h,
            None => *focus.insert(focus_window(target)?),
        };
        // SAFETY: read-only keyboard layout lookup for the target's thread.
        let layout = unsafe { GetKeyboardLayout(GetWindowThreadProcessId(h, None)) };
        background::messages_with(events, &layout_fn(layout))?
    } else {
        background::messages(events)?
    };
    let mut checked = false;
    let mut posted_at = None;
    for m in msgs {
        super::interrupt::check()?;
        match m {
            Msg::Mouse { msg, x, y, wparam } => {
                let screen = POINT {
                    x: x.floor() as i32,
                    y: y.floor() as i32,
                };
                // SAFETY: plain queries; the result is checked before use.
                let h = unsafe { WindowFromPoint(screen) };
                if !owned_by(h, target) || clicked.is_some_and(|id| h.0 as isize != id || !scoped(h, Some(screen))) {
                    return Err("off_target_window".into());
                }
                let lp = message_point(h, screen, true)?;
                if !checked && let Some(guard) = before_dispatch {
                    guard()?;
                    // SAFETY: re-confirm the exact receiver right before PostMessageW.
                    if unsafe { WindowFromPoint(screen) } != h
                        || !owned_by(h, target)
                        || (clicked.is_some() && !scoped(h, Some(screen)))
                    {
                        return Err("off_target_window".into());
                    }
                    checked = true;
                }
                posted_at = Some(post(target, h, msg, wparam, lp)?);
            }
            Msg::Wheel { msg, x, y, delta } => {
                let screen = POINT {
                    x: x.floor() as i32,
                    y: y.floor() as i32,
                };
                // SAFETY: as above.
                let h = unsafe { WindowFromPoint(screen) };
                if !owned_by(h, target) || clicked.is_some_and(|id| h.0 as isize != id || !scoped(h, Some(screen))) {
                    return Err("off_target_window".into());
                }
                posted_at = Some(post(
                    target,
                    h,
                    msg,
                    ((delta as u16) as usize) << 16,
                    message_point(h, screen, false)?,
                )?);
            }
            Msg::Key { msg, vk } => {
                let h = match focus {
                    Some(h) => h,
                    None => *focus.insert(focus_window(target)?),
                };
                if !owned_by(h, target) || (clicked.is_some() && !in_scope(h)) {
                    return Err("off_target_window".into());
                }
                // SAFETY: a pure mapping call.
                let scan = unsafe { MapVirtualKeyW(vk as u32, MAPVK_VK_TO_VSC) };
                let extended = keys::EXTENDED_VKS.contains(&vk);
                posted_at = Some(post(
                    target,
                    h,
                    msg,
                    vk as usize,
                    background::key_lparam(msg, scan, extended),
                )?);
            }
            Msg::Chord { mods, steps } => {
                let h = match focus {
                    Some(h) => h,
                    None => *focus.insert(focus_window(target)?),
                };
                if !owned_by(h, target) || (clicked.is_some() && !in_scope(h)) {
                    return Err("off_target_window".into());
                }
                posted_at = post_background_chord(h, target, mods, &steps)?;
            }
            Msg::Char { unit } => {
                let h = match focus {
                    Some(h) => h,
                    None => *focus.insert(focus_window(target)?),
                };
                if !owned_by(h, target) || (clicked.is_some() && !in_scope(h)) {
                    return Err("off_target_window".into());
                }
                posted_at = Some(post(target, h, background::WM_CHAR, unit as usize, 1)?);
            }
            Msg::Sleep { ms } => {
                posted_at = None;
                super::interrupt::pause(Duration::from_millis(ms));
            }
        }
    }
    Ok(("pid-events", posted_at))
}

fn input(r: &Record, swapped: bool) -> Option<INPUT> {
    Some(match *r {
        Record::Mouse { dx, dy, data, flags } => INPUT {
            r#type: INPUT_MOUSE,
            Anonymous: INPUT_0 {
                mi: MOUSEINPUT {
                    dx,
                    dy,
                    mouseData: data as u32,
                    dwFlags: MOUSE_EVENT_FLAGS(if swapped { keys::swap_buttons(flags) } else { flags }),
                    time: 0,
                    dwExtraInfo: EXTRA_INFO,
                },
            },
        },
        Record::Key { vk, scan, flags } => INPUT {
            r#type: INPUT_KEYBOARD,
            Anonymous: INPUT_0 {
                ki: KEYBDINPUT {
                    wVk: VIRTUAL_KEY(vk),
                    wScan: scan,
                    dwFlags: KEYBD_EVENT_FLAGS(flags),
                    time: 0,
                    dwExtraInfo: EXTRA_INFO,
                },
            },
        },
        Record::Sleep { .. } => return None,
    })
}

/// One SendInput call; returns how many records Windows accepted.
fn send(records: &[Record], swapped: bool) -> usize {
    super::interrupt::send(records, swapped, send_raw)
}

pub(super) fn send_raw(records: &[Record], swapped: bool) -> usize {
    let inputs: Vec<INPUT> = records.iter().filter_map(|r| input(r, swapped)).collect();
    if inputs.is_empty() {
        return records.len();
    }
    if super::interrupt::check().is_err() {
        return 0;
    }
    // SAFETY: a slice of fully initialized INPUT records.
    let accepted = unsafe { SendInput(&inputs, size_of::<INPUT>() as i32) as usize };
    for r in records
        .iter()
        .filter(|r| !matches!(r, Record::Sleep { .. }))
        .take(accepted)
    {
        if let Record::Mouse { flags, .. } = r {
            if flags & (0x02 | 0x08 | 0x20) != 0 {
                freefall_client_core::timing::mark("button_down_posted");
            }
            if flags & (0x04 | 0x10 | 0x40) != 0 {
                freefall_client_core::timing::mark("button_up_posted");
            }
        }
    }
    if accepted < inputs.len() {
        freefall_client_core::timing::mark("sendinput_partial");
    }
    accepted
}

/// The virtual screen and the foreground thread's keyboard layout.
fn screen_and_layout() -> (keys::VirtualScreen, HKL) {
    // SAFETY: system metrics and the foreground thread's layout are plain reads.
    unsafe {
        let screen = [
            GetSystemMetrics(SM_XVIRTUALSCREEN),
            GetSystemMetrics(SM_YVIRTUALSCREEN),
            GetSystemMetrics(SM_CXVIRTUALSCREEN),
            GetSystemMetrics(SM_CYVIRTUALSCREEN),
        ];
        let thread = GetWindowThreadProcessId(GetForegroundWindow(), None);
        (screen, GetKeyboardLayout(thread))
    }
}

fn layout_fn(layout: HKL) -> impl Fn(char) -> Option<i16> {
    move |c| {
        let mut units = [0u16; 2];
        // SAFETY: VkKeyScanExW is a pure lookup in the layout.
        (c.encode_utf16(&mut units).len() == 1).then(|| unsafe { VkKeyScanExW(units[0], layout) })
    }
}

type Pixel = (i32, i32);

// Interior samples only. The original tagged batch still owns the exact
// endpoint, button transitions and double-click timing.
fn glide_budget(from: Pixel, to: Pixel) -> Duration {
    let distance = (to.0 as f64 - from.0 as f64).hypot(to.1 as f64 - from.1 as f64);
    Duration::from_millis((2.5 * distance.sqrt()).round().clamp(24.0, 96.0) as u64)
}

// Interior samples only. The original plan owns the exact endpoint.
fn glide_path(from: Pixel, to: Pixel) -> Vec<Pixel> {
    let dx = to.0 as f64 - from.0 as f64;
    let dy = to.1 as f64 - from.1 as f64;
    let distance = dx.hypot(dy);
    if distance < 8.0 {
        return vec![];
    }
    let count = (13.0 + distance.sqrt() * 0.52).min(32.0).round() as usize;
    let mut points = Vec::with_capacity(count);
    for i in 1..count {
        let t = i as f64 / count as f64;
        let s = t * t * (3.0 - 2.0 * t);
        let p = (from.0 + (dx * s).round() as i32, from.1 + (dy * s).round() as i32);
        if p != from && p != to && points.last() != Some(&p) {
            points.push(p);
        }
    }
    points
}

fn play_glide(
    path: &[Pixel],
    mut allowed: impl FnMut(Pixel) -> bool,
    mut post: impl FnMut(Pixel) -> Result<(), String>,
) -> Result<(), String> {
    // Do not introduce hover events in unrelated windows. An obstructed
    // path before the first sample leaves the normal direct route intact.
    if !path.iter().copied().all(&mut allowed) {
        return Ok(());
    }
    for &p in path {
        if !allowed(p) {
            return Err("off_target_window".into());
        }
        post(p)?;
    }
    Ok(())
}

struct Physical(DPI_AWARENESS_CONTEXT);
impl Physical {
    fn enter() -> Result<Self, String> {
        // SAFETY: the previous context is restored on every return path.
        let old = unsafe { SetThreadDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2) };
        if old.0.is_null() {
            return Err("input: dpi".into());
        }
        Ok(Self(old))
    }
}
impl Drop for Physical {
    fn drop(&mut self) {
        // SAFETY: a non-null previous context on the same input thread.
        unsafe {
            let _ = SetThreadDpiAwarenessContext(self.0);
        }
    }
}

fn physical_cursor() -> Result<POINT, String> {
    let mut point = POINT::default();
    // SAFETY: writable local buffer.
    unsafe { GetPhysicalCursorPos(&mut point) }.map_err(err("physical cursor"))?;
    Ok(point)
}

fn hit_at(point: POINT, target: Option<TargetBinding>) -> Result<HWND, String> {
    // SAFETY: the hit handle is queried, never retained as authority.
    let h = unsafe { WindowFromPhysicalPoint(point) };
    if h.0.is_null() || !target.map_or_else(|| scoped(h, Some(point)), |t| owned_by(h, t)) {
        return Err("off_target_window: hit".into());
    }
    Ok(h)
}

// A successful SendInput enqueues the move. The low-level mouse hook may
// still be processing it when the first cursor read returns. Poll only: no
// second move, no pixel tolerance and no retry of a button transition.
fn await_landing(mut sample: impl FnMut() -> Result<bool, String>) -> Result<bool, String> {
    let start = std::time::Instant::now();
    let mut delayed = false;
    loop {
        if sample()? {
            return Ok(delayed);
        }
        if start.elapsed() >= Duration::from_millis(48) {
            return Err("off_target_window: landing".into());
        }
        delayed = true;
        std::thread::sleep(Duration::from_millis(1));
    }
}

// Split at each down, including the second half of double click. Return the
// precise accepted prefix so keys::drive can release even a partial drag.
fn guarded_send(
    records: &[Record],
    mut post: impl FnMut(&[Record]) -> usize,
    mut check: impl FnMut() -> Result<(), String>,
    reason: &mut Option<String>,
) -> usize {
    let mut start = 0;
    for (i, r) in records.iter().enumerate() {
        const BUTTON_DOWN: u32 = 0x02 | 0x08 | 0x20; // left, right, middle
        if !matches!(r, Record::Mouse { flags, .. } if flags & BUTTON_DOWN != 0) {
            continue;
        }
        if i > start {
            let sent = post(&records[start..i]);
            if sent != i - start {
                return start + sent;
            }
        }
        if let Err(e) = check() {
            freefall_client_core::timing::mark("landing_refused");
            *reason = Some(e);
            return i;
        }
        freefall_client_core::timing::mark("landing_ok");
        start = i;
    }
    start + post(&records[start..])
}

fn glide(events: &[PlannedEvent], target: Option<TargetBinding>) -> Result<(), String> {
    use windows::Win32::Graphics::Gdi::{MONITOR_DEFAULTTONULL, MonitorFromPoint};
    use windows::Win32::UI::WindowsAndMessaging::{GA_ROOT, GetAncestor};
    let [PlannedEvent::MouseMove { x, y }, rest @ ..] = events else {
        return Ok(());
    };
    if !rest
        .chunks(2)
        .all(|pair| matches!(pair, [PlannedEvent::MouseDown { .. }, PlannedEvent::MouseUp { .. }]))
        || std::env::var("STARDIVE_GLIDE").as_deref() != Ok("1")
    {
        return Ok(());
    }
    let epoch = monitor::motion_epoch().ok_or("input: stopped")?;
    let mut start = POINT::default();
    // SAFETY: read-only OS queries, with a stack buffer for GetCursorPos.
    let front = unsafe {
        GetCursorPos(&mut start).map_err(err("cursor"))?;
        GetForegroundWindow()
    };
    let from = (start.x, start.y);
    let to = (x.floor() as i32, y.floor() as i32);
    let path = glide_path(from, to);
    if path.is_empty() {
        return Ok(());
    }
    let screen = screen_and_layout().0;
    let dest = POINT { x: to.0, y: to.1 };
    // SAFETY: window/monitor handles are used solely for immediate comparisons.
    let (hit, display) = unsafe {
        (
            WindowFromPhysicalPoint(dest),
            MonitorFromPoint(dest, MONITOR_DEFAULTTONULL),
        )
    };
    if hit.0.is_null() || display.0.is_null() || !target.map_or_else(|| scoped(hit, Some(dest)), |t| owned_by(hit, t)) {
        return Err("off_target_window".into());
    }
    let belongs = |h| target.map_or_else(|| probe::pid_of(h) == probe::pid_of(hit), |t| owned_by(h, t));
    let allowed = |(x, y): Pixel| {
        let p = POINT { x, y };
        // SAFETY: read-only hit testing. Only glide within the foreground root.
        unsafe {
            let h = WindowFromPhysicalPoint(p);
            MonitorFromPoint(p, MONITOR_DEFAULTTONULL) == display
                && !front.0.is_null()
                && GetAncestor(h, GA_ROOT) == front
                && GetAncestor(hit, GA_ROOT) == front
                && belongs(h)
        }
    };
    let guard = || {
        super::interrupt::check()?;
        // SAFETY: no writes, abort if user takes over or the target changes.
        if monitor::motion_epoch() != Some(epoch)
            || screen_and_layout().0 != screen
            || unsafe {
                GetForegroundWindow() != front
                    || WindowFromPhysicalPoint(dest) != hit
                    || MonitorFromPoint(dest, MONITOR_DEFAULTTONULL) != display
            }
            || [1, 2, 4, 5, 6].iter().any(|&vk| unsafe { GetAsyncKeyState(vk) } < 0)
        {
            return Err("input: interrupted".to_string());
        }
        keys::modifier_guard(&|vk| unsafe { GetAsyncKeyState(vk as i32) } < 0, &[])
    };
    if allowed(from) {
        freefall_client_core::timing::mark("glide_start");
        let begin = std::time::Instant::now();
        let budget = glide_budget(from, to);
        let mut n = 0;
        play_glide(&path, allowed, |(x, y)| {
            guard()?;
            let event = PlannedEvent::MouseMove {
                x: x as f64 + 0.5,
                y: y as f64 + 0.5,
            };
            let records = keys::records(&[event], screen)?;
            if send(&records, false) != 1 {
                return Err("input: move failed".into());
            }
            n += 1;
            let due = budget * n / path.len() as u32;
            if let Some(left) = due.checked_sub(begin.elapsed()) {
                super::interrupt::pause(left);
            }
            Ok(())
        })?;
        freefall_client_core::timing::mark("glide_end");
    }
    guard()?;
    if !target.map_or_else(|| scoped(hit, Some(dest)), |t| owned_by(hit, t)) {
        return Err("off_target_window".into());
    }
    Ok(())
}

impl WinInput {
    fn drive(&mut self, events: &[PlannedEvent], target: Option<TargetBinding>) -> Result<&'static str, String> {
        // SAFETY: GetAsyncKeyState only reads key state.
        keys::modifier_guard(
            &|vk| unsafe { GetAsyncKeyState(vk as i32) } < 0,
            &keys::held_vks(&self.held),
        )?;
        let _physical = Physical::enter()?;
        let epoch = monitor::motion_epoch().ok_or("input: stopped")?;
        let cursor = physical_cursor()?;
        let mut at = cursor;
        let mut down = None;
        for e in events {
            match e {
                PlannedEvent::MouseMove { x, y } => {
                    at = POINT {
                        x: x.floor() as i32,
                        y: y.floor() as i32,
                    }
                }
                PlannedEvent::MouseDown { .. } if down.is_none() => down = Some((at, hit_at(at, target)?)),
                _ => {}
            }
        }
        if target.is_some() || std::env::var_os("STARDIVE_DISPLAY").is_some() {
            // Private mode: the pointer and the keys stay on the bound app,
            // as in background mode. Checked before anything is sent.
            // SAFETY: plain foreground query.
            let front = unsafe { GetForegroundWindow() };
            let on_target = |x: f64, y: f64| {
                hit_at(
                    POINT {
                        x: x.floor() as i32,
                        y: y.floor() as i32,
                    },
                    target,
                )
                .is_ok()
            };
            keys::require_on_target(
                events,
                (cursor.x as f64, cursor.y as f64),
                &on_target,
                target.map_or_else(|| in_scope(front), |t| owned_by(front, t)),
            )?;
        }
        #[cfg(test)]
        if let (Some((_, h)), Ok(pid)) = (down, std::env::var("STARDIVE_TEST_PID")) {
            assert_eq!(probe::pid_of(h).to_string(), pid);
        }
        let inspect = down.filter(|_| {
            target.is_none()
                && std::env::var_os("STARDIVE_DISPLAY").is_some()
                && matches!(
                    events,
                    [
                        PlannedEvent::MouseMove { .. },
                        PlannedEvent::MouseDown { .. },
                        PlannedEvent::MouseUp { .. }
                    ]
                )
        });
        let control = inspect.and_then(|(p, h)| self.landing.at(p, probe::pid_of(h)));
        if control == Some(landing::State::Disabled) {
            return Err("element_disabled".into());
        }
        if self.held.is_empty() {
            glide(events, target)?;
        }
        let (screen, front_layout) = screen_and_layout();
        let layout = self.held_layout.for_batch(front_layout);
        // Checked again before each typed character after the first (#939
        // review): Esc, a takeover, a held modifier or another window in
        // front stops the line within one pause.
        let user_input = monitor::user_input_count;
        // SAFETY: GetAsyncKeyState only reads key state.
        let modifiers =
            |held: &Held| keys::modifier_guard(&|vk| unsafe { GetAsyncKeyState(vk as i32) } < 0, &keys::held_vks(held));
        // SAFETY: a plain read.
        let front = || unsafe { GetForegroundWindow() }.0 as isize;
        let on_target =
            |w: isize| target.map_or_else(|| in_scope(HWND(w as *mut _)), |t| owned_by(HWND(w as *mut _), t));
        let mut watch = keys::TypingWatch::new(&user_input, &modifiers, &front, &on_target);
        let mut refused = None;
        let delayed = std::cell::Cell::new(false);
        let check = || {
            let (point, expected) = down.ok_or("input: no point")?;
            let waited = await_landing(|| {
                super::interrupt::check()?;
                if monitor::motion_epoch() != Some(epoch) || screen_and_layout().0 != screen {
                    return Err("input: interrupted".into());
                }
                if hit_at(point, target)? != expected {
                    return Err("off_target_window: changed".into());
                }
                let actual = physical_cursor()?;
                Ok((actual.x, actual.y) == (point.x, point.y))
            })?;
            delayed.set(delayed.get() || waited);
            Ok(())
        };
        // A partial send can need a second call to release the same button.
        self.swapped = keys::swap_for_batch(&self.held, events, self.swapped, || {
            // SAFETY: a plain system metric read.
            unsafe { GetSystemMetrics(SM_SWAPBUTTON) != 0 }
        });
        let driven = keys::drive_checked(
            events,
            screen,
            &layout_fn(layout),
            &mut self.held,
            &mut |batch| guarded_send(batch, |records| send(records, self.swapped), check, &mut refused),
            &mut |ms| super::interrupt::pause(Duration::from_millis(ms)),
            &mut |ms, held| {
                super::interrupt::pause(Duration::from_millis(ms));
                super::interrupt::check()?;
                watch.check(held)
            },
            &super::interrupt::check,
        );
        self.held_layout.after_batch(&self.held, layout);
        if let Some(reason) = refused {
            return Err(reason);
        }
        driven?;
        if delayed.get() && std::env::var("STARDIVE_RESULT").as_deref() == Ok("1") {
            println!("SD landing settled");
        }
        if let Some((point, h)) = inspect {
            // A focus readback is evidence about focus only. The new frame is
            // still required to verify any effect. Keep observed.via unchanged.
            let signal = if control.is_some() && hit_at(point, target) == Ok(h) {
                if self.landing.at(point, probe::pid_of(h)) == Some(landing::State::Focused) {
                    "uia_focus"
                } else {
                    "uia_hit"
                }
            } else {
                "visual_hit"
            };
            if std::env::var("STARDIVE_RESULT").as_deref() == Ok("1") {
                println!("SD landing {signal}");
            }
        }
        Ok("hid-events")
    }
}

impl Input for WinInput {
    fn supports_private_click(&self) -> bool {
        true
    }

    fn observe_private_frame(&mut self, target: TargetBinding, region: [f64; 4], seq: u32) {
        self.private_frames.observe(target, region, seq);
    }

    fn reset_private_frames(&mut self) {
        self.private_frames.reset();
    }

    fn post_native_background(
        &mut self,
        events: &[PlannedEvent],
        target: TargetBinding,
    ) -> Result<&'static str, String> {
        self.posted_at = None;
        self.private_frames.reset();
        // Like guarded_click, hit-test the real receiver and keep its dispatch time.
        let (via, posted_at) = background(events, target, None)?;
        self.posted_at = posted_at;
        Ok(via)
    }

    fn guarded_click(
        &mut self,
        events: &[PlannedEvent],
        target: TargetBinding,
        source: u32,
        latest: u32,
    ) -> Result<&'static str, String> {
        self.posted_at = None;
        let verified = self.private_frames.verify(events, target, source, latest)?;
        let recheck = || verified.recheck();
        let (via, posted_at) = background_with_guard(events, target, Some(verified.receiver_id()), Some(&recheck))?;
        self.posted_at = posted_at;
        Ok(via)
    }

    fn open_app(&mut self, name: &str) -> Result<(), String> {
        self.posted_at = None;
        self.private_frames.reset();
        self.activated = None;
        self.activated = super::launch::activate(name)?;
        Ok(())
    }

    fn open_state(&self) -> &'static str {
        self.activated.as_ref().map_or("unknown", |a| a.state())
    }

    fn supports_guarded_keys(&self) -> bool {
        true
    }

    fn observe_receiver(&mut self, target: TargetBinding, region: [f64; 4]) {
        self.receiver = super::receiver::Proof::read(target, region);
    }

    fn guarded_arrow(&mut self, events: &[PlannedEvent], target: TargetBinding) -> Result<&'static str, String> {
        self.posted_at = None;
        self.private_frames.reset();
        let proof = self.receiver.take().ok_or("focus_unverified")?;
        let [PlannedEvent::KeyDown { key: down }, PlannedEvent::KeyUp { key: up }] = events else {
            return Err("stale_target".into());
        };
        if down != up || !matches!(down.as_str(), "up" | "down" | "left" | "right") {
            return Err("stale_target".into());
        }
        let id = proof.verify(target).ok_or("focus_unverified")?;
        let (via, posted_at) = background(events, target, Some(id))?;
        self.posted_at = posted_at;
        Ok(via)
    }

    fn screen_background(&self) -> bool {
        true
    }

    fn name(&self) -> &'static str {
        "win32"
    }

    fn post(
        &mut self,
        events: &[PlannedEvent],
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        if let (Mode::Background, Some(target)) = (mode, target) {
            return self.post_native_background(events, target);
        }
        self.posted_at = None;
        // A background message can change the target without moving the physical pointer.
        self.private_frames.reset();
        match mode {
            Mode::Background => {
                if std::env::var_os("STARDIVE_DISPLAY").is_none() {
                    return Err("no_target_app".into());
                }
                let previous = self.clicked.take();
                let mut at: Option<(f64, f64)> = None;
                let mut first_point: Option<(f64, f64, bool)> = None;
                for e in events {
                    match e {
                        PlannedEvent::MouseMove { x, y } => at = Some((*x, *y)),
                        PlannedEvent::MouseDown { .. } | PlannedEvent::MouseUp { .. } => {
                            if let Some((x, y)) = at {
                                first_point = Some((x, y, false));
                            }
                            break;
                        }
                        PlannedEvent::Scroll { .. } => {
                            if let Some((x, y)) = at {
                                first_point = Some((x, y, true));
                            }
                            break;
                        }
                        PlannedEvent::Sleep { .. } => {}
                        _ => break,
                    }
                }
                let (binding, id, is_wheel) = match first_point {
                    Some((x, y, wheel)) => {
                        let point = POINT {
                            x: x.floor() as i32,
                            y: y.floor() as i32,
                        };
                        // SAFETY: hit test only. background rechecks scope and owner before posting.
                        let h = unsafe { WindowFromPoint(point) };
                        if !scoped(h, Some(point)) {
                            return Err("off_target_window".into());
                        }
                        let (pid, owner_hwnd) = probe::owner_of(h);
                        let path = probe::image_path(pid).ok_or("off_target_window")?;
                        if winlist::refusal(&path).is_some() {
                            return Err("off_target_window".into());
                        }
                        let start_time = probe::start_time(pid).ok_or("off_target_window")?;
                        (TargetBinding { pid, start_time }, owner_hwnd, wheel)
                    }
                    None => {
                        let (b, id) = previous.ok_or("off_target_window")?;
                        (b, id, false)
                    }
                };
                let (result, posted_at) = background(events, binding, Some(id))?;
                self.posted_at = posted_at;
                if !is_wheel {
                    self.clicked = Some((binding, id));
                }
                Ok(result)
            }
            Mode::Drive => self.drive(events, target),
        }
    }

    fn held(&self) -> Vec<String> {
        self.held.names()
    }

    fn release_all(&mut self) -> Result<Vec<String>, String> {
        self.release_with(keys::release_records)
    }

    fn let_go(&mut self) -> Result<Vec<String>, String> {
        self.release_with(keys::let_go_records)
    }

    fn take_posted_at(&mut self) -> Option<Instant> {
        self.posted_at.take()
    }
}

type Records = fn(&Held, keys::VirtualScreen, &dyn Fn(char) -> Option<i16>) -> Vec<keys::Record>;

impl WinInput {
    fn release_with(&mut self, records_for: Records) -> Result<Vec<String>, String> {
        self.posted_at = None;
        self.private_frames.reset();
        if super::interrupt::check().is_err() {
            // The independent release path owns the accepted records.
            let names = self.held.names();
            self.held.clear();
            self.held_layout = Default::default();
            self.clicked = None;
            self.receiver = None;
            return Ok(names);
        }
        if self.held.is_empty() {
            return Ok(Vec::new());
        }
        let names = self.held.names();
        let (screen, front_layout) = screen_and_layout();
        let layout = self.held_layout.for_release(front_layout);
        let records = records_for(&self.held, screen, &layout_fn(layout));
        // Forget them either way: retrying a blocked release would only repeat.
        self.held.clear();
        if send(&records, self.swapped) < records.len() {
            return Err(format!("input: Windows blocked releasing {}", names.join(", ")));
        }
        Ok(names)
    }
}

#[cfg(test)]
mod motion_tests {
    use super::*;

    #[test]
    fn delayed_move_may_settle_but_a_takeover_or_wrong_pixel_never_passes() {
        assert_eq!(await_landing(|| Ok(true)), Ok(false));
        let mut checks = 0;
        assert_eq!(
            await_landing(|| {
                checks += 1;
                Ok(checks == 2)
            }),
            Ok(true)
        );
        assert_eq!(checks, 2);
        assert_eq!(await_landing(|| Err("interrupted".into())), Err("interrupted".into()));
        assert_eq!(await_landing(|| Ok(false)), Err("off_target_window: landing".into()));
    }

    #[test]
    fn each_press_is_checked_after_the_move_and_before_any_down() {
        use std::cell::Cell;
        let mouse = |flags| Record::Mouse {
            dx: 0,
            dy: 0,
            data: 0,
            flags,
        };
        let records = [mouse(1), mouse(2), mouse(4), mouse(2), mouse(4)];
        for (fail, expected) in [(1, 1), (2, 3), (3, 5)] {
            let posted = Cell::new(0);
            let mut calls = 0;
            let mut refusal = None;
            let sent = guarded_send(
                &records,
                |batch| {
                    posted.set(posted.get() + batch.len());
                    batch.len()
                },
                || {
                    calls += 1;
                    assert_eq!(posted.get(), 2 * calls - 1);
                    if calls == fail {
                        Err("off_target_window: landing".into())
                    } else {
                        Ok(())
                    }
                },
                &mut refusal,
            );
            assert_eq!((sent, posted.get()), (expected, expected));
            assert_eq!(refusal.is_some(), fail <= 2);
        }
        assert_eq!(guarded_send(&records, |_| 1, || Ok(()), &mut None), 2);
        assert_eq!(
            guarded_send(&records[4..], |r| r.len(), || panic!("release"), &mut None),
            1
        );
        assert_eq!(guarded_send(&records, |_| 0, || panic!("failed move"), &mut None), 0);
    }

    #[test]
    #[ignore = "interactive, requires the opt-in foreground FocusLab test fixture"]
    fn physical_fixture() {
        use freefall_client_core::lines::Button;
        use windows::Win32::UI::WindowsAndMessaging::GetWindowRect;
        let _com = super::super::init().unwrap();
        let pid = std::env::var("STARDIVE_TEST_PID").unwrap().parse::<u32>().unwrap();
        let _monitor = monitor::Monitor::start().unwrap();
        // SAFETY: read only handles and rectangle, never choose another window.
        let front = unsafe { GetForegroundWindow() };
        let window = if let Ok(id) = std::env::var("STARDIVE_TEST_BEHIND") {
            assert_eq!(probe::class_name(front), "FocusLab");
            assert_ne!(probe::pid_of(front), pid);
            HWND(id.parse::<isize>().unwrap() as *mut _)
        } else {
            front
        };
        assert_eq!(probe::pid_of(window), pid);
        assert_eq!(probe::class_name(window), "FocusLab");
        assert!(probe::image_path(pid).unwrap().ends_with(r"\FocusLab.exe"));
        let mut r = Default::default();
        // SAFETY: valid local rect.
        unsafe { GetWindowRect(window, &mut r) }.unwrap();
        let point = POINT {
            x: (r.left + r.right) / 2,
            y: (r.top + r.bottom) / 2,
        };
        let h = hit_at(point, None).unwrap();
        if std::env::var_os("STARDIVE_TEST_OCCLUDED").is_some() {
            assert_eq!(probe::pid_of(h), probe::pid_of(front));
            assert_ne!(probe::pid_of(h), pid);
            let binding = TargetBinding {
                pid,
                start_time: probe::start_time(pid).unwrap(),
            };
            assert_eq!(hit_at(point, Some(binding)), Err("off_target_window: hit".into()));
            return;
        }
        assert_eq!(probe::pid_of(h), pid);
        let mut input = WinInput::default();
        let state = input.landing.at(point, pid);
        println!("fixture probe {state:?}");
        if std::env::var_os("STARDIVE_TEST_CANVAS").is_some() {
            assert_eq!(state, None);
        }
        let pressed = [
            PlannedEvent::MouseMove {
                x: point.x as f64 + 0.5,
                y: point.y as f64 + 0.5,
            },
            PlannedEvent::MouseDown { button: Button::Left },
            PlannedEvent::MouseUp { button: Button::Left },
        ];
        let binding = TargetBinding {
            pid,
            start_time: probe::start_time(pid).unwrap(),
        };
        assert_eq!(hit_at(point, Some(binding)).unwrap(), h);
        assert!(hit_at(point, Some(TargetBinding { pid, start_time: 0 })).is_err());
        let result = input.drive(&pressed, None);
        if std::env::var_os("STARDIVE_TEST_DISABLED").is_some() {
            assert_eq!(result, Err("element_disabled".into()));
        } else {
            assert_eq!(result, Ok("hid-events"));
            let actual = physical_cursor().unwrap();
            assert_eq!((actual.x, actual.y), (point.x, point.y));
        }
    }

    #[test]
    fn short_and_long_glides_have_one_total_deadline() {
        let from = (0, 0);
        for (x, ms) in [(16, 24), (400, 50), (1600, 96), (4000, 96)] {
            let path = glide_path(from, (x, 0));
            let total = glide_budget(from, (x, 0));
            assert_eq!(total, Duration::from_millis(ms));
            assert!(total < Duration::from_millis(16 * path.len() as u64));
            assert!(path.last().is_some_and(|p| p.0 < x));
        }
        assert_eq!(glide_budget((-1600, 0), from), glide_budget(from, (1600, 0)));
    }

    #[test]
    fn glide_eases_without_overshoot_or_extra_clicks() {
        assert!(glide_path((0, 0), (4, 2)).is_empty());
        let path = glide_path((-1800, -90), (-100, 890));
        assert!((20..32).contains(&path.len()));
        assert!(path.windows(2).all(|w| w[0].0 < w[1].0 && w[0].1 < w[1].1));
        assert!(path[0].0 > -1800 && path.last().unwrap().0 < -100);
        let mid = path.len() / 2;
        assert!(path[1].0 - path[0].0 < path[mid].0 - path[mid - 1].0);
        let mut seen = vec![];
        play_glide(
            &path,
            |_| true,
            |p| {
                seen.push(p);
                Ok(())
            },
        )
        .unwrap();
        assert_eq!(seen, path);
    }

    #[test]
    fn glide_never_crosses_obstruction_or_continues_after_interruption() {
        let path = [(1, 1), (2, 2), (3, 3)];
        let mut seen = vec![];
        play_glide(
            &path,
            |p| p.0 != 2,
            |p| {
                seen.push(p);
                Ok(())
            },
        )
        .unwrap();
        assert!(seen.is_empty());
        let mut checks = 0;
        let result = play_glide(
            &path,
            |_| {
                checks += 1;
                checks < 5
            },
            |p| {
                seen.push(p);
                Ok(())
            },
        );
        assert!(result.is_err());
        assert_eq!(seen, [(1, 1)]);
        let result = play_glide(&path, |_| true, |_| Err("input: interrupted".to_string()));
        assert!(result.is_err());
    }
}
