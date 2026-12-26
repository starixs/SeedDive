//! Local confirmation evidence and secure-field geometry. No name, text or value patterns.
use super::probe;
use crate::draw::RectF;
use std::sync::{OnceLock, mpsc};
use std::time::{Duration, Instant};
use windows::Win32::{
    Foundation::{POINT, RECT},
    System::{
        Com::{CLSCTX_INPROC_SERVER, CoCreateInstance},
        Ole::{SafeArrayDestroy, SafeArrayGetElement, SafeArrayGetLBound, SafeArrayGetUBound},
        Variant::VARIANT,
    },
    UI::{
        Accessibility::{CUIAutomation, IUIAutomation, TreeScope_Subtree, UIA_IsPasswordPropertyId},
        WindowsAndMessaging::{
            GUITHREADINFO, GetForegroundWindow, GetGUIThreadInfo, GetWindowRect, GetWindowThreadProcessId,
            WindowFromPoint,
        },
    },
};

type Job = Box<dyn FnOnce(&IUIAutomation) + Send>;
fn worker(slot: &OnceLock<mpsc::SyncSender<Job>>) -> &mpsc::SyncSender<Job> {
    slot.get_or_init(|| {
        let (tx, rx) = mpsc::sync_channel::<Job>(1);
        std::thread::spawn(move || {
            let Ok(_com) = super::initialize_com() else { return };
            // SAFETY: this MTA owns the client and all returned elements.
            let Ok(uia) = (unsafe { CoCreateInstance::<_, IUIAutomation>(&CUIAutomation, None, CLSCTX_INPROC_SERVER) })
            else {
                return;
            };
            for job in rx {
                job(&uia)
            }
        });
        tx
    })
}
fn query<T: Send + 'static>(ms: u64, f: impl FnOnce(&IUIAutomation) -> Option<T> + Send + 'static) -> Option<T> {
    // A hung provider must neither block the input loop indefinitely nor create unbounded workers.
    static WORKER: OnceLock<mpsc::SyncSender<Job>> = OnceLock::new();
    let worker = worker(&WORKER);
    let (tx, rx) = mpsc::sync_channel(1);
    let budget = Duration::from_millis(ms);
    let start = Instant::now();
    worker
        .try_send(Box::new(move |uia| {
            if start.elapsed() < budget {
                let _ = tx.send(f(uia));
            }
        }))
        .ok()?;
    rx.recv_timeout(budget).ok()?
}

pub(super) fn focus(point: Option<(i32, i32)>) -> Option<(Vec<u8>, (i32, i32))> {
    // SAFETY: read-only queries, with owned runtime ID array released on every outcome.
    query(150, move |uia| unsafe {
        let front = GetForegroundWindow();
        let pid = probe::pid_of(front);
        let thread = GetWindowThreadProcessId(front, None);
        let mut info = GUITHREADINFO {
            cbSize: size_of::<GUITHREADINFO>() as u32,
            ..Default::default()
        };
        GetGUIThreadInfo(thread, &mut info).ok()?;
        if front.is_invalid() || info.hwndFocus.is_invalid() || info.hwndActive != front {
            return None;
        }
        let mut rect = RECT::default();
        GetWindowRect(front, &mut rect).ok()?;
        let el = uia.GetFocusedElement().ok()?;
        let r = el.CurrentBoundingRectangle().ok()?;
        let middle = |a: i32, b: i32| ((i64::from(a) + i64::from(b)) / 2) as i32;
        let xy = point.unwrap_or((middle(r.left, r.right), middle(r.top, r.bottom)));
        let hit = WindowFromPoint(POINT { x: xy.0, y: xy.1 });
        if hit.is_invalid() {
            return None;
        }
        let mut stamp = Vec::new();
        for n in [
            front.0 as usize,
            info.hwndFocus.0 as usize,
            hit.0 as usize,
            pid as usize,
            probe::pid_of(hit) as usize,
        ] {
            stamp.extend(n.to_le_bytes());
        }
        stamp.extend(probe::start_time(pid)?.to_le_bytes());
        for n in [
            rect.left,
            rect.top,
            rect.right,
            rect.bottom,
            r.left,
            r.top,
            r.right,
            r.bottom,
        ] {
            stamp.extend(n.to_le_bytes());
        }
        let hit_element = point
            .map(|_| uia.ElementFromPoint(POINT { x: xy.0, y: xy.1 }))
            .transpose()
            .ok()?;
        for element in std::iter::once(el).chain(hit_element) {
            let ids = element.GetRuntimeId().ok()?;
            if ids.is_null() {
                return None;
            }
            let valid = (|| {
                let lo = SafeArrayGetLBound(ids, 1).ok()?;
                let hi = SafeArrayGetUBound(ids, 1).ok()?;
                if !(0..128).contains(&hi.checked_sub(lo)?) {
                    return None;
                }
                stamp.extend((hi - lo + 1).to_le_bytes());
                for i in lo..=hi {
                    let mut id = 0i32;
                    SafeArrayGetElement(ids, &i, (&raw mut id).cast()).ok()?;
                    stamp.extend(id.to_le_bytes());
                }
                Some(())
            })();
            let _ = SafeArrayDestroy(ids);
            valid?;
        }
        (GetForegroundWindow() == front).then_some((stamp, xy))
    })
}

fn rect([x, y, right, bottom]: [i32; 4]) -> RectF {
    RectF::new(x as f32, y as f32, right as f32 - x as f32, bottom as f32 - y as f32)
}

pub(super) fn safe_area(area: RectF) -> bool {
    // SAFETY: inspect only the password flag and physical rectangle of matching controls.
    query(2000, move |uia| {
        secure_fields(uia, &[area]).map(|fields| !fields.iter().any(|r| r.intersects(area)))
    }) == Some(true)
}

fn secure_fields(uia: &IUIAutomation, areas: &[RectF]) -> Option<Vec<RectF>> {
    let mut result = Vec::new();
    // SAFETY: all elements stay on the owning COM worker. Only bounds leave this function.
    unsafe {
        let condition = uia
            .CreatePropertyCondition(UIA_IsPasswordPropertyId, &VARIANT::from(true))
            .ok()?;
        let windows = probe::raw_windows();
        if windows.is_empty() {
            return None;
        }
        for w in windows {
            if !w.visible || w.cloaked || w.iconic || !areas.iter().any(|a| rect(w.bounds).intersects(*a)) {
                continue;
            }
            if w.tool && w.pid == std::process::id() {
                continue;
            }
            let root = uia.ElementFromHandle(probe::hwnd(w.hwnd)).ok()?;
            let fields = root.FindAll(TreeScope_Subtree, &condition).ok()?;
            for i in 0..fields.Length().ok()? {
                let r = fields.GetElement(i).ok()?.CurrentBoundingRectangle().ok()?;
                result.push(rect([r.left, r.top, r.right, r.bottom]));
            }
        }
        Some(result)
    }
}

// Keep watching previously accepted annotations when the user changes windows.
// Never wait for UIA on the GPU thread or queue work behind the focus probe.
type FieldScan = (Instant, u64, mpsc::Receiver<Option<Vec<RectF>>>);

#[derive(Default)]
pub(super) struct SecureWatch {
    next: Option<Instant>,
    flight: Option<FieldScan>,
}
impl SecureWatch {
    pub fn refresh(&mut self, board: &mut crate::draw::DrawBoard) -> bool {
        static WATCH: OnceLock<mpsc::SyncSender<Job>> = OnceLock::new();
        let now = Instant::now();
        if let Some((deadline, last, rx)) = &self.flight {
            let fields = match rx.try_recv() {
                Ok(fields) => fields,
                Err(mpsc::TryRecvError::Empty) if now < *deadline => return false,
                _ => None,
            };
            let before = board.items.len();
            board.items.retain(|item| {
                item.seq > *last
                    || fields
                        .as_ref()
                        .is_some_and(|rs| !rs.iter().any(|r| r.intersects(item.protected_bounds(board.region))))
            });
            self.flight = None;
            self.next = Some(now + Duration::from_millis(500));
            return board.items.len() != before;
        }
        if let Some(item) = board.items.last()
            && self.next.is_none_or(|t| now >= t)
        {
            let areas: Vec<_> = board.items.iter().map(|v| v.protected_bounds(board.region)).collect();
            let (tx, rx) = mpsc::sync_channel(1);
            let _ = worker(&WATCH).try_send(Box::new(move |uia| {
                let _ = tx.send(secure_fields(uia, &areas));
            }));
            self.flight = Some((now + Duration::from_secs(2), item.seq, rx));
        }
        false
    }
}

#[test]
fn newly_protected_area_removes_existing_ink_but_not_a_newer_drawing() {
    let mut board = crate::draw::DrawBoard::new([0., 0., 800., 600.]);
    let ev =
        crate::draw::RawDrawEvent::from_value(&serde_json::json!({"shape":"box","args":{"x":20,"y":20,"w":40,"h":30}}))
            .unwrap();
    board.apply(&ev);
    let (tx, rx) = mpsc::sync_channel(1);
    let mut watch = SecureWatch {
        flight: Some((Instant::now(), board.items[0].seq, rx)),
        next: None,
    };
    board.apply(&ev);
    tx.send(Some(vec![RectF::new(30., 30., 20., 20.)])).unwrap();
    assert!(watch.refresh(&mut board));
    assert_eq!(board.items.len(), 1);
}

#[test]
#[ignore = "requires an interactive Windows desktop with UI Automation"]
fn native_password_control_blocks_ink_without_reading_text() {
    use windows::Win32::UI::WindowsAndMessaging::{
        CreateWindowExW, DestroyWindow, DispatchMessageW, ES_PASSWORD, MSG, PM_REMOVE, PeekMessageW, WINDOW_STYLE,
        WS_EX_NOACTIVATE, WS_POPUP, WS_VISIBLE,
    };
    use windows::core::w;

    // SAFETY: the test owns an empty Edit window, pumps it while the MTA
    // reads geometry, then destroys it on the creating thread.
    unsafe {
        let edit = CreateWindowExW(
            WS_EX_NOACTIVATE,
            w!("EDIT"),
            None,
            WS_POPUP | WS_VISIBLE | WINDOW_STYLE(ES_PASSWORD as u32),
            80,
            80,
            160,
            30,
            None,
            None,
            None,
            None,
        )
        .unwrap();
        let mut r = RECT::default();
        GetWindowRect(edit, &mut r).unwrap();
        let area = rect([r.left, r.top, r.right, r.bottom]);
        let scan = std::thread::spawn(move || {
            query(2000, move |uia| secure_fields(uia, &[area]))
                .is_some_and(|fields| fields.iter().any(|field| field.intersects(area)))
        });
        let mut msg = MSG::default();
        while !scan.is_finished() {
            while PeekMessageW(&mut msg, None, 0, 0, PM_REMOVE).as_bool() {
                DispatchMessageW(&msg);
            }
            std::thread::sleep(Duration::from_millis(5));
        }
        let _ = DestroyWindow(edit);
        assert!(scan.join().unwrap());
    }
}
