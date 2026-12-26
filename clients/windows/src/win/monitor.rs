//! The user-input monitor: WH_KEYBOARD_LL and WH_MOUSE_LL on a thread of its
//! own with a message loop. Every event is passed on (CallNextHookEx); a copy
//! goes to the session through a channel, via [`crate::hooks`]. Esc twice
//! stops everything; other user input while the agent works takes over.

use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{Receiver, Sender, channel};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

use freefall_client_core::final_gate::FinalReviewGate;
use freefall_client_core::safety::UserEvent;
use windows::Win32::Foundation::{HINSTANCE, LPARAM, LRESULT, WPARAM};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::System::Threading::GetCurrentThreadId;
use windows::Win32::UI::WindowsAndMessaging::{
    CallNextHookEx, DispatchMessageW, GetMessageW, HC_ACTION, KBDLLHOOKSTRUCT, MSG, MSLLHOOKSTRUCT, PM_NOREMOVE,
    PeekMessageW, PostThreadMessageW, SetWindowsHookExW, TranslateMessage, UnhookWindowsHookEx, WH_KEYBOARD_LL,
    WH_MOUSE_LL, WM_QUIT,
};

use crate::hooks::{self, Pumped};

type FinalGateHook = (Arc<FinalReviewGate>, Instant);
// A hook that is still winding down can only signal its original run.
struct HookSink {
    tx: Sender<UserEvent>,
    background: bool,
    kill: freefall_client_core::safety::KillSwitch,
    emergency: Option<Box<dyn Fn() + Send>>,
}
thread_local! {
    static SINK: std::cell::RefCell<Option<HookSink>> = const { std::cell::RefCell::new(None) };
}
/// Optional synchronous Gate 1 fence updated directly on the low-level hook thread.
static FINAL_GATE: OnceLock<Mutex<Option<FinalGateHook>>> = OnceLock::new();
/// Set when GetMessageW fails on the hook thread (the hooks are gone).
static LOST: AtomicBool = AtomicBool::new(false);
static CLOCK: OnceLock<Instant> = OnceLock::new();

pub fn attach_final_gate(gate: Arc<FinalReviewGate>, started: Instant) {
    let slot = FINAL_GATE.get_or_init(|| Mutex::new(None));
    if let Ok(mut g) = slot.lock() {
        *g = Some((gate, started));
    }
}

pub fn detach_final_gate() {
    if let Some(slot) = FINAL_GATE.get()
        && let Ok(mut g) = slot.lock()
    {
        *g = None;
    }
}

fn now() -> f64 {
    CLOCK.get_or_init(Instant::now).elapsed().as_secs_f64()
}

/// Key or button presses and scrolls by the user (not the agent's own
/// tagged input), counted on the hook thread. Drive mode reads it between
/// typed characters to stop a long line at once (`keys::TypingWatch`); the
/// events still go to the session, which decides Esc twice or a takeover.
static USER_INPUT: AtomicU64 = AtomicU64::new(0);
// A user move interrupts a glide even though it doesn't interrupt typing.
static USER_MOTION: AtomicU64 = AtomicU64::new(0);
static PIPE_CLOSED: AtomicBool = AtomicBool::new(false);

pub fn pipe_closed() {
    PIPE_CLOSED.store(true, Ordering::SeqCst);
}

pub(super) fn motion_epoch() -> Option<(u64, u64)> {
    let input = user_input_count();
    (input != u64::MAX && !PIPE_CLOSED.load(Ordering::SeqCst)).then(|| (input, USER_MOTION.load(Ordering::SeqCst)))
}

/// The user-input count; `u64::MAX` once the hooks are lost (Esc twice can
/// no longer be seen, so typing stops).
pub fn user_input_count() -> u64 {
    if LOST.load(Ordering::SeqCst) {
        return u64::MAX;
    }
    USER_INPUT.load(Ordering::SeqCst)
}

impl HookSink {
    fn forward(&mut self, e: UserEvent) {
        if hooks::counts_as_user_input(&e) {
            if matches!(
                e.kind,
                freefall_client_core::safety::UserEventKind::KeyDown { escape: true }
            ) && self.kill.on_escape(e.t)
                && let Some(stop) = &self.emergency
            {
                stop();
            }
            USER_INPUT.fetch_add(1, Ordering::SeqCst);
            if !self.background
                && let Some(slot) = FINAL_GATE.get()
                && let Ok(guard) = slot.try_lock()
                && let Some((gate, started)) = guard.as_ref()
            {
                gate.record_interrupt(started.elapsed().as_secs_f64(), true);
            }
        }
        let _ = self.tx.send(e);
    }
}

fn forward(e: Option<UserEvent>) {
    if let Some(e) = e {
        SINK.with_borrow_mut(|slot| {
            if let Some(sink) = slot {
                sink.forward(e);
            }
        });
    }
}

unsafe extern "system" fn keyboard(code: i32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    if code == HC_ACTION as i32 {
        // SAFETY: for HC_ACTION, lparam points to a KBDLLHOOKSTRUCT.
        let k = unsafe { &*(lparam.0 as *const KBDLLHOOKSTRUCT) };
        forward(hooks::keyboard(wparam.0 as u32, k.vkCode, k.dwExtraInfo, now()));
    }
    // SAFETY: always pass the event on; the monitor never swallows input.
    unsafe { CallNextHookEx(None, code, wparam, lparam) }
}

unsafe extern "system" fn mouse(code: i32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    if code == HC_ACTION as i32 {
        // SAFETY: for HC_ACTION, lparam points to an MSLLHOOKSTRUCT.
        let m = unsafe { &*(lparam.0 as *const MSLLHOOKSTRUCT) };
        if m.dwExtraInfo == crate::keys::EXTRA_INFO {
            use freefall_client_core::timing::mark;
            match wparam.0 as u32 {
                hooks::WM_MOUSEMOVE => mark("move_seen"),
                hooks::WM_LBUTTONDOWN | hooks::WM_RBUTTONDOWN | hooks::WM_MBUTTONDOWN => mark("button_down_seen"),
                hooks::WM_LBUTTONUP | hooks::WM_RBUTTONUP | hooks::WM_MBUTTONUP => mark("button_up_seen"),
                _ => {}
            }
        }
        let mut event = hooks::mouse(wparam.0 as u32, m.dwExtraInfo, now());
        if wparam.0 as u32 == hooks::WM_MOUSEMOVE
            && let Some(e) = &mut event
        {
            e.kind = freefall_client_core::safety::UserEventKind::PointerMove { x: m.pt.x, y: m.pt.y };
            if m.dwExtraInfo != crate::keys::EXTRA_INFO {
                USER_MOTION.fetch_add(1, Ordering::SeqCst);
            }
        }
        forward(event);
    }
    // SAFETY: as above.
    unsafe { CallNextHookEx(None, code, wparam, lparam) }
}

pub struct Monitor {
    rx: Receiver<UserEvent>,
    thread: u32,
    worker: Option<std::thread::JoinHandle<()>>,
}

impl Monitor {
    /// Install both hooks. One monitor per process.
    pub fn start() -> Result<Monitor, String> {
        Self::start_inner(false, None)
    }

    pub fn start_for_run(background: bool, emergency: impl Fn() + Send + 'static) -> Result<Monitor, String> {
        Self::start_inner(background, Some(Box::new(emergency)))
    }

    fn start_inner(background: bool, emergency: Option<Box<dyn Fn() + Send>>) -> Result<Monitor, String> {
        let (tx, rx) = channel();
        now();
        let (ready_tx, ready_rx) = channel::<Result<u32, String>>();
        // Only one monitor owns the process-wide motion counters at a time.
        // A lost hook from the previous (already joined) run cannot veto this one.
        LOST.store(false, Ordering::SeqCst);
        let worker = std::thread::Builder::new()
            .name("freefall-input-monitor".into())
            .spawn(move || {
                SINK.replace(Some(HookSink {
                    tx,
                    background,
                    emergency,
                    kill: freefall_client_core::safety::KillSwitch::new(),
                }));
                // SAFETY: hooks are installed and removed on this thread, which
                // runs the message loop they need.
                unsafe {
                    let module = GetModuleHandleW(None).ok().map(|m| HINSTANCE(m.0));
                    let kb = SetWindowsHookExW(WH_KEYBOARD_LL, Some(keyboard), module, 0);
                    let ms = SetWindowsHookExW(WH_MOUSE_LL, Some(mouse), module, 0);
                    let (kb, ms) = match (kb, ms) {
                        (Ok(kb), Ok(ms)) => (kb, ms),
                        (kb, ms) => {
                            if let Ok(h) = kb {
                                let _ = UnhookWindowsHookEx(h);
                            }
                            if let Ok(h) = ms {
                                let _ = UnhookWindowsHookEx(h);
                            }
                            let _ = ready_tx.send(Err("monitor: cannot install the low-level hooks".into()));
                            return;
                        }
                    };
                    // Ensure the queue exists before Drop can post WM_QUIT.
                    let mut msg = MSG::default();
                    let _ = PeekMessageW(&mut msg, None, 0, 0, PM_NOREMOVE);
                    if ready_tx.send(Ok(GetCurrentThreadId())).is_err() {
                        let _ = UnhookWindowsHookEx(kb);
                        let _ = UnhookWindowsHookEx(ms);
                        return;
                    }
                    loop {
                        match hooks::pumped(GetMessageW(&mut msg, None, 0, 0).0) {
                            Pumped::Message => {
                                let _ = TranslateMessage(&msg);
                                DispatchMessageW(&msg);
                            }
                            Pumped::Quit => break,
                            Pumped::Failed => {
                                // Never spin on -1: end the loop and stop the session.
                                LOST.store(true, Ordering::SeqCst);
                                SINK.with_borrow(|slot| {
                                    if let Some(stop) = slot.as_ref().and_then(|s| s.emergency.as_ref()) {
                                        stop();
                                    }
                                });
                                break;
                            }
                        }
                    }
                    let _ = UnhookWindowsHookEx(kb);
                    let _ = UnhookWindowsHookEx(ms);
                }
            })
            .map_err(|e| format!("monitor: {e}"))?;
        let thread = ready_rx
            .recv_timeout(Duration::from_secs(5))
            .map_err(|_| "monitor: hook thread did not start")??;
        Ok(Monitor {
            rx,
            thread,
            worker: Some(worker),
        })
    }

    /// Everything the user did since the last call. If the hook thread died,
    /// Esc twice can no longer be seen: report it as pressed (fail-safe).
    pub fn drain(&self) -> Vec<UserEvent> {
        self.drain_with_status().0
    }

    pub fn drain_with_status(&self) -> (Vec<UserEvent>, bool) {
        let mut events: Vec<UserEvent> = self.rx.try_iter().collect();
        let lost = LOST.swap(false, Ordering::SeqCst);
        if lost {
            events.extend(hooks::hooks_lost(now()));
        }
        (events, lost)
    }
}

impl Drop for Monitor {
    fn drop(&mut self) {
        detach_final_gate();
        // Only the retiring owner waits here, never the hook or the stop
        // handler. Otherwise an old hook could update the next run's gate.
        // SAFETY: the thread created its message queue before reporting ready.
        if let Some(worker) = self.worker.take()
            && (worker.is_finished()
                || unsafe { PostThreadMessageW(self.thread, WM_QUIT, WPARAM(0), LPARAM(0)) }.is_ok())
        {
            let _ = worker.join();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn background_input_and_tagged_esc_do_not_stop_but_physical_double_escape_does() {
        let (tx, _rx) = channel();
        let token = freefall_client_core::final_gate::RunInterrupt::default();
        let run = token.clone();
        let mut sink = HookSink {
            tx,
            background: true,
            kill: freefall_client_core::safety::KillSwitch::new(),
            emergency: Some(Box::new(move || {
                run.stop();
            })),
        };
        sink.forward(hooks::mouse(hooks::WM_LBUTTONDOWN, 0, 0.1).unwrap());
        for (vk, tag, t) in [(65, 0, 0.2), (27, crate::keys::EXTRA_INFO, 0.3), (27, 0, 0.4)] {
            sink.forward(hooks::keyboard(hooks::WM_KEYDOWN, vk, tag, t).unwrap());
            assert!(!token.stopped());
        }
        sink.forward(hooks::keyboard(hooks::WM_KEYDOWN, 27, 0, 0.8).unwrap());
        assert!(token.stopped());
    }
}
