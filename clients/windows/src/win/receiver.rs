//! A single-use, local proof for guarded background arrows. Never select an active-window fallback.
use super::{monitor, probe};
use crate::winlist;
use freefall_client_core::privacy::TargetBinding;
use windows::Win32::System::Com::{CLSCTX_INPROC_SERVER, CoCreateInstance};
use windows::Win32::UI::Accessibility::{
    CUIAutomation, IUIAutomation, IUIAutomationElement, IUIAutomationValuePattern, UIA_ComboBoxControlTypeId,
    UIA_EditControlTypeId, UIA_ValuePatternId,
};
use windows::Win32::UI::Input::KeyboardAndMouse::GetAsyncKeyState;
use windows::Win32::UI::WindowsAndMessaging::{
    GA_ROOT, GUITHREADINFO, GetAncestor, GetGUIThreadInfo, GetWindowThreadProcessId,
};

pub(super) struct Proof {
    target: TargetBinding,
    top: isize,
    focus: isize,
    frame: [f64; 4],
    node: IUIAutomationElement,
    epoch: (u64, u64),
}

impl Proof {
    pub(super) fn read(target: TargetBinding, region: [f64; 4]) -> Option<Self> {
        let epoch = monitor::motion_epoch()?;
        let windows = winlist::paint_order(&probe::windows(), target);
        let [(top, frame)] = windows.as_slice() else {
            return None;
        };
        let [x, y, w, h] = *frame;
        if w <= 0.
            || h <= 0.
            || x >= region[0] + region[2]
            || y >= region[1] + region[3]
            || x + w <= region[0]
            || y + h <= region[1]
        {
            return None;
        }
        let root = probe::hwnd(*top);
        if winlist::is_shell_window(&probe::class_name(root)) {
            return None;
        }
        let (pid, receiver) = probe::owner_of(root);
        if pid != target.pid {
            return None;
        }
        // SAFETY: read-only queries against the bound GUI thread and its focused control.
        unsafe {
            let thread = GetWindowThreadProcessId(probe::hwnd(receiver), None);
            if thread == 0 {
                return None;
            }
            let mut info = GUITHREADINFO {
                cbSize: size_of::<GUITHREADINFO>() as u32,
                ..Default::default()
            };
            GetGUIThreadInfo(thread, &mut info).ok()?;
            let h = info.hwndFocus;
            if h.0.is_null() || info.flags.0 != 0 || probe::pid_of(h) != target.pid || GetAncestor(h, GA_ROOT) != root {
                return None;
            }
            let client: IUIAutomation = CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER).ok()?;
            let host = client.ElementFromHandle(h).ok()?;
            // Browser render HWNDs may contain many distinct edit controls. Require a positive
            // focus identity and ancestry instead of trusting the process or HWND alone.
            let node = if host.CurrentHasKeyboardFocus().ok()?.as_bool() {
                host.clone()
            } else {
                use windows::Win32::UI::Accessibility::{TreeScope_Descendants, UIA_HasKeyboardFocusPropertyId};
                let focused = client
                    .CreatePropertyCondition(UIA_HasKeyboardFocusPropertyId, &true.into())
                    .ok()?;
                host.FindFirst(TreeScope_Descendants, &focused).ok()?
            };
            let walker = client.RawViewWalker().ok()?;
            let mut current = node.clone();
            for _ in 0..32 {
                let kind = current.CurrentControlType().ok()?;
                if current.CurrentProcessId().ok()? as u32 != pid
                    || current.CurrentIsPassword().ok()?.as_bool()
                    || !current.CurrentIsEnabled().ok()?.as_bool()
                    || kind == UIA_EditControlTypeId
                    || kind == UIA_ComboBoxControlTypeId
                    || current
                        .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                        .is_ok_and(|p| !p.CurrentIsReadOnly().is_ok_and(|v| v.as_bool()))
                {
                    return None;
                }
                if client.CompareElements(&current, &host).ok()?.as_bool() {
                    return Some(Self {
                        target,
                        top: *top,
                        focus: h.0 as isize,
                        frame: *frame,
                        node,
                        epoch,
                    });
                }
                current = walker.GetParentElement(&current).ok()?;
            }
        }
        None
    }
    pub(super) fn verify(self, target: TargetBinding) -> Option<isize> {
        if target != self.target {
            return None;
        }
        let now = Self::read(target, self.frame)?;
        if (now.top, now.focus, now.frame, now.epoch) != (self.top, self.focus, self.frame, self.epoch) {
            return None;
        }
        // SAFETY: both objects were acquired in this COM apartment. No focus changes.
        unsafe {
            let client: IUIAutomation = CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER).ok()?;
            if !client.CompareElements(&self.node, &now.node).ok()?.as_bool()
                || [0x10, 0x11, 0x12, 0x5b, 0x5c]
                    .iter()
                    .any(|key| GetAsyncKeyState(*key) < 0)
                || monitor::motion_epoch() != Some(self.epoch)
            {
                return None;
            }
        }
        Some(self.focus)
    }
}
