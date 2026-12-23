//! One client session with the brain: send frames and element tables, run the
//! brain's commands through the mode gate, answer confirmations and queries.
//!
//! Defaults are the safe ones: dry-run mode (plan, post nothing), full-screen
//! capture unless the user picks Private mode, confirmations denied by a
//! client without UI, Esc twice stops everything.

use std::collections::VecDeque;
use std::time::{Duration, Instant};

use serde::Serialize;
use serde_json::{Value, json};

use crate::backend::{AxAction, Backends, ElementSource};
use crate::lines::{self, Line};
use crate::media::{self, MediaKind};
use crate::owner;
use crate::plan::{self, Mapping};
use crate::privacy::{self, CaptureScope, FrameGuard, TargetBinding};
use crate::protocol::*;
use crate::safety::{self, ConfirmPolicy, Decision, InputArbiter, UserEvent};
use crate::transport::{Incoming, Transport};

#[derive(Debug, Clone)]
pub struct ClientConfig {
    /// `client` in session.create, e.g. "stardive-windows/0.2".
    pub client_name: String,
    pub mode: Mode,
    pub scope: CaptureScope,
    pub drive_consent: bool,
    pub confirm: ConfirmPolicy,
    /// `platform` in session.create (macos, windows, linux): the brain plans
    /// ctrl shortcuts on Windows and Linux. From the client name by default.
    pub platform: Option<String>,
    /// The token the launcher started the brain with. Set: `start` sends
    /// the owner proof and fails unless the brain proves the same token, so
    /// nothing is captured for a program that only holds the port.
    pub owner_token: Option<String>,
}

impl ClientConfig {
    pub fn new(client_name: &str) -> Self {
        ClientConfig {
            client_name: client_name.to_string(),
            mode: Mode::DryRun,
            scope: CaptureScope::FullScreen { display: 1 },
            drive_consent: false,
            confirm: ConfirmPolicy::Deny,
            platform: platform_of(client_name).map(str::to_string),
            owner_token: None,
        }
    }
}

/// `start` with an owner token, when the brain did not prove it holds it.
pub const NOT_OURS: &str = "brain not verified: the program at the brain's address did not prove it is the brain \
     this launch started, so nothing was sent. Another program may hold the port; close StarDive and start it again";

/// The brain's close reason when it serves only the app that started it
/// (in the brain's server/__init__.py).
const OWNER_ONLY_REASON: &str = "serves only the app that started it";

/// Said instead of a bare close when another StarDive's brain holds the port.
pub const ANOTHER_FREEFALL: &str = "another StarDive is running, and its brain serves only the StarDive that started it, \
     so this run sent nothing. Close that StarDive first (on Windows, the \"StarDive brain\" window on the taskbar), \
     then start StarDive again";

fn closed(reason: Option<String>) -> String {
    match reason {
        Some(r) => format!("brain closed the session: {r}"),
        None => "brain closed the session".into(),
    }
}

/// A session refused because another StarDive started the brain gets the
/// plain words; any other error stays as it is.
fn another_freefall(error: String) -> String {
    if error.contains(OWNER_ONLY_REASON) {
        ANOTHER_FREEFALL.into()
    } else {
        error
    }
}

/// Drains the user's input since the last call (the OS monitor).
pub type UserMonitor = Box<dyn FnMut() -> Vec<UserEvent>>;

const KEEP_FRAMES: usize = 16;
const KEEP_TABLES: usize = 8;

const POINTER_REFUSAL_HINT: &str =
    "Background pointer input refused. Check that the requested point is inside the target window and unobstructed.";
const KEYBOARD_REFUSAL_HINT: &str = "Background keyboard/text input refused. Check that the target window is still open and the intended field is selected.";

struct InputRefusal {
    cmd_id: String,
    hint: &'static str,
}

/// Only attribute refusals when the plan identifies exactly one input family.
fn refusal_hint(events: &[plan::PlannedEvent]) -> Option<&'static str> {
    let (mut pointer, mut keys) = (false, false);
    for e in events {
        match e {
            plan::PlannedEvent::MouseMove { .. }
            | plan::PlannedEvent::MouseDown { .. }
            | plan::PlannedEvent::MouseUp { .. }
            | plan::PlannedEvent::Scroll { .. } => pointer = true,
            plan::PlannedEvent::KeyDown { .. }
            | plan::PlannedEvent::KeyUp { .. }
            | plan::PlannedEvent::Unicode { .. } => keys = true,
            plan::PlannedEvent::Sleep { .. } => {}
        }
    }
    match (pointer, keys) {
        (true, false) => Some(POINTER_REFUSAL_HINT),
        (false, true) => Some(KEYBOARD_REFUSAL_HINT),
        _ => None,
    }
}

struct SentTable {
    name: String,
    rows: Vec<AxElement>,
    size: [u32; 2],
    sources: Vec<ElementSource>,
}

pub struct Client<T: Transport> {
    pub cfg: ClientConfig,
    t: T,
    /// Brain messages read for keepalive, in wire order, until consent is granted.
    pending: VecDeque<String>,
    b: Backends,
    /// Successful button holds when the backend does not identify the button.
    unreported_buttons: plan::Held,
    started: Instant,
    ids: u64,
    pub session: Option<String>,
    seq: u32,
    frames: VecDeque<(u32, Mapping)>,
    guard: FrameGuard,
    tables: VecDeque<SentTable>,
    table_serial: u32,
    last_open_id: Option<String>,
    arbiter: InputArbiter,
    /// Commands not finished yet, the running one first.
    queue: VecDeque<WireCommand>,
    /// When the `wait` at the front of the queue is over.
    wake: Option<Instant>,
    /// Results not sent yet.
    finished: Vec<CommandResult>,
    stopped: bool,
    seed_live: bool,
    /// The OS user-input monitor (low-level hooks on Windows), polled between
    /// brain messages and before every command, so takeover and Esc twice
    /// fire while a batch runs.
    monitor: Option<UserMonitor>,
    /// Local-only notes (never sent to the brain or a model).
    pub log: Vec<String>,
    pub said: Vec<String>,
    pub labels: Vec<String>,
    pub results: Vec<CommandResult>,
    /// Local Windows diagnostics, kept separate from the session log and wire results.
    refusals: Vec<InputRefusal>,
}

impl<T: Transport> Client<T> {
    pub fn new(cfg: ClientConfig, t: T, b: Backends) -> Self {
        let guard = FrameGuard::new(&cfg.scope);
        Client {
            cfg,
            t,
            pending: VecDeque::new(),
            b,
            unreported_buttons: plan::Held::default(),
            started: Instant::now(),
            ids: 0,
            session: None,
            seq: 0,
            frames: VecDeque::new(),
            guard,
            tables: VecDeque::new(),
            table_serial: 0,
            last_open_id: None,
            arbiter: InputArbiter::new(),
            queue: VecDeque::new(),
            wake: None,
            finished: Vec::new(),
            stopped: false,
            seed_live: false,
            monitor: None,
            log: Vec::new(),
            said: Vec::new(),
            labels: Vec::new(),
            results: Vec::new(),
            refusals: Vec::new(),
        }
    }

    pub fn now(&self) -> f64 {
        self.started.elapsed().as_secs_f64()
    }

    pub fn stopped(&self) -> bool {
        self.stopped
    }

    pub(crate) fn capture_blocked(&self) -> bool {
        self.guard.tripped().is_some()
    }

    fn send(&mut self, kind: &str, data: &impl Serialize) -> Result<(), String> {
        self.ids += 1;
        let text = encode(kind, self.session.as_deref(), self.now(), self.ids, data);
        self.t.send_text(text)
    }

    pub fn set_pointer_tolerance(&mut self, value: safety::PointerTolerance) {
        self.arbiter.set_tolerance(value);
    }

    fn binding(&self) -> Option<TargetBinding> {
        self.cfg.scope.binding()
    }

    /// Send `session.create` and wait for `session.created`.
    pub fn start(&mut self, timeout: Duration) -> Result<SessionCreated, String> {
        let mut modes = vec![Mode::DryRun];
        if self.cfg.mode != Mode::DryRun {
            modes.push(self.cfg.mode);
        }
        let target_app = match &self.cfg.scope {
            CaptureScope::Private { name, .. } => Some(name.clone()),
            CaptureScope::FullScreen { .. } => None,
        };
        let mut capabilities = vec![CAPABILITIES[0].to_string()];
        if target_app.is_some() {
            capabilities.push(CAPABILITIES[1].to_string()); // element tables need a bound target
            if self.cfg.mode == Mode::Background && self.b.input.supports_guarded_keys() {
                capabilities.push("input.single_window".into());
            }
        }
        // The brain uses the first display until the frame metadata arrives.
        let mut displays = self.b.capture.displays();
        if self.cfg.platform.as_deref() == Some("windows")
            && let Some(index) = displays.iter().position(|d| d.id == self.cfg.scope.display())
        {
            displays[..=index].rotate_right(1);
        }
        let mut create = SessionCreate {
            client: self.cfg.client_name.clone(),
            displays,
            modes,
            mode: self.cfg.mode,
            input_backend: if self.cfg.mode.posts_nothing() {
                "dry-run".into()
            } else {
                self.b.input.name().into()
            },
            target_app,
            capabilities,
            drive_consent: (self.cfg.mode == Mode::Drive).then_some(self.cfg.drive_consent),
            platform: self.cfg.platform.clone(),
            owner_nonce: None,
            owner_proof: None,
        };
        let mut expected = None;
        if let Some(token) = &self.cfg.owner_token {
            let nonce = owner::random_hex()?;
            create.owner_proof = Some(owner::proof(token, owner::Role::App, &nonce));
            expected = Some(owner::proof(token, owner::Role::Brain, &nonce));
            create.owner_nonce = Some(nonce);
        }
        self.send(ev::SESSION_CREATE, &create)?;
        let deadline = Instant::now() + timeout;
        let Some(expected) = expected else {
            while Instant::now() < deadline {
                let event = self.pump(deadline - Instant::now()).map_err(another_freefall)?;
                if let Some(BrainEvent::SessionCreated(c)) = event {
                    return Ok(c);
                }
            }
            return Err("no session.created from the brain".into());
        };
        // Until the brain proves the token, nothing it sends is acted on:
        // only session.created is read and every other event is dropped (no
        // command runs, no element table or confirmation reply goes out), as
        // in the Mac app. A brain started with a token closes a session that
        // does not prove it; one that does not answer is no more ours.
        while Instant::now() < deadline {
            let text = match self.t.recv(deadline - Instant::now()) {
                Ok(None) | Ok(Some(Incoming::Binary(_))) => continue,
                Ok(Some(Incoming::Text(t))) => t,
                Ok(Some(Incoming::Closed)) => {
                    let why = closed(self.t.close_reason());
                    return Err(another_freefall(format!("{NOT_OURS} ({why})")));
                }
                Err(e) => return Err(format!("{NOT_OURS} ({e})")),
            };
            let Ok(BrainEvent::SessionCreated(c)) = BrainEvent::parse(&text) else {
                continue;
            };
            if !c.owner_proof.as_deref().is_some_and(|p| owner::matches(p, &expected)) {
                return Err(NOT_OURS.into());
            }
            self.handle(&BrainEvent::SessionCreated(c.clone()))?;
            return Ok(c);
        }
        Err(format!("{NOT_OURS} (no session.created from the brain)"))
    }

    pub fn send_text(&mut self, text: &str) -> Result<(), String> {
        self.send(ev::INPUT_TEXT_APPEND, &json!({ "text": text }))
    }

    pub(crate) fn start_seed_live(&mut self, route: &str) -> Result<(), String> {
        // Only explicit desktop-owned routes. Never fall back to direct service.
        let payload = match route {
            "Raixis-Qwen" => json!({"provider":"raixis-realtime:qwen3.8-omni-flash-realtime","speak":false}),
            "Raixis-Realtime" => json!({"provider":"raixis-realtime:1.3.0.0","speak":true}),
            "Raixis-Live" => json!({"provider":"raixis:doubao-seed-2-2-turbo","speak":false}),
            "Seed-Realtime" => json!({"provider":"seed-realtime:1.3.0.0","speak":true}),
            _ => return Err("invalid desktop voice route".into()),
        };
        self.send(ev::LIVE_START, &payload)?;
        self.seed_live = true;
        Ok(())
    }

    pub(crate) fn stop_seed_live(&mut self) -> Result<(), String> {
        self.seed_live = false;
        self.send(ev::LIVE_STOP, &json!({}))
    }

    // A stop can arrive while the socket, capture or accessibility backend is
    // busy. Process it through the usual release and NACK path before sharing.
    pub(crate) fn sharing_stopped(&mut self) -> Result<bool, String> {
        Ok(self.stopped || self.poll_user()? == Decision::KillAll)
    }

    /// Capture and send one frame if the scope allows it, then the target's
    /// element table (Private mode). Returns whether a frame was sent.
    pub fn capture_once(&mut self) -> Result<bool, String> {
        if self.guard.tripped().is_some() || self.sharing_stopped()? {
            return Ok(false);
        }
        // Live layout first (#748): bounds, windows and input must agree
        // with the OS right now, not with startup coordinates.
        self.b.capture.refresh();
        self.b.capture.verify_display()?;
        let display = self.cfg.scope.display();
        let bounds = self.b.capture.display_bounds(display).ok_or("unknown display")?;
        let windows = self.b.capture.windows();
        let plan = match privacy::plan_capture(&self.cfg.scope, bounds, &windows) {
            Ok(p) => p,
            Err(why) => {
                self.log.push(format!("no frame: {why:?}"));
                return Ok(false);
            }
        };
        // Commands run in this same loop, so every input acknowledged so far
        // was posted before this instant and none during the grab.
        let captured = self.now();
        if self.cfg.mode == Mode::Background
            && let Some(target) = self.binding()
        {
            self.b.input.observe_receiver(target, plan.region);
        }
        let frame = self.b.capture.grab(display, &plan)?;
        if !self.guard.allow(frame.owner, self.b.probe.as_ref()) {
            self.log
                .push(format!("capture stopped: {}", self.guard.tripped().unwrap_or("guard")));
            return Ok(false);
        }
        if self.sharing_stopped()? {
            return Ok(false);
        }
        self.seq += 1;
        let seq = self.seq;
        let size = [frame.width, frame.height];
        self.t
            .send_binary(media::encode(MediaKind::ScreenFrame, self.now(), seq, &frame.jpeg))?;
        let private = plan.keep.is_some();
        let meta = FrameMeta {
            seq,
            width: frame.width,
            height: frame.height,
            display,
            scale: frame.width as f64 / plan.region[2],
            changed_rect: None,
            region: private.then_some(plan.region),
            windows: plan.windows,
            captured: Some(captured),
            mapping_floor: (self.seed_live && !private).then(|| seq.saturating_sub(KEEP_FRAMES as u32 - 1)),
        };
        self.send(ev::FRAME_META, &meta)?;
        self.frames.push_back((
            seq,
            Mapping {
                region: plan.region,
                frame: size,
            },
        ));
        while self.frames.len() > KEEP_FRAMES {
            self.frames.pop_front();
        }
        // Once the JPEG has gone out, finish its metadata before checking
        // again. A stop here still prevents a private control read.
        if !self.sharing_stopped()?
            && let Some(target) = self.binding()
        {
            self.send_table(target, seq, plan.region, size)?;
        }
        Ok(true)
    }

    fn send_table(&mut self, target: TargetBinding, seq: u32, region: [f64; 4], size: [u32; 2]) -> Result<(), String> {
        let tree = self.b.ax.tree(target, region, size)?;
        if self.sharing_stopped()? {
            return Ok(());
        }
        if self.cfg.owner_token.is_some() && std::env::var("STARDIVE_DESKTOP_UI").as_deref() == Ok("1") {
            fn masks(nodes: &[privacy::AxNode], out: &mut Vec<[i64; 4]>) {
                for node in nodes {
                    if node.secure {
                        out.push(node.rect);
                    } else {
                        masks(&node.children, out);
                    }
                }
            }
            let mut secure = Vec::new();
            masks(&tree, &mut secure);
            eprintln!("SDMASK {}", json!({"seq":seq,"masks":secure,"pid":target.pid}));
        }
        let (elements, truncated) = privacy::element_table(&tree, target, size);
        let sources: Vec<_> = elements.iter().map(|e| self.b.ax.element_source(e)).collect();
        if self.sharing_stopped()? {
            return Ok(());
        }
        if let Some(last) = self.tables.back()
            && last.rows == elements
            && last.size == size
            && last.sources == sources
        {
            let table = last.name.clone();
            return self.send(
                ev::AX_ELEMENTS,
                &AxElements {
                    table,
                    frame_seq: seq,
                    frame: size,
                    elements: None,
                    truncated: None,
                    unchanged: Some(true),
                },
            );
        }
        // Linux Background can act only on elements. A later frame may have them.
        if self.tables.is_empty()
            && elements.is_empty()
            && self.cfg.mode == Mode::Background
            && self.cfg.platform.as_deref() == Some("linux")
        {
            self.log
                .push("first frame has no usable accessibility elements for Linux Background mode".into());
        }
        self.table_serial += 1;
        let table = format!("t{}", self.table_serial);
        self.tables.push_back(SentTable {
            name: table.clone(),
            rows: elements.clone(),
            size,
            sources,
        });
        while self.tables.len() > KEEP_TABLES {
            self.tables.pop_front();
        }
        self.send(
            ev::AX_ELEMENTS,
            &AxElements {
                table,
                frame_seq: seq,
                frame: size,
                elements: Some(elements),
                truncated: truncated.then_some(true),
                unchanged: None,
            },
        )
    }

    /// Reading the WebSocket answers pings. Borrow just the transport while
    /// the terminal blocks, never the OS backends or the command dispatcher.
    pub(crate) fn during_consent(&mut self, ask: impl FnOnce(&dyn Fn()) -> Result<(), String>) -> Result<(), String>
    where
        T: Send,
    {
        let (transport, pending) = (&mut self.t, &mut self.pending);
        std::thread::scope(|scope| {
            // Send once when the question opens. Dropping the sender ends
            // the wait even when no question was needed or it unwinds.
            let (prompt, waiting) = std::sync::mpsc::channel::<()>();
            let reader = std::thread::Builder::new()
                .spawn_scoped(scope, move || {
                    // Even without a prompt, check for an already buffered
                    // close before the first frame, without an idle poll.
                    let mut timeout = if waiting.recv().is_ok() {
                        Duration::from_millis(50)
                    } else {
                        Duration::ZERO
                    };
                    // Normally just the initial label. Bound both bytes and
                    // message count even if the question stays open indefinitely.
                    let mut remaining = 1024 * 1024;
                    let mut ignored = 0;
                    loop {
                        match transport.recv(timeout)? {
                            Some(Incoming::Closed) => return Err(closed(transport.close_reason())),
                            Some(Incoming::Text(text)) => {
                                if pending.len() >= 64 || text.len() > remaining {
                                    return Err("too much data while waiting for consent".into());
                                }
                                remaining -= text.len();
                                pending.push_back(text);
                            }
                            // Only buffered data remains after the decision. A label
                            // can precede a close. Bound unused audio during this drain.
                            Some(Incoming::Binary(_)) if timeout.is_zero() => {
                                ignored += 1;
                                if ignored > 64 {
                                    return Err("too much data while waiting for consent".into());
                                }
                            }
                            None if timeout.is_zero() => return Ok(()),
                            Some(Incoming::Binary(_)) | None => {}
                        }
                        if !timeout.is_zero()
                            && matches!(waiting.try_recv(), Err(std::sync::mpsc::TryRecvError::Disconnected))
                        {
                            timeout = Duration::ZERO;
                        }
                    }
                })
                .map_err(|e| format!("cannot start consent reader: {e}"))?;
            let decision = ask(&|| {
                let _ = prompt.send(());
            });
            drop(prompt);
            decision.and(reader.join().expect("consent reader panicked"))
        })
    }

    /// Receive and handle at most one message, and carry on after a `wait`
    /// that is over. Returns early when a `wait` ends before `timeout`.
    pub fn pump(&mut self, timeout: Duration) -> Result<Option<BrainEvent>, String> {
        let left = |t: Instant| t.saturating_duration_since(Instant::now());
        let timeout = self.wake.map_or(timeout, |t| timeout.min(left(t)));
        let incoming = match self.pending.pop_front() {
            Some(text) => Some(Incoming::Text(text)),
            None => self.t.recv(timeout)?,
        };
        let text = match incoming {
            // Only when nothing has arrived: a stop already sent comes first.
            None => return self.run_queue().map(|_| None),
            Some(Incoming::Binary(_)) => return Ok(None), // agent voice: not in this skeleton
            Some(Incoming::Closed) => return Err(closed(self.t.close_reason())),
            Some(Incoming::Text(t)) => t,
        };
        let event = BrainEvent::parse(&text)?;
        self.handle(&event)?;
        Ok(Some(event))
    }

    fn handle(&mut self, event: &BrainEvent) -> Result<(), String> {
        match event {
            BrainEvent::SessionCreated(c) => self.session = Some(c.session.clone()),
            BrainEvent::Label(l) => {
                if matches!(l.label.as_str(), "Paused" | "Listening") {
                    // The task ended. As on macOS, what is left never runs and
                    // nothing stays held; the brain forgets its holds here too.
                    self.queue.clear();
                    self.wake = None;
                    self.release_input();
                }
                self.labels.push(l.label.clone());
            }
            BrainEvent::Say(s) => self.said.push(s.text.clone()),
            BrainEvent::Error(e) => self.log.push(format!("brain error {}: {}", e.code, e.message)),
            BrainEvent::Commands(c) => {
                self.queue.extend(c.cmds.iter().cloned());
                self.run_queue()?;
            }
            BrainEvent::ConfirmRequest(r) => {
                let approved = self.cfg.confirm == ConfirmPolicy::Approve && !self.stopped;
                self.log.push(format!("confirm {:?}: {}", approved, r.summary));
                self.send(
                    ev::CONFIRM_REPLY,
                    &ConfirmReply {
                        confirm_id: r.confirm_id.clone(),
                        approved,
                    },
                )?;
            }
            BrainEvent::AxQuery(_) if self.sharing_stopped()? => return Ok(()),
            BrainEvent::AxQuery(q) => {
                // A directory query cannot be satisfied by a general AX tree.
                let directory = q.directory_frame.is_some()
                    || q.directory_names.is_some()
                    || q.directory_side.is_some()
                    || q.directory_app.is_some()
                    || q.directory_token.is_some()
                    || q.directory_gesture.is_some();
                if let Some(id) = &q.open_cmd_id {
                    // Never fall through to a control-tree read on a missing or stale receipt.
                    let state = if self.last_open_id.as_ref() == Some(id)
                        && !directory
                        && !self.stopped
                        && self.cfg.platform.as_deref() == Some("windows")
                        && self.cfg.owner_token.is_some()
                        && self.cfg.mode == Mode::Drive
                        && self.cfg.drive_consent
                        && matches!(self.cfg.scope, CaptureScope::FullScreen { .. })
                        && self.b.capture.verify_display().is_ok()
                    {
                        self.b.input.open_state()
                    } else {
                        "unknown"
                    };
                    return self.send(
                        ev::AX_RESULT,
                        &AxResult {
                            query_id: q.query_id.clone(),
                            open_state: Some(state.into()),
                            controls_table: None,
                            directory_options: None,
                            directory_status: None,
                            directory_token: None,
                            app: None,
                            elements: vec![],
                            windows: vec![],
                            frame: None,
                        },
                    );
                }
                let binding = self.binding();
                let mapping = if directory {
                    None
                } else {
                    self.frames.back().map(|(_, m)| *m)
                };
                let frame = mapping.map(|m| m.frame);
                let inspection = if let Some(m) = mapping
                    && (binding.is_some()
                        || (self.cfg.platform.as_deref() == Some("windows")
                            && self.cfg.owner_token.is_some()
                            && self.cfg.mode == Mode::Drive
                            && self.cfg.drive_consent))
                {
                    self.b.capture.verify_display()?;
                    self.b.ax.inspect(binding, m.region, m.frame).unwrap_or_default()
                } else {
                    Default::default()
                };
                let app = match &self.cfg.scope {
                    CaptureScope::Private { name, .. } => Some(name.clone()),
                    CaptureScope::FullScreen { .. } => None,
                };
                if self.sharing_stopped()? {
                    return Ok(());
                }
                self.send(
                    ev::AX_RESULT,
                    &AxResult {
                        controls_table: None,
                        directory_options: None,
                        directory_status: None,
                        directory_token: None,
                        open_state: None,
                        query_id: q.query_id.clone(),
                        app,
                        elements: inspection.elements,
                        windows: inspection.windows,
                        frame,
                    },
                )?;
            }
            BrainEvent::TaskUpdated(_) | BrainEvent::Other(_) => {}
        }
        Ok(())
    }

    /// Run queued commands up to a `wait` that is not over, and send their
    /// results. It never sleeps: frames, queries and stop go on meanwhile.
    fn run_queue(&mut self) -> Result<(), String> {
        while let Some(c) = self.queue.front().cloned() {
            // The user moves first: a takeover or Esc twice since the last
            // command NACKs the rest, which then never run.
            if self.poll_user()? != Decision::Ignore {
                break;
            }
            if c.single_window.is_none()
                && let Ok(Line::Wait { ms }) = lines::parse(&c.line)
                && !self.stopped
            {
                let now = Instant::now();
                if now < *self.wake.get_or_insert(now + Duration::from_millis(ms)) {
                    break;
                }
                self.wake = None;
            }
            let result = self.execute(&c);
            self.finished.push(result);
            self.queue.pop_front();
        }
        self.send_results()
    }

    fn send_results(&mut self) -> Result<(), String> {
        if self.finished.is_empty() {
            return Ok(());
        }
        let results = std::mem::take(&mut self.finished);
        self.results.extend(results.iter().cloned());
        self.send(ev::COMMAND_RESULTS, &CommandResults { results })
    }

    fn execute(&mut self, c: &WireCommand) -> CommandResult {
        #[cfg(windows)]
        let trace = crate::timing::begin(&c.cmd_id);
        let outcome = self.run(c);
        let at = self.now();
        #[cfg(windows)]
        if let Some(start) = trace {
            crate::timing::finish(&c.cmd_id, start, outcome.is_ok());
        }
        match outcome {
            Ok(observed) => CommandResult {
                cmd_id: c.cmd_id.clone(),
                ok: true,
                at,
                error: None,
                observed: Some(observed),
            },
            Err(error) => CommandResult {
                cmd_id: c.cmd_id.clone(),
                ok: false,
                at,
                error: Some(error),
                observed: None,
            },
        }
    }

    fn run(&mut self, c: &WireCommand) -> Result<Value, String> {
        if (c.open_folder.is_some()
            && (self.cfg.platform.as_deref() != Some("windows")
                || self.binding().is_none()
                || c.element.is_some()
                || c.single_window.is_some()
                || c.after_click.is_some()
                || !self.b.input.held().is_empty()))
            || (c.single_window.is_some()
                && (!self.b.input.supports_guarded_keys()
                    || c.single_window != Some(Value::Bool(true))
                    || c.mode != Some(Mode::Background)
                    || self.cfg.mode != Mode::Background
                    || self.binding().is_none()
                    || c.frame_seq != Some(self.seq)
                    || c.seq.is_some_and(|s| s != self.seq)
                    || c.target.is_some()
                    || c.element.is_some()
                    || c.after_click.is_some()
                    || !self.b.input.held().is_empty()))
        {
            return Err("stale_target".into());
        }
        if c.after_click.is_some() {
            // This backend cannot prove which AX field received the click.
            return Err("focus_unverified".into());
        }
        if self.stopped {
            return Err("bad_command: stopped by the user".into());
        }
        let line = lines::parse(&c.line).map_err(|e| format!("bad_command: {e}"))?;
        if c.single_window.is_some()
            && !matches!(&line, Line::Press{keys} if keys.len()==1 && matches!(keys[0].as_str(),"left"|"right"|"up"|"down"))
        {
            return Err("stale_target".into());
        }
        if c.open_folder.is_some()
            && !matches!(
                &line,
                Line::Double { .. }
                    | Line::Click {
                        button: lines::Button::Left,
                        count: 2,
                        ..
                    }
            )
        {
            return Err("stale_target".into());
        }
        if !line.posts_input() {
            return Ok(json!({ "via": "noop" }));
        }
        let target = self.binding();
        self.b.capture.verify_display()?;
        let can_bind = target.is_some() || (self.cfg.owner_token.is_some() && self.b.input.screen_background());
        safety::check_mode(self.cfg.mode, c.mode, self.cfg.drive_consent, can_bind)?;
        if line.is_element() || c.open_folder.is_some() {
            return self.run_element(c, &line);
        }
        if matches!(&line, Line::Release { key } if key == "all") {
            if self.cfg.mode == Mode::DryRun {
                return Ok(json!({ "via": "dry-run", "planned": ["release all"] }));
            }
            // The brain's own `release all` ends a drag where the pointer is.
            let released = self.release(false);
            return Ok(json!({ "via": "hid-events", "released": released }));
        }
        if let Line::Open { target } = &line {
            self.last_open_id = None;
            let receipt = self.open(target)?;
            if receipt.get("via").and_then(Value::as_str) == Some("windows-app") {
                self.last_open_id = Some(c.cmd_id.clone());
            }
            return Ok(receipt);
        }
        let seq = c.frame_seq.or(c.seq).ok_or("no_frame_mapping")?;
        let mapping = self
            .frames
            .iter()
            .find(|(s, _)| *s == seq)
            .map(|(_, m)| *m)
            .ok_or("no_frame_mapping")?;
        let events = plan::plan(&line, &mapping)?;
        // Resolve standalone releases only. A complete click or drag owns its paired up event.
        let events = if let [plan::PlannedEvent::MouseUp { button }] = events.as_slice() {
            let bare = lines::bare_mouse_release(&c.line);
            match self.cfg.mode {
                Mode::Drive => {
                    let Some(button) = self.held_button((!bare).then_some(*button))? else {
                        return Ok(json!({ "via": "noop" }));
                    };
                    vec![plan::PlannedEvent::MouseUp { button }]
                }
                Mode::DryRun if bare => return Ok(json!({ "via": "dry-run", "planned": ["release mouse"] })),
                _ if bare => return Err("bad_command: release mouse needs a held button".into()),
                _ => events,
            }
        } else {
            events
        };
        if let Some((x, y)) = events.iter().rev().find_map(|event| match event {
            plan::PlannedEvent::MouseMove { x, y } => Some((*x, *y)),
            _ => None,
        }) {
            self.show_pointer(x, y);
        }
        if self.cfg.mode == Mode::DryRun {
            let planned: Vec<String> = events.iter().map(ToString::to_string).collect();
            return Ok(json!({ "via": "dry-run", "planned": planned }));
        }
        if c.single_window.is_some() {
            let via = self.b.input.guarded_arrow(&events, target.ok_or("stale_target")?)?;
            return Ok(json!({"via":via}));
        }
        match self.b.input.post(&events, self.cfg.mode, target) {
            Ok(via) => Ok(json!({ "via": via })),
            Err(e) => {
                // Part of the events may have gone out: let go of anything
                // the agent still holds before reporting the failure.
                let released = self.release_input();
                if !released.is_empty() {
                    self.log.push(format!("released after a failed post: {released:?}"));
                }
                if self.cfg.platform.as_deref() == Some("windows")
                    && self.cfg.mode == Mode::Background
                    && e == "off_target_window"
                    && let Some(hint) = refusal_hint(&events)
                {
                    self.refusals.push(InputRefusal {
                        cmd_id: c.cmd_id.clone(),
                        hint,
                    });
                }
                Err(e)
            }
        }
        .inspect(|_| self.note_posted_buttons(&events))
    }

    /// Some backends report nothing or only "mouse". Only use local evidence
    /// for those. A specific report supersedes any earlier fallback.
    fn button_report(&mut self) -> Option<Vec<String>> {
        let names = self.b.input.held();
        if names.is_empty()
            || (names.iter().any(|key| key == "mouse") && !names.iter().any(|key| plan::mouse_button(key).is_some()))
        {
            return None;
        }
        self.unreported_buttons.clear();
        Some(names)
    }

    fn held_button(&mut self, requested: Option<lines::Button>) -> Result<Option<lines::Button>, String> {
        let held = self.button_report().unwrap_or_else(|| self.unreported_buttons.names());
        let mut buttons = held
            .iter()
            .filter_map(|key| plan::mouse_button(key))
            .filter(|b| requested.is_none_or(|r| *b == r));
        let first = buttons.next();
        if buttons.next().is_some() {
            return Err("bad_command: multiple mouse buttons held, specify which to release".into());
        }
        Ok(first)
    }

    fn note_posted_buttons(&mut self, events: &[plan::PlannedEvent]) {
        if self.cfg.mode != Mode::Drive {
            return;
        }
        if let [down @ plan::PlannedEvent::MouseDown { .. }] = events
            && self.button_report().is_none()
        {
            self.unreported_buttons.apply(down);
        }
        if !self.unreported_buttons.is_empty() {
            for event in events {
                if matches!(event, plan::PlannedEvent::MouseUp { .. }) {
                    self.unreported_buttons.apply(event);
                }
            }
        }
    }

    /// Let go of every key and button the agent holds (drive mode), as a stop
    /// does: a held mouse button goes back to where it went down first.
    /// Returns the names released; a failure is logged, never fatal.
    pub fn release_input(&mut self) -> Vec<String> {
        self.release(true)
    }

    fn release(&mut self, back: bool) -> Vec<String> {
        self.unreported_buttons.clear();
        if self.cfg.mode.posts_nothing() {
            return Vec::new();
        }
        let res = if back {
            self.b.input.let_go()
        } else {
            self.b.input.release_all()
        };
        match res {
            Ok(names) => names,
            Err(e) => {
                self.log.push(format!("release failed: {e}"));
                Vec::new()
            }
        }
    }

    /// The OS user-input monitor, polled between brain messages and before
    /// every command.
    pub fn set_user_monitor(&mut self, monitor: UserMonitor) {
        self.monitor = Some(monitor);
    }

    /// Feed everything the user did since the last poll to the session.
    /// Returns the strongest decision (KillAll over Interrupt over Ignore).
    pub fn poll_user(&mut self) -> Result<Decision, String> {
        let events = match self.monitor.as_mut() {
            Some(m) => m(),
            None => return Ok(Decision::Ignore),
        };
        let mut strongest = Decision::Ignore;
        for e in events {
            match self.on_user_event(e)? {
                Decision::KillAll => strongest = Decision::KillAll,
                Decision::Interrupt if strongest == Decision::Ignore => strongest = Decision::Interrupt,
                _ => {}
            }
        }
        Ok(strongest)
    }

    fn show_pointer(&self, x: f64, y: f64) {
        if self.cfg.owner_token.is_some() && std::env::var("STARDIVE_SHOW_POINTER").as_deref() == Ok("1") {
            eprintln!("SDPOINT {}", json!({"x": x, "y": y}));
        }
    }

    /// `open "name"`: no input events. A session with a target app opens only
    /// that app in dry-run. A native activation must not escape a private binding.
    fn open(&mut self, name: &str) -> Result<Value, String> {
        let app = |s: &str| s.trim().to_lowercase().trim_end_matches(".exe").to_string();
        if let CaptureScope::Private { name: target, .. } = &self.cfg.scope
            && app(name) != app(target)
        {
            return Err("off_target_app".into());
        }
        if self.cfg.mode == Mode::DryRun {
            return Ok(json!({ "via": "dry-run", "planned": ["open"] }));
        }
        if self.cfg.mode == Mode::Drive
            && self.cfg.drive_consent
            && self.cfg.platform.as_deref() == Some("windows")
            && self.cfg.owner_token.is_some()
            && matches!(self.cfg.scope, CaptureScope::FullScreen { .. })
            && self.b.input.held().is_empty()
        {
            self.b.input.open_app(name)?;
            return Ok(json!({"via":"windows-app","open":"app","opened_app":name}));
        }
        Err("bad_command: this client cannot open apps or folders yet".into())
    }

    fn run_element(&mut self, c: &WireCommand, line: &Line) -> Result<Value, String> {
        let target = self.binding().ok_or("no_target_app")?;
        let r = c
            .element
            .as_ref()
            .or(c.open_folder.as_ref())
            .ok_or("bad_command: element line without a table")?;
        let n = match line {
            Line::PressElement { n } | Line::TypeElement { n, .. } | Line::FocusElement { n } => *n,
            Line::Double { .. } | Line::Click { .. } if c.open_folder.is_some() => r.n,
            _ => unreachable!(),
        };
        if n != r.n {
            return Err("bad_command: element id differs from the table reference".into());
        }
        let sent = self.tables.iter().find(|t| t.name == r.table).ok_or("stale_target")?;
        let table = &sent.rows;
        let index = table.iter().position(|e| e.n == Some(n)).ok_or("stale_target")?;
        let el = &table[index];
        // Re-read: the element must still be there with the same role, name and frame.
        let m = self.frames.back().map(|(_, m)| *m).ok_or("no_frame_mapping")?;
        let tree = self.b.ax.tree(target, m.region, m.frame)?;
        let (now, truncated) = privacy::element_table(&tree, target, m.frame);
        if let Line::Double { x, y } | Line::Click { x, y, .. } = line
            && (truncated
                || c.target.as_ref().is_none_or(|p| {
                    p.x != *x as f64 || p.y != *y as f64 || p.display != Some(self.cfg.scope.display())
                })
                || el.role != "row"
                || *x < el.x
                || *x >= el.x + el.w
                || *y < el.y
                || *y >= el.y + el.h
                || now.iter().any(|e| e.dialog.is_some())
                || now.iter().filter(|e| e.role == "row" && e.title == el.title).count() != 1)
        {
            return Err("stale_target".into());
        }
        let same = |e: &AxElement| {
            e.role == el.role
                && e.window == el.window
                && (
                    e.title.as_ref(),
                    e.label.as_ref(),
                    e.placeholder.as_ref(),
                    e.id.as_ref(),
                ) == (
                    el.title.as_ref(),
                    el.label.as_ref(),
                    el.placeholder.as_ref(),
                    el.id.as_ref(),
                )
                && (e.x - el.x).abs() <= 1
                && (e.y - el.y).abs() <= 1
                && (e.w - el.w).abs() <= 1
                && (e.h - el.h).abs() <= 1
        };
        let mut live = now.into_iter().filter(same);
        let current = live.next().ok_or("stale_target")?;
        // A row has to name one control. Twins with the same role, names and
        // frame cannot be told apart, in the table the planner read or on
        // this re-read, so the line is refused before anything is acted on.
        if live.next().is_some() || table.iter().filter(|e| same(e)).count() > 1 {
            return Err("off_target_element: more than one element matches".into());
        }
        let source = &sent.sources[index];
        if *source == ElementSource::Ambiguous || *source != self.b.ax.element_source(&current) {
            return Err("stale_target".into());
        }
        let action = match line {
            // A recycled control can have the same name and bounds in a different row.
            _ if el.local_row.is_some() && el.local_row != current.local_row => return Err("stale_target".into()),
            Line::PressElement { .. } | Line::Double { .. } | Line::Click { .. } => AxAction::Press,
            Line::FocusElement { .. } => AxAction::Focus,
            Line::TypeElement { text, .. } => AxAction::Insert(text.clone()),
            _ => unreachable!(),
        };
        // An OK button can keep its name and bounds while the question changes.
        if current.dialog != el.dialog {
            return Err("stale_target".into());
        }
        if current.enabled == Some(false) && action != AxAction::Focus {
            return Err("element_disabled".into());
        }
        // An insert depends on the text the planner saw, even if the field stayed in place.
        if matches!(action, AxAction::Insert(_)) && el.value.is_some() && el.value != current.value {
            return Err("stale_target".into());
        }
        // Background mode must not steal foreground focus (#747): a Focus
        // action (or Press on a text field, which focuses) is refused
        // recoverably so the planner can use coordinates or ask for Drive.
        // Dry-run above already planned it without posting anything.
        if self.cfg.mode == Mode::Background
            && (matches!(action, AxAction::Focus)
                || (matches!(action, AxAction::Press)
                    && matches!(current.role.as_str(), "field" | "combobox" | "document")))
        {
            return Err(
                "background_focus: focusing would steal the foreground in Background mode; use coordinates or Drive mode"
                    .into(),
            );
        }
        let read_back = json!({ "role": current.role, "title": current.title, "label": current.label });
        if let Ok((x, y)) = m.to_global(current.x + current.w / 2, current.y + current.h / 2) {
            self.show_pointer(x, y);
        }
        if self.cfg.mode == Mode::DryRun {
            let verb = match action {
                AxAction::Press => "press",
                AxAction::Focus => "focus",
                AxAction::Insert(_) => "insert",
            };
            return Ok(json!({ "via": "dry-run", "planned": [format!("ax {verb} #{n}")], "element": read_back }));
        }
        let via = if c.open_folder.is_some() {
            self.b.ax.open_folder(target, &current)?
        } else {
            self.b.ax.act(target, &current, &action)?
        };
        Ok(json!({ "via": via, "element": read_back }))
    }

    /// Feed one user input event from the OS monitor. Esc twice stops the
    /// session for good; other user input NACKs what is in flight.
    ///
    /// Takeover follows the macOS client: it applies while commands are in
    /// flight or the agent holds a key or button, and not in background or
    /// guide mode (the user keeps working elsewhere there). Esc twice applies
    /// in every mode. Both let go of whatever the agent holds.
    pub fn on_user_event(&mut self, e: UserEvent) -> Result<Decision, String> {
        let interrupts = !matches!(self.cfg.mode, Mode::Background | Mode::Guide);
        let busy = interrupts
            && (!self.queue.is_empty() || !self.b.input.held().is_empty() || !self.unreported_buttons.is_empty());
        let d = self.arbiter.observe(e, busy);
        let scope = match d {
            Decision::Ignore => return Ok(d),
            Decision::Interrupt => NackScope::UserInput,
            Decision::KillAll => {
                self.stopped = true;
                NackScope::Escape
            }
        };
        let released = self.release_input();
        self.wake = None;
        let cmd_ids: Vec<String> = self.queue.drain(..).map(|c| c.cmd_id).collect();
        let at = self.now();
        self.finished.extend(cmd_ids.iter().map(|id| CommandResult {
            cmd_id: id.clone(),
            ok: false,
            at,
            error: Some("bad_command: interrupted by the user".into()),
            observed: None,
        }));
        let nack = InputNack {
            scope,
            cmd_ids,
            released,
        };
        self.send(ev::INPUT_NACK, &nack)?;
        self.send_results()?;
        Ok(d)
    }

    /// `client.state` with the pointer and held keys. `frontmost` is the
    /// frontmost app instance; only the target's name is ever sent.
    pub fn send_state(
        &mut self,
        held: Vec<String>,
        pointer: Point,
        frontmost: Option<TargetBinding>,
    ) -> Result<(), String> {
        let state = ClientState {
            held,
            frontmost_app: privacy::frontmost_for_wire(frontmost, &self.cfg.scope),
            pointer,
            drive_consent: (self.cfg.mode == Mode::Drive).then_some(self.cfg.drive_consent),
        };
        self.send(ev::CLIENT_STATE, &state)
    }

    /// The CLI prints these once at exit, after releasing input.
    pub fn refusal_hints(&self) -> impl Iterator<Item = String> + '_ {
        self.refusals.iter().map(|r| format!("{}: {}", r.cmd_id, r.hint))
    }
}

/// Exit, an error or a panic: never leave a key or button down.
impl<T: Transport> Drop for Client<T> {
    fn drop(&mut self) {
        let _ = self.release_input();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::fakes::{self, FakeHandles};
    use crate::transport::{MemTransport, mem_pair};

    #[test]
    fn desktop_live_routes_send_exact_start_and_stop() {
        let (mut client, mut peer, _) = background();
        assert!(client.start_seed_live("qwen-direct").is_err());
        for (route, provider, speak) in [
            ("Raixis-Qwen", "raixis-realtime:qwen3.8-omni-flash-realtime", false),
            ("Raixis-Realtime", "raixis-realtime:1.3.0.0", true),
            ("Raixis-Live", "raixis:doubao-seed-2-2-turbo", false),
            ("Seed-Realtime", "seed-realtime:1.3.0.0", true),
        ] {
            client.start_seed_live(route).unwrap();
            client.stop_seed_live().unwrap();
            for (event, data) in [
                ("live.start", json!({"provider":provider,"speak":speak})),
                ("live.stop", json!({})),
            ] {
                let Some(Incoming::Text(line)) = peer.recv(Duration::ZERO).unwrap() else {
                    panic!("missing {event}");
                };
                let message: Value = serde_json::from_str(&line).unwrap();
                assert_eq!(message["type"], event);
                assert_eq!(message["data"], data);
            }
        }
        assert!(peer.recv(Duration::ZERO).unwrap().is_none());
    }

    #[test]
    fn a_close_behind_a_queued_label_still_prevents_capture() {
        for ask in [true, false] {
            let (wire, mut peer) = crate::transport::mem_pair();
            let (backends, handles) = crate::fakes::backends(None);
            let mut client = Client::new(ClientConfig::new("fixture"), wire, backends);
            peer.send_text(encode(
                ev::LABEL_UPDATED,
                Some("s"),
                0.0,
                1,
                &json!({"label":"Listening"}),
            ))
            .unwrap();
            drop(peer);
            let outcome = client.during_consent(|prompt| {
                if ask {
                    prompt();
                }
                Ok(())
            });
            assert_eq!(outcome.unwrap_err(), "brain closed the session");
            assert!(client.labels.is_empty());
            assert_eq!(*handles.grabs.borrow(), 0);
        }
    }

    #[test]
    fn a_refusal_hint_needs_one_unambiguous_input_family() {
        use crate::lines::parse;
        use crate::plan::plan;
        let m = Mapping {
            region: [0.0, 0.0, 10.0, 10.0],
            frame: [10, 10],
        };
        let planned = |l: &str| plan(&parse(l).unwrap(), &m).unwrap();
        assert_eq!(refusal_hint(&planned("click 1 1")), Some(POINTER_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned(r#"type "x""#)), Some(KEYBOARD_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned("press a")), Some(KEYBOARD_REFUSAL_HINT));
        assert_eq!(refusal_hint(&planned("wait 10")), None, "sleeps only");
        assert_eq!(refusal_hint(&[]), None, "nothing to post");
        let mixed = [planned("click 1 1"), planned("press a")].concat();
        assert_eq!(refusal_hint(&mixed), None, "both families: no guess");
    }

    const APP: TargetBinding = TargetBinding { pid: 7, start_time: 1 };

    /// The Save button of one of the app's windows. All of them look alike.
    fn save(window: Option<i64>) -> privacy::AxNode {
        privacy::AxNode {
            role: "button".into(),
            title: Some("Save".into()),
            enabled: true,
            owner: Some(APP),
            rect: [600, 300, 80, 30],
            window,
            ..Default::default()
        }
    }

    fn press(table: &str) -> WireCommand {
        serde_json::from_value(json!({
            "cmd_id": "c1", "line": "press #1", "frame_seq": 1, "mode": "background",
            "element": {"table": table, "n": 1}
        }))
        .unwrap()
    }

    fn background() -> (Client<MemTransport>, MemTransport, FakeHandles) {
        let (end, brain) = mem_pair();
        let (backends, h) = fakes::backends(Some(APP));
        let mut cfg = ClientConfig::new("freefall-test/0.1");
        cfg.mode = Mode::Background;
        cfg.scope = CaptureScope::Private {
            display: 1,
            binding: APP,
            name: "FixtureApp".into(),
        };
        (Client::new(cfg, end, backends), brain, h)
    }

    #[test]
    fn a_numbered_press_stays_in_the_window_it_was_planned_for() {
        const A: Option<i64> = Some(0xA0);
        const B: Option<i64> = Some(0xB0);
        for (planned, now, pressed) in [
            (A, vec![A], true),
            // The window closed or was minimized; another one is behind it.
            (A, vec![B], false),
            (A, vec![], false),
            // Both are open, whichever is in front.
            (A, vec![A, B], true),
            (A, vec![B, A], true),
            // A backend that does not know the window works as before.
            (None, vec![None], true),
        ] {
            let (mut c, _brain, h) = background();
            h.tree.borrow_mut().push(save(planned));
            assert!(c.capture_once().unwrap());
            *h.tree.borrow_mut() = now.iter().copied().map(save).collect();
            let r = c.run(&press("t1")).map(|v| v["via"].clone());
            let want = if pressed {
                Ok(json!("ax-press"))
            } else {
                Err("stale_target".to_string())
            };
            assert_eq!(r, want, "{planned:?} -> {now:?}");
            assert_eq!(h.acted.borrow().len(), usize::from(pressed));
        }
    }

    #[test]
    fn a_lookalike_window_gets_its_own_table_and_its_handle_stays_local() {
        let (mut c, mut brain, h) = background();
        let mut tables = Vec::new();
        for window in [0xA0, 0xA0, 0xB0] {
            *h.tree.borrow_mut() = vec![save(Some(window))];
            assert!(c.capture_once().unwrap());
            while let Some(message) = brain.recv(Duration::ZERO).unwrap() {
                let Incoming::Text(text) = message else { continue };
                let event: Value = serde_json::from_str(&text).unwrap();
                if event["type"] == ev::AX_ELEMENTS {
                    tables.push(event["data"].clone());
                }
            }
        }
        // Reusing the first table would refuse every press in the window now shown.
        assert_eq!([0, 1, 2].map(|i| tables[i]["table"].clone()), ["t1", "t1", "t2"]);
        assert_eq!(tables[1]["unchanged"], true);
        assert!(c.run(&press("t2")).is_ok());
        assert_eq!(tables[0]["elements"], tables[2]["elements"]);
        assert_eq!(tables[0]["elements"][0].get("window"), None, "never sent");
    }
}
