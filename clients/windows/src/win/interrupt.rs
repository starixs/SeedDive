//! Per-run native dispatch. All Tauri input and COM calls execute on the
//! session worker. Bind its token for that stack only, never process-wide.
//! The hook only revokes the token. A separate thread can release accepted
//! records without acquiring the client, a UIA interface or a socket.
use super::input;
use crate::keys::{self, Record};
use freefall_client_core::final_gate::RunInterrupt;
use freefall_client_core::privacy::TargetBinding;
use std::cell::RefCell;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use windows::Win32::Foundation::HWND;

#[derive(Clone, Default)]
pub struct InputRun {
    pub token: RunInterrupt,
    held: Arc<Mutex<Releases>>,
}

#[derive(Default)]
struct Releases {
    ups: Vec<Record>,
    swapped: bool,
    cursor: Option<Record>,
    drag_origin: Option<Record>,
    messages: Vec<PendingUp>,
}

struct PendingUp {
    target: TargetBinding,
    window: isize,
    msg: u32,
    wp: usize,
    lp: isize,
}

thread_local! {
    static CURRENT: RefCell<Option<InputRun>> = const { RefCell::new(None) };
}

impl InputRun {
    pub fn scoped<T>(&self, f: impl FnOnce() -> T) -> T {
        struct Restore(Option<InputRun>);
        impl Drop for Restore {
            fn drop(&mut self) {
                CURRENT.replace(self.0.take());
            }
        }
        let _restore = Restore(CURRENT.replace(Some(self.clone())));
        f()
    }

    /// Serialize only with the final Win32 post and its accepted-prefix
    /// bookkeeping. Never hold this lock during UIA, a sleep or a hit test.
    pub fn release(&self) -> bool {
        self.release_with(input::send_raw, |up| {
            let h = HWND(up.window as *mut _);
            input::owned_by(h, up.target) && input::post_raw(h, up.msg, up.wp, up.lp).is_ok()
        })
    }

    fn release_with(&self, send: impl FnOnce(&[Record], bool) -> usize, post: impl Fn(&PendingUp) -> bool) -> bool {
        let mut plan = std::mem::take(&mut *self.held.lock().unwrap_or_else(|e| e.into_inner()));
        plan.ups.reverse();
        // Match Held::let_go_events: never drop a drag on the last hover target.
        if let Some(origin) = plan.drag_origin {
            plan.ups.insert(0, origin);
        }
        let mut ok = plan.ups.is_empty() || send(&plan.ups, plan.swapped) == plan.ups.len();
        for up in plan.messages.iter().rev() {
            ok &= post(up);
        }
        ok
    }
}

pub(super) fn check() -> Result<(), String> {
    CURRENT.with_borrow(|run| run.as_ref().map_or(Ok(()), |r| r.token.check()))
}

pub(super) fn pause(duration: Duration) {
    let start = Instant::now();
    while let Some(left) = duration.checked_sub(start.elapsed()) {
        if check().is_err() {
            return;
        }
        std::thread::sleep(left.min(Duration::from_millis(10)));
    }
}

pub(super) fn send(records: &[Record], swapped: bool, send: impl FnOnce(&[Record], bool) -> usize) -> usize {
    CURRENT.with_borrow(|run| {
        let Some(run) = run else { return send(records, swapped) };
        let mut held = run.held.lock().unwrap_or_else(|e| e.into_inner());
        if run.token.stopped() {
            return 0;
        }
        let accepted = send(records, swapped).min(records.len());
        held.swapped = swapped;
        for r in &records[..accepted] {
            if let Record::Mouse { flags, .. } = r {
                if flags & keys::MOUSEEVENTF_MOVE != 0 {
                    held.cursor = Some(r.clone());
                }
                if flags & (2 | 8 | 32) != 0 && held.drag_origin.is_none() {
                    held.drag_origin = held.cursor.clone();
                }
            }
            keys::track_accepted(&mut held.ups, std::slice::from_ref(r));
            if !held.ups.iter().any(|u| matches!(u, Record::Mouse { .. })) {
                held.drag_origin = None;
            }
        }
        accepted
    })
}

/// A directed release must use the original process instance and HWND.
pub(super) fn post(
    target: TargetBinding,
    h: HWND,
    msg: u32,
    wp: usize,
    lp: isize,
    post: impl FnOnce() -> Result<Instant, String>,
) -> Result<Instant, String> {
    use crate::background::*;
    CURRENT.with_borrow(|run| {
        let Some(run) = run else { return post() };
        let mut held = run.held.lock().unwrap_or_else(|e| e.into_inner());
        run.token.check()?;
        let at = post()?;
        let window = h.0 as isize;
        let key = matches!(msg, WM_KEYDOWN | WM_KEYUP | WM_SYSKEYDOWN | WM_SYSKEYUP);
        let (up, mask) = match msg {
            WM_KEYDOWN => (WM_KEYUP, 0),
            WM_SYSKEYDOWN => (WM_SYSKEYUP, 0),
            WM_LBUTTONDOWN => (WM_LBUTTONUP, MK_LBUTTON),
            WM_RBUTTONDOWN => (WM_RBUTTONUP, MK_RBUTTON),
            WM_MBUTTONDOWN => (WM_MBUTTONUP, MK_MBUTTON),
            WM_KEYUP | WM_SYSKEYUP | WM_LBUTTONUP | WM_RBUTTONUP | WM_MBUTTONUP => (msg, 0),
            _ => return Ok(at),
        };
        held.messages
            .retain(|u| u.window != window || u.target != target || u.msg != up || (key && u.wp != wp));
        if msg != up {
            held.messages.push(PendingUp {
                target,
                window,
                msg: up,
                wp: wp & !mask,
                lp: if key { lp | 0xc0000000u32 as isize } else { lp },
            });
        }
        Ok(at)
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use freefall_client_core::lines::Button;
    use freefall_client_core::plan::PlannedEvent::*;
    use std::sync::mpsc;

    #[test]
    fn interrupted_drag_releases_only_accepted_holds_once() {
        let run = InputRun::default();
        let records = keys::records(
            &[
                KeyDown { key: "control".into() },
                KeyDown { key: "alt".into() },
                KeyDown { key: "shift".into() },
                MouseMove { x: 10., y: 10. },
                MouseDown { button: Button::Left },
                MouseMove { x: 40., y: 60. },
                MouseUp { button: Button::Left },
            ],
            [0, 0, 100, 100],
        )
        .unwrap();
        run.scoped(|| {
            assert_eq!(send(&records, true, |_, _| 6), 6);
            run.token.stop();
            assert_eq!(send(&records, true, |_, _| panic!("post after stop")), 0);
        });
        assert!(run.release_with(
            |ups, swapped| {
                assert!(swapped);
                assert_eq!(ups.len(), 5);
                assert_eq!(ups[0], records[3]);
                assert_eq!(ups[1], records[6]);
                assert_eq!(
                    ups[2..],
                    keys::records(
                        &[
                            KeyUp { key: "shift".into() },
                            KeyUp { key: "alt".into() },
                            KeyUp { key: "control".into() }
                        ],
                        [0, 0, 100, 100]
                    )
                    .unwrap()
                );
                ups.len()
            },
            |_| unreachable!()
        ));
        assert!(run.release_with(|_, _| panic!("duplicate release"), |_| unreachable!()));
    }

    #[test]
    fn directed_ups_stay_on_the_original_window() {
        let run = InputRun::default();
        let target = TargetBinding { pid: 42, start_time: 7 };
        let h = HWND(11usize as *mut _);
        run.scoped(|| {
            post(target, h, crate::background::WM_KEYDOWN, 65, 1, || Ok(Instant::now())).unwrap();
            run.token.stop();
            assert!(post(target, h, crate::background::WM_CHAR, 65, 1, || unreachable!()).is_err());
        });
        assert!(run.release_with(
            |_, _| unreachable!(),
            |u| {
                assert_eq!(
                    (u.target, u.window, u.msg, u.wp),
                    (target, 11, crate::background::WM_KEYUP, 65)
                );
                true
            }
        ));
    }

    #[test]
    fn blocked_native_call_cannot_delay_revocation_or_lose_a_late_down() {
        let run = InputRun::default();
        let worker = run.clone();
        let (entered, wait) = mpsc::channel();
        let (resume, blocked) = mpsc::channel();
        let join = std::thread::spawn(move || {
            worker.scoped(|| {
                let key = Record::Key {
                    vk: 65,
                    scan: 0,
                    flags: 0,
                };
                send(&[key], false, |_, _| {
                    entered.send(()).unwrap();
                    blocked.recv_timeout(Duration::from_secs(3)).unwrap();
                    1
                });
                assert!(check().is_err());
            })
        });
        wait.recv_timeout(Duration::from_secs(3)).unwrap();
        let now = Instant::now();
        run.token.stop();
        let fence = now.elapsed();
        let releasing = run.clone();
        let release = std::thread::spawn(move || {
            releasing.release_with(
                |ups, _| {
                    assert_eq!(
                        ups,
                        &[Record::Key {
                            vk: 65,
                            scan: 0,
                            flags: keys::KEYEVENTF_KEYUP
                        }]
                    );
                    1
                },
                |_| unreachable!(),
            )
        });
        assert!(fence <= Duration::from_millis(100));
        resume.send(()).unwrap();
        assert!(release.join().unwrap());
        eprintln!("mock in-flight SendInput: fence={fence:?} release={:?}", now.elapsed());
        join.join().unwrap();
    }
}
