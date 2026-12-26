//! Global low-level Windows keyboard hook for the customizable continuous-voice toggle shortcut.
//!
//! Default binding is `LeftShift+Z` (matching macOS). Users can customize or clear it in
//! Settings -> Shortcuts (`set_voice_shortcut`), and recording temporarily suspends global
//! interception (`set_voice_shortcut_suspended`) so the newly pressed combo reaches the UI.
//!
//! Why `WH_KEYBOARD_LL` instead of `RegisterHotKey`:
//! - Win32 `RegisterHotKey` cannot distinguish Left Shift from Right Shift, so binding
//!   `LeftShift+Z` would break typing uppercase `Z` with Right Shift.
//! - Checking `VK_LSHIFT` specifically swallows `LeftShift+Z` while passing through
//!   `Right Shift + Z`, `Ctrl + Shift + Z`, `Alt + Shift + Z`, `Win + Shift + Z`, and
//!   all synthesized (`LLKHF_INJECTED`) input untouched.

use std::sync::{
    Mutex, OnceLock,
    mpsc::{self, Sender},
};
use windows::Win32::{
    Foundation::{LPARAM, LRESULT, WPARAM},
    UI::WindowsAndMessaging::{
        CallNextHookEx, DispatchMessageW, GetMessageW, KBDLLHOOKSTRUCT, LLKHF_INJECTED,
        LLKHF_LOWER_IL_INJECTED, MSG, SetWindowsHookExW, TranslateMessage, UnhookWindowsHookEx,
        WH_KEYBOARD_LL, WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP,
    },
};

const VK_BACK: u32 = 0x08;
const VK_TAB: u32 = 0x09;
const VK_RETURN: u32 = 0x0D;
const VK_ESCAPE: u32 = 0x1B;
const VK_SPACE: u32 = 0x20;
const VK_PRIOR: u32 = 0x21;
const VK_NEXT: u32 = 0x22;
const VK_END: u32 = 0x23;
const VK_HOME: u32 = 0x24;
const VK_LEFT: u32 = 0x25;
const VK_UP: u32 = 0x26;
const VK_RIGHT: u32 = 0x27;
const VK_DOWN: u32 = 0x28;
const VK_DELETE: u32 = 0x2E;
const VK_LWIN: u32 = 0x5B;
const VK_RWIN: u32 = 0x5C;
const VK_F1: u32 = 0x70;
const VK_F12: u32 = 0x7B;
const VK_LSHIFT: u32 = 0xA0;
const VK_RSHIFT: u32 = 0xA1;
const VK_LCONTROL: u32 = 0xA2;
const VK_RCONTROL: u32 = 0xA3;
const VK_LMENU: u32 = 0xA4;
const VK_RMENU: u32 = 0xA5;
const VK_OEM_1: u32 = 0xBA; // ;
const VK_OEM_PLUS: u32 = 0xBB; // =
const VK_OEM_COMMA: u32 = 0xBC; // ,
const VK_OEM_MINUS: u32 = 0xBD; // -
const VK_OEM_PERIOD: u32 = 0xBE; // .
const VK_OEM_2: u32 = 0xBF; // /
const VK_OEM_3: u32 = 0xC0; // `
const VK_OEM_4: u32 = 0xDB; // [
const VK_OEM_5: u32 = 0xDC; // \
const VK_OEM_6: u32 = 0xDD; // ]
const VK_OEM_7: u32 = 0xDE; // '

#[link(name = "user32")]
unsafe extern "system" {
    fn GetAsyncKeyState(vkey: i32) -> i16;
}

fn async_key_down(vk: u32) -> bool {
    // SAFETY: GetAsyncKeyState is a read-only Win32 key state query.
    unsafe { GetAsyncKeyState(vk as i32) < 0 }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HookAction {
    PassThrough,
    Swallow,
    TriggerAndSwallow,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ShortcutBinding {
    pub vk: u32,
    pub ctrl: bool,
    pub alt: bool,
    pub win: bool,
    pub shift: bool,
    pub left_shift_only: bool,
}

impl Default for ShortcutBinding {
    fn default() -> Self {
        Self {
            vk: b'Z' as u32,
            ctrl: false,
            alt: false,
            win: false,
            shift: false,
            left_shift_only: true,
        }
    }
}

impl ShortcutBinding {
    /// Parse a canonical shortcut string (e.g. `"LeftShift+Z"`, `"Ctrl+Alt+V"`, `"F8"`).
    /// Returns `Ok(None)` for empty string (disabled), or `Err` for invalid/unsafe specs.
    pub fn parse(spec: &str) -> Result<Option<Self>, String> {
        let trimmed = spec.trim();
        if trimmed.is_empty() {
            return Ok(None);
        }
        let mut ctrl = false;
        let mut alt = false;
        let mut win = false;
        let mut shift = false;
        let mut left_shift = false;
        let mut vk: Option<u32> = None;

        for raw_part in trimmed.split('+') {
            let part = raw_part.trim();
            if part.is_empty() {
                return Err("快捷键格式无效".into());
            }
            match part.to_ascii_lowercase().as_str() {
                "ctrl" | "control" => ctrl = true,
                "alt" | "option" => alt = true,
                "win" | "meta" | "super" => win = true,
                "shift" => shift = true,
                "leftshift" | "lshift" => left_shift = true,
                other => {
                    if vk.is_some() {
                        return Err("快捷键只能包含一个主键".into());
                    }
                    vk = Some(parse_key_vk(other).ok_or_else(|| format!("不支持的按键：{part}"))?);
                }
            }
        }

        let vk = vk.ok_or_else(|| "快捷键缺少主键".to_string())?;
        if vk == VK_ESCAPE {
            return Err("Esc 固定用于急停，不能设为语音快捷键".into());
        }
        let is_function_key = (VK_F1..=VK_F12).contains(&vk);
        // If combined with Ctrl/Alt/Win, LeftShift normalizes to standard Shift.
        let left_shift_only = left_shift && !shift && !ctrl && !alt && !win;
        let effective_shift = (shift || left_shift) && !left_shift_only;

        if !ctrl && !alt && !win && !left_shift_only && !is_function_key {
            return Err("请加上 Ctrl、Alt、Win 或使用左 Shift（也支持 F1–F12）".into());
        }
        if ctrl && effective_shift && !alt && !win && vk == VK_SPACE {
            return Err("与「打开指令框（Ctrl + Shift + Space）」冲突".into());
        }

        Ok(Some(Self {
            vk,
            ctrl,
            alt,
            win,
            shift: effective_shift,
            left_shift_only,
        }))
    }

    pub fn canonical(&self) -> String {
        let mut parts: Vec<&str> = Vec::with_capacity(5);
        if self.ctrl {
            parts.push("Ctrl");
        }
        if self.alt {
            parts.push("Alt");
        }
        if self.win {
            parts.push("Win");
        }
        if self.left_shift_only {
            parts.push("LeftShift");
        } else if self.shift {
            parts.push("Shift");
        }
        parts.push(vk_to_name(self.vk));
        parts.join("+")
    }
}

fn parse_key_vk(lower: &str) -> Option<u32> {
    if lower.len() == 1 {
        let b = lower.as_bytes()[0];
        if b.is_ascii_alphabetic() {
            return Some(b.to_ascii_uppercase() as u32);
        }
        if b.is_ascii_digit() {
            return Some(b as u32);
        }
    }
    match lower {
        "f1" => Some(VK_F1),
        "f2" => Some(VK_F1 + 1),
        "f3" => Some(VK_F1 + 2),
        "f4" => Some(VK_F1 + 3),
        "f5" => Some(VK_F1 + 4),
        "f6" => Some(VK_F1 + 5),
        "f7" => Some(VK_F1 + 6),
        "f8" => Some(VK_F1 + 7),
        "f9" => Some(VK_F1 + 8),
        "f10" => Some(VK_F1 + 9),
        "f11" => Some(VK_F1 + 10),
        "f12" => Some(VK_F12),
        "space" => Some(VK_SPACE),
        "enter" | "return" => Some(VK_RETURN),
        "tab" => Some(VK_TAB),
        "backspace" => Some(VK_BACK),
        "delete" | "del" => Some(VK_DELETE),
        "home" => Some(VK_HOME),
        "end" => Some(VK_END),
        "pageup" => Some(VK_PRIOR),
        "pagedown" => Some(VK_NEXT),
        "up" => Some(VK_UP),
        "down" => Some(VK_DOWN),
        "left" => Some(VK_LEFT),
        "right" => Some(VK_RIGHT),
        "backquote" | "`" => Some(VK_OEM_3),
        "minus" | "-" => Some(VK_OEM_MINUS),
        "equal" | "=" => Some(VK_OEM_PLUS),
        "bracketleft" | "[" => Some(VK_OEM_4),
        "bracketright" | "]" => Some(VK_OEM_6),
        "backslash" | "\\" => Some(VK_OEM_5),
        "semicolon" | ";" => Some(VK_OEM_1),
        "quote" | "'" => Some(VK_OEM_7),
        "comma" | "," => Some(VK_OEM_COMMA),
        "period" | "." => Some(VK_OEM_PERIOD),
        "slash" | "/" => Some(VK_OEM_2),
        "escape" | "esc" => Some(VK_ESCAPE),
        _ => None,
    }
}

fn vk_to_name(vk: u32) -> &'static str {
    match vk {
        0x41 => "A",
        0x42 => "B",
        0x43 => "C",
        0x44 => "D",
        0x45 => "E",
        0x46 => "F",
        0x47 => "G",
        0x48 => "H",
        0x49 => "I",
        0x4A => "J",
        0x4B => "K",
        0x4C => "L",
        0x4D => "M",
        0x4E => "N",
        0x4F => "O",
        0x50 => "P",
        0x51 => "Q",
        0x52 => "R",
        0x53 => "S",
        0x54 => "T",
        0x55 => "U",
        0x56 => "V",
        0x57 => "W",
        0x58 => "X",
        0x59 => "Y",
        0x5A => "Z",
        0x30 => "0",
        0x31 => "1",
        0x32 => "2",
        0x33 => "3",
        0x34 => "4",
        0x35 => "5",
        0x36 => "6",
        0x37 => "7",
        0x38 => "8",
        0x39 => "9",
        VK_F1 => "F1",
        0x71 => "F2",
        0x72 => "F3",
        0x73 => "F4",
        0x74 => "F5",
        0x75 => "F6",
        0x76 => "F7",
        0x77 => "F8",
        0x78 => "F9",
        0x79 => "F10",
        0x7A => "F11",
        VK_F12 => "F12",
        VK_SPACE => "Space",
        VK_RETURN => "Enter",
        VK_TAB => "Tab",
        VK_BACK => "Backspace",
        VK_DELETE => "Delete",
        VK_HOME => "Home",
        VK_END => "End",
        VK_PRIOR => "PageUp",
        VK_NEXT => "PageDown",
        VK_UP => "Up",
        VK_DOWN => "Down",
        VK_LEFT => "Left",
        VK_RIGHT => "Right",
        VK_OEM_3 => "Backquote",
        VK_OEM_MINUS => "Minus",
        VK_OEM_PLUS => "Equal",
        VK_OEM_4 => "BracketLeft",
        VK_OEM_6 => "BracketRight",
        VK_OEM_5 => "Backslash",
        VK_OEM_1 => "Semicolon",
        VK_OEM_7 => "Quote",
        VK_OEM_COMMA => "Comma",
        VK_OEM_PERIOD => "Period",
        VK_OEM_2 => "Slash",
        _ => "Unknown",
    }
}

/// Pure state machine for customizable global shortcut detection (unit-tested without Win32 hooks).
pub struct ShortcutMatcher {
    binding: Option<ShortcutBinding>,
    suspended: bool,
    left_shift: bool,
    right_shift: bool,
    left_ctrl: bool,
    right_ctrl: bool,
    left_alt: bool,
    right_alt: bool,
    left_win: bool,
    right_win: bool,
    swallowed_vk: Option<u32>,
}

impl Default for ShortcutMatcher {
    fn default() -> Self {
        Self::new(Some(ShortcutBinding::default()))
    }
}

impl ShortcutMatcher {
    pub fn new(binding: Option<ShortcutBinding>) -> Self {
        Self {
            binding,
            suspended: false,
            left_shift: false,
            right_shift: false,
            left_ctrl: false,
            right_ctrl: false,
            left_alt: false,
            right_alt: false,
            left_win: false,
            right_win: false,
            swallowed_vk: None,
        }
    }

    pub fn set_binding(&mut self, binding: Option<ShortcutBinding>) {
        self.binding = binding;
        self.swallowed_vk = None;
    }

    pub fn set_suspended(&mut self, suspended: bool) {
        self.suspended = suspended;
        if suspended {
            self.swallowed_vk = None;
        }
    }

    pub fn handle(&mut self, vk: u32, is_down: bool, injected: bool) -> HookAction {
        self.handle_with_async_state(vk, is_down, injected, |_| None)
    }

    /// Reconciles tracked modifier flags against live OS key state when provided so
    /// missed key-ups across Secure Desktop (`Win+L`, UAC) can never leave modifiers stuck.
    pub fn handle_with_async_state<F>(
        &mut self,
        vk: u32,
        is_down: bool,
        injected: bool,
        async_down: F,
    ) -> HookAction
    where
        F: Fn(u32) -> Option<bool>,
    {
        if injected {
            return HookAction::PassThrough;
        }
        match vk {
            VK_LSHIFT => {
                self.left_shift = is_down;
                return HookAction::PassThrough;
            }
            VK_RSHIFT => {
                self.right_shift = is_down;
                return HookAction::PassThrough;
            }
            VK_LCONTROL => {
                self.left_ctrl = is_down;
                return HookAction::PassThrough;
            }
            VK_RCONTROL => {
                self.right_ctrl = is_down;
                return HookAction::PassThrough;
            }
            VK_LMENU => {
                self.left_alt = is_down;
                return HookAction::PassThrough;
            }
            VK_RMENU => {
                self.right_alt = is_down;
                return HookAction::PassThrough;
            }
            VK_LWIN => {
                self.left_win = is_down;
                return HookAction::PassThrough;
            }
            VK_RWIN => {
                self.right_win = is_down;
                return HookAction::PassThrough;
            }
            _ => {}
        }

        if !is_down {
            if self.swallowed_vk == Some(vk) {
                self.swallowed_vk = None;
                return HookAction::Swallow;
            }
            return HookAction::PassThrough;
        }

        if self.suspended {
            return HookAction::PassThrough;
        }

        let Some(binding) = self.binding else {
            return HookAction::PassThrough;
        };
        if vk != binding.vk {
            return HookAction::PassThrough;
        }

        if self.swallowed_vk == Some(vk) {
            // Swallow autorepeats of the already-triggered key even if the modifier was released first.
            return HookAction::Swallow;
        }

        let reconcile_required = |tracked: &mut bool, key: u32| -> bool {
            match async_down(key) {
                Some(live) => {
                    if !live {
                        *tracked = false;
                    }
                    *tracked && live
                }
                None => *tracked,
            }
        };
        let reconcile_any = |tracked: &mut bool, key: u32| -> bool {
            match async_down(key) {
                Some(live) => {
                    if !live {
                        *tracked = false;
                    }
                    live
                }
                None => *tracked,
            }
        };

        let lshift_req = reconcile_required(&mut self.left_shift, VK_LSHIFT);
        let rshift_req = reconcile_required(&mut self.right_shift, VK_RSHIFT);
        let lctrl_req = reconcile_required(&mut self.left_ctrl, VK_LCONTROL);
        let rctrl_req = reconcile_required(&mut self.right_ctrl, VK_RCONTROL);
        let lalt_req = reconcile_required(&mut self.left_alt, VK_LMENU);
        let ralt_req = reconcile_required(&mut self.right_alt, VK_RMENU);
        let lwin_req = reconcile_required(&mut self.left_win, VK_LWIN);
        let rwin_req = reconcile_required(&mut self.right_win, VK_RWIN);

        let lshift_any = reconcile_any(&mut self.left_shift, VK_LSHIFT);
        let rshift_any = reconcile_any(&mut self.right_shift, VK_RSHIFT);
        let ctrl_any = reconcile_any(&mut self.left_ctrl, VK_LCONTROL)
            || reconcile_any(&mut self.right_ctrl, VK_RCONTROL);
        let alt_any = reconcile_any(&mut self.left_alt, VK_LMENU)
            || reconcile_any(&mut self.right_alt, VK_RMENU);
        let win_any = reconcile_any(&mut self.left_win, VK_LWIN)
            || reconcile_any(&mut self.right_win, VK_RWIN);

        let ctrl_ok = if binding.ctrl {
            lctrl_req || rctrl_req
        } else {
            !ctrl_any
        };
        let alt_ok = if binding.alt {
            lalt_req || ralt_req
        } else {
            !alt_any
        };
        let win_ok = if binding.win {
            lwin_req || rwin_req
        } else {
            !win_any
        };
        let shift_ok = if binding.left_shift_only {
            lshift_req && !rshift_any
        } else if binding.shift {
            lshift_req || rshift_req
        } else {
            !lshift_any && !rshift_any
        };

        if ctrl_ok && alt_ok && win_ok && shift_ok {
            self.swallowed_vk = Some(vk);
            return HookAction::TriggerAndSwallow;
        }
        HookAction::PassThrough
    }
}

struct HookState {
    matcher: ShortcutMatcher,
    tx: Sender<()>,
}

static HOOK_STATE: OnceLock<Mutex<HookState>> = OnceLock::new();

unsafe extern "system" fn ll_keyboard_proc(code: i32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    if code >= 0 {
        let msg = wparam.0 as u32;
        let is_down = matches!(msg, WM_KEYDOWN | WM_SYSKEYDOWN);
        let is_up = matches!(msg, WM_KEYUP | WM_SYSKEYUP);
        if is_down || is_up {
            let kb = unsafe { &*(lparam.0 as *const KBDLLHOOKSTRUCT) };
            let injected = (kb.flags.0 & (LLKHF_INJECTED.0 | LLKHF_LOWER_IL_INJECTED.0)) != 0;
            if let Some(lock) = HOOK_STATE.get() {
                if let Ok(mut st) = lock.lock() {
                    match st.matcher.handle_with_async_state(
                        kb.vkCode,
                        is_down,
                        injected,
                        |vk| Some(async_key_down(vk)),
                    ) {
                        HookAction::TriggerAndSwallow => {
                            let _ = st.tx.send(());
                            return LRESULT(1);
                        }
                        HookAction::Swallow => {
                            return LRESULT(1);
                        }
                        HookAction::PassThrough => {}
                    }
                }
            }
        }
    }
    unsafe { CallNextHookEx(None, code, wparam, lparam) }
}

/// Update the active global continuous-voice shortcut binding at runtime.
pub fn set_binding(spec: &str) -> Result<String, String> {
    let parsed = ShortcutBinding::parse(spec)?;
    let normalized = parsed.map(|b| b.canonical()).unwrap_or_default();
    if let Some(lock) = HOOK_STATE.get() {
        if let Ok(mut st) = lock.lock() {
            st.matcher.set_binding(parsed);
        }
    }
    Ok(normalized)
}

/// Pause or resume global interception while Settings is recording a new shortcut.
pub fn set_suspended(suspended: bool) {
    if let Some(lock) = HOOK_STATE.get() {
        if let Ok(mut st) = lock.lock() {
            st.matcher.set_suspended(suspended);
        }
    }
}

/// Start the background `WH_KEYBOARD_LL` listener and dispatch `on_trigger` off-hook.
pub fn start<F>(on_trigger: F)
where
    F: Fn() + Send + 'static,
{
    let (tx, rx) = mpsc::channel::<()>();
    if HOOK_STATE
        .set(Mutex::new(HookState {
            matcher: ShortcutMatcher::default(),
            tx,
        }))
        .is_err()
    {
        return;
    }

    std::thread::Builder::new()
        .name("stardive-voice-shortcut-dispatch".into())
        .spawn(move || {
            while rx.recv().is_ok() {
                on_trigger();
            }
        })
        .expect("spawn stardive-voice-shortcut-dispatch");

    std::thread::Builder::new()
        .name("stardive-voice-shortcut-hook".into())
        .spawn(move || unsafe {
            let Ok(hook) = SetWindowsHookExW(WH_KEYBOARD_LL, Some(ll_keyboard_proc), None, 0) else {
                return;
            };
            let mut msg = MSG::default();
            loop {
                let ret = GetMessageW(&mut msg, None, 0, 0);
                if ret.0 <= 0 {
                    if ret.0 < 0 {
                        crate::log_bridge_error(
                            "voice_shortcut_getmessage",
                            None,
                            std::io::Error::last_os_error().raw_os_error(),
                            None,
                        );
                    }
                    break;
                }
                let _ = TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
            let _ = UnhookWindowsHookEx(hook);
        })
        .expect("spawn stardive-voice-shortcut-hook");
}

#[cfg(test)]
mod tests {
    use super::*;

    const VK_Z: u32 = b'Z' as u32;
    const VK_V: u32 = b'V' as u32;

    #[test]
    fn parse_validates_and_normalizes_bindings() {
        assert_eq!(ShortcutBinding::parse("").unwrap(), None);
        let def = ShortcutBinding::parse("LeftShift+Z").unwrap().unwrap();
        assert_eq!(def, ShortcutBinding::default());
        assert_eq!(def.canonical(), "LeftShift+Z");

        let custom = ShortcutBinding::parse("alt+ctrl+v").unwrap().unwrap();
        assert_eq!(custom.canonical(), "Ctrl+Alt+V");

        // LeftShift combined with Ctrl normalizes to standard Shift.
        let combo = ShortcutBinding::parse("Ctrl+LeftShift+K").unwrap().unwrap();
        assert_eq!(combo.canonical(), "Ctrl+Shift+K");
        assert!(!combo.left_shift_only);
        assert!(combo.shift);

        let fn_key = ShortcutBinding::parse("f8").unwrap().unwrap();
        assert_eq!(fn_key.canonical(), "F8");

        // Unsafe / conflicting bindings must be rejected.
        assert!(ShortcutBinding::parse("Z").is_err());
        assert!(ShortcutBinding::parse("Shift+Z").is_err());
        assert!(ShortcutBinding::parse("Ctrl+Shift+Space").is_err());
        assert!(ShortcutBinding::parse("Ctrl+Esc").is_err());
    }

    #[test]
    fn left_shift_z_triggers_once_and_swallows_repeat_and_keyup() {
        let mut m = ShortcutMatcher::default();
        assert_eq!(m.handle(VK_LSHIFT, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::TriggerAndSwallow);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::Swallow);
        assert_eq!(m.handle(VK_Z, false, false), HookAction::Swallow);
        assert_eq!(m.handle(VK_LSHIFT, false, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, false, false), HookAction::PassThrough);
    }

    #[test]
    fn right_shift_and_ctrl_shift_z_pass_through() {
        let mut m = ShortcutMatcher::default();
        assert_eq!(m.handle(VK_RSHIFT, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, false, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_RSHIFT, false, false), HookAction::PassThrough);

        assert_eq!(m.handle(VK_LCONTROL, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_LSHIFT, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, false, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_LSHIFT, false, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_LCONTROL, false, false), HookAction::PassThrough);
    }

    #[test]
    fn injected_events_never_trigger_or_mutate_state() {
        let mut m = ShortcutMatcher::default();
        assert_eq!(m.handle(VK_LSHIFT, true, true), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, true), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::PassThrough);
    }

    #[test]
    fn left_shift_released_before_z_swallows_autorepeat_and_keyup() {
        let mut m = ShortcutMatcher::default();
        assert_eq!(m.handle(VK_LSHIFT, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::TriggerAndSwallow);
        assert_eq!(m.handle(VK_LSHIFT, false, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::Swallow);
        assert_eq!(m.handle(VK_Z, false, false), HookAction::Swallow);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::PassThrough);
    }

    #[test]
    fn stale_win_modifier_after_secure_desktop_does_not_block_shortcut() {
        let mut m = ShortcutMatcher::default();
        assert_eq!(m.handle(VK_LWIN, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_LSHIFT, true, false), HookAction::PassThrough);
        let action = m.handle_with_async_state(VK_Z, true, false, |vk| Some(vk == VK_LSHIFT));
        assert_eq!(action, HookAction::TriggerAndSwallow);
        assert_eq!(m.handle(VK_Z, false, false), HookAction::Swallow);
        assert_eq!(m.handle(VK_LSHIFT, false, false), HookAction::PassThrough);
    }

    #[test]
    fn custom_binding_function_key_and_clear_work_dynamically() {
        let mut m = ShortcutMatcher::default();
        // Switch to Ctrl+Alt+V
        m.set_binding(ShortcutBinding::parse("Ctrl+Alt+V").unwrap());
        assert_eq!(m.handle(VK_LSHIFT, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_LSHIFT, false, false), HookAction::PassThrough);

        assert_eq!(m.handle(VK_RCONTROL, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_LMENU, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_V, true, false), HookAction::TriggerAndSwallow);
        assert_eq!(m.handle(VK_V, false, false), HookAction::Swallow);
        assert_eq!(m.handle(VK_LMENU, false, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_RCONTROL, false, false), HookAction::PassThrough);

        // Switch to bare F8
        m.set_binding(ShortcutBinding::parse("F8").unwrap());
        assert_eq!(m.handle(VK_F1 + 7, true, false), HookAction::TriggerAndSwallow);
        assert_eq!(m.handle(VK_F1 + 7, false, false), HookAction::Swallow);
        // Ctrl+F8 must not trigger bare F8
        assert_eq!(m.handle(VK_LCONTROL, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_F1 + 7, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_LCONTROL, false, false), HookAction::PassThrough);

        // Clear binding
        m.set_binding(None);
        assert_eq!(m.handle(VK_F1 + 7, true, false), HookAction::PassThrough);
    }

    #[test]
    fn suspended_mode_passes_keys_through_for_shortcut_recording() {
        let mut m = ShortcutMatcher::default();
        m.set_suspended(true);
        assert_eq!(m.handle(VK_LSHIFT, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, false, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_LSHIFT, false, false), HookAction::PassThrough);

        m.set_suspended(false);
        assert_eq!(m.handle(VK_LSHIFT, true, false), HookAction::PassThrough);
        assert_eq!(m.handle(VK_Z, true, false), HookAction::TriggerAndSwallow);
        assert_eq!(m.handle(VK_Z, false, false), HookAction::Swallow);
        assert_eq!(m.handle(VK_LSHIFT, false, false), HookAction::PassThrough);
    }
}
