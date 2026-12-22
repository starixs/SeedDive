//! Local-only point probe for full-screen Drive. Never enumerate the desktop,
//! fetch a name/value, move to a nearby control, or send an accessibility action.
use std::sync::mpsc::{self, SyncSender};
use std::time::{Duration, Instant};
use windows::Win32::Foundation::POINT;
use windows::Win32::System::Com::{CLSCTX_INPROC_SERVER, CoCreateInstance};
use windows::Win32::UI::Accessibility::{
    CUIAutomation, IUIAutomation, IUIAutomationCacheRequest, TreeScope_Element, UIA_BoundingRectanglePropertyId,
    UIA_ControlTypePropertyId, UIA_CustomControlTypeId, UIA_HasKeyboardFocusPropertyId, UIA_IsEnabledPropertyId,
    UIA_IsPasswordPropertyId, UIA_PaneControlTypeId, UIA_ProcessIdPropertyId, UIA_WindowControlTypeId,
};

#[derive(Clone, Copy, Debug, PartialEq)]
pub(super) enum State {
    Disabled,
    Enabled,
    Focused,
}

struct Query {
    point: POINT,
    pid: u32,
    deadline: Instant,
    reply: SyncSender<Option<State>>,
}

#[derive(Default)]
pub(super) struct Probe(Option<SyncSender<Query>>);

impl Probe {
    // A slow provider cannot hold the input thread. One worker per client,
    // one bounded queue. A late reply cannot be applied to another click.
    pub(super) fn at(&mut self, point: POINT, pid: u32) -> Option<State> {
        if self.0.is_none() {
            let (tx, rx) = mpsc::sync_channel::<Query>(1);
            std::thread::Builder::new()
                .name("point-uia".into())
                .spawn(move || {
                    let Ok(_com) = super::initialize_com() else { return };
                    let Ok((uia, cache)) = open() else { return };
                    for q in rx {
                        if Instant::now() < q.deadline {
                            let _ = q.reply.send(read(&uia, &cache, &q));
                        }
                    }
                })
                .ok()?;
            self.0 = Some(tx);
        }
        let (reply, result) = mpsc::sync_channel(1);
        let wait = Duration::from_millis(90);
        self.0
            .as_ref()?
            .try_send(Query {
                point,
                pid,
                reply,
                deadline: Instant::now() + wait,
            })
            .ok()?;
        result.recv_timeout(wait).ok().flatten()
    }
}

fn open() -> windows::core::Result<(IUIAutomation, IUIAutomationCacheRequest)> {
    // SAFETY: the worker owns an MTA apartment. Only cache non-text properties.
    unsafe {
        let uia: IUIAutomation = CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER)?;
        let cache = uia.CreateCacheRequest()?;
        cache.SetTreeScope(TreeScope_Element)?;
        for property in [
            UIA_ProcessIdPropertyId,
            UIA_ControlTypePropertyId,
            UIA_IsPasswordPropertyId,
            UIA_IsEnabledPropertyId,
            UIA_BoundingRectanglePropertyId,
            UIA_HasKeyboardFocusPropertyId,
        ] {
            cache.AddProperty(property)?;
        }
        Ok((uia, cache))
    }
}

fn read(uia: &IUIAutomation, cache: &IUIAutomationCacheRequest, q: &Query) -> Option<State> {
    // SAFETY: same COM thread, cached properties of only the hit element.
    unsafe {
        let e = uia.ElementFromPointBuildCache(q.point, cache).ok()?;
        let r = e.CachedBoundingRectangle().ok()?;
        if e.CachedProcessId().ok()? as u32 != q.pid
            || e.CachedIsPassword().ok()?.as_bool()
            || !(r.left..r.right).contains(&q.point.x)
            || !(r.top..r.bottom).contains(&q.point.y)
        {
            return None;
        }
        Some(if !e.CachedIsEnabled().ok()?.as_bool() {
            State::Disabled
        } else if [UIA_WindowControlTypeId, UIA_PaneControlTypeId, UIA_CustomControlTypeId]
            .contains(&e.CachedControlType().ok()?)
        {
            // A generic container does not identify an actionable child.
            return None;
        } else if e.CachedHasKeyboardFocus().ok()?.as_bool() {
            State::Focused
        } else {
            State::Enabled
        })
    }
}
