//! Opt-in launcher's private stdout. Keep the hook free of formatting and I/O.
//! Collect only StarDive's own tagged events during a single serial command.
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, SyncSender};
use std::sync::{Mutex, OnceLock};
use std::time::{SystemTime, UNIX_EPOCH};

type Sample = (u128, &'static str);
struct Queue {
    tx: SyncSender<Sample>,
    rx: Mutex<Receiver<Sample>>,
}
static QUEUE: OnceLock<Queue> = OnceLock::new();
static ACTIVE: AtomicBool = AtomicBool::new(false);
static MOVED: AtomicBool = AtomicBool::new(false);

fn stamp() -> u128 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_micros()
}

pub fn mark(name: &'static str) {
    if ACTIVE.load(Ordering::Acquire)
        && let Some(q) = QUEUE.get()
        && (name != "move_seen" || !MOVED.swap(true, Ordering::Relaxed))
    {
        let _ = q.tx.try_send((stamp(), name));
    }
}

fn serial(id: &str) -> bool {
    id.strip_prefix("c_")
        .is_some_and(|n| (1..=20).contains(&n.len()) && n.bytes().all(|b| b.is_ascii_digit()))
}

pub(crate) fn begin(id: &str) -> Option<u128> {
    if !serial(id) || std::env::var("STARDIVE_TIMELINE").as_deref() != Ok("1") {
        return None;
    }
    QUEUE.get_or_init(|| {
        let (tx, rx) = mpsc::sync_channel(64);
        Queue { tx, rx: Mutex::new(rx) }
    });
    MOVED.store(false, Ordering::Relaxed);
    ACTIVE.store(true, Ordering::Release);
    Some(stamp())
}

pub(crate) fn finish(id: &str, start: u128, ok: bool) {
    use std::io::Write;
    ACTIVE.store(false, Ordering::Release);
    let end = stamp();
    if let Some(q) = QUEUE.get()
        && let Ok(rx) = q.rx.lock()
    {
        let mut out = std::io::stdout().lock();
        let _ = writeln!(out, "SD timing {start} native_begin {id}");
        for (at, name) in rx.try_iter().filter(|(at, _)| *at >= start && *at <= end) {
            let _ = writeln!(out, "SD timing {at} {name}");
        }
        let name = if ok { "native_ok" } else { "native_refused" };
        let _ = writeln!(out, "SD timing {end} {name}");
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn command_ids_are_local_serials_only() {
        assert!(super::serial("c_000000000001"));
        for bad in ["", "c_", "c_21\nsecret", "c_abc", "c_111111111111111111111"] {
            assert!(!super::serial(bad));
        }
    }
}
