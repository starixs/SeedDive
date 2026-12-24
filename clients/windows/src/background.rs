//! Background mode for raw lines (click X Y, type, press): window messages
//! posted to the bound target only, pure. The user's pointer never moves and
//! nothing goes to the foreground app: each message is posted to a window
//! the real backend has checked belongs to the target instance (the window
//! under the point for mouse messages, the target's focused window for keys).
//!
//! Element lines (press #N, type #N, focus #N) do not come here: they go
//! through UI Automation patterns ([`crate::uia`]), which is the preferred
//! path. Safe modifier shortcuts (ctrl / shift / alt + main key) are planned
//! as [`Msg::Chord`] so the backend can temporarily apply the modifier state
//! on the target thread only and unconditionally restore it afterwards.
//! System modifiers (win / cmd / fn), high-risk system chords (alt+tab,
//! alt+f4, ctrl+alt+delete, etc.), and unclosed modifier holds remain refused
//! in background mode.

use freefall_client_core::lines::Button;
use freefall_client_core::plan::PlannedEvent;

use crate::keys::{self, Vk};

pub const WM_KEYDOWN: u32 = 0x0100;
pub const WM_KEYUP: u32 = 0x0101;
pub const WM_CHAR: u32 = 0x0102;
pub const WM_SYSKEYDOWN: u32 = 0x0104;
pub const WM_SYSKEYUP: u32 = 0x0105;
pub const WM_LBUTTONDOWN: u32 = 0x0201;
pub const WM_LBUTTONUP: u32 = 0x0202;
pub const WM_RBUTTONDOWN: u32 = 0x0204;
pub const WM_RBUTTONUP: u32 = 0x0205;
pub const WM_MBUTTONDOWN: u32 = 0x0207;
pub const WM_MBUTTONUP: u32 = 0x0208;
pub const WM_MOUSEWHEEL: u32 = 0x020A;
pub const WM_MOUSEHWHEEL: u32 = 0x020E;
pub const MK_LBUTTON: usize = 0x0001;
pub const MK_RBUTTON: usize = 0x0002;
pub const MK_MBUTTON: usize = 0x0010;

pub const VK_BACK: u16 = 0x08;
pub const VK_TAB: u16 = 0x09;
pub const VK_SHIFT: u16 = 0x10;
pub const VK_CONTROL: u16 = 0x11;
pub const VK_MENU: u16 = 0x12;
pub const VK_ESCAPE: u16 = 0x1B;
pub const VK_SPACE: u16 = 0x20;
pub const VK_DELETE: u16 = 0x2E;
pub const VK_LWIN: u16 = 0x5B;
pub const VK_RWIN: u16 = 0x5C;
pub const VK_F4: u16 = 0x73;
pub const VK_LSHIFT: u16 = 0xA0;
pub const VK_RSHIFT: u16 = 0xA1;
pub const VK_LCONTROL: u16 = 0xA2;
pub const VK_RCONTROL: u16 = 0xA3;
pub const VK_LMENU: u16 = 0xA4;
pub const VK_RMENU: u16 = 0xA5;

/// Modifier keys active during a background shortcut chord.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct Modifiers {
    pub ctrl: bool,
    pub shift: bool,
    pub alt: bool,
    pub right_ctrl: bool,
    pub right_shift: bool,
    pub right_alt: bool,
}

impl Modifiers {
    pub fn is_empty(&self) -> bool {
        !self.ctrl && !self.shift && !self.alt
    }

    /// Apply this modifier mask to a 256-byte Win32 thread keyboard state.
    /// Clears all modifier high bits first so unrelated physical keys held by
    /// the user cannot bleed into the background chord, then sets both the
    /// generic and side-specific VKs for every active modifier.
    pub fn apply_to_keyboard_state(&self, state: &mut [u8; 256]) {
        const ALL_MODS: [u16; 11] = [
            VK_SHIFT,
            VK_LSHIFT,
            VK_RSHIFT,
            VK_CONTROL,
            VK_LCONTROL,
            VK_RCONTROL,
            VK_MENU,
            VK_LMENU,
            VK_RMENU,
            VK_LWIN,
            VK_RWIN,
        ];
        for vk in ALL_MODS {
            state[vk as usize] &= !0x80;
        }
        if self.ctrl {
            state[VK_CONTROL as usize] |= 0x80;
            let side = if self.right_ctrl { VK_RCONTROL } else { VK_LCONTROL };
            state[side as usize] |= 0x80;
        }
        if self.shift {
            state[VK_SHIFT as usize] |= 0x80;
            let side = if self.right_shift { VK_RSHIFT } else { VK_LSHIFT };
            state[side as usize] |= 0x80;
        }
        if self.alt {
            state[VK_MENU as usize] |= 0x80;
            let side = if self.right_alt { VK_RMENU } else { VK_LMENU };
            state[side as usize] |= 0x80;
        }
    }

    /// Side-specific non-Alt modifier virtual keys (Ctrl / Shift) to pair as
    /// WM_KEYDOWN/WM_KEYUP around the main key. Alt (`VK_MENU`) is intentionally
    /// omitted here so a bare menu key-up never activates the window menu bar.
    pub fn non_alt_vks(&self) -> Vec<u16> {
        let mut out = Vec::with_capacity(2);
        if self.ctrl {
            out.push(if self.right_ctrl { VK_RCONTROL } else { VK_LCONTROL });
        }
        if self.shift {
            out.push(if self.right_shift { VK_RSHIFT } else { VK_LSHIFT });
        }
        out
    }

    /// System-intercepted or high-risk chords refused in background mode.
    pub fn blocked_chord(&self, vk: u16) -> Option<&'static str> {
        if self.alt && !self.ctrl && vk == VK_TAB {
            return Some("alt+tab");
        }
        if self.alt && self.ctrl && vk == VK_TAB {
            return Some("ctrl+alt+tab");
        }
        if self.alt && vk == VK_F4 {
            return Some("alt+f4");
        }
        if self.alt && vk == VK_ESCAPE {
            return Some("alt+escape");
        }
        if self.alt && !self.ctrl && vk == VK_SPACE {
            return Some("alt+space");
        }
        if self.ctrl && vk == VK_ESCAPE {
            return Some(if self.shift { "ctrl+shift+escape" } else { "ctrl+escape" });
        }
        if self.ctrl && self.alt && matches!(vk, VK_DELETE | VK_BACK) {
            return Some("ctrl+alt+delete");
        }
        None
    }
}

/// One key transition inside a background modifier chord.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ChordStep {
    pub msg: u32,
    pub vk: u16,
    pub alt_down: bool,
}

/// One message to post. Mouse messages carry the global point; the backend
/// finds the window under it, checks its owner and converts to client
/// coordinates (wheel messages keep screen coordinates, as Windows does).
#[derive(Debug, Clone, PartialEq)]
pub enum Msg {
    Mouse {
        msg: u32,
        x: f64,
        y: f64,
        wparam: usize,
    },
    Wheel {
        msg: u32,
        x: f64,
        y: f64,
        delta: i16,
    },
    Key {
        msg: u32,
        vk: u16,
    },
    /// One self-contained modifier chord dispatched under a temporary,
    /// unconditionally restored target-thread keyboard state.
    Chord {
        mods: Modifiers,
        steps: Vec<ChordStep>,
    },
    Char {
        unit: u16,
    },
    Sleep {
        ms: u64,
    },
}

/// Generic RAII guard that snapshots a 256-byte keyboard state and
/// unconditionally invokes `restore` on drop (normal return, error, or panic).
pub struct KeyboardStateGuard<Restore: FnOnce(&[u8; 256])> {
    saved: [u8; 256],
    restore: Option<Restore>,
}

impl<Restore: FnOnce(&[u8; 256])> KeyboardStateGuard<Restore> {
    pub fn new(saved: [u8; 256], restore: Restore) -> Self {
        Self {
            saved,
            restore: Some(restore),
        }
    }
}

impl<Restore: FnOnce(&[u8; 256])> Drop for KeyboardStateGuard<Restore> {
    fn drop(&mut self) {
        if let Some(restore) = self.restore.take() {
            restore(&self.saved);
        }
    }
}

fn button_msgs(b: Button) -> (u32, u32, usize) {
    match b {
        Button::Left => (WM_LBUTTONDOWN, WM_LBUTTONUP, MK_LBUTTON),
        Button::Right => (WM_RBUTTONDOWN, WM_RBUTTONUP, MK_RBUTTON),
        Button::Middle => (WM_MBUTTONDOWN, WM_MBUTTONUP, MK_MBUTTON),
    }
}

enum ModifierKind {
    LeftCtrl,
    RightCtrl,
    LeftShift,
    RightShift,
    LeftAlt,
    RightAlt,
    System,
}

fn classify_modifier(key: &str) -> Option<ModifierKind> {
    match key.to_ascii_lowercase().as_str() {
        "control" | "ctrl" => Some(ModifierKind::LeftCtrl),
        "rightcontrol" => Some(ModifierKind::RightCtrl),
        "shift" => Some(ModifierKind::LeftShift),
        "rightshift" => Some(ModifierKind::RightShift),
        "option" | "alt" => Some(ModifierKind::LeftAlt),
        "rightoption" => Some(ModifierKind::RightAlt),
        "cmd" | "win" | "rightcmd" | "fn" => Some(ModifierKind::System),
        _ => None,
    }
}

fn update_modifier(mods: &mut Modifiers, kind: ModifierKind, down: bool) {
    match kind {
        ModifierKind::LeftCtrl => {
            mods.ctrl = down;
            if !down {
                mods.right_ctrl = false;
            }
        }
        ModifierKind::RightCtrl => {
            mods.ctrl = down;
            mods.right_ctrl = down;
        }
        ModifierKind::LeftShift => {
            mods.shift = down;
            if !down {
                mods.right_shift = false;
            }
        }
        ModifierKind::RightShift => {
            mods.shift = down;
            mods.right_shift = down;
        }
        ModifierKind::LeftAlt => {
            mods.alt = down;
            if !down {
                mods.right_alt = false;
            }
        }
        ModifierKind::RightAlt => {
            mods.alt = down;
            mods.right_alt = down;
        }
        ModifierKind::System => {}
    }
}

/// The messages for planned events without a target keyboard layout.
/// Punctuation keys inside a modifier chord require [`messages_with`].
pub fn messages(events: &[PlannedEvent]) -> Result<Vec<Msg>, String> {
    messages_with(events, &|_| None)
}

/// The messages for planned events, resolving layout-dependent chord keys
/// (such as `ctrl+-` or `ctrl+/`) through `layout` (VkKeyScanExW).
pub fn messages_with(events: &[PlannedEvent], layout: &dyn Fn(char) -> Option<i16>) -> Result<Vec<Msg>, String> {
    let mut out = Vec::new();
    let mut at: Option<(f64, f64)> = None;
    let mut buttons = 0usize;
    let mut mods = Modifiers::default();
    let mut chord_mods = Modifiers::default();
    let mut chord_steps: Vec<ChordStep> = Vec::new();
    let mut saw_modifier_down = false;

    for e in events {
        match e {
            PlannedEvent::MouseMove { x, y } => {
                if !mods.is_empty() {
                    return Err("bad_command: modifier+mouse combinations need drive mode on Windows".into());
                }
                at = Some((*x, *y));
            }
            PlannedEvent::MouseDown { button } | PlannedEvent::MouseUp { button } => {
                if !mods.is_empty() {
                    return Err("bad_command: modifier+mouse combinations need drive mode on Windows".into());
                }
                let (x, y) = at.ok_or("bad_command: no point for the click")?;
                let (down, up, mk) = button_msgs(*button);
                let msg = if matches!(e, PlannedEvent::MouseDown { .. }) {
                    buttons |= mk;
                    down
                } else {
                    buttons &= !mk;
                    up
                };
                out.push(Msg::Mouse {
                    msg,
                    x,
                    y,
                    wparam: buttons,
                });
            }
            PlannedEvent::Scroll { dx, dy } => {
                if !mods.is_empty() {
                    return Err("bad_command: modifier+scroll combinations need drive mode on Windows".into());
                }
                let (x, y) = at.ok_or("bad_command: no point for the scroll")?;
                // Same units and signs as drive mode's SendInput records (keys::records).
                let (Some(up), Some(left)) = (keys::wheel_units(*dy), keys::wheel_units(*dx)) else {
                    return Err("scroll distance exceeds the Windows wheel range".into());
                };
                // i16::MIN has no positive twin: refused like any distance out of range.
                let right = left
                    .checked_neg()
                    .ok_or("scroll distance exceeds the Windows wheel range")?;
                for (msg, delta) in [(WM_MOUSEWHEEL, up), (WM_MOUSEHWHEEL, right)] {
                    if delta != 0 {
                        out.push(Msg::Wheel { msg, x, y, delta });
                    }
                }
            }
            PlannedEvent::KeyDown { key } | PlannedEvent::KeyUp { key } => {
                let is_down = matches!(e, PlannedEvent::KeyDown { .. });
                if let Some(kind) = classify_modifier(key) {
                    if matches!(kind, ModifierKind::System) {
                        return Err(
                            "bad_command: system modifier shortcuts (win/cmd/fn) need drive mode on Windows".into(),
                        );
                    }
                    if is_down {
                        if mods.is_empty() {
                            chord_mods = Modifiers::default();
                            chord_steps.clear();
                        }
                        update_modifier(&mut mods, kind, true);
                        saw_modifier_down = true;
                    } else {
                        if mods.is_empty() {
                            return Err("bad_command: standalone modifier release needs drive mode on Windows".into());
                        }
                        update_modifier(&mut mods, kind, false);
                        if mods.is_empty() {
                            if chord_steps.is_empty() {
                                return Err(
                                    "bad_command: standalone modifier press without a main key is not supported in background mode"
                                        .into(),
                                );
                            }
                            out.push(Msg::Chord {
                                mods: chord_mods,
                                steps: std::mem::take(&mut chord_steps),
                            });
                            chord_mods = Modifiers::default();
                            saw_modifier_down = false;
                        }
                    }
                    continue;
                }

                if !mods.is_empty() {
                    let vk = match keys::virtual_key(key)? {
                        Vk::Code(vk) => vk,
                        Vk::NeedsLayout(c) => match layout(c) {
                            Some(scan) => keys::layout_vk(c, scan)?,
                            None => {
                                return Err(format!(
                                    "bad_command: shortcut key {c:?} needs the target's keyboard layout"
                                ));
                            }
                        },
                    };
                    if let Some(blocked) = mods.blocked_chord(vk) {
                        return Err(format!(
                            "bad_command: system shortcut {blocked} is blocked in background mode on Windows"
                        ));
                    }
                    if chord_steps.is_empty() {
                        chord_mods = mods;
                    } else if chord_mods != mods {
                        return Err(
                            "bad_command: changing modifiers mid-chord is not supported in background mode".into(),
                        );
                    }
                    let alt_down = mods.alt && !mods.ctrl;
                    let msg = match (is_down, alt_down) {
                        (true, true) => WM_SYSKEYDOWN,
                        (false, true) => WM_SYSKEYUP,
                        (true, false) => WM_KEYDOWN,
                        (false, false) => WM_KEYUP,
                    };
                    chord_steps.push(ChordStep { msg, vk, alt_down });
                    continue;
                }

                let vk = match keys::virtual_key(key)? {
                    Vk::Code(vk) => vk,
                    Vk::NeedsLayout(c) => {
                        // A punctuation key in background: its character, typed.
                        if is_down {
                            out.extend(
                                keys::utf16_units(&c.to_string())
                                    .into_iter()
                                    .map(|unit| Msg::Char { unit }),
                            );
                        }
                        continue;
                    }
                };
                let msg = if is_down { WM_KEYDOWN } else { WM_KEYUP };
                out.push(Msg::Key { msg, vk });
            }
            PlannedEvent::Unicode { text } => {
                if !mods.is_empty() {
                    return Err("bad_command: modifier+text combinations need drive mode on Windows".into());
                }
                for piece in keys::typed(text) {
                    match piece {
                        keys::Typed::Key(vk) => {
                            out.push(Msg::Key { msg: WM_KEYDOWN, vk });
                            out.push(Msg::Key { msg: WM_KEYUP, vk });
                        }
                        keys::Typed::Unit(unit) => out.push(Msg::Char { unit }),
                    }
                }
            }
            PlannedEvent::Sleep { ms } => {
                if !mods.is_empty() {
                    return Err("bad_command: sleep inside a held modifier needs drive mode on Windows".into());
                }
                out.push(Msg::Sleep { ms: *ms });
            }
        }
    }

    if !mods.is_empty() || saw_modifier_down {
        return Err("bad_command: held modifiers without release need drive mode on Windows".into());
    }
    Ok(out)
}

/// lParam of a WM_KEYDOWN or WM_KEYUP: repeat count 1, the scan code, and
/// for key up the previous-state and transition bits.
pub fn key_lparam(msg: u32, scan: u32, extended: bool) -> isize {
    chord_key_lparam(msg, scan, extended, false)
}

/// lParam of a WM_KEYDOWN/WM_KEYUP/WM_SYSKEYDOWN/WM_SYSKEYUP message,
/// including bit 29 (context code) when Alt is down without Ctrl.
pub fn chord_key_lparam(msg: u32, scan: u32, extended: bool, alt_down: bool) -> isize {
    let mut l = 1u32 | ((scan & 0xFF) << 16);
    if extended {
        l |= 1 << 24;
    }
    if alt_down {
        l |= 1 << 29;
    }
    if matches!(msg, WM_KEYUP | WM_SYSKEYUP) {
        l |= (1 << 30) | (1 << 31);
    }
    l as i32 as isize
}

/// lParam with a point: x in the low word, y in the high word, both signed.
pub fn point_lparam(x: i32, y: i32) -> isize {
    (((y as u16 as u32) << 16) | (x as u16 as u32)) as i32 as isize
}

pub fn checked_point(x: i32, y: i32) -> Result<isize, String> {
    if i16::try_from(x).is_err() || i16::try_from(y).is_err() {
        return Err("off_target_window: coordinate outside Win32 message range".into());
    }
    Ok(point_lparam(x, y))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn press(keys: &[&str]) -> Vec<PlannedEvent> {
        keys.iter()
            .map(|k| PlannedEvent::KeyDown { key: (*k).into() })
            .chain(keys.iter().rev().map(|k| PlannedEvent::KeyUp { key: (*k).into() }))
            .collect()
    }

    #[test]
    fn a_click_is_down_and_up_at_the_planned_point() {
        let ev = [
            PlannedEvent::MouseMove { x: 120.5, y: 40.5 },
            PlannedEvent::MouseDown { button: Button::Left },
            PlannedEvent::MouseUp { button: Button::Left },
        ];
        assert_eq!(
            messages(&ev).unwrap(),
            vec![
                Msg::Mouse {
                    msg: WM_LBUTTONDOWN,
                    x: 120.5,
                    y: 40.5,
                    wparam: MK_LBUTTON
                },
                Msg::Mouse {
                    msg: WM_LBUTTONUP,
                    x: 120.5,
                    y: 40.5,
                    wparam: 0
                },
            ]
        );
        assert!(
            messages(&[PlannedEvent::MouseDown { button: Button::Left }]).is_err(),
            "no point"
        );
    }

    #[test]
    fn text_is_chars_and_named_keys_are_key_messages() {
        let ev = [
            PlannedEvent::Unicode { text: "é😀".into() },
            PlannedEvent::KeyDown { key: "return".into() },
            PlannedEvent::KeyUp { key: "return".into() },
            PlannedEvent::KeyDown { key: ";".into() },
            PlannedEvent::KeyUp { key: ";".into() },
        ];
        let m = messages(&ev).unwrap();
        assert_eq!(m.len(), 3 + 2 + 1);
        assert_eq!(
            m[3],
            Msg::Key {
                msg: WM_KEYDOWN,
                vk: 0x0D
            }
        );
        assert_eq!(m[5], Msg::Char { unit: ';' as u16 });
    }

    #[test]
    fn safe_modifier_chords_are_planned_in_background() {
        assert_eq!(
            messages(&press(&["ctrl", "a"])).unwrap(),
            vec![Msg::Chord {
                mods: Modifiers {
                    ctrl: true,
                    ..Default::default()
                },
                steps: vec![
                    ChordStep {
                        msg: WM_KEYDOWN,
                        vk: b'A' as u16,
                        alt_down: false
                    },
                    ChordStep {
                        msg: WM_KEYUP,
                        vk: b'A' as u16,
                        alt_down: false
                    },
                ],
            }]
        );

        assert_eq!(
            messages(&press(&["control", "shift", "z"])).unwrap(),
            vec![Msg::Chord {
                mods: Modifiers {
                    ctrl: true,
                    shift: true,
                    ..Default::default()
                },
                steps: vec![
                    ChordStep {
                        msg: WM_KEYDOWN,
                        vk: b'Z' as u16,
                        alt_down: false
                    },
                    ChordStep {
                        msg: WM_KEYUP,
                        vk: b'Z' as u16,
                        alt_down: false
                    },
                ],
            }]
        );

        assert_eq!(
            messages(&press(&["shift", "tab"])).unwrap(),
            vec![Msg::Chord {
                mods: Modifiers {
                    shift: true,
                    ..Default::default()
                },
                steps: vec![
                    ChordStep {
                        msg: WM_KEYDOWN,
                        vk: VK_TAB,
                        alt_down: false
                    },
                    ChordStep {
                        msg: WM_KEYUP,
                        vk: VK_TAB,
                        alt_down: false
                    },
                ],
            }]
        );

        assert_eq!(
            messages(&press(&["alt", "f"])).unwrap(),
            vec![Msg::Chord {
                mods: Modifiers {
                    alt: true,
                    ..Default::default()
                },
                steps: vec![
                    ChordStep {
                        msg: WM_SYSKEYDOWN,
                        vk: b'F' as u16,
                        alt_down: true
                    },
                    ChordStep {
                        msg: WM_SYSKEYUP,
                        vk: b'F' as u16,
                        alt_down: true
                    },
                ],
            }]
        );
    }

    #[test]
    fn layout_punctuation_chords_resolve_with_layout_and_refuse_without() {
        let ev = press(&["ctrl", "-"]);
        assert!(messages(&ev).is_err());
        let resolved = messages_with(&ev, &|c| (c == '-').then_some(0xBD)).unwrap();
        assert_eq!(
            resolved,
            vec![Msg::Chord {
                mods: Modifiers {
                    ctrl: true,
                    ..Default::default()
                },
                steps: vec![
                    ChordStep {
                        msg: WM_KEYDOWN,
                        vk: 0xBD,
                        alt_down: false
                    },
                    ChordStep {
                        msg: WM_KEYUP,
                        vk: 0xBD,
                        alt_down: false
                    },
                ],
            }]
        );
    }

    #[test]
    fn system_modifiers_high_risk_chords_and_dangling_holds_are_refused() {
        for combo in [
            &["win", "r"][..],
            &["cmd", "c"][..],
            &["fn", "f1"][..],
            &["alt", "tab"][..],
            &["alt", "f4"][..],
            &["alt", "escape"][..],
            &["alt", "space"][..],
            &["ctrl", "escape"][..],
            &["ctrl", "shift", "escape"][..],
            &["ctrl", "alt", "forwarddelete"][..],
            &["ctrl", "alt", "delete"][..],
            &["ctrl"][..],
        ] {
            assert!(messages(&press(combo)).is_err(), "must refuse {combo:?}");
        }
        // Dangling modifier hold (not released in this batch).
        let dangling = [
            PlannedEvent::KeyDown { key: "control".into() },
            PlannedEvent::KeyDown { key: "s".into() },
        ];
        assert!(messages(&dangling).unwrap_err().contains("drive mode"));
    }

    #[test]
    fn keyboard_state_application_and_raii_guard_restore_across_panic() {
        use std::cell::RefCell;

        let mut initial = [0u8; 256];
        // Simulate unrelated Shift held by user and CapsLock toggle bit set.
        initial[VK_SHIFT as usize] = 0x80;
        initial[VK_LSHIFT as usize] = 0x80;
        initial[0x14] = 0x01; // VK_CAPITAL toggled

        let mut patched = initial;
        let mods = Modifiers {
            ctrl: true,
            ..Default::default()
        };
        mods.apply_to_keyboard_state(&mut patched);
        assert_eq!(patched[VK_CONTROL as usize] & 0x80, 0x80);
        assert_eq!(patched[VK_LCONTROL as usize] & 0x80, 0x80);
        assert_eq!(patched[VK_SHIFT as usize] & 0x80, 0);
        assert_eq!(patched[VK_LSHIFT as usize] & 0x80, 0);
        assert_eq!(patched[0x14], 0x01, "non-modifier toggle bit preserved");

        let current = RefCell::new(patched);
        let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let _guard = KeyboardStateGuard::new(initial, |orig| {
                *current.borrow_mut() = *orig;
            });
            panic!("simulated failure mid-chord");
        }));
        assert!(panicked.is_err());
        assert_eq!(
            *current.borrow(),
            initial,
            "RAII guard must restore exact state on panic"
        );
    }

    #[test]
    fn wheel_deltas_match_drive_mode() {
        let ev = [
            PlannedEvent::MouseMove { x: 1.0, y: 2.0 },
            PlannedEvent::Scroll { dx: -1, dy: -2 },
        ];
        // Lines, positive up and left: 2 lines down, 1 line right.
        assert_eq!(
            messages(&ev).unwrap(),
            vec![
                Msg::Wheel {
                    msg: WM_MOUSEWHEEL,
                    x: 1.0,
                    y: 2.0,
                    delta: -80
                },
                Msg::Wheel {
                    msg: WM_MOUSEHWHEEL,
                    x: 1.0,
                    y: 2.0,
                    delta: 40
                },
            ]
        );
        // The same numbers drive mode sends through SendInput.
        let drive = keys::records(&ev, [0, 0, 100, 100]).unwrap();
        assert_eq!(
            drive[1],
            keys::Record::Mouse {
                dx: 0,
                dy: 0,
                data: -80,
                flags: keys::MOUSEEVENTF_WHEEL
            }
        );
        assert_eq!(
            drive[2],
            keys::Record::Mouse {
                dx: 0,
                dy: 0,
                data: 40,
                flags: keys::MOUSEEVENTF_HWHEEL
            }
        );
    }

    #[test]
    fn lparams_pack_like_win32() {
        assert_eq!(checked_point(-32768, 32767), Ok(0x7fff8000));
        assert!(checked_point(32768, 0).is_err());
        assert!(checked_point(0, -32769).is_err());
        assert_eq!(point_lparam(10, 20), 0x0014_000A);
        assert_eq!(point_lparam(-1, 0), 0x0000_FFFF);
        assert_eq!(key_lparam(WM_KEYDOWN, 0x1C, false), 0x001C_0001);
        assert_eq!(key_lparam(WM_KEYUP, 0x1C, false) as u32, 0xC01C_0001);
        assert_eq!(chord_key_lparam(WM_SYSKEYDOWN, 0x21, false, true) as u32, 0x2021_0001);
        assert_eq!(chord_key_lparam(WM_SYSKEYUP, 0x21, false, true) as u32, 0xE021_0001);
    }

    #[test]
    fn unicode_newlines_and_tabs_emit_key_messages() {
        let got = messages(&[PlannedEvent::Unicode {
            text: "a\r\nb\tc".into(),
        }])
        .unwrap();
        let key = |msg, vk| Msg::Key { msg, vk };
        assert_eq!(
            got,
            vec![
                Msg::Char { unit: b'a' as u16 },
                key(WM_KEYDOWN, keys::VK_RETURN),
                key(WM_KEYUP, keys::VK_RETURN),
                Msg::Char { unit: b'b' as u16 },
                key(WM_KEYDOWN, keys::VK_TAB),
                key(WM_KEYUP, keys::VK_TAB),
                Msg::Char { unit: b'c' as u16 },
            ]
        );
    }
}
