//! UI Automation on the bound target only: ElementFromHandleBuildCache on each
//! of the target's top-level windows with one cache request (control view,
//! subtree), then `uia::to_ax`. Field values are read afterwards for plain
//! text fields only; a password field, and anything under one, is never read.
//!
//! A Store app is read from its CoreWindow (winlist::owner), never from the
//! frame host that draws every Store app.
//!
//! Acting never touches the pointer: InvokePattern, TogglePattern,
//! SelectionItemPattern, ExpandCollapsePattern, ValuePattern.SetValue and
//! SetFocus on the element the session picked from the table, and as the last
//! press choice LegacyIAccessible DoDefaultAction (classic Win32 controls with
//! none of those patterns). One action is chosen in `uia::plan_act`; never a
//! password field.

use std::time::Instant;

use freefall_client_core::backend::{Accessibility, AxAction, BoundText, Inspection};
use freefall_client_core::plan::Mapping;
use freefall_client_core::privacy::{AxNode, TargetBinding};
use freefall_client_core::protocol::AxElement;
use windows::Win32::System::Com::{CLSCTX_INPROC_SERVER, CoCreateInstance};
use windows::Win32::UI::Accessibility::{
    CUIAutomation, CUIAutomation8, IUIAutomation, IUIAutomation2, IUIAutomationCacheRequest, IUIAutomationElement,
    IUIAutomationExpandCollapsePattern, IUIAutomationInvokePattern, IUIAutomationLegacyIAccessiblePattern,
    IUIAutomationSelectionItemPattern, IUIAutomationTogglePattern, IUIAutomationValuePattern, TreeScope_Subtree,
    UIA_AutomationIdPropertyId, UIA_BoundingRectanglePropertyId, UIA_ClassNamePropertyId, UIA_ControlTypePropertyId,
    UIA_ExpandCollapsePatternId, UIA_HelpTextPropertyId, UIA_InvokePatternId, UIA_IsDialogPropertyId,
    UIA_IsEnabledPropertyId, UIA_IsPasswordPropertyId, UIA_LegacyIAccessiblePatternId, UIA_NamePropertyId,
    UIA_PROPERTY_ID, UIA_ProcessIdPropertyId, UIA_SelectionItemPatternId, UIA_TogglePatternId, UIA_ValuePatternId,
    UIA_WindowIsModalPropertyId,
};
use windows::Win32::UI::WindowsAndMessaging::GetForegroundWindow;
use windows::core::{BSTR, Interface};

use super::{monitor, probe};
use crate::uia::{self, Patterns, UiaAct, UiaElement, property};
use crate::winlist;

// The pure module's ids are the SDK's: checked when this compiles for Windows.
const _: () = {
    assert!(UIA_BoundingRectanglePropertyId.0 == property::BOUNDING_RECTANGLE);
    assert!(UIA_ProcessIdPropertyId.0 == property::PROCESS_ID);
    assert!(UIA_ControlTypePropertyId.0 == property::CONTROL_TYPE);
    assert!(UIA_NamePropertyId.0 == property::NAME);
    assert!(UIA_IsEnabledPropertyId.0 == property::IS_ENABLED);
    assert!(UIA_AutomationIdPropertyId.0 == property::AUTOMATION_ID);
    assert!(UIA_HelpTextPropertyId.0 == property::HELP_TEXT);
    assert!(UIA_IsPasswordPropertyId.0 == property::IS_PASSWORD);
    assert!(UIA_ClassNamePropertyId.0 == property::CLASS_NAME);
    assert!(UIA_WindowIsModalPropertyId.0 == property::WINDOW_IS_MODAL);
    assert!(UIA_IsDialogPropertyId.0 == property::IS_DIALOG);
};

/// Bounds of one read, so a huge app cannot stall the session.
const MAX_NODES: usize = 3000;
const MAX_DEPTH: usize = 40;

fn err(what: &'static str) -> impl Fn(windows::core::Error) -> String {
    move |e| format!("uia: {what}: {e}")
}

/// A cached boolean property; false when it is not cached, not supported or
/// not a boolean.
unsafe fn cached_bool(e: &IUIAutomationElement, id: i32) -> bool {
    // SAFETY: a cached read on an element from this thread's UIA client.
    unsafe { e.GetCachedPropertyValue(UIA_PROPERTY_ID(id)) }
        .ok()
        .and_then(|v| bool::try_from(&v).ok())
        .unwrap_or(false)
}

pub struct WinAx {
    /// Background mode (#747) also refuses explicit focus actions in plan_act.
    background: bool,
    uia: IUIAutomation,
    cache: IUIAutomationCacheRequest,
    /// Live elements of the last read, indexed by `UiaElement::handle`.
    store: Vec<IUIAutomationElement>,
    last: Vec<UiaElement>,
    explorer: bool,
    posted_at: Option<Instant>,
    risk_probe: super::ax_guard::WinRiskProbe,
}

impl WinAx {
    pub fn new(background: bool) -> Result<WinAx, String> {
        // SAFETY: COM is initialized (MTA) by win::init.
        unsafe {
            // UIA normally focuses the element before actions such as SetValue and Invoke.
            // Adapted from @claudeYang-codex in https://github.com/walidboulanouar/freefall/pull/2584.
            let (class, name) = if background {
                (&CUIAutomation8, "CUIAutomation8")
            } else {
                (&CUIAutomation, "CUIAutomation")
            };
            let uia: IUIAutomation = CoCreateInstance(class, None, CLSCTX_INPROC_SERVER).map_err(err(name))?;
            if background {
                let options = uia.cast::<IUIAutomation2>().map_err(err("IUIAutomation2"))?;
                options.SetAutoSetFocus(false).map_err(err("disable UIA auto-focus"))?;
                if options.AutoSetFocus().map_err(err("read UIA auto-focus"))?.as_bool() {
                    return Err("uia: automatic focus is still enabled in background mode".into());
                }
            }
            let cache = uia.CreateCacheRequest().map_err(err("cache request"))?;
            for id in property::CACHED {
                cache.AddProperty(UIA_PROPERTY_ID(id)).map_err(err("cache property"))?;
            }
            for id in property::DIALOG {
                // An older system refuses IsDialog: the others still tell a dialog.
                let _ = cache.AddProperty(UIA_PROPERTY_ID(id));
            }
            cache.SetTreeScope(TreeScope_Subtree).map_err(err("tree scope"))?;
            cache
                .SetTreeFilter(&uia.ControlViewCondition().map_err(err("control view"))?)
                .map_err(err("tree filter"))?;
            Ok(WinAx {
                background,
                uia,
                cache,
                store: Vec::new(),
                last: Vec::new(),
                explorer: false,
                posted_at: None,
                risk_probe: super::ax_guard::WinRiskProbe::default(),
            })
        }
    }

    /// One cached element to the pure struct; its value read only when allowed.
    /// `top_window`: the window whose tree this is.
    fn read(
        &mut self,
        e: &IUIAutomationElement,
        top_window: isize,
        under_password: bool,
        depth: usize,
    ) -> Result<UiaElement, String> {
        // SAFETY: cached reads on an element from this thread's UIA client.
        unsafe {
            let control_type = e.CachedControlType().map(|c| c.0).unwrap_or(0); // unknown: "group", never listed as a control
            let is_password = e.CachedIsPassword().map(|b| b.as_bool()).unwrap_or(true); // unknown: treat as secret
            let r = e.CachedBoundingRectangle().unwrap_or_default();
            let mut out = UiaElement {
                handle: self.store.len(),
                control_type,
                name: e.CachedName().map(|s| s.to_string()).unwrap_or_default(),
                automation_id: e.CachedAutomationId().map(|s| s.to_string()).unwrap_or_default(),
                help_text: e.CachedHelpText().map(|s| s.to_string()).unwrap_or_default(),
                is_enabled: e.CachedIsEnabled().map(|b| b.as_bool()).unwrap_or(false),
                is_password,
                process_id: e.CachedProcessId().unwrap_or(0) as u32,
                top_window,
                class_name: e.CachedClassName().map(|s| s.to_string()).unwrap_or_default(),
                is_dialog: cached_bool(e, property::IS_DIALOG),
                is_modal: cached_bool(e, property::WINDOW_IS_MODAL),
                // Screen rect for now; mapped to frame pixels by `tree`.
                rect: [
                    r.left as i64,
                    r.top as i64,
                    (r.right - r.left) as i64,
                    (r.bottom - r.top) as i64,
                ],
                ..Default::default()
            };
            self.store.push(e.clone());
            if uia::reads_value(control_type, is_password, under_password)
                && let Ok(p) = e.GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                && let Ok(v) = p.CurrentValue()
            {
                out.value = Some(uia::clip_value(&v.to_string()));
            }
            if depth < MAX_DEPTH
                && self.store.len() < MAX_NODES
                && let Ok(children) = e.GetCachedChildren()
            {
                let n = children.Length().unwrap_or(0);
                for i in 0..n {
                    if self.store.len() >= MAX_NODES {
                        break;
                    }
                    if let Ok(c) = children.GetElement(i) {
                        let child = self.read(&c, top_window, under_password || is_password, depth + 1)?;
                        out.children.push(child);
                    }
                }
            }
            Ok(out)
        }
    }

    fn patterns(e: &IUIAutomationElement) -> Patterns {
        // SAFETY: pattern queries on a live element; failures mean "not supported".
        unsafe {
            Patterns {
                invoke: e
                    .GetCurrentPatternAs::<IUIAutomationInvokePattern>(UIA_InvokePatternId)
                    .is_ok(),
                toggle: e
                    .GetCurrentPatternAs::<IUIAutomationTogglePattern>(UIA_TogglePatternId)
                    .is_ok(),
                selection_item: e
                    .GetCurrentPatternAs::<IUIAutomationSelectionItemPattern>(UIA_SelectionItemPatternId)
                    .is_ok(),
                expand_collapse: e
                    .GetCurrentPatternAs::<IUIAutomationExpandCollapsePattern>(UIA_ExpandCollapsePatternId)
                    .is_ok(),
                value: e
                    .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                    .is_ok(),
                default_action: e
                    .GetCurrentPatternAs::<IUIAutomationLegacyIAccessiblePattern>(UIA_LegacyIAccessiblePatternId)
                    .and_then(|p| p.CurrentDefaultAction())
                    .is_ok_and(|a| !a.is_empty()),
            }
        }
    }
}

fn map_rects(e: &mut UiaElement, region: [f64; 4], frame: [u32; 2]) {
    let r = e.rect;
    e.rect = uia::frame_rect([r[0] as f64, r[1] as f64, r[2] as f64, r[3] as f64], region, frame);
    for c in &mut e.children {
        map_rects(c, region, frame);
    }
}

impl WinAx {
    fn read_windows(
        &mut self,
        target: TargetBinding,
        region: [f64; 4],
        frame: [u32; 2],
        only: Option<isize>,
        folder_evidence: bool,
    ) -> Result<Vec<AxNode>, String> {
        self.store.clear();
        self.last.clear();
        self.explorer = false;
        if probe::start_time(target.pid) != Some(target.start_time) {
            return Err("uia: the target app exited".into());
        }
        // Only the target's own top-level business roots: no other process is
        // read, provable IME tool overlays are skipped, and File Explorer's
        // desktop and taskbars are left out (winlist::ax_windows).
        let raws = probe::raw_windows();
        let start = probe::memo_start_time();
        let classes: Vec<(isize, &str)> = winlist::uia_candidate_windows(&raws, target, &start)
            .into_iter()
            .rev()
            .filter(|w| only.is_none_or(|h| h == w.hwnd))
            .map(|w| (w.hwnd, w.class.as_str()))
            .collect();
        for hwnd in winlist::ax_windows(&classes) {
            // A Store app is read from its CoreWindow: the frame around it
            // belongs to the frame host, and to_ax drops other processes' nodes.
            let (pid, root) = probe::owner_of(probe::hwnd(hwnd));
            if pid != target.pid {
                continue; // changed owner between the list and the read
            }
            // SAFETY: a window of the target, checked just above.
            let root = match unsafe { self.uia.ElementFromHandleBuildCache(probe::hwnd(root), &self.cache) } {
                Ok(r) => r,
                Err(_) => continue, // closed between the list and the read
            };
            let mut e = self.read(&root, hwnd, false, 0)?;
            map_rects(&mut e, region, frame);
            self.last.push(e);
        }
        if folder_evidence && let [root] = self.last.as_mut_slice() {
            self.explorer = super::explorer::annotate(root, target.pid);
        }
        let start = probe::memo_start_time();
        Ok(self.last.iter().map(|e| uia::to_ax(e, &start)).collect())
    }
}
impl Accessibility for WinAx {
    fn supports_bound_type(&self) -> bool {
        self.background
    }

    fn bind_text(
        &mut self,
        target: TargetBinding,
        mapping: Mapping,
        point: [f64; 2],
    ) -> Result<Option<Box<dyn BoundText>>, String> {
        if !self.background {
            return Err("stale_target".into());
        }
        super::bound_text::bind(&self.uia, target, mapping, point)
    }

    fn inspect(
        &mut self,
        binding: Option<TargetBinding>,
        region: [f64; 4],
        frame: [u32; 2],
    ) -> Result<Inspection, String> {
        let front = || unsafe { GetForegroundWindow() }.0 as isize;
        let only = binding.is_none().then(front);
        let candidates = probe::raw_windows();
        let Some(target) = binding.or_else(|| {
            let start = probe::memo_start_time();
            winlist::inspect_foreground_target(&candidates, only?, &start)
        }) else {
            return Ok(Inspection::default());
        };
        if target.pid == std::process::id() {
            return Ok(Inspection::default());
        }
        let rects = |raws: &[winlist::RawWindow]| {
            let start = probe::memo_start_time();
            winlist::uia_candidate_windows(raws, target, &start)
                .into_iter()
                .filter(|w| only.is_none_or(|id| id == w.hwnd) && !winlist::is_shell_window(&w.class))
                .filter_map(|w| {
                    let [x, y, wgt, hgt] = uia::frame_rect(w.rect(), region, frame);
                    let (l, t) = (x.max(0), y.max(0));
                    let width = (x + wgt).min(i64::from(frame[0])) - l;
                    let height = (y + hgt).min(i64::from(frame[1])) - t;
                    (width > 0 && height > 0).then_some((w.hwnd, [l, t, width, height]))
                })
                .collect::<Vec<_>>()
        };
        let before = rects(&candidates);
        if before.is_empty() {
            return Ok(Inspection::default());
        }
        let nodes = self.read_windows(target, region, frame, only, false)?;
        if only.is_some_and(|id| front() != id) || before != rects(&probe::raw_windows()) {
            return Ok(Inspection::default());
        }
        let mut elements = freefall_client_core::privacy::element_table(&nodes, target, frame).0;
        elements.retain_mut(|e| {
            if only.is_some() {
                e.n = None;
                e.value = None;
                e.dialog = None;
                e.id = None;
                e.label = None;
                // Full-screen hints are read-only. Omit obscured controls and edit contents.
                if matches!(e.role.as_str(), "field" | "combobox") {
                    e.title = None;
                }
                let point = windows::Win32::Foundation::POINT {
                    x: (region[0] + (e.x as f64 + e.w as f64 / 2.) * region[2] / frame[0] as f64).floor() as i32,
                    y: (region[1] + (e.y as f64 + e.h as f64 / 2.) * region[3] / frame[1] as f64).floor() as i32,
                };
                // SAFETY: read-only hit test in physical desktop coordinates.
                let root = unsafe {
                    use windows::Win32::UI::WindowsAndMessaging::{GA_ROOT, GetAncestor, WindowFromPhysicalPoint};
                    GetAncestor(WindowFromPhysicalPoint(point), GA_ROOT)
                };
                if Some(root.0 as isize) != only {
                    return false;
                }
                if !matches!(
                    e.role.as_str(),
                    "button"
                        | "link"
                        | "tab"
                        | "menuitem"
                        | "checkbox"
                        | "radio"
                        | "row"
                        | "cell"
                        | "field"
                        | "combobox"
                ) {
                    return false;
                }
            }
            before
                .iter()
                .any(|(_, [x, y, w, h])| e.x >= *x && e.y >= *y && e.x + e.w <= x + w && e.y + e.h <= y + h)
        });
        Ok(Inspection {
            elements,
            windows: before.into_iter().map(|(_, r)| r).collect(),
        })
    }

    fn tree(&mut self, target: TargetBinding, region: [f64; 4], frame: [u32; 2]) -> Result<Vec<AxNode>, String> {
        self.read_windows(target, region, frame, None, true)
    }

    fn open_folder(&mut self, target: TargetBinding, element: &AxElement) -> Result<&'static str, String> {
        self.posted_at = None;
        let start = probe::memo_start_time();
        let found = uia::locate(&self.last, element, &start, target).ok_or("stale_target")?;
        if !self.explorer
            || found.class_name != "UIItem"
            || !found.is_enabled
            || !found.automation_id.starts_with("explorer-child-")
        {
            return Err("stale_target".into());
        }
        let live = self.store.get(found.handle).ok_or("stale_target")?;
        let epoch = monitor::motion_epoch().ok_or("input: stopped")?;
        // SAFETY: the re-read row belongs to this bound Explorer instance.
        unsafe {
            let invoke = live
                .GetCurrentPatternAs::<IUIAutomationInvokePattern>(UIA_InvokePatternId)
                .map_err(|_| "folder_unsupported")?;
            if live.CurrentName().map_err(|_| "stale_target")? != found.name
                || live.CurrentProcessId().map_err(|_| "stale_target")? as u32 != target.pid
                || monitor::motion_epoch() != Some(epoch)
            {
                return Err("stale_target".into());
            }
            super::interrupt::check()?;
            let posted_at = Instant::now();
            invoke.Invoke().map_err(|_| "folder_unverified")?;
            super::interrupt::check()?;
            self.posted_at = Some(posted_at);
        }
        Ok("ax-press")
    }

    fn act(&mut self, target: TargetBinding, element: &AxElement, action: &AxAction) -> Result<&'static str, String> {
        self.posted_at = None;
        let start = probe::memo_start_time();
        let found = uia::locate_in_window(&self.last, element, &start, target)
            .ok_or("stale_target")?
            .clone();
        let live = self.store.get(found.handle).ok_or("stale_target")?.clone();
        let mut e = found;
        e.patterns = Self::patterns(&live);
        // The current text, to append to (never read for a password field:
        // plan_act refuses those before anything is read or written).
        let current = if matches!(action, AxAction::Insert(_)) && !e.is_password {
            // SAFETY: ValuePattern on a live, non-password element of the target.
            unsafe {
                let p = live
                    .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                    .ok();
                if let Some(p) = &p
                    && p.CurrentIsReadOnly().map(|b| b.as_bool()).unwrap_or(true)
                {
                    return Err("bad_command: the field is read-only".into());
                }
                p.and_then(|p| p.CurrentValue().ok()).map(|v| v.to_string())
            }
        } else {
            None
        };
        let act = uia::plan_act(&e, action, current.as_deref(), self.background)?;
        let epoch = monitor::motion_epoch().ok_or("input: stopped")?;
        // SAFETY: pattern calls on a live element of the bound target.
        let posted_at = unsafe {
            match &act {
                UiaAct::Invoke => {
                    let p = live
                        .GetCurrentPatternAs::<IUIAutomationInvokePattern>(UIA_InvokePatternId)
                        .map_err(err("act"))?;
                    super::interrupt::check()?;
                    let at = Instant::now();
                    p.Invoke().map_err(err("act"))?;
                    at
                }
                UiaAct::Toggle => {
                    let p = live
                        .GetCurrentPatternAs::<IUIAutomationTogglePattern>(UIA_TogglePatternId)
                        .map_err(err("act"))?;
                    super::interrupt::check()?;
                    let at = Instant::now();
                    p.Toggle().map_err(err("act"))?;
                    at
                }
                UiaAct::Select => {
                    let p = live
                        .GetCurrentPatternAs::<IUIAutomationSelectionItemPattern>(UIA_SelectionItemPatternId)
                        .map_err(err("act"))?;
                    super::interrupt::check()?;
                    let at = Instant::now();
                    p.Select().map_err(err("act"))?;
                    at
                }
                UiaAct::Expand => {
                    let p = live
                        .GetCurrentPatternAs::<IUIAutomationExpandCollapsePattern>(UIA_ExpandCollapsePatternId)
                        .map_err(err("act"))?;
                    super::interrupt::check()?;
                    let at = Instant::now();
                    p.Expand().map_err(err("act"))?;
                    at
                }
                UiaAct::DefaultAction => {
                    let p = live
                        .GetCurrentPatternAs::<IUIAutomationLegacyIAccessiblePattern>(UIA_LegacyIAccessiblePatternId)
                        .map_err(err("act"))?;
                    super::interrupt::check()?;
                    let at = Instant::now();
                    p.DoDefaultAction().map_err(err("act"))?;
                    at
                }
                UiaAct::Focus => {
                    super::interrupt::check()?;
                    let at = Instant::now();
                    live.SetFocus().map_err(err("act"))?;
                    at
                }
                UiaAct::SetValue(v) => {
                    let p = live
                        .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                        .map_err(err("act"))?;
                    let value = BSTR::from(v.as_str());
                    super::interrupt::check()?;
                    let at = Instant::now();
                    p.SetValue(&value).map_err(err("act"))?;
                    at
                }
            }
        };
        super::interrupt::check()?;
        // A posted UIA call is not proof of focus or a completed edit. Re-read
        // this element only, never the desktop, and never post a second time.
        if matches!(act, UiaAct::Focus | UiaAct::SetValue(_)) {
            wait_for_field(|| {
                if monitor::motion_epoch() != Some(epoch) {
                    return Err("input: stopped");
                }
                // SAFETY: read only the bound process's existing UIA element.
                unsafe {
                    if live.CurrentProcessId().ok().map(|p| p as u32) != Some(target.pid)
                        || probe::start_time(target.pid) != Some(target.start_time)
                    {
                        return Err("focus_unverified");
                    }
                    match &act {
                        UiaAct::Focus => Ok(live.CurrentHasKeyboardFocus().is_ok_and(|v| v.as_bool())),
                        UiaAct::SetValue(expected) => {
                            if e.is_password || !live.CurrentIsPassword().is_ok_and(|v| !v.as_bool()) {
                                return Err("focus_unverified");
                            }
                            let value = live
                                .GetCurrentPatternAs::<IUIAutomationValuePattern>(UIA_ValuePatternId)
                                .and_then(|p| p.CurrentValue())
                                .map_err(|_| "focus_unverified")?;
                            Ok(value.to_string().replace("\r\n", "\n") == expected.replace("\r\n", "\n"))
                        }
                        _ => unreachable!(),
                    }
                }
            })?;
        }
        self.posted_at = Some(posted_at);
        Ok(act.via())
    }

    fn take_posted_at(&mut self) -> Option<Instant> {
        self.posted_at.take()
    }

    fn review_point(
        &mut self,
        x: f64,
        y: f64,
        target: Option<TargetBinding>,
    ) -> freefall_client_core::ax_guard::AxReadOutcome {
        self.risk_probe.review_point(x, y, target)
    }

    fn review_focused(&mut self, target: Option<TargetBinding>) -> freefall_client_core::ax_guard::AxReadOutcome {
        self.risk_probe.review_focused(target)
    }
}

/// Only an unmodified left click may use this fast path. No second dispatch after a pattern call.
pub(super) fn background_press(
    point: windows::Win32::Foundation::POINT,
    target: TargetBinding,
    still_hit: impl Fn() -> bool,
) -> Result<Option<(&'static str, Instant)>, String> {
    let epoch = monitor::motion_epoch().ok_or("input: stopped")?;
    // SAFETY: initialized on the input thread. The element and walker never leave this apartment.
    unsafe {
        let Ok(client): Result<IUIAutomation, _> = CoCreateInstance(&CUIAutomation8, None, CLSCTX_INPROC_SERVER) else {
            return Ok(None);
        };
        if let Ok(options) = client.cast::<IUIAutomation2>() {
            let _ = options.SetAutoSetFocus(false);
        }
        let Ok(mut el) = client.ElementFromPoint(point) else {
            return Ok(None);
        };
        let leaf = el.clone();
        for depth in 0..3 {
            if el.CurrentProcessId().ok().map(|x| x as u32) != Some(target.pid) {
                return Err("off_target_window".into());
            }
            if !el.CurrentIsPassword().is_ok_and(|b| !b.as_bool()) {
                return Err("secure_target".into());
            }
            let Ok(kind) = el.CurrentControlType() else {
                return Ok(None);
            };
            let role = uia::role(kind.0);
            if matches!(role, "text" | "image") && depth < 2 {
                let Ok(parent) = client.ControlViewWalker().and_then(|w| w.GetParentElement(&el)) else {
                    return Ok(None);
                };
                el = parent;
                continue;
            }
            if !matches!(role, "button" | "checkbox" | "radio" | "link" | "tab") {
                return Ok(None);
            }
            if !el.CurrentIsEnabled().is_ok_and(|b| b.as_bool()) {
                return Err("element_disabled".into());
            }
            let verify = || -> Result<(), String> {
                let r = el.CurrentBoundingRectangle().map_err(|_| "stale_target")?;
                if monitor::motion_epoch() != Some(epoch)
                    || !still_hit()
                    || !(r.left..r.right).contains(&point.x)
                    || !(r.top..r.bottom).contains(&point.y)
                    || !client
                        .ElementFromPoint(point)
                        .and_then(|now| client.CompareElements(&leaf, &now))
                        .is_ok_and(|v| v.as_bool())
                {
                    return Err("stale_target".into());
                }
                Ok(())
            };
            let (posted_at, call) = match role {
                "checkbox" => {
                    let Ok(p) = el.GetCurrentPatternAs::<IUIAutomationTogglePattern>(UIA_TogglePatternId) else {
                        return Ok(None);
                    };
                    verify()?;
                    super::interrupt::check()?;
                    let at = Instant::now();
                    (at, p.Toggle())
                }
                "radio" | "tab" => {
                    let Ok(p) = el.GetCurrentPatternAs::<IUIAutomationSelectionItemPattern>(UIA_SelectionItemPatternId)
                    else {
                        return Ok(None);
                    };
                    verify()?;
                    super::interrupt::check()?;
                    let at = Instant::now();
                    (at, p.Select())
                }
                _ => {
                    let Ok(p) = el.GetCurrentPatternAs::<IUIAutomationInvokePattern>(UIA_InvokePatternId) else {
                        return Ok(None);
                    };
                    verify()?;
                    super::interrupt::check()?;
                    let at = Instant::now();
                    (at, p.Invoke())
                }
            };
            super::interrupt::check()?;
            return call
                .map(|_| Some(("ax-press", posted_at)))
                .map_err(|_| "press_unverified".into());
        }
    }
    Ok(None)
}

fn wait_for_field(mut read: impl FnMut() -> Result<bool, &'static str>) -> Result<(), String> {
    let deadline = std::time::Instant::now() + std::time::Duration::from_millis(300);
    loop {
        super::interrupt::check()?;
        let ready = read()?;
        super::interrupt::check()?;
        if ready {
            return Ok(());
        }
        if std::time::Instant::now() >= deadline {
            return Err("focus_unverified".into());
        }
        super::interrupt::pause(std::time::Duration::from_millis(10));
    }
}

#[cfg(test)]
mod tests {
    use super::{Accessibility, IUIAutomation2, Interface, WinAx, wait_for_field};

    #[test]
    fn stop_during_uia_read_prevents_another_call() {
        let input = crate::win::interrupt::InputRun::default();
        let worker = input.clone();
        let (entered, wait) = std::sync::mpsc::channel();
        let (resume, blocked) = std::sync::mpsc::channel();
        let join = std::thread::spawn(move || {
            worker.scoped(|| {
                let mut calls = 0;
                let result = wait_for_field(|| {
                    calls += 1;
                    entered.send(()).unwrap();
                    blocked.recv_timeout(std::time::Duration::from_secs(5)).unwrap();
                    Ok(true) // even a late success cannot authorize a follow-up
                });
                assert!(result.is_err());
                assert_eq!(calls, 1);
                assert!(crate::win::interrupt::check().is_err());
            })
        });
        wait.recv_timeout(std::time::Duration::from_secs(5)).unwrap();
        let now = std::time::Instant::now();
        input.token.stop();
        assert!(input.token.stopped());
        let fence = now.elapsed();
        resume.send(()).unwrap();
        join.join().unwrap();
        eprintln!("mock UIA fence={fence:?} return={:?}", now.elapsed());
    }

    #[test]
    fn read_until_ready_without_reposting() {
        let mut reads = 0;
        wait_for_field(|| {
            reads += 1;
            Ok(reads >= 2)
        })
        .unwrap();
        assert_eq!(reads, 2);
        assert_eq!(wait_for_field(|| Err("stopped")).unwrap_err(), "stopped");
        assert_eq!(wait_for_field(|| Ok(false)).unwrap_err(), "focus_unverified");
    }

    #[test]
    fn background_disables_automatic_focus_before_pattern_actions() {
        let _apartment = crate::win::initialize_com().unwrap();
        let ax = WinAx::new(true).unwrap();
        assert!(ax.supports_bound_type());
        let client = ax.uia.cast::<IUIAutomation2>().unwrap();
        // SAFETY: the COM apartment outlives both interfaces. No elements are queried.
        let automatic = unsafe { client.AutoSetFocus() }.unwrap();
        assert!(!automatic.as_bool());

        let mut drive = WinAx::new(false).unwrap();
        assert!(!drive.supports_bound_type());
        assert_eq!(
            drive
                .bind_text(
                    freefall_client_core::privacy::TargetBinding { pid: 1, start_time: 1 },
                    freefall_client_core::plan::Mapping {
                        region: [0.0, 0.0, 100.0, 100.0],
                        frame: [100, 100],
                    },
                    [10.0, 10.0],
                )
                .err()
                .as_deref(),
            Some("stale_target")
        );
    }
}

#[cfg(test)]
#[test]
#[ignore = "opens dedicated empty directories in Windows Explorer"]
fn explorer_transition() {
    use std::{thread::sleep, time::Duration};
    let _com = super::init().unwrap();
    let mut ax = WinAx::new(false).unwrap();
    let unique = format!("StarDiveValidation{}", std::process::id());
    let dir = std::env::temp_dir().join(&unique);
    std::fs::create_dir(&dir).unwrap();
    std::fs::create_dir(dir.join("ProofFolder")).unwrap();
    std::process::Command::new("explorer.exe")
        .arg(&dir)
        .spawn()
        .unwrap()
        .wait()
        .unwrap();
    let find = || {
        probe::windows().into_iter().find(|(h, w)| {
            w.on_screen && probe::class_name(probe::hwnd(*h)) == "CabinetWClass" && probe::title(*h).contains(&unique)
        })
    };
    let (h, w) = (0..50)
        .find_map(|_| {
            sleep(Duration::from_millis(100));
            find()
        })
        .unwrap();
    sleep(Duration::from_millis(1100));
    ax.read_windows(w.owner, [0., 0., 3000., 2000.], [3000, 2000], Some(h), true)
        .unwrap();
    let elements = |ax: &WinAx| {
        let nodes = vec![uia::to_ax(&ax.last[0], &probe::memo_start_time())];
        freefall_client_core::privacy::element_table(&nodes, w.owner, [3000, 2000]).0
    };
    let before = elements(&ax);
    assert!(ax.explorer);
    let child = before
        .iter()
        .find(|e| e.title.as_deref() == Some("ProofFolder") && e.role == "row")
        .unwrap();
    let key = child.id.as_ref().unwrap().strip_prefix("explorer-child-").unwrap();
    let header = format!("explorer-dir-{key}");
    assert_eq!(ax.open_folder(w.owner, child).unwrap(), "ax-press");
    for _ in 0..25 {
        sleep(Duration::from_millis(120));
        ax.read_windows(w.owner, [0., 0., 3000., 2000.], [3000, 2000], Some(h), true)
            .unwrap();
        if elements(&ax)
            .iter()
            .any(|e| e.id.as_ref() == Some(&header) && e.title.as_deref() == Some("ProofFolder"))
        {
            assert!(ax.open_folder(w.owner, child).is_err());
            println!("new directory identity confirmed, original row no longer actionable");
            // SAFETY: close only the newly created, verified Explorer fixture.
            if probe::title(h).contains("ProofFolder") {
                unsafe {
                    windows::Win32::UI::WindowsAndMessaging::PostMessageW(
                        Some(probe::hwnd(h)),
                        windows::Win32::UI::WindowsAndMessaging::WM_CLOSE,
                        Default::default(),
                        Default::default(),
                    )
                    .unwrap();
                }
            }
            sleep(Duration::from_millis(300));
            std::fs::remove_dir(dir.join("ProofFolder")).unwrap();
            std::fs::remove_dir(dir).unwrap();
            return;
        }
    }
    panic!("no fresh directory proof");
}
