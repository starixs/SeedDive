//! Media vs. control backpressure isolation for persistent WebSocket sessions.
//!
//! Mirrors macOS `BrainConnection.swift` (`maxInFlightVideo = 16`,
//! `maxInFlightAudio = 64`):
//! - Control frames (`stop` / `input.nack`, `live.start`, `live.stop`,
//!   `input.text.append`, `confirm.reply`, `memory.set`, `computer.command.results`,
//!   etc.) are never dropped during normal operation. Emergency termination
//!   explicitly revokes the entire outgoing queue except the final stop.
//! - Media frames live in bounded queues (`video <= 16`, `audio <= 64`). When
//!   saturated, oldest queued media frames are actively dropped and counted so
//!   control latency stays bounded (`< 50 ms`) and the brain always receives the
//!   freshest frame/audio packet.
//! - `media.frame.meta` stays attached to its paired `ScreenFrame` slot so
//!   dropping a stale video frame also drops its stale metadata without leaking
//!   into the control lane.
//! - Transport send/receive errors are recorded explicitly and propagated to all
//!   callers so the host can surface the failure and reconnect (never silently
//!   swallowed).

use crate::final_gate::RunInterrupt;
use std::collections::VecDeque;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::mpsc::{Receiver, RecvTimeoutError, Sender, channel};
use std::sync::{Arc, Condvar, Mutex};
use std::thread::{self, JoinHandle};
use std::time::Duration;

use crate::media::{self, MediaKind};
use crate::transport::{Incoming, Transport, WsTransport};

/// Default cap for queued screen frames (aligned with macOS `BrainConnection.maxInFlightVideo`).
pub const MAX_IN_FLIGHT_VIDEO: usize = 16;
/// Default cap for queued 20 ms audio frames (aligned with macOS `BrainConnection.maxInFlightAudio`).
pub const MAX_IN_FLIGHT_AUDIO: usize = 64;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BackpressureConfig {
    pub max_in_flight_video: usize,
    pub max_in_flight_audio: usize,
}

impl Default for BackpressureConfig {
    fn default() -> Self {
        Self {
            max_in_flight_video: MAX_IN_FLIGHT_VIDEO,
            max_in_flight_audio: MAX_IN_FLIGHT_AUDIO,
        }
    }
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct BackpressureMetrics {
    pub dropped_video: u64,
    pub dropped_audio: u64,
    pub sent_control: u64,
    pub sent_video: u64,
    pub sent_audio: u64,
}

#[derive(Default)]
struct AtomicMetrics {
    dropped_video: AtomicU64,
    dropped_audio: AtomicU64,
    sent_control: AtomicU64,
    sent_video: AtomicU64,
    sent_audio: AtomicU64,
}

impl AtomicMetrics {
    fn snapshot(&self) -> BackpressureMetrics {
        BackpressureMetrics {
            dropped_video: self.dropped_video.load(Ordering::Relaxed),
            dropped_audio: self.dropped_audio.load(Ordering::Relaxed),
            sent_control: self.sent_control.load(Ordering::Relaxed),
            sent_video: self.sent_video.load(Ordering::Relaxed),
            sent_audio: self.sent_audio.load(Ordering::Relaxed),
        }
    }
}

enum ControlFrame {
    Text(String),
    Binary(Vec<u8>),
}

struct VideoPacket {
    binary: Vec<u8>,
    meta: Option<String>,
}

struct Emergency {
    run: RunInterrupt,
    notice: Box<dyn FnOnce() -> String + Send>,
}

struct OutboundState {
    control: VecDeque<ControlFrame>,
    audio: VecDeque<Vec<u8>>,
    video: VecDeque<VideoPacket>,
    emergency: Option<Emergency>,
    aborted: bool,
    incoming_ready: bool,
    closed: bool,
    fatal_error: Option<String>,
    close_reason: Option<String>,
}

impl OutboundState {
    fn new() -> Self {
        Self {
            control: VecDeque::new(),
            audio: VecDeque::new(),
            video: VecDeque::new(),
            emergency: None,
            aborted: false,
            incoming_ready: false,
            closed: false,
            fatal_error: None,
            close_reason: None,
        }
    }

    fn has_outbound(&self) -> bool {
        !self.control.is_empty() || !self.audio.is_empty() || !self.video.is_empty()
    }

    fn revoked(&self) -> bool {
        self.aborted || self.emergency.as_ref().is_some_and(|e| e.run.stopped())
    }

    /// Check on the I/O side as well as on producers. The stop can race a
    /// queued approval, an audio callback or Drop on the session worker.
    fn apply_stop(&mut self) {
        if self.revoked()
            && let Some(emergency) = self.emergency.take()
        {
            self.aborted = true;
            self.closed = true;
            self.audio.clear();
            self.video.clear();
            self.control.clear();
            self.control.push_back(ControlFrame::Text((emergency.notice)()));
        }
    }

    fn check_writable(&self) -> Result<(), String> {
        if self.revoked() {
            return Err("transport stopped".into());
        }
        if let Some(err) = &self.fatal_error {
            return Err(err.clone());
        }
        if self.closed {
            return Err(match &self.close_reason {
                Some(r) => format!("transport closed: {r}"),
                None => "transport closed".into(),
            });
        }
        Ok(())
    }
}

struct Shared {
    cfg: BackpressureConfig,
    state: Mutex<OutboundState>,
    wake: Condvar,
    metrics: AtomicMetrics,
}

impl Shared {
    fn new(cfg: BackpressureConfig) -> Self {
        Self {
            cfg: BackpressureConfig {
                max_in_flight_video: cfg.max_in_flight_video.max(1),
                max_in_flight_audio: cfg.max_in_flight_audio.max(1),
            },
            state: Mutex::new(OutboundState::new()),
            wake: Condvar::new(),
            metrics: AtomicMetrics::default(),
        }
    }

    fn signal_incoming(&self) {
        if let Ok(mut guard) = self.state.lock() {
            guard.incoming_ready = true;
            self.wake.notify_all();
        }
    }

    fn fail(&self, err: String, incoming_tx: &Sender<Result<Incoming, String>>) {
        if let Ok(mut guard) = self.state.lock() {
            if guard.fatal_error.is_none() {
                guard.fatal_error = Some(err.clone());
            }
            guard.closed = true;
            guard.audio.clear();
            guard.video.clear();
            guard.control.clear();
            self.wake.notify_all();
        }
        let _ = incoming_tx.send(Err(err));
    }

    fn mark_closed(&self, reason: Option<String>, incoming_tx: &Sender<Result<Incoming, String>>) {
        if let Ok(mut guard) = self.state.lock() {
            if guard.close_reason.is_none() {
                guard.close_reason = reason;
            }
            guard.closed = true;
            self.wake.notify_all();
        }
        let _ = incoming_tx.send(Ok(Incoming::Closed));
    }
}

/// Thread-safe, cloneable outbound handle into a [`PrioritizedTransport`].
///
/// Allows auxiliary threads (such as the 20 ms WASAPI audio capture worker or
/// urgent UI stop handlers) to enqueue frames without contending with the
/// session loop.
#[derive(Clone)]
pub struct PrioritizedSender {
    shared: Arc<Shared>,
}

impl PrioritizedSender {
    /// Enqueue a high-priority control text envelope (never dropped).
    pub fn send_control_text(&self, text: String) -> Result<(), String> {
        let mut guard = self
            .shared
            .state
            .lock()
            .map_err(|_| "transport state poisoned".to_string())?;
        guard.check_writable()?;
        guard.control.push_back(ControlFrame::Text(text));
        self.shared.wake.notify_all();
        Ok(())
    }

    /// Enqueue a raw binary frame, automatically routing `ScreenFrame` (kind 1)
    /// to the bounded video queue and `AudioIn` (kind 2) to the bounded audio
    /// queue. Any other binary kind routes via the control queue.
    pub fn send_binary(&self, bytes: Vec<u8>) -> Result<(), String> {
        match bytes.first().copied().and_then(MediaKind::from_byte) {
            Some(MediaKind::ScreenFrame) => self.send_video_binary(bytes),
            Some(MediaKind::AudioIn) => self.send_audio_binary(bytes),
            _ => {
                let mut guard = self
                    .shared
                    .state
                    .lock()
                    .map_err(|_| "transport state poisoned".to_string())?;
                guard.check_writable()?;
                guard.control.push_back(ControlFrame::Binary(bytes));
                self.shared.wake.notify_all();
                Ok(())
            }
        }
    }

    /// Encode and enqueue one 20 ms 24 kHz mono PCM16LE audio frame (`MediaKind::AudioIn`, kind 2).
    pub fn send_audio_pcm16(&self, ts: f64, seq: u32, pcm: &[u8]) -> Result<(), String> {
        let frame = media::encode(MediaKind::AudioIn, ts, seq, pcm);
        self.send_audio_binary(frame)
    }

    /// Enqueue an already-encoded `MediaKind::AudioIn` binary frame.
    /// Drops the oldest queued audio frame if `max_in_flight_audio` is reached.
    pub fn send_audio_binary(&self, bytes: Vec<u8>) -> Result<(), String> {
        let mut guard = self
            .shared
            .state
            .lock()
            .map_err(|_| "transport state poisoned".to_string())?;
        guard.check_writable()?;
        let cap = self.shared.cfg.max_in_flight_audio;
        while guard.audio.len() >= cap {
            guard.audio.pop_front();
            self.shared.metrics.dropped_audio.fetch_add(1, Ordering::Relaxed);
        }
        guard.audio.push_back(bytes);
        self.shared.wake.notify_all();
        Ok(())
    }

    /// Enqueue an already-encoded `MediaKind::ScreenFrame` binary frame.
    /// Drops the oldest queued video frame (together with its paired metadata)
    /// if `max_in_flight_video` is reached.
    pub fn send_video_binary(&self, bytes: Vec<u8>) -> Result<(), String> {
        let mut guard = self
            .shared
            .state
            .lock()
            .map_err(|_| "transport state poisoned".to_string())?;
        guard.check_writable()?;
        let cap = self.shared.cfg.max_in_flight_video;
        while guard.video.len() >= cap {
            guard.video.pop_front();
            self.shared.metrics.dropped_video.fetch_add(1, Ordering::Relaxed);
        }
        guard.video.push_back(VideoPacket {
            binary: bytes,
            meta: None,
        });
        self.shared.wake.notify_all();
        Ok(())
    }

    /// Attach `media.frame.meta` to the most recently queued video frame if it
    /// is still pending; otherwise enqueue it in the control lane so metadata
    /// for an already-dispatched JPEG arrives promptly.
    pub fn send_frame_meta(&self, text: String) -> Result<(), String> {
        let mut guard = self
            .shared
            .state
            .lock()
            .map_err(|_| "transport state poisoned".to_string())?;
        guard.check_writable()?;
        if let Some(last) = guard.video.back_mut()
            && last.meta.is_none()
        {
            last.meta = Some(text);
        } else {
            guard.control.push_back(ControlFrame::Text(text));
        }
        self.shared.wake.notify_all();
        Ok(())
    }

    /// Clear any pending queued media frames (e.g. after barge-in or mute) without
    /// touching control frames.
    pub fn clear_pending_media(&self) {
        if let Ok(mut guard) = self.shared.state.lock() {
            guard.audio.clear();
            guard.video.clear();
        }
    }

    /// The I/O thread sends only the final NACK once this generation stops.
    pub fn bind_emergency(
        &self,
        run: RunInterrupt,
        notice: impl FnOnce() -> String + Send + 'static,
    ) -> Result<(), String> {
        let mut state = self.shared.state.lock().map_err(|_| "transport state poisoned")?;
        state.check_writable()?;
        state.emergency = Some(Emergency {
            run,
            notice: Box::new(notice),
        });
        Ok(())
    }

    pub fn interrupt(&self) {
        let mut state = self.shared.state.lock().unwrap_or_else(|e| e.into_inner());
        state.apply_stop();
        self.shared.wake.notify_all();
    }

    pub fn metrics(&self) -> BackpressureMetrics {
        self.shared.metrics.snapshot()
    }

    pub fn fatal_error(&self) -> Option<String> {
        self.shared.state.lock().ok().and_then(|g| g.fatal_error.clone())
    }

    pub fn is_closed(&self) -> bool {
        self.shared.state.lock().map_or(true, |g| g.closed)
    }
}

/// Low-level driver trait used by the `PrioritizedTransport` I/O worker.
trait IoBackend: Send + 'static {
    fn send_text(&mut self, text: String) -> Result<(), String>;
    fn send_binary(&mut self, bytes: Vec<u8>) -> Result<(), String>;
    fn poll_recv(&mut self) -> Result<Option<Incoming>, String>;
    fn close_reason(&self) -> Option<String>;
    /// Whether an external reader thread explicitly wakes `Shared::wake` on
    /// incoming bytes (true for `WsTransport`, false for generic poll backends).
    fn has_push_wake(&self) -> bool {
        false
    }
}

impl IoBackend for WsTransport {
    fn send_text(&mut self, text: String) -> Result<(), String> {
        Transport::send_text(self, text)
    }
    fn send_binary(&mut self, bytes: Vec<u8>) -> Result<(), String> {
        Transport::send_binary(self, bytes)
    }
    fn poll_recv(&mut self) -> Result<Option<Incoming>, String> {
        self.try_recv()
    }
    fn close_reason(&self) -> Option<String> {
        Transport::close_reason(self)
    }
    fn has_push_wake(&self) -> bool {
        true
    }
}

struct GenericBackend<T: Transport + Send + 'static>(T);

impl<T: Transport + Send + 'static> IoBackend for GenericBackend<T> {
    fn send_text(&mut self, text: String) -> Result<(), String> {
        self.0.send_text(text)
    }
    fn send_binary(&mut self, bytes: Vec<u8>) -> Result<(), String> {
        self.0.send_binary(bytes)
    }
    fn poll_recv(&mut self) -> Result<Option<Incoming>, String> {
        self.0.recv(Duration::ZERO)
    }
    fn close_reason(&self) -> Option<String> {
        self.0.close_reason()
    }
}

/// WebSocket (or generic [`Transport`]) wrapper with strict control-over-media
/// priority and bounded media drop-oldest queues.
pub struct PrioritizedTransport {
    shared: Arc<Shared>,
    incoming_rx: Receiver<Result<Incoming, String>>,
    worker: Option<JoinHandle<()>>,
}

/// Convenience alias for the desktop persistent WebSocket transport.
pub type PrioritizedWsTransport = PrioritizedTransport;

impl PrioritizedTransport {
    /// Connect to a local loopback Brain WebSocket endpoint with media/control
    /// backpressure isolation.
    pub fn connect(url: &str, timeout: Duration, cfg: BackpressureConfig) -> Result<Self, String> {
        let shared = Arc::new(Shared::new(cfg));
        let wake_shared = Arc::clone(&shared);
        let wake: Arc<dyn Fn() + Send + Sync> = Arc::new(move || wake_shared.signal_incoming());
        let ws = WsTransport::connect_with_wake(url, timeout, Some(wake))?;
        Ok(Self::spawn_with_shared(ws, shared))
    }

    /// Wrap any `Transport + Send + 'static` (e.g. `MemTransport` or a slow mock
    /// transport in tests) with media/control backpressure isolation.
    pub fn from_transport<T: Transport + Send + 'static>(transport: T, cfg: BackpressureConfig) -> Self {
        let shared = Arc::new(Shared::new(cfg));
        Self::spawn_with_shared(GenericBackend(transport), shared)
    }

    fn spawn_with_shared<B: IoBackend>(backend: B, shared: Arc<Shared>) -> Self {
        let (incoming_tx, incoming_rx) = channel::<Result<Incoming, String>>();
        let worker_shared = Arc::clone(&shared);
        let worker = thread::Builder::new()
            .name("stardive-ws-io".into())
            .spawn(move || run_io_loop(backend, worker_shared, incoming_tx))
            .expect("spawn stardive-ws-io thread");
        Self {
            shared,
            incoming_rx,
            worker: Some(worker),
        }
    }

    /// Return a cloneable thread-safe sender for auxiliary threads (e.g. 20 ms
    /// WASAPI capture thread or UI stop handler).
    pub fn sender(&self) -> PrioritizedSender {
        PrioritizedSender {
            shared: Arc::clone(&self.shared),
        }
    }

    pub fn metrics(&self) -> BackpressureMetrics {
        self.shared.metrics.snapshot()
    }

    /// Explicit graceful shutdown (also invoked automatically on [`Drop`]).
    pub fn shutdown(&mut self) {
        if let Ok(mut guard) = self.shared.state.lock() {
            guard.apply_stop();
            guard.closed = true;
            self.shared.wake.notify_all();
            if guard.aborted {
                // An already-entered socket call must not pin the next run.
                self.worker.take();
                return;
            }
        }
        if let Some(handle) = self.worker.take() {
            let _ = handle.join();
        }
    }
}

impl Drop for PrioritizedTransport {
    fn drop(&mut self) {
        self.shutdown();
    }
}

impl Transport for PrioritizedTransport {
    fn send_text(&mut self, text: String) -> Result<(), String> {
        self.sender().send_control_text(text)
    }

    fn send_binary(&mut self, bytes: Vec<u8>) -> Result<(), String> {
        self.sender().send_binary(bytes)
    }

    fn send_frame_meta(&mut self, text: String) -> Result<(), String> {
        self.sender().send_frame_meta(text)
    }

    fn recv(&mut self, timeout: Duration) -> Result<Option<Incoming>, String> {
        match self.incoming_rx.recv_timeout(timeout) {
            Ok(Ok(msg)) => Ok(Some(msg)),
            Ok(Err(err)) => Err(err),
            Err(RecvTimeoutError::Timeout) => {
                if let Some(err) = self.sender().fatal_error() {
                    return Err(err);
                }
                Ok(None)
            }
            Err(RecvTimeoutError::Disconnected) => {
                if let Some(err) = self.sender().fatal_error() {
                    Err(err)
                } else {
                    Ok(Some(Incoming::Closed))
                }
            }
        }
    }

    fn close_reason(&self) -> Option<String> {
        self.shared.state.lock().ok().and_then(|g| g.close_reason.clone())
    }
}

enum NextWork {
    Control(ControlFrame),
    Audio(Vec<u8>),
    Video(VideoPacket),
    PollInbound,
    Closed,
}

fn run_io_loop<B: IoBackend>(mut backend: B, shared: Arc<Shared>, incoming_tx: Sender<Result<Incoming, String>>) {
    let wait_slice = if backend.has_push_wake() {
        Duration::from_millis(25)
    } else {
        Duration::from_millis(2)
    };

    loop {
        // 1. Drain ALL pending control frames before touching media or waiting.
        loop {
            let next_ctrl = {
                let Ok(mut guard) = shared.state.lock() else { return };
                guard.apply_stop();
                if guard.closed && guard.control.is_empty() {
                    return;
                }
                guard.control.pop_front()
            };
            let Some(frame) = next_ctrl else { break };
            let res = match frame {
                ControlFrame::Text(t) => backend.send_text(t),
                ControlFrame::Binary(b) => backend.send_binary(b),
            };
            match res {
                Ok(()) => {
                    shared.metrics.sent_control.fetch_add(1, Ordering::Relaxed);
                }
                Err(err) => {
                    shared.fail(err, &incoming_tx);
                    return;
                }
            }
        }

        // 2. Drain any ready inbound frames non-blockingly (so stop/confirm/voice_out
        //    never starve behind uplink traffic).
        loop {
            match backend.poll_recv() {
                Ok(Some(Incoming::Closed)) => {
                    shared.mark_closed(backend.close_reason(), &incoming_tx);
                    return;
                }
                Ok(Some(msg)) => {
                    if incoming_tx.send(Ok(msg)).is_err() {
                        return;
                    }
                    // Yield back immediately if a control frame was enqueued while receiving.
                    if shared.state.lock().is_ok_and(|g| !g.control.is_empty()) {
                        break;
                    }
                }
                Ok(None) => break,
                Err(err) => {
                    shared.fail(err, &incoming_tx);
                    return;
                }
            }
        }

        // 3. Pick next unit of work: Control > Audio > Video, or wait on Condvar.
        let work = {
            let Ok(mut guard) = shared.state.lock() else { return };
            guard.apply_stop();
            if guard.closed && !guard.has_outbound() {
                NextWork::Closed
            } else if let Some(ctrl) = guard.control.pop_front() {
                NextWork::Control(ctrl)
            } else if let Some(audio) = guard.audio.pop_front() {
                NextWork::Audio(audio)
            } else if let Some(video) = guard.video.pop_front() {
                NextWork::Video(video)
            } else if guard.incoming_ready {
                guard.incoming_ready = false;
                NextWork::PollInbound
            } else {
                let (mut waited, _) = shared
                    .wake
                    .wait_timeout(guard, wait_slice)
                    .unwrap_or_else(|e| e.into_inner());
                waited.incoming_ready = false;
                if waited.closed && !waited.has_outbound() {
                    NextWork::Closed
                } else {
                    NextWork::PollInbound
                }
            }
        };

        match work {
            NextWork::Closed => return,
            NextWork::PollInbound => continue,
            NextWork::Control(frame) => {
                let res = match frame {
                    ControlFrame::Text(t) => backend.send_text(t),
                    ControlFrame::Binary(b) => backend.send_binary(b),
                };
                match res {
                    Ok(()) => {
                        shared.metrics.sent_control.fetch_add(1, Ordering::Relaxed);
                    }
                    Err(err) => {
                        shared.fail(err, &incoming_tx);
                        return;
                    }
                }
            }
            NextWork::Audio(bytes) => match backend.send_binary(bytes) {
                Ok(()) => {
                    shared.metrics.sent_audio.fetch_add(1, Ordering::Relaxed);
                }
                Err(err) => {
                    shared.fail(err, &incoming_tx);
                    return;
                }
            },
            NextWork::Video(pkt) => {
                if let Err(err) = backend.send_binary(pkt.binary) {
                    shared.fail(err, &incoming_tx);
                    return;
                }
                shared.metrics.sent_video.fetch_add(1, Ordering::Relaxed);
                if let Some(meta) = pkt.meta
                    && !shared.state.lock().is_ok_and(|s| s.revoked())
                {
                    if let Err(err) = backend.send_text(meta) {
                        shared.fail(err, &incoming_tx);
                        return;
                    }
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::TcpListener;
    use std::sync::atomic::AtomicBool;
    use std::time::Instant;
    use tungstenite::Message;

    use crate::protocol::SESSION_PATH;

    #[test]
    fn emergency_revokes_queued_approval_audio_and_video_behind_a_blocked_send() {
        struct Blocked(Sender<String>, Receiver<()>);
        impl Transport for Blocked {
            fn send_text(&mut self, text: String) -> Result<(), String> {
                let blocked = text == "in-flight";
                self.0.send(text).unwrap();
                if blocked {
                    self.1.recv_timeout(Duration::from_secs(3)).unwrap();
                }
                Ok(())
            }
            fn send_binary(&mut self, _: Vec<u8>) -> Result<(), String> {
                panic!("late media")
            }
            fn recv(&mut self, _: Duration) -> Result<Option<Incoming>, String> {
                Ok(None)
            }
        }
        let (tx, rx) = channel();
        let (resume, wait) = channel();
        let t = PrioritizedTransport::from_transport(Blocked(tx, wait), BackpressureConfig::default());
        let sender = t.sender();
        let token = RunInterrupt::default();
        sender.bind_emergency(token.clone(), || "escape".into()).unwrap();
        sender.send_control_text("in-flight".into()).unwrap();
        assert_eq!(rx.recv_timeout(Duration::from_secs(2)).unwrap(), "in-flight");
        sender.send_control_text("approve".into()).unwrap();
        sender.send_audio_binary(vec![2]).unwrap();
        sender.send_video_binary(vec![1]).unwrap();
        let started = Instant::now();
        token.stop();
        assert!(sender.send_control_text("late".into()).is_err());
        assert!(sender.send_audio_binary(vec![2]).is_err());
        drop(t);
        assert!(started.elapsed() < Duration::from_millis(100));
        resume.send(()).unwrap();
        assert_eq!(rx.recv_timeout(Duration::from_secs(2)).unwrap(), "escape");
        assert!(rx.recv_timeout(Duration::from_secs(2)).is_err());
    }

    struct SlowMockTransport {
        media_delay: Duration,
        sent: Arc<Mutex<Vec<(String, Instant)>>>,
        fail_next: Arc<AtomicBool>,
        rx: Receiver<Incoming>,
    }

    impl Transport for SlowMockTransport {
        fn send_text(&mut self, text: String) -> Result<(), String> {
            if self.fail_next.load(Ordering::Acquire) {
                return Err("mock write broken pipe".into());
            }
            self.sent.lock().unwrap().push((text, Instant::now()));
            Ok(())
        }

        fn send_binary(&mut self, bytes: Vec<u8>) -> Result<(), String> {
            if self.fail_next.load(Ordering::Acquire) {
                return Err("mock binary broken pipe".into());
            }
            thread::sleep(self.media_delay);
            let tag = match bytes.first().copied().and_then(MediaKind::from_byte) {
                Some(MediaKind::ScreenFrame) => {
                    let (_, _, seq, _) = media::decode(&bytes).unwrap();
                    format!("video:{seq}")
                }
                Some(MediaKind::AudioIn) => {
                    let (_, _, seq, _) = media::decode(&bytes).unwrap();
                    format!("audio:{seq}")
                }
                _ => "binary:other".into(),
            };
            self.sent.lock().unwrap().push((tag, Instant::now()));
            Ok(())
        }

        fn recv(&mut self, timeout: Duration) -> Result<Option<Incoming>, String> {
            match self.rx.recv_timeout(timeout) {
                Ok(m) => Ok(Some(m)),
                Err(RecvTimeoutError::Timeout) => Ok(None),
                Err(RecvTimeoutError::Disconnected) => Ok(Some(Incoming::Closed)),
            }
        }
    }

    #[test]
    fn control_frames_never_block_under_saturated_media_flood_and_old_media_drops_are_counted() {
        let sent = Arc::new(Mutex::new(Vec::new()));
        let fail_next = Arc::new(AtomicBool::new(false));
        let (_in_tx, in_rx) = channel();
        let mock = SlowMockTransport {
            media_delay: Duration::from_millis(4),
            sent: Arc::clone(&sent),
            fail_next,
            rx: in_rx,
        };
        let mut t = PrioritizedTransport::from_transport(mock, BackpressureConfig::default());
        let sender = t.sender();

        // Saturate both video (cap 16) and audio (cap 64) queues far beyond capacity.
        for seq in 1..=80u32 {
            t.send_binary(media::encode(MediaKind::ScreenFrame, seq as f64 * 0.01, seq, b"jpeg"))
                .unwrap();
            t.send_frame_meta(format!("meta:{seq}")).unwrap();
        }
        for seq in 1..=200u32 {
            sender.send_audio_pcm16(seq as f64 * 0.02, seq, &[0u8; 960]).unwrap();
        }

        // Inject high-priority control frames right in the middle of the media flood.
        let control_sent_at = Instant::now();
        t.send_text("ctrl:stop".into()).unwrap();
        t.send_text("ctrl:memory.set".into()).unwrap();
        t.send_text("ctrl:confirm.reply".into()).unwrap();

        // Wait until all 3 control frames hit the underlying transport.
        let deadline = Instant::now() + Duration::from_secs(2);
        let latencies = loop {
            {
                let log = sent.lock().unwrap();
                let hits: Vec<Duration> = log
                    .iter()
                    .filter(|(tag, _)| tag.starts_with("ctrl:"))
                    .map(|(_, at)| at.saturating_duration_since(control_sent_at))
                    .collect();
                if hits.len() == 3 {
                    break hits;
                }
            }
            assert!(Instant::now() < deadline, "control frames timed out");
            thread::sleep(Duration::from_millis(1));
        };

        // All 3 control frames must arrive well under 50 ms even though 16+64 media frames were queued.
        for (idx, lat) in latencies.iter().enumerate() {
            assert!(
                *lat < Duration::from_millis(50),
                "control frame #{idx} blocked behind media flood: {lat:?}"
            );
        }

        let metrics = t.metrics();
        assert!(
            metrics.dropped_video >= 50,
            "expected excess video frames dropped, got {}",
            metrics.dropped_video
        );
        assert!(
            metrics.dropped_audio >= 120,
            "expected excess audio frames dropped, got {}",
            metrics.dropped_audio
        );

        // Verify paired video meta never leaks ahead of its dropped JPEG:
        // every observed `meta:N` must immediately follow `video:N`.
        t.shutdown();
        let log = sent.lock().unwrap();
        for (i, (tag, _)) in log.iter().enumerate() {
            if let Some(seq) = tag.strip_prefix("meta:") {
                assert!(i > 0, "meta:{seq} emitted without preceding video");
                assert_eq!(log[i - 1].0, format!("video:{seq}"));
            }
        }
    }

    #[test]
    fn send_errors_propagate_explicitly_and_are_never_swallowed() {
        let sent = Arc::new(Mutex::new(Vec::new()));
        let fail_next = Arc::new(AtomicBool::new(true));
        let (_in_tx, in_rx) = channel();
        let mock = SlowMockTransport {
            media_delay: Duration::ZERO,
            sent,
            fail_next,
            rx: in_rx,
        };
        let mut t = PrioritizedTransport::from_transport(mock, BackpressureConfig::default());
        // First send enqueues; worker hits send failure and propagates it on recv and later sends.
        let _ = t.send_text("trigger".into());
        let recv_err = t.recv(Duration::from_secs(1)).unwrap_err();
        assert!(recv_err.contains("broken pipe"), "got {recv_err}");
        let send_err = t.send_text("after-error".into()).unwrap_err();
        assert!(send_err.contains("broken pipe"), "got {send_err}");
        let audio_err = t.sender().send_audio_pcm16(0.02, 1, &[0u8; 960]).unwrap_err();
        assert!(audio_err.contains("broken pipe"), "got {audio_err}");
    }

    #[test]
    fn ws_prioritized_transport_round_trips_20ms_audio_and_voice_out() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("ws://{}{SESSION_PATH}", listener.local_addr().unwrap());
        let server = thread::spawn(move || {
            let (stream, _) = listener.accept().unwrap();
            let mut ws = tungstenite::accept(stream).unwrap();
            // Receive client 20 ms AudioIn (kind 2, 960 B) and echo back as VoiceOut (kind 3, 960 B).
            let Message::Binary(bin) = ws.read().unwrap() else {
                panic!("expected binary audio_in");
            };
            let (kind, ts, seq, pcm) = media::decode(&bin).unwrap();
            assert_eq!(kind, MediaKind::AudioIn);
            assert_eq!(seq, 7);
            assert_eq!(pcm.len(), 960);
            ws.send(Message::binary(media::encode(MediaKind::VoiceOut, ts, 1, pcm)))
                .unwrap();
            let Message::Text(ctrl) = ws.read().unwrap() else {
                panic!("expected control text");
            };
            assert_eq!(ctrl.as_str(), r#"{"type":"live.stop","data":{}}"#);
            let _ = ws.close(None);
            while ws.read().is_ok() {}
        });

        let mut t =
            PrioritizedWsTransport::connect(&url, Duration::from_secs(5), BackpressureConfig::default()).unwrap();
        let pcm = vec![0x34u8; 960];
        t.sender().send_audio_pcm16(0.02, 7, &pcm).unwrap();
        let Some(Incoming::Binary(reply)) = t.recv(Duration::from_secs(2)).unwrap() else {
            panic!("expected voice_out binary frame");
        };
        let (kind, _ts, seq, got_pcm) = media::decode(&reply).unwrap();
        assert_eq!(kind, MediaKind::VoiceOut);
        assert_eq!(seq, 1);
        assert_eq!(got_pcm, pcm.as_slice());

        t.send_text(r#"{"type":"live.stop","data":{}}"#.into()).unwrap();
        assert_eq!(t.recv(Duration::from_secs(2)).unwrap(), Some(Incoming::Closed));
        drop(t);
        server.join().unwrap();
    }
}
