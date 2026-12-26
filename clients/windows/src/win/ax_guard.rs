//! Gate 4 native Windows 50 ms single-point `IUIAutomation` risk probe.
//!
//! Strictly local-only:
//! - Calls ONLY `ElementFromPointBuildCache` (clicks) or `GetFocusedElementBuildCache`
//!   (Enter/Space/submit keys) with `TreeScope_Element` on a dedicated MTA COM worker.
//! - Walks up at most 6 ancestor hops to inspect an enclosing dialog's title/default button.
//! - NEVER enumerates the desktop tree, NEVER reads password or editable text values,
//!   and NEVER serializes or reports UIA data to any LLM.

use std::sync::mpsc::{self, SyncSender};
use std::time::{Duration, Instant};

use freefall_client_core::ax_guard::{AxReadOutcome, AxTargetSnapshot, QUERY_BUDGET_MS};
use freefall_client_core::privacy::TargetBinding;
use windows::Win32::Foundation::POINT;
use windows::Win32::System::Com::{CLSCTX_INPROC_SERVER, CoCreateInstance};
use windows::Win32::UI::Accessibility::{
    CUIAutomation, IUIAutomation, IUIAutomationCacheRequest, IUIAutomationElement, TreeScope_Element,
    UIA_ButtonControlTypeId, UIA_ComboBoxControlTypeId, UIA_ControlTypePropertyId, UIA_DocumentControlTypeId,
    UIA_EditControlTypeId, UIA_HelpTextPropertyId, UIA_IsDialogPropertyId, UIA_IsPasswordPropertyId,
    UIA_NamePropertyId, UIA_ProcessIdPropertyId, UIA_WindowControlTypeId,
};

enum ProbeReq {
    Point {
        point: POINT,
        target: Option<TargetBinding>,
        deadline: Instant,
        reply: SyncSender<AxReadOutcome>,
    },
    Focused {
        target: Option<TargetBinding>,
        deadline: Instant,
        reply: SyncSender<AxReadOutcome>,
    },
}

#[derive(Default)]
pub struct WinRiskProbe(Option<SyncSender<ProbeReq>>);

impl WinRiskProbe {
    fn ensure_worker(&mut self) -> Option<&SyncSender<ProbeReq>> {
        if self.0.is_none() {
            let (tx, rx) = mpsc::sync_channel::<ProbeReq>(1);
            std::thread::Builder::new()
                .name("risk-guard-uia".into())
                .spawn(move || {
                    let Ok(_com) = super::initialize_com() else { return };
                    let Ok((uia, cache)) = open() else { return };
                    for req in rx {
                        match req {
                            ProbeReq::Point {
                                point,
                                target,
                                deadline,
                                reply,
                            } => {
                                if Instant::now() >= deadline {
                                    let _ = reply.send(AxReadOutcome::TimedOut);
                                    continue;
                                }
                                let _ = reply.send(read_point(&uia, &cache, point, target, deadline));
                            }
                            ProbeReq::Focused {
                                target,
                                deadline,
                                reply,
                            } => {
                                if Instant::now() >= deadline {
                                    let _ = reply.send(AxReadOutcome::TimedOut);
                                    continue;
                                }
                                let _ = reply.send(read_focused(&uia, &cache, target, deadline));
                            }
                        }
                    }
                })
                .ok()?;
            self.0 = Some(tx);
        }
        self.0.as_ref()
    }

    /// 50 ms bounded single-point UIA query under `(x, y)`.
    pub fn review_point(&mut self, x: f64, y: f64, target: Option<TargetBinding>) -> AxReadOutcome {
        let Some(tx) = self.ensure_worker() else {
            return AxReadOutcome::Unavailable(-1);
        };
        let (reply, rx) = mpsc::sync_channel(1);
        let budget = Duration::from_millis(QUERY_BUDGET_MS);
        let req = ProbeReq::Point {
            point: POINT {
                x: x.round() as i32,
                y: y.round() as i32,
            },
            target,
            deadline: Instant::now() + budget,
            reply,
        };
        if tx.try_send(req).is_err() {
            return AxReadOutcome::TimedOut;
        }
        rx.recv_timeout(budget).unwrap_or(AxReadOutcome::TimedOut)
    }

    /// 50 ms bounded single-element UIA query for current keyboard focus.
    pub fn review_focused(&mut self, target: Option<TargetBinding>) -> AxReadOutcome {
        let Some(tx) = self.ensure_worker() else {
            return AxReadOutcome::Unavailable(-1);
        };
        let (reply, rx) = mpsc::sync_channel(1);
        let budget = Duration::from_millis(QUERY_BUDGET_MS);
        let req = ProbeReq::Focused {
            target,
            deadline: Instant::now() + budget,
            reply,
        };
        if tx.try_send(req).is_err() {
            return AxReadOutcome::TimedOut;
        }
        rx.recv_timeout(budget).unwrap_or(AxReadOutcome::TimedOut)
    }
}

fn open() -> windows::core::Result<(IUIAutomation, IUIAutomationCacheRequest)> {
    // SAFETY: worker owns an MTA COM apartment; only caches non-secret metadata properties.
    unsafe {
        let uia: IUIAutomation = CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER)?;
        let cache = uia.CreateCacheRequest()?;
        cache.SetTreeScope(TreeScope_Element)?;
        for prop in [
            UIA_ProcessIdPropertyId,
            UIA_ControlTypePropertyId,
            UIA_IsPasswordPropertyId,
            UIA_NamePropertyId,
            UIA_HelpTextPropertyId,
            UIA_IsDialogPropertyId,
        ] {
            cache.AddProperty(prop)?;
        }
        Ok((uia, cache))
    }
}

fn control_type_role(ct: windows::Win32::UI::Accessibility::UIA_CONTROLTYPE_ID) -> &'static str {
    if ct == UIA_EditControlTypeId {
        "Edit"
    } else if ct == UIA_DocumentControlTypeId {
        "Document"
    } else if ct == UIA_ComboBoxControlTypeId {
        "ComboBox"
    } else if ct == UIA_ButtonControlTypeId {
        "Button"
    } else if ct == UIA_WindowControlTypeId {
        "Window"
    } else {
        "Control"
    }
}

fn read_point(
    uia: &IUIAutomation,
    cache: &IUIAutomationCacheRequest,
    point: POINT,
    target: Option<TargetBinding>,
    deadline: Instant,
) -> AxReadOutcome {
    let elem = match unsafe { uia.ElementFromPointBuildCache(point, cache) } {
        Ok(e) => e,
        Err(_) => {
            return if Instant::now() >= deadline {
                AxReadOutcome::TimedOut
            } else {
                AxReadOutcome::Empty
            };
        }
    };
    extract_snapshot(uia, cache, &elem, target, deadline)
}

fn read_focused(
    uia: &IUIAutomation,
    cache: &IUIAutomationCacheRequest,
    target: Option<TargetBinding>,
    deadline: Instant,
) -> AxReadOutcome {
    let elem = match unsafe { uia.GetFocusedElementBuildCache(cache) } {
        Ok(e) => e,
        Err(_) => {
            return if Instant::now() >= deadline {
                AxReadOutcome::TimedOut
            } else {
                AxReadOutcome::Empty
            };
        }
    };
    extract_snapshot(uia, cache, &elem, target, deadline)
}

fn extract_snapshot(
    uia: &IUIAutomation,
    cache: &IUIAutomationCacheRequest,
    elem: &IUIAutomationElement,
    target: Option<TargetBinding>,
    deadline: Instant,
) -> AxReadOutcome {
    let pid = unsafe { elem.CachedProcessId() }.unwrap_or(0) as u32;
    if pid == 0 {
        return AxReadOutcome::Empty;
    }
    if let Some(bound) = target
        && pid != bound.pid
    {
        return AxReadOutcome::Empty;
    }
    if unsafe { elem.CachedIsPassword() }.is_ok_and(|b| b.as_bool()) {
        return AxReadOutcome::Empty;
    }
    let ct = unsafe { elem.CachedControlType() }.unwrap_or(UIA_ButtonControlTypeId);
    let role = control_type_role(ct).to_string();
    let title = unsafe { elem.CachedName() }
        .ok()
        .map(|s| s.to_string().trim().to_string())
        .unwrap_or_default();
    let label = unsafe { elem.CachedHelpText() }
        .ok()
        .map(|s| s.to_string().trim().to_string())
        .unwrap_or_default();

    if Instant::now() >= deadline && title.is_empty() && label.is_empty() {
        return AxReadOutcome::TimedOut;
    }

    // Walk up at most 6 parents to capture an enclosing dialog title (never scan siblings/children).
    let mut dialog = String::new();
    if Instant::now() < deadline
        && let Ok(walker) = unsafe { uia.ControlViewWalker() }
    {
        let mut cur = elem.clone();
        for _ in 0..6 {
            if Instant::now() >= deadline {
                break;
            }
            let Ok(parent) = (unsafe { walker.GetParentElementBuildCache(&cur, cache) }) else {
                break;
            };
            let p_ct = unsafe { parent.CachedControlType() }.unwrap_or_default();
            let is_dialog = unsafe { parent.GetCachedPropertyValue(UIA_IsDialogPropertyId) }
                .ok()
                .and_then(|v| bool::try_from(&v).ok())
                .unwrap_or(false);
            if is_dialog || p_ct == UIA_WindowControlTypeId {
                let p_name = unsafe { parent.CachedName() }
                    .ok()
                    .map(|s| s.to_string().trim().to_string())
                    .unwrap_or_default();
                if is_dialog && !p_name.is_empty() {
                    dialog = p_name.chars().take(120).collect();
                }
                break;
            }
            cur = parent;
        }
    }

    AxReadOutcome::Resolved(AxTargetSnapshot {
        role,
        title,
        label,
        value: String::new(), // Never read user-entered field values.
        dialog,
        default_button: String::new(),
    })
}
