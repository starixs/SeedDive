//! OS-level window proof for guarded private-mode single left clicks.
//! Keeps only minimal in-memory window/occlusion geometry (no titles, pixels,
//! control text, or external persistence); all decision rules live in `winlist`.

use std::time::Instant;

use freefall_client_core::plan::PlannedEvent;
use freefall_client_core::privacy::TargetBinding;
use windows::Win32::Foundation::{HWND, POINT};
use windows::Win32::UI::Input::KeyboardAndMouse::{GetAsyncKeyState, IsWindowEnabled};
use windows::Win32::UI::WindowsAndMessaging::{
    GA_ROOT, GWL_EXSTYLE, GWLP_USERDATA, GetAncestor, GetWindowLongPtrW, IsIconic, IsWindow, IsWindowVisible,
    WindowFromPoint,
};

use super::{input, monitor, overlay, probe};
use crate::winlist::{self, BoundInk, PrivateFrameHistory, PrivateWindowSnapshot};

/// Mouse buttons, Esc, and modifier keys whose physical press blocks delivery.
const TAKEOVER_VKS: [i32; 17] = [
    0x01, 0x02, 0x04, 0x05, 0x06, // mouse buttons
    0x10, 0x11, 0x12, 0x1B, // Shift, Ctrl, Alt, Esc
    0x5B, 0x5C, // Win keys
    0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, // side-specific Shift/Ctrl/Alt
];

pub(super) fn any_takeover_key_down() -> bool {
    // SAFETY: GetAsyncKeyState only reads live key state.
    TAKEOVER_VKS.iter().any(|&vk| unsafe { GetAsyncKeyState(vk) } < 0)
}

fn window_usable(root: HWND, target: TargetBinding) -> bool {
    if root.0.is_null() || winlist::is_shell_window(&probe::class_name(root)) {
        return false;
    }
    // SAFETY: read-only window state checks on a bound target root.
    let ok = unsafe {
        IsWindow(Some(root)).as_bool()
            && IsWindowVisible(root).as_bool()
            && !IsIconic(root).as_bool()
            && IsWindowEnabled(root).as_bool()
    };
    if !ok {
        return false;
    }
    let (pid, inner) = probe::owner_of(root);
    if pid != target.pid || probe::start_time(target.pid) != Some(target.start_time) {
        return false;
    }
    if inner != root.0 as isize {
        let h = probe::hwnd(inner);
        // SAFETY: read-only checks on the hosted Store CoreWindow.
        let inner_ok =
            unsafe { IsWindow(Some(h)).as_bool() && IsWindowVisible(h).as_bool() && IsWindowEnabled(h).as_bool() };
        if !inner_ok {
            return false;
        }
    }
    true
}

pub(super) fn receiver_valid(receiver: HWND, root: HWND, target: TargetBinding, point: POINT) -> bool {
    if receiver.0.is_null() {
        return false;
    }
    // SAFETY: read-only window state and root-ancestor checks.
    let ok = unsafe {
        IsWindow(Some(receiver)).as_bool()
            && IsWindowVisible(receiver).as_bool()
            && IsWindowEnabled(receiver).as_bool()
            && GetAncestor(receiver, GA_ROOT) == root
    };
    ok && input::owned_by(receiver, target) && input::scoped(receiver, Some(point))
}

// Neither the process name nor a transparent style alone establishes ownership.
pub(super) fn desktop_ink() -> Option<BoundInk> {
    let raw = std::env::var("STARDIVE_INK_WINDOW").ok()?;
    let (pid, hwnd) = raw.split_once(':')?;
    let pid = pid.parse().ok()?;
    let hwnd = hwnd.parse().ok()?;
    let start_time = probe::start_time(pid)?;
    let exe = std::env::current_exe().ok()?;
    let desktop = exe.parent()?.parent()?.join("StarDiveDesktop.exe");
    if hwnd == 0
        || probe::pid_of(probe::hwnd(hwnd)) != pid
        || std::fs::canonicalize(probe::image_path(pid)?).ok()? != desktop.canonicalize().ok()?
    {
        return None;
    }
    Some(BoundInk {
        hwnd,
        owner: TargetBinding { pid, start_time },
    })
}

// A change of display can recreate the native popup. Its tag must still
// match the process-bound indicator handed to us at live start.
fn native_ink(ink: BoundInk, w: &winlist::RawWindow, start: Option<u64>, tag: isize, style: isize) -> bool {
    w.pid == ink.owner.pid
        && start == Some(ink.owner.start_time)
        && tag != 0
        && tag == ink.hwnd
        && w.tool
        && w.class == overlay::OVERLAY_CLASS
        && overlay::overlay_ex_style_has_zero_focus(style)
}

pub(super) fn read_live_snapshot(target: TargetBinding, ink: Option<BoundInk>) -> Option<PrivateWindowSnapshot> {
    let epoch = monitor::motion_epoch()?;
    if any_takeover_key_down() {
        return None;
    }
    let mut raws = probe::raw_windows();
    let start = probe::memo_start_time();
    let (hwnd, bounds) = winlist::private_proof_window(&raws, target, &start)?;
    let root = probe::hwnd(hwnd);
    if !window_usable(root, target) {
        return None;
    }
    let monitor = input::selected_monitor(root, None)?;
    // Only the geometry proof omits our own indicator surfaces:
    // 1. Same-process native DirectComposition overlay identified by PID +
    //    OVERLAY_CLASS + zero-focus ex-style + active process-level indicator.
    // 2. Legacy external `STARDIVE_INK_WINDOW` binding for standalone processes.
    // Keep live hit testing and all capture, privacy and target selection rules unchanged.
    let self_pid = std::process::id();
    let active_indicator = overlay::active_overlay_indicator();
    let legacy_ink = ink.filter(|ink| ink.hwnd != hwnd);
    if active_indicator.is_some() || legacy_ink.is_some() {
        raws.retain(|w| {
            if w.hwnd == hwnd {
                return true;
            }
            let is_self_candidate = active_indicator.is_some() && w.pid == self_pid;
            let is_legacy_candidate = legacy_ink.is_some_and(|ink| w.pid == ink.owner.pid);
            if !is_self_candidate && !is_legacy_candidate {
                return true;
            }
            let handle = probe::hwnd(w.hwnd);
            // SAFETY: read-only queries on an enumerated top-level window.
            let style = unsafe { GetWindowLongPtrW(handle, GWL_EXSTYLE) };
            if is_self_candidate {
                let tag = unsafe { GetWindowLongPtrW(handle, GWLP_USERDATA) };
                if winlist::is_same_process_native_ink(self_pid, active_indicator, w, tag, style) {
                    return false;
                }
            }
            if let Some(ink) = legacy_ink
                && w.pid == ink.owner.pid
            {
                if w.hwnd == ink.hwnd {
                    return !ink.matches(w, start(w.pid), style as u32);
                }
                let tag = unsafe { GetWindowLongPtrW(handle, GWLP_USERDATA) };
                return !native_ink(ink, w, start(w.pid), tag, style);
            }
            true
        });
    }
    let occluders = winlist::occluder_rects(&raws, hwnd, bounds)?;
    Some(PrivateWindowSnapshot {
        target,
        hwnd,
        bounds,
        monitor,
        epoch,
        occluders,
    })
}

pub(super) struct Tracker {
    origin: Instant,
    history: PrivateFrameHistory,
    ink: Option<BoundInk>,
}

impl Default for Tracker {
    fn default() -> Self {
        Self {
            origin: Instant::now(),
            history: PrivateFrameHistory::default(),
            ink: desktop_ink(),
        }
    }
}

pub(super) struct VerifiedClick {
    expected: PrivateWindowSnapshot,
    ink: Option<BoundInk>,
    deadline: Instant,
    root: HWND,
    point: POINT,
    receiver: HWND,
}

impl VerifiedClick {
    pub(super) fn receiver_id(&self) -> isize {
        self.receiver.0 as isize
    }

    /// Last-chance OS check right before UIA invocation or PostMessageW.
    pub(super) fn recheck(&self) -> Result<(), String> {
        let live = read_live_snapshot(self.expected.target, self.ink).ok_or_else(|| {
            if monitor::motion_epoch().is_none() {
                "input: stopped"
            } else {
                "stale_target"
            }
        })?;
        if !live.same_identity(&self.expected)
            || winlist::is_occluded(&live.occluders, self.point.x, self.point.y)
            || input::selected_monitor(self.root, Some(self.point)) != Some(self.expected.monitor)
        {
            return Err("stale_target".into());
        }
        // SAFETY: read-only hit test right before input dispatch.
        let hit = unsafe { WindowFromPoint(self.point) };
        if hit != self.receiver || !receiver_valid(hit, self.root, self.expected.target, self.point) {
            return Err("off_target_window".into());
        }
        let epoch = monitor::motion_epoch().ok_or("input: stopped")?;
        if epoch != self.expected.epoch || any_takeover_key_down() || Instant::now() > self.deadline {
            return Err("stale_target".into());
        }
        Ok(())
    }
}

impl Tracker {
    pub(super) fn observe(&mut self, target: TargetBinding, region: [f64; 4], seq: u32) {
        let now = self.origin.elapsed();
        let Some(snapshot) = read_live_snapshot(target, self.ink) else {
            self.history.clear();
            return;
        };
        self.history.record(seq, snapshot, region, now);
    }

    pub(super) fn reset(&mut self) {
        self.history.clear();
    }

    pub(super) fn verify(
        &mut self,
        events: &[PlannedEvent],
        target: TargetBinding,
        source: u32,
        latest: u32,
    ) -> Result<VerifiedClick, String> {
        // Consume the proof so it can never be replayed without fresh frames.
        let history = std::mem::take(&mut self.history);
        let (x, y, px, py) = winlist::private_click_point(events).ok_or("stale_target")?;
        let live = read_live_snapshot(target, self.ink).ok_or_else(|| {
            if monitor::motion_epoch().is_none() {
                "input: stopped"
            } else {
                "stale_target"
            }
        })?;
        let point = POINT { x: px, y: py };
        let root = probe::hwnd(live.hwnd);
        if input::selected_monitor(root, Some(point)) != Some(live.monitor) {
            return Err("stale_target".into());
        }
        let now = self.origin.elapsed();
        if !history.verify(target, source, latest, (x, y), (px, py), &live, now) {
            return Err("stale_target".into());
        }
        // SAFETY: read-only hit test verified against the unique target root.
        let receiver = unsafe { WindowFromPoint(point) };
        if !receiver_valid(receiver, root, target, point) {
            return Err("off_target_window".into());
        }
        Ok(VerifiedClick {
            ink: self.ink,
            deadline: self.origin + history.deadline(source).ok_or("stale_target")?,
            expected: PrivateWindowSnapshot {
                occluders: Vec::new(),
                ..live
            },
            root,
            point,
            receiver,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_the_bound_indicators_tagged_click_through_popup_is_ink() {
        let ink = BoundInk {
            hwnd: 301,
            owner: TargetBinding { pid: 7, start_time: 23 },
        };
        let mut popup = winlist::RawWindow {
            hwnd: 302,
            pid: 7,
            tool: true,
            class: overlay::OVERLAY_CLASS.into(),
            ..Default::default()
        };
        let flags = overlay::OVERLAY_EX_STYLE_BITS as isize;
        let check = |w: &winlist::RawWindow, start, tag, style| native_ink(ink, w, start, tag, style);
        assert!(check(&popup, Some(23), 301, flags));
        assert!(!check(&popup, Some(23), 0, flags));
        assert!(!check(&popup, Some(23), 303, flags));
        assert!(!check(&popup, Some(24), 301, flags));
        assert!(!check(&popup, None, 301, flags));
        for bit in [0x20, 0x80000, 0x08000000, 0x80, 0x8, 0x200000] {
            assert!(!check(&popup, Some(23), 301, flags & !bit));
        }
        popup.pid = 8;
        assert!(!check(&popup, Some(23), 301, flags));
        popup.pid = 7;
        popup.tool = false;
        assert!(!check(&popup, Some(23), 301, flags));
        popup.tool = true;
        popup.class = "Other".into();
        assert!(!check(&popup, Some(23), 301, flags));
    }

    #[test]
    fn same_process_active_dcomp_overlay_is_excluded_without_env_var() {
        let indicator = overlay::allocate_overlay_indicator();
        let pid = std::process::id();
        let popup = winlist::RawWindow {
            hwnd: 909,
            pid,
            tool: true,
            class: overlay::OVERLAY_CLASS.into(),
            ..Default::default()
        };
        let flags = overlay::OVERLAY_EX_STYLE_BITS as isize;
        assert!(winlist::is_same_process_native_ink(
            pid,
            Some(indicator),
            &popup,
            indicator.get(),
            flags
        ));
        assert!(!winlist::is_same_process_native_ink(
            pid,
            Some(indicator),
            &popup,
            0,
            flags
        ));
        assert!(!winlist::is_same_process_native_ink(
            pid,
            None,
            &popup,
            indicator.get(),
            flags
        ));
    }
}
