//! One client session with the brain: send frames and element tables, run the
//! brain's commands through the mode gate, answer confirmations and queries.
//!
//! Defaults: drive (foreground) mode, full-screen capture unless the user picks
//! Private mode, confirmations denied by a client without UI, Esc twice stops everything.

mod annotations;
#[cfg(test)]
mod feature_tests;
use std::collections::VecDeque;
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde::Serialize;
use serde_json::{Value, json};

use crate::ax_guard::{self, LocalRiskDecision};
use crate::backend::{AxAction, Backends, BoundText, ElementSource, FrameCaptureTime, SampleResult};
use crate::final_gate::{ActionReviewContext, FinalReviewGate, FinalReviewVetoGate};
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
    pub confirm: ConfirmPolicy,
    /// Aligned with macOS `SessionConfig.confirmations`: enables Gate 4 local
    /// 50 ms UIA high-risk review and destructive key-chord interception.
    pub confirm_risky: bool,
    /// Optional `confirmations` flag sent in `session.create` (only honored by
    /// the brain when `owner_token` proves ownership).
    pub confirmations: Option<bool>,
    /// Advertise `"live"` and `"voice.out"` capabilities in `session.create`.
    pub advertise_live: bool,
    /// Advertise `"ui.surface.v1"` (ephemeral island micro-surfaces) in `session.create`.
    pub advertise_ui_surface: bool,
    /// Advertise `"ui.pinned.v1"` (top-right pinned desktop widgets) in `session.create`.
    pub advertise_ui_pinned: bool,
    /// Render native overlay pointer/glass-cursor/ripple feedback for pointer actions.
    pub pointer_visual: bool,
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
            mode: Mode::Drive,
            scope: CaptureScope::FullScreen { display: 1 },
            confirm: ConfirmPolicy::Deny,
            confirm_risky: true,
            confirmations: None,
            advertise_live: false,
            advertise_ui_surface: false,
            advertise_ui_pinned: false,
            pointer_visual: false,
            platform: platform_of(client_name).map(str::to_string),
            owner_token: None,
        }
    }
}

/// Streaming downlink audio sink for `MediaKind::VoiceOut` (kind 3, 24 kHz mono PCM16LE).
pub trait VoiceOutput: Send {
    fn push_pcm16(&mut self, ts: f64, seq: u32, pcm: &[u8]);
    fn flush(&mut self);
}

/// Maximum Unicode scalar count accepted by `memory.set` in the wire schema.
const MAX_MEMORY_CHARS: usize = 2000;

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

// Retain enough lightweight (seq, Mapping) entries (~48 B each) to cover slow
// HTTP planner turns (10-30 s) and multi-click batches without evicting the
// source frame's coordinate mapping mid-turn.
const KEEP_FRAMES: usize = 128;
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

fn parse_private_click_seq(value: &Value) -> Option<u32> {
    value.as_u64().and_then(|v| u32::try_from(v).ok()).filter(|&s| s >= 1)
}

fn is_canonical_left_click(raw: &str, line: &Line) -> bool {
    matches!(
        line,
        Line::Click {
            x,
            y,
            button: lines::Button::Left,
            count: 1,
        } if *x >= 0 && *y >= 0 && raw == format!("click {x} {y}")
    )
}

fn valid_text_caret(caret: [u32; 4], frame: [u32; 2]) -> bool {
    let [x, y, w, h] = caret;
    let [fw, fh] = frame;
    (1..=4).contains(&w)
        && (1..=128).contains(&h)
        && x.checked_add(w).is_some_and(|r| r <= fw)
        && y.checked_add(h).is_some_and(|b| b <= fh)
}

struct BoundField {
    cmd_id: String,
    click_seq: u32,
    target: TargetBinding,
    display: u32,
    mapping: Mapping,
    keep: [f64; 4],
    post_chain_started: bool,
    text: Box<dyn BoundText>,
}

enum BoundTextSlot {
    Active(BoundField),
    Lost,
}

fn single_window_captured_at(
    started: Instant,
    grab_started: Instant,
    post_grab: Instant,
    reported: FrameCaptureTime,
) -> f64 {
    let pre_grab = grab_started.saturating_duration_since(started).as_secs_f64();
    match reported {
        FrameCaptureTime::Unsupported => pre_grab,
        FrameCaptureTime::Unavailable => 0.0,
        FrameCaptureTime::Known(at) if at > post_grab => 0.0,
        FrameCaptureTime::Known(at) => at.min(grab_started).saturating_duration_since(started).as_secs_f64(),
    }
}

fn command_ack_at(
    started: Instant,
    pre_run: Instant,
    post_run: Instant,
    input_posted: Option<Instant>,
    ax_posted: Option<Instant>,
) -> f64 {
    let at = match (input_posted, ax_posted) {
        (Some(t), None) | (None, Some(t)) if t >= pre_run && t <= post_run => t,
        _ => post_run,
    };
    at.saturating_duration_since(started).as_secs_f64()
}

#[derive(Clone, Copy)]
struct PrivateChain {
    first_seq: u32,
    last_seq: u32,
    target: TargetBinding,
    display: u32,
    mapping: Mapping,
    keep: [f64; 4],
    table_serial: u32,
}

struct SentTable {
    name: String,
    rows: Vec<AxElement>,
    size: [u32; 2],
    truncated: bool,
    sources: Vec<ElementSource>,
}

// One outstanding authorization per connection. No UIA text or draft leaves the device.
struct LocalReview {
    id: String,
    token: String,
    summary: &'static str,
    line: String,
    epoch: Option<u64>,
    held: Vec<String>,
    mapping: Mapping,
    point: Option<(i32, i32)>,
    stamp: Vec<u8>,
    last_interrupt: f64,
    deadline: Instant,
    checked: Instant,
    shown: bool,
    approved: bool,
}

pub struct Client<T: Transport> {
    review: Option<LocalReview>,
    pub cfg: ClientConfig,
    t: T,
    /// Brain messages read for keepalive, in wire order, until consent is granted.
    pending: VecDeque<String>,
    b: Backends,
    /// Successful button holds when the backend does not identify the button.
    unreported_buttons: plan::Held,
    // Session clock and wire epoch when the agent began holding input.
    held_since: Option<(f64, Option<u64>)>,
    started: Instant,
    ids: u64,
    pub session: Option<String>,
    seq: u32,
    frames: VecDeque<(u32, Mapping)>,
    frame_times: VecDeque<(u32, f64)>,
    final_gate: Arc<FinalReviewGate>,
    private_chain: Option<PrivateChain>,
    bound_text: Option<BoundTextSlot>,
    guard: FrameGuard,
    tables: VecDeque<SentTable>,
    table_serial: u32,
    last_open_id: Option<String>,
    last_frontmost_wire: Option<Option<String>>,
    arbiter: InputArbiter,
    /// Commands not finished yet, the running one first.
    queue: VecDeque<WireCommand>,
    /// When the `wait` at the front of the queue is over.
    wake: Option<Instant>,
    /// Results not sent yet.
    finished: Vec<CommandResult>,
    stopped: bool,
    interrupted: bool,
    seed_live: bool,
    hosted_qwen_text: bool,
    raixis_qwen_live: bool,
    private_click_owner: Option<String>,
    /// The OS user-input monitor (low-level hooks on Windows), polled between
    /// brain messages and before every command, so takeover and Esc twice
    /// fire while a batch runs.
    monitor: Option<UserMonitor>,
    /// Local-only notes (never sent to the brain or a model).
    pub log: Vec<String>,
    pub said: Vec<String>,
    pub labels: Vec<String>,
    pub results: Vec<CommandResult>,
    /// Conservative timestamp of the last real mutating action dispatch, for
    /// post-action FramePacer VIP boundary bypass.
    last_action_posted_at: Option<Instant>,
    /// Conservative capture instant of the last sent frame.
    last_frame_captured_at: Option<Instant>,
    /// Last validated `(display, CapturePlan)` used for cheap 30 FPS local
    /// sampling; `capture_once()` always recomputes live layout & windows
    /// before encoding or sending any frame.
    last_capture_plan: Option<(u32, privacy::CapturePlan)>,
    /// Local Windows diagnostics, kept separate from the session log and wire results.
    refusals: Vec<InputRefusal>,
    /// Optional in-process streaming audio sink for kind 3 (`VoiceOut`) frames.
    voice_output: Option<Box<dyn VoiceOutput>>,
    /// Total kind 3 (`VoiceOut`) binary frames dispatched to `voice_output`.
    voice_frames_received: u64,
    /// Monotonic serial for native overlay pointer animations.
    pointer_serial: u64,
}

impl<T: Transport> Client<T> {
    pub fn new(cfg: ClientConfig, t: T, mut b: Backends) -> Self {
        let guard = FrameGuard::new(&cfg.scope);
        let started = Instant::now();
        let final_gate = Arc::new(FinalReviewGate::new());
        if let Some(overlay) = b.overlay.as_mut() {
            overlay.attach_final_gate(Arc::clone(&final_gate), started);
        }
        Client {
            cfg,
            t,
            pending: VecDeque::new(),
            b,
            unreported_buttons: plan::Held::default(),
            held_since: None,
            started,
            ids: 0,
            session: None,
            seq: 0,
            frames: VecDeque::new(),
            review: None,
            frame_times: VecDeque::new(),
            final_gate,
            private_chain: None,
            bound_text: None,
            guard,
            tables: VecDeque::new(),
            table_serial: 0,
            last_open_id: None,
            last_frontmost_wire: None,
            arbiter: InputArbiter::new(),
            queue: VecDeque::new(),
            wake: None,
            finished: Vec::new(),
            stopped: false,
            interrupted: false,
            seed_live: false,
            hosted_qwen_text: false,
            raixis_qwen_live: false,
            private_click_owner: None,
            monitor: None,
            log: Vec::new(),
            said: Vec::new(),
            labels: Vec::new(),
            results: Vec::new(),
            last_action_posted_at: None,
            last_frame_captured_at: None,
            last_capture_plan: None,
            refusals: Vec::new(),
            voice_output: None,
            voice_frames_received: 0,
            pointer_serial: 0,
        }
    }

    pub fn now(&self) -> f64 {
        self.started.elapsed().as_secs_f64()
    }

    pub fn started_at(&self) -> Instant {
        self.started
    }

    pub fn final_gate(&self) -> Arc<FinalReviewGate> {
        Arc::clone(&self.final_gate)
    }

    pub fn set_final_gate(&mut self, gate: Arc<FinalReviewGate>) {
        if let Some(overlay) = self.b.overlay.as_mut() {
            overlay.attach_final_gate(Arc::clone(&gate), self.started);
        }
        self.final_gate = gate;
    }

    fn captured_ts_for(&self, seq: Option<u32>) -> Option<f64> {
        let seq = seq?;
        self.frame_times
            .iter()
            .rev()
            .find(|(s, _)| *s == seq)
            .map(|(_, ts)| *ts)
    }

    pub fn stopped(&self) -> bool {
        self.stopped
    }

    pub fn interrupted(&self) -> bool {
        self.interrupted
    }

    pub(crate) fn capture_blocked(&self) -> bool {
        self.guard.tripped().is_some()
    }

    pub fn has_pending_frame(&mut self) -> bool {
        self.b.capture.has_pending_frame()
    }

    fn sync_frontmost(&mut self) -> Result<(), String> {
        if self.binding().is_none() {
            return Ok(());
        }
        let Some(frontmost) = self.b.probe.frontmost() else {
            return Ok(());
        };
        let wire = privacy::frontmost_for_wire(frontmost, &self.cfg.scope);
        if self.last_frontmost_wire.as_ref() == Some(&wire) {
            return Ok(());
        }
        self.last_frontmost_wire = Some(wire);
        let held = self.b.input.held();
        self.send_state(held, Point { x: 0.0, y: 0.0 }, frontmost)
    }

    fn send(&mut self, kind: &str, data: &impl Serialize) -> Result<(), String> {
        self.ids += 1;
        let text = encode(kind, self.session.as_deref(), self.now(), self.ids, data);
        self.t.send_text(text)
    }

    fn send_frame_meta(&mut self, data: &FrameMeta) -> Result<(), String> {
        self.ids += 1;
        let text = encode(ev::FRAME_META, self.session.as_deref(), self.now(), self.ids, data);
        self.t.send_frame_meta(text)
    }

    pub fn transport(&self) -> &T {
        &self.t
    }

    pub fn transport_mut(&mut self) -> &mut T {
        &mut self.t
    }

    pub fn set_voice_output(&mut self, output: Box<dyn VoiceOutput>) {
        self.voice_output = Some(output);
    }

    pub fn flush_voice(&mut self) {
        if let Some(voice) = self.voice_output.as_mut() {
            voice.flush();
        }
    }

    pub fn voice_frames_received(&self) -> u64 {
        self.voice_frames_received
    }

    /// Clear stopped/interrupted state before starting a fresh task or live call
    /// on a persistent WebSocket session.
    pub fn reset_stopped_for_new_run(&mut self) {
        self.review = None;
        self.stopped = false;
        self.interrupted = false;
        self.arbiter.reset();
        self.queue.clear();
        self.wake = None;
        self.finished.clear();
    }

    pub fn set_pointer_tolerance(&mut self, value: safety::PointerTolerance) {
        self.arbiter.set_tolerance(value);
    }

    fn binding(&self) -> Option<TargetBinding> {
        self.cfg.scope.binding()
    }

    fn private_click_eligible(&self) -> bool {
        self.cfg.platform.as_deref() == Some("windows")
            && self
                .cfg
                .owner_token
                .as_deref()
                .is_some_and(|token| !token.trim().is_empty())
            && self.binding().is_some()
            && self.cfg.mode == Mode::Background
            && self.b.input.supports_private_click()
    }

    fn private_click_active(&self) -> bool {
        self.seed_live
            && self.raixis_qwen_live
            && self.private_click_eligible()
            && self.private_click_owner == self.cfg.owner_token
            && self.session.is_some()
    }

    fn bound_type_active(&self) -> bool {
        self.private_click_active() && self.b.ax.supports_bound_type()
    }

    fn reset_private_state(&mut self) {
        self.private_chain = None;
        self.bound_text = None;
        self.b.input.reset_private_frames();
    }

    fn lose_bound_text(&mut self) {
        self.bound_text = match self.bound_text.take() {
            Some(BoundTextSlot::Active(_) | BoundTextSlot::Lost) if self.bound_type_active() => {
                Some(BoundTextSlot::Lost)
            }
            _ => None,
        };
    }

    fn fail_bound_text(&mut self) {
        self.bound_text = self.bound_type_active().then_some(BoundTextSlot::Lost);
    }

    fn invalidate_private_frames(&mut self) {
        self.private_chain = None;
        self.lose_bound_text();
        self.b.input.reset_private_frames();
    }

    fn validate_bound_text(&mut self, extended_chain: bool) {
        let active = self.bound_type_active();
        let no_held = self.b.input.held().is_empty() && self.unreported_buttons.is_empty();
        let chain = self.private_chain;
        let seq = self.seq;
        let table_serial = self.table_serial;
        let Some(BoundTextSlot::Active(bound)) = &mut self.bound_text else {
            if !active {
                self.bound_text = None;
            }
            return;
        };
        let keep = active
            && no_held
            && chain.is_some_and(|chain| {
                (!bound.post_chain_started || extended_chain)
                    && chain.first_seq > bound.click_seq
                    && chain.last_seq == seq
                    && chain.target == bound.target
                    && chain.display == bound.display
                    && chain.mapping == bound.mapping
                    && chain.keep == bound.keep
                    && chain.table_serial == table_serial
            })
            && bound.text.valid();
        if keep {
            bound.post_chain_started = true;
        } else {
            self.lose_bound_text();
        }
    }

    fn capture_plan(&self, bounds: [f64; 4]) -> Result<privacy::CapturePlan, privacy::Refusal> {
        let windows = if self.bound_type_active() {
            self.b.capture.bound_capture_windows()
        } else {
            self.b.capture.windows()
        };
        privacy::plan_capture(&self.cfg.scope, bounds, &windows)
    }

    fn live_single_window(&mut self, display: u32, mapping: Mapping) -> Option<[f64; 4]> {
        self.b.capture.refresh();
        let live_plan = self
            .b
            .capture
            .verify_display()
            .ok()
            .and_then(|()| self.b.capture.display_bounds(display))
            .and_then(|bounds| self.capture_plan(bounds).ok())?;
        if live_plan.windows != Some(1) || live_plan.region != mapping.region {
            return None;
        }
        match live_plan.keep.as_deref() {
            Some([keep]) => Some(*keep),
            _ => None,
        }
    }

    /// Send `session.create` and wait for `session.created`.
    pub fn start(&mut self, timeout: Duration) -> Result<SessionCreated, String> {
        self.review = None;
        self.private_click_owner = None;
        self.raixis_qwen_live = false;
        self.interrupted = false;
        self.reset_private_state();
        let modes = vec![self.cfg.mode];
        let target_app = match &self.cfg.scope {
            CaptureScope::Private { name, .. } => Some(name.clone()),
            CaptureScope::FullScreen { .. } => None,
        };
        let advertise_private_click = self.private_click_eligible();
        let mut capabilities = vec![CAPABILITIES[0].to_string()];
        if target_app.is_some() {
            capabilities.push(CAPABILITIES[1].to_string()); // element tables need a bound target
            if self.cfg.mode == Mode::Background && self.b.input.supports_guarded_keys() {
                capabilities.push("input.single_window".into());
            }
            if advertise_private_click {
                capabilities.push("input.private_click".into());
                if self.b.ax.supports_bound_type() {
                    capabilities.push("input.bound_type".into());
                }
            }
        }
        if self.b.capture.supports_tile_grid() {
            capabilities.push("vision.tile_grid".into());
        }
        if self.cfg.platform.as_deref() == Some("windows")
            && self.cfg.mode == Mode::Drive
            && target_app.is_none()
            && self.cfg.owner_token.is_some()
            && self.b.input.supports_open_app()
        {
            capabilities.push("input.open_app".into());
        }
        if self.local_review_enabled() {
            capabilities.push("input.local_confirm".into());
        }
        if self.b.overlay.as_ref().is_some_and(|o| o.supports_norm1000()) {
            capabilities.push("ink.norm1000".into());
        }
        if self.cfg.platform.as_deref() == Some("windows") && self.b.overlay.as_ref().is_some_and(|o| o.supports_draw())
        {
            capabilities.push("draw".into());
        }
        if self.cfg.advertise_live {
            capabilities.push(CAPABILITIES[2].to_string()); // "live"
            capabilities.push(CAPABILITIES[3].to_string()); // "voice.out"
        }
        if self.cfg.advertise_ui_surface {
            capabilities.push("ui.surface.v1".into());
            if self.cfg.advertise_ui_pinned {
                capabilities.push("ui.pinned.v1".into());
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
            input_backend: self.b.input.name().into(),
            target_app,
            // The brain requires an explicit shared scope to negotiate private clicks.
            capture: advertise_private_click.then_some(brain::Capture::App),
            capabilities,
            confirmations: self.cfg.confirmations,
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
            if advertise_private_click {
                self.private_click_owner = self.cfg.owner_token.clone();
            }
            return Ok(c);
        }
        Err(format!("{NOT_OURS} (no session.created from the brain)"))
    }

    pub fn send_text(&mut self, text: &str) -> Result<(), String> {
        self.send_text_with_live_provider(text, None)
    }

    pub fn send_text_with_live_provider(&mut self, text: &str, live_provider: Option<&str>) -> Result<(), String> {
        let mut payload = json!({ "text": text });
        let provider = live_provider.map(str::trim).filter(|p| !p.is_empty());
        if let Some(provider) = provider {
            payload["live_provider"] = json!(provider);
        }
        self.send(ev::INPUT_TEXT_APPEND, &payload)?;
        self.hosted_qwen_text = provider == Some("raixis-realtime:qwen3.8-omni-flash-realtime");
        Ok(())
    }

    /// Send one raw 24 kHz mono PCM16LE microphone frame (`MediaKind::AudioIn`, kind 2).
    pub fn send_audio_pcm16(&mut self, seq: u32, pcm: &[u8]) -> Result<(), String> {
        self.t
            .send_binary(media::encode(MediaKind::AudioIn, self.now(), seq, pcm))
    }

    /// Send `memory.set` to synchronize or revoke user memory in the resident brain.
    ///
    /// Mirrors macOS `ClientSession.setMemory(_:enabled:clear:)`:
    /// - Sending `text = ""` with `enabled = None, clear = None` disables memory and
    ///   cascade-clears short-term history, `VoiceContext`, and the Skydive 4-table store.
    /// - Passing `clear = Some(true)` wipes session and managed fast-brain memory immediately
    ///   while honoring `enabled`.
    pub fn send_memory_set(&mut self, text: &str, enabled: Option<bool>, clear: Option<bool>) -> Result<(), String> {
        let capped: String = text.chars().take(MAX_MEMORY_CHARS).collect();
        let payload = brain::MemorySet {
            text: capped,
            enabled,
            clear,
        };
        self.send(ev::MEMORY_SET, &payload)
    }

    fn local_review_enabled(&self) -> bool {
        self.cfg.platform.as_deref() == Some("windows")
            && self.cfg.owner_token.is_some()
            && self.cfg.confirm == ConfirmPolicy::Defer
            && self.cfg.confirm_risky
            && self.cfg.mode == Mode::Drive
            && self.binding().is_none()
    }

    fn unchanged(&mut self, r: &LocalReview) -> bool {
        self.local_review_enabled()
            && !self.stopped
            && r.held == self.b.input.held()
            && self.final_gate.last_interrupt_ts() == r.last_interrupt
            && self.frames.back().is_some_and(|(_, m)| *m == r.mapping)
            && Instant::now() < r.deadline
            && self.b.capture.review_stamp(self.cfg.scope.display(), r.point).as_ref() == Some(&r.stamp)
            && self.final_gate.last_interrupt_ts() == r.last_interrupt
            && Instant::now() < r.deadline
    }

    pub fn review_active(&self, id: &str) -> bool {
        self.review
            .as_ref()
            .is_some_and(|r| r.id == id && r.shown && Instant::now() < r.deadline)
    }

    fn check_waiting_review(&mut self) {
        if let Some(mut r) = self.review.take() {
            if r.checked.elapsed() >= Duration::from_millis(80) {
                if !self.unchanged(&r) {
                    return;
                }
                r.checked = Instant::now();
            }
            self.review = Some(r);
        }
    }

    /// Answer a pending `confirm.request` (used when `ConfirmPolicy::Defer` is active).
    pub fn send_confirm_reply(&mut self, confirm_id: &str, approved: bool) -> Result<(), String> {
        let mut approved = approved;
        if confirm_id.starts_with("local-") {
            approved &= self.review_active(confirm_id);
            if self.review.as_ref().is_some_and(|r| r.id == confirm_id) {
                if approved {
                    if let Some(r) = &mut self.review {
                        r.approved = true;
                    }
                } else {
                    self.review = None;
                }
            }
        }
        self.send(
            ev::CONFIRM_REPLY,
            &ConfirmReply {
                confirm_id: confirm_id.to_string(),
                approved,
            },
        )
    }

    /// Forward a structured `ui.action` emitted from a declarative micro-surface.
    pub fn send_ui_action(&mut self, action: &UiAction) -> Result<(), String> {
        self.send(ev::UI_ACTION, action)
    }

    /// Ask the brain to insert `text` into the focused field through the safety gate (`answer.insert`).
    pub fn send_answer_insert(&mut self, text: &str) -> Result<(), String> {
        let trimmed: String = text.trim().chars().take(2000).collect();
        if trimmed.is_empty() {
            return Err("empty answer insert".into());
        }
        self.send(ev::ANSWER_INSERT, &brain::AnswerInsert { text: trimmed })
    }

    /// Start live voice mode over the persistent WebSocket connection.
    pub fn start_live(&mut self, provider: Option<&str>, speak: bool) -> Result<(), String> {
        let payload = brain::LiveStart {
            provider: provider.map(str::to_string),
            speak: Some(speak),
            record_replay: None,
        };
        self.reset_private_state();
        self.final_gate.reset_epoch_for_new_live_run();
        let is_qwen = provider
            .is_some_and(|p| p == "raixis-realtime:qwen3.8-omni-flash-realtime" || p.starts_with("qwen-direct:"));
        self.hosted_qwen_text = false;
        self.raixis_qwen_live = false;
        if let Err(err) = self.send(ev::LIVE_START, &payload) {
            self.seed_live = false;
            return Err(err);
        }
        self.seed_live = true;
        self.raixis_qwen_live = is_qwen;
        Ok(())
    }

    /// Stop live voice listening. Pass `keep_task = true` to pause audio capture/upload
    /// while letting an in-flight task run to completion.
    pub fn stop_live(&mut self, keep_task: bool) -> Result<(), String> {
        self.flush_voice();
        let cleanup = if keep_task { Ok(()) } else { self.end_live_run() };
        let payload = brain::LiveStop {
            keep_task: keep_task.then_some(true),
        };
        // Still notify the brain if a local release failed.
        cleanup.and(self.send(ev::LIVE_STOP, &payload))
    }

    /// Trigger an immediate user-initiated hard stop (same wire path as Esc twice):
    /// releases held input, flushes downlink audio, clears queued commands, and
    /// sends `computer.input.nack(escape)` + cancelled command results.
    pub fn send_user_stop(&mut self) -> Result<(), String> {
        self.stopped = true;
        self.flush_voice();
        let released = self.release_input();
        self.wake = None;
        let cmd_ids: Vec<String> = self.queue.drain(..).map(|c| c.cmd_id).collect();
        let at = self.now();
        self.final_gate.record_interrupt(at, true);
        if let Some(overlay) = self.b.overlay.as_mut() {
            overlay.clear();
        }
        self.finished.extend(cmd_ids.iter().map(|id| CommandResult {
            cmd_id: id.clone(),
            ok: false,
            at,
            error: Some("bad_command: interrupted by the user".into()),
            observed: None,
        }));
        let nack = InputNack {
            scope: NackScope::Escape,
            cmd_ids,
            released,
        };
        self.send(ev::INPUT_NACK, &nack)?;
        self.send_results()
    }

    pub fn start_seed_live(&mut self, route: &str) -> Result<(), String> {
        // Only explicit desktop-owned routes. Never fall back to direct service.
        let payload = match route {
            "Raixis-Qwen" => json!({"provider":"raixis-realtime:qwen3.8-omni-flash-realtime","speak":false}),
            "Raixis-Realtime" => json!({"provider":"raixis-realtime:1.3.0.0","speak":true}),
            "Raixis-Live" => json!({"provider":"raixis:doubao-seed-2-2-turbo","speak":false}),
            "Seed-Realtime" => json!({"provider":"seed-realtime:1.3.0.0","speak":true}),
            _ => return Err("invalid desktop voice route".into()),
        };
        self.reset_private_state();
        self.final_gate.reset_epoch_for_new_live_run();
        self.hosted_qwen_text = false;
        self.raixis_qwen_live = false;
        if let Err(err) = self.send(ev::LIVE_START, &payload) {
            self.seed_live = false;
            return Err(err);
        }
        self.seed_live = true;
        self.raixis_qwen_live = route == "Raixis-Qwen";
        Ok(())
    }

    pub(crate) fn stop_seed_live(&mut self) -> Result<(), String> {
        self.end_live_run().and(self.send(ev::LIVE_STOP, &json!({})))
    }

    fn end_live_run(&mut self) -> Result<(), String> {
        // A microphone pause that keeps the task must not retire its commands.
        let cancel = self.cfg.platform.as_deref() == Some("windows")
            && self.raixis_qwen_live
            && (self.final_gate.has_observed_epoch()
                || self
                    .queue
                    .iter()
                    .any(|cmd| cmd.frame_ts.is_some() || cmd.epoch.is_some()));
        self.seed_live = false;
        self.hosted_qwen_text = false;
        self.raixis_qwen_live = false;
        self.reset_private_state();
        if cancel {
            self.final_gate.record_interrupt(self.now(), false);
            self.cancel_live_input()?;
        }
        Ok(())
    }

    // A stop can arrive while the socket, capture or accessibility backend is
    // busy. Process it through the usual release and NACK path before sharing.
    pub(crate) fn sharing_stopped(&mut self) -> Result<bool, String> {
        Ok(self.stopped || self.poll_user()? == Decision::KillAll)
    }

    pub fn take_action_posted_at(&mut self) -> Option<Instant> {
        self.last_action_posted_at.take()
    }

    pub fn last_frame_captured_at(&self) -> Option<Instant> {
        self.last_frame_captured_at
    }

    /// Cheap zero-JPEG-encode local sample against the last committed frame
    /// baseline. Returns `SampleResult::Unsupported` on backends that do not
    /// implement local high-frequency sampling.
    pub fn sample_for_pacing(&mut self) -> Result<SampleResult, String> {
        if !self.b.capture.supports_local_sampling() {
            return Ok(SampleResult::Unsupported);
        }
        if self.guard.tripped().is_some() || self.sharing_stopped()? {
            return Ok(SampleResult::Idle { captured_at: None });
        }
        // Reuse the last validated plan so 30 FPS local sampling does not
        // re-enumerate every desktop window 30 times/sec; `capture_once()`
        // always refreshes layout, windows, and FrameGuard before sending.
        let Some((display, plan)) = self.last_capture_plan.as_ref() else {
            return Ok(SampleResult::Sampled {
                changed: true,
                changed_rect: None,
                captured_at: Some(Instant::now()),
            });
        };
        self.b.capture.sample_change(*display, plan)
    }

    /// Capture and send one frame if the scope allows it, then the target's
    /// element table (Private mode). Returns whether a frame was sent.
    pub fn capture_once(&mut self) -> Result<bool, String> {
        if self.guard.tripped().is_some() || self.sharing_stopped()? {
            self.invalidate_private_frames();
            return Ok(false);
        }
        // Live layout first (#748): bounds, windows and input must agree
        // with the OS right now, not with startup coordinates.
        self.b.capture.refresh();
        if let Err(err) = self.b.capture.verify_display() {
            self.invalidate_private_frames();
            return Err(err);
        }
        let display = self.cfg.scope.display();
        let Some(bounds) = self.b.capture.display_bounds(display) else {
            self.invalidate_private_frames();
            return Err("unknown display".into());
        };
        let plan = match self.capture_plan(bounds) {
            Ok(p) => p,
            Err(why) => {
                self.invalidate_private_frames();
                self.log.push(format!("no frame: {why:?}"));
                return Ok(false);
            }
        };
        // Commands run in this same loop, so every input acknowledged so far
        // was posted before this instant and none during the grab.
        let grab_started = Instant::now();
        if self.cfg.mode == Mode::Background
            && let Some(target) = self.binding()
        {
            self.b.input.observe_receiver(target, plan.region);
        }
        let next_seq = self.seq.checked_add(1).ok_or_else(|| {
            self.invalidate_private_frames();
            "frame sequence overflow".to_string()
        })?;
        let observed_private = if self.private_click_active()
            && plan.windows == Some(1)
            && let Some(target) = self.binding()
            && let Some([keep]) = plan.keep.as_deref()
        {
            if self.private_chain.is_some_and(|c| {
                c.target != target
                    || c.display != display
                    || c.mapping.region != plan.region
                    || c.keep != *keep
                    || c.last_seq + 1 != next_seq
            }) {
                self.invalidate_private_frames();
            }
            self.b.input.observe_private_frame(target, plan.region, next_seq);
            Some((target, display, *keep, plan.region, next_seq))
        } else {
            if self.private_chain.is_some()
                || self.bound_text.is_some()
                || (self.private_click_active() && plan.windows != Some(1))
            {
                self.invalidate_private_frames();
            }
            None
        };
        let timed = self.private_click_active() && plan.windows == Some(1);
        let result = if timed {
            self.b.capture.grab_with_time(display, &plan)
        } else {
            self.b
                .capture
                .grab(display, &plan)
                .map(|frame| (frame, FrameCaptureTime::Unsupported))
        };
        let (frame, reported) = match result {
            Ok(frame) => frame,
            Err(err) => {
                self.invalidate_private_frames();
                return Err(err);
            }
        };
        let post_grab = Instant::now();
        let captured = single_window_captured_at(self.started, grab_started, post_grab, reported);
        if !self.guard.allow(frame.owner, self.b.probe.as_ref()) {
            self.invalidate_private_frames();
            self.log
                .push(format!("capture stopped: {}", self.guard.tripped().unwrap_or("guard")));
            return Ok(false);
        }
        if self.sharing_stopped()? {
            self.invalidate_private_frames();
            return Ok(false);
        }
        self.seq = next_seq;
        let seq = self.seq;
        let size = [frame.width, frame.height];
        if let Err(err) = self
            .t
            .send_binary(media::encode(MediaKind::ScreenFrame, self.now(), seq, &frame.jpeg))
        {
            self.invalidate_private_frames();
            return Err(err);
        }
        let private = plan.keep.is_some();
        self.b.capture.record_sent_frame(seq);
        let tile = self.b.capture.last_tile_diff();
        let meta = FrameMeta {
            seq,
            width: frame.width,
            height: frame.height,
            display,
            scale: frame.width as f64 / plan.region[2],
            changed_rect: tile.as_ref().and_then(|t| t.changed_rect.map(|r| r.to_vec())),
            region: private.then_some(plan.region),
            windows: plan.windows,
            captured: Some(captured),
            mapping_floor: ((self.seed_live || self.hosted_qwen_text) && !private)
                .then(|| seq.saturating_sub(KEEP_FRAMES as u32 - 1)),
            tile_grid: tile.as_ref().map(|t| t.base64_rgb()),
            tile_diff_ratio: tile.as_ref().map(|t| t.luma_change_ratio),
            tile_rgb_diff_ratio: tile.as_ref().map(|t| t.rgb_change_ratio),
            diff_tiles: tile.as_ref().map(|t| t.diff_tiles.clone()),
            diff_tile_overflow: tile.as_ref().map(|t| t.diff_tile_overflow),
        };
        if let Err(err) = self.send_frame_meta(&meta) {
            self.invalidate_private_frames();
            return Err(err);
        }
        self.b.capture.commit_sent_frame();
        self.last_capture_plan = Some((display, plan.clone()));
        self.last_frame_captured_at = Some(match reported {
            FrameCaptureTime::Known(at) if at <= post_grab => at.min(grab_started),
            _ => grab_started,
        });
        self.frames.push_back((
            seq,
            Mapping {
                region: plan.region,
                frame: size,
            },
        ));
        self.frame_times.push_back((seq, captured));
        while self.frames.len() > KEEP_FRAMES {
            self.frames.pop_front();
        }
        while self.frame_times.len() > KEEP_FRAMES {
            self.frame_times.pop_front();
        }
        // Once the JPEG has gone out, finish its metadata before checking
        // again. A stop here still prevents a private control read.
        if !self.sharing_stopped()?
            && let Some(target) = self.binding()
        {
            if let Err(err) = self.send_table(target, seq, plan.region, size) {
                self.invalidate_private_frames();
                return Err(err);
            }
            if let Err(err) = self.sync_frontmost() {
                self.invalidate_private_frames();
                return Err(err);
            }
            if let Some((obs_target, obs_display, keep, region, obs_seq)) = observed_private {
                let mapping = Mapping { region, frame: size };
                if !self.stopped
                    && obs_target == target
                    && obs_seq == seq
                    && self.tables.back().is_some_and(|t| !t.truncated && t.size == size)
                {
                    let serial = self.table_serial;
                    let extended = self.private_chain.is_some_and(|c| {
                        c.last_seq + 1 == seq
                            && c.target == target
                            && c.display == obs_display
                            && c.mapping == mapping
                            && c.keep == keep
                            && c.table_serial == serial
                    });
                    self.private_chain = Some(match self.private_chain {
                        Some(c) if extended => PrivateChain { last_seq: seq, ..c },
                        _ => PrivateChain {
                            first_seq: seq,
                            last_seq: seq,
                            target,
                            display: obs_display,
                            mapping,
                            keep,
                            table_serial: serial,
                        },
                    });
                    self.validate_bound_text(extended);
                } else {
                    self.invalidate_private_frames();
                }
            }
        } else if observed_private.is_some() {
            self.invalidate_private_frames();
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
            && last.truncated == truncated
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
            truncated,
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
            Some(Incoming::Binary(bytes)) => {
                if let Ok((MediaKind::VoiceOut, ts, seq, payload)) = media::decode(&bytes)
                    && !payload.is_empty()
                {
                    self.voice_frames_received = self.voice_frames_received.saturating_add(1);
                    if let Some(voice) = self.voice_output.as_mut() {
                        voice.push_pcm16(ts, seq, payload);
                    }
                }
                return Ok(None);
            }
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
                if l.label == "Working" && self.review.as_ref().is_some_and(|r| r.shown && !r.approved) {
                    self.review = None;
                }
                if l.label == "Paused" {
                    self.flush_voice();
                }
                if matches!(l.label.as_str(), "Paused" | "Listening") {
                    // The task ended. As on macOS, what is left never runs and
                    // nothing stays held; the brain forgets its holds here too.
                    self.queue.clear();
                    self.wake = None;
                    self.release_input();
                    if let Some(overlay) = self.b.overlay.as_mut() {
                        overlay.clear();
                    }
                }
                self.labels.push(l.label.clone());
            }
            BrainEvent::InkDraw(ink) => {
                if ink.shape == "clear" {
                    if let Some(overlay) = self.b.overlay.as_mut() {
                        overlay.clear();
                    }
                    return Ok(());
                }
                if self.stopped || self.poll_user()? != Decision::Ignore {
                    return Ok(());
                }
                let captured_ts = self.captured_ts_for(ink.frame_seq);
                let prior_epoch = self.observed_epoch();
                if !self
                    .final_gate
                    .evaluate_annotation(ink.frame_ts, captured_ts, ink.epoch)
                    .is_allowed()
                {
                    return Ok(());
                }
                if let Some(ep) = ink.epoch {
                    self.preempt_stale_queue_for_epoch(ep, prior_epoch, self.queue.len())?;
                    self.send_results()?;
                }
                let mapped = ink
                    .frame_seq
                    .and_then(|s| self.frames.iter().rev().find(|(seq, _)| *seq == s).map(|(_, m)| *m))
                    .or_else(|| self.frames.back().map(|(_, m)| *m));
                let region = mapped
                    .map(|m| m.region)
                    .or_else(|| self.b.capture.display_bounds(self.cfg.scope.display()));
                if let (Some(overlay), Some(region)) = (self.b.overlay.as_mut(), region) {
                    overlay.draw(ink, region, mapped.map(|m| m.frame));
                }
            }
            BrainEvent::Say(s) => self.said.push(s.text.clone()),
            BrainEvent::Error(e) => self.log.push(format!("brain error {}: {}", e.code, e.message)),
            BrainEvent::Commands(c) => {
                let pending = self.queue.len();
                self.queue.extend(c.cmds.iter().cloned());
                if !self.stopped
                    && c.cmds.iter().any(|cmd| cmd.epoch.is_some())
                    && (pending != 0 || !self.b.input.held().is_empty() || !self.unreported_buttons.is_empty())
                {
                    // A pending takeover must see all command IDs and held input.
                    if self.poll_user()? != Decision::Ignore {
                        return Ok(());
                    }
                    if let Some(epoch) = c.cmds.iter().filter_map(|cmd| self.valid_incoming_epoch(cmd)).max() {
                        self.preempt_stale_queue_for_epoch(epoch, self.observed_epoch(), pending)?;
                    }
                }
                self.run_queue()?;
            }
            BrainEvent::ConfirmRequest(r) => {
                if let Some(local) = &mut self.review {
                    if !local.shown
                        && r.confirm_id == local.id
                        && r.summary == local.summary
                        && r.cmd_id.as_deref() == local.id.strip_prefix("local-")
                    {
                        local.shown = true;
                    } else {
                        self.review = None;
                    }
                }
                if self.cfg.confirm == ConfirmPolicy::Defer {
                    self.log.push(format!("confirm deferred: {}", r.summary));
                } else {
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
                            && self.cfg.mode == Mode::Drive))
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
            BrainEvent::LiveActivity(activity) => {
                if activity.interrupted == Some(true) {
                    self.flush_voice();
                }
                if activity.manual_input == Some(true) {
                    return Ok(());
                }
                // ADR 0001: playback-only interruption (interrupted=true, cancel_actions=false)
                // must only clear audio playback without fencing pending desktop actions.
                let cancels_actions = activity.cancel_actions == Some(true)
                    || (activity.interrupted == Some(true) && activity.cancel_actions != Some(false));
                if cancels_actions {
                    let at = self.now();
                    self.final_gate.record_interrupt(at, false);
                    if let Some(ep) = activity.epoch.filter(|&e| e < u64::MAX) {
                        let _ = self.final_gate.check_temporal_and_epoch(None, None, Some(ep), true);
                    }
                    if let Some(overlay) = self.b.overlay.as_mut() {
                        overlay.clear();
                    }
                    if self.cfg.platform.as_deref() == Some("windows") {
                        // Report each cancelled command to the waiting live session.
                        self.cancel_live_input()?;
                    } else {
                        self.queue.clear();
                        self.wake = None;
                        self.release_input();
                    }
                }
            }
            BrainEvent::LiveState(st) => {
                if !st.on && st.task_active != Some(true) {
                    self.flush_voice();
                }
            }
            BrainEvent::LiveTranscript(_)
            | BrainEvent::TaskUpdated(_)
            | BrainEvent::UiSurface(_)
            | BrainEvent::UiSurfaceClose(_)
            | BrainEvent::Other(_) => {}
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
            // A hook can interrupt before its event reaches the monitor.
            // A batch can also contain a transition between two commands.
            if let Some((_, Some(owner))) = self.held_since
                && (owner < self.final_gate.min_accepted_epoch()
                    || self.valid_incoming_epoch(&c).is_some_and(|next| next > owner))
            {
                self.invalidate_private_frames();
                self.try_release(true)?;
            }
            if c.single_window.is_none()
                && c.private_click_seq.is_none()
                && c.after_click.is_none()
                && let Ok(Line::Wait { ms }) = lines::parse(&c.line)
                && !self.stopped
            {
                let captured_ts = (c.frame_ts.is_some() || c.epoch.is_some() || self.seed_live)
                    .then(|| self.captured_ts_for(c.frame_seq.or(c.seq)))
                    .flatten();
                let gate1_ok = self
                    .final_gate
                    .check_temporal_and_epoch(c.frame_ts, captured_ts, c.epoch, false)
                    .is_allowed();
                if gate1_ok {
                    let effective_ms = FinalReviewGate::deduct_wait_credit(ms, c.elapsed_credit_ms);
                    if effective_ms > 0 {
                        let now = Instant::now();
                        if now < *self.wake.get_or_insert(now + Duration::from_millis(effective_ms)) {
                            break;
                        }
                    }
                }
                self.wake = None;
            }
            let result = self.execute(&c);
            // Timestamp-only commands can be interrupted without an epoch
            // bump. A veto only unwinds a chord that predates the interruption.
            if result.error.as_deref() == Some("stale_context")
                && self
                    .held_since
                    .is_some_and(|(at, _)| at < self.final_gate.last_interrupt_ts())
            {
                self.invalidate_private_frames();
                self.try_release(true)?;
            }
            if !self.queue.is_empty() {
                self.finished.push(result);
                self.queue.pop_front();
            }
        }
        let had_finished = !self.finished.is_empty();
        self.send_results()?;
        if had_finished && !self.sharing_stopped()? {
            self.sync_frontmost()?;
        }
        Ok(())
    }

    fn observed_epoch(&self) -> Option<u64> {
        // Zero is also a real observed epoch.
        self.final_gate
            .has_observed_epoch()
            .then(|| self.final_gate.min_accepted_epoch())
    }

    fn valid_incoming_epoch(&self, cmd: &WireCommand) -> Option<u64> {
        let epoch = cmd.epoch?;
        if cmd.single_window.is_some() || cmd.private_click_seq.is_some() || cmd.after_click.is_some() {
            return None;
        }
        let seq = cmd.frame_seq.or(cmd.seq);
        let captured = self.captured_ts_for(seq);
        if seq.is_some() && captured.is_none() {
            return None;
        }
        self.final_gate
            .check_temporal_and_epoch(cmd.frame_ts, captured, cmd.epoch, false)
            .is_allowed()
            .then_some(epoch)
    }

    fn cancel_live_input(&mut self) -> Result<(), String> {
        // The interrupted turn no longer owns a confirmation, even without queued or held input.
        self.review = None;
        if !self.stopped && self.poll_user()? == Decision::Ignore {
            self.invalidate_private_frames();
            self.preempt_queued_input(self.queue.len(), true, |_| true)?;
            self.send_results()?;
        }
        Ok(())
    }

    /// Only the previous queue can be superseded by an arriving batch.
    fn preempt_stale_queue_for_epoch(
        &mut self,
        incoming: u64,
        prior: Option<u64>,
        pending: usize,
    ) -> Result<(), String> {
        let stale = |cmd: &WireCommand| cmd.epoch.is_some_and(|e| e < incoming);
        let advanced = prior.map_or_else(|| self.queue.iter().take(pending).any(stale), |e| incoming > e);
        self.preempt_queued_input(pending, advanced, stale)
    }

    fn preempt_queued_input(
        &mut self,
        pending: usize,
        advanced: bool,
        stale: impl Fn(&WireCommand) -> bool,
    ) -> Result<(), String> {
        let old_wait = self.wake.is_some() && self.queue.front().is_some_and(&stale);
        if old_wait {
            self.wake = None;
        }
        if (advanced || old_wait) && (!self.b.input.held().is_empty() || !self.unreported_buttons.is_empty()) {
            self.invalidate_private_frames();
            // Never start the next action if the backend could not let go.
            self.try_release(true)?;
        }
        if !self.queue.iter().take(pending).any(&stale) {
            return Ok(());
        }
        let at = self.now();
        let mut kept = VecDeque::with_capacity(self.queue.len());
        for (i, cmd) in std::mem::take(&mut self.queue).into_iter().enumerate() {
            if i < pending && stale(&cmd) {
                self.final_gate.record_veto(FinalReviewVetoGate::Gate1TemporalEpoch);
                self.lose_bound_text();
                self.finished.push(CommandResult {
                    cmd_id: cmd.cmd_id,
                    ok: false,
                    at,
                    error: Some("stale_context".into()),
                    observed: Some(json!({ "via": "none", "posted": "0" })),
                });
            } else {
                kept.push_back(cmd);
            }
        }
        self.queue = kept;
        Ok(())
    }

    fn send_results(&mut self) -> Result<(), String> {
        if self.finished.is_empty() {
            return Ok(());
        }
        let results = std::mem::take(&mut self.finished);
        // Keep the single-use proof out of the resident client's result history.
        self.results.extend(results.iter().cloned().map(|mut result| {
            if let Some(Value::Object(fields)) = &mut result.observed {
                fields.remove("confirm_token");
            }
            result
        }));
        self.send(ev::COMMAND_RESULTS, &CommandResults { results })
    }

    fn execute(&mut self, c: &WireCommand) -> CommandResult {
        #[cfg(windows)]
        let trace = crate::timing::begin(&c.cmd_id);
        let _ = self.b.input.take_posted_at();
        let _ = self.b.ax.take_posted_at();
        let track_posted = self.private_click_active();
        let pointer_anim = if c.readonly_mode == Some(true) {
            None
        } else {
            self.begin_pointer_overlay(c)
        };
        let pre_run = Instant::now();
        let pending = self.review.take();
        // Take the challenge before validation, including failed and tokenless retries.
        let (outcome, bound_at) = if (c.confirm_token.is_some() || (pending.is_some() && c.line != "release all"))
            && !pending.as_ref().is_some_and(|r| {
                r.approved
                    && Some(&r.token) == c.confirm_token.as_ref()
                    && r.id.strip_prefix("local-") == Some(&c.cmd_id)
                    && c.line == r.line
                    && c.epoch == r.epoch
                    && c.mode == Some(Mode::Drive)
                    && c.confirm_handoff.is_none()
                    && c.after_click.is_none()
                    && c.private_click_seq.is_none()
                    && c.element.is_none()
                    && c.single_window.is_none()
                    && c.open_folder.is_none()
            }) {
            (Err("stale_target".into()), None)
        } else if c.after_click.is_some()
            && c.private_click_seq.is_none()
            && c.open_folder.is_none()
            && c.single_window.is_none()
        {
            self.run_bound_type(c)
        } else {
            (self.run(c, pending.filter(|_| c.confirm_token.is_some())), None)
        };
        let post_run = Instant::now();
        if let Some((serial, verb)) = pointer_anim {
            if let Some(overlay) = self.b.overlay.as_mut() {
                overlay.finish_pointer(serial, outcome.is_ok(), verb);
            }
        }
        let input_posted = self.b.input.take_posted_at();
        let ax_posted = self.b.ax.take_posted_at();
        let at = if outcome.is_ok()
            && track_posted
            && self.private_click_active()
            && !(bound_at.is_some() && ax_posted.is_some())
        {
            command_ack_at(self.started, pre_run, post_run, input_posted, ax_posted.or(bound_at))
        } else {
            post_run.saturating_duration_since(self.started).as_secs_f64()
        };
        #[cfg(windows)]
        if let Some(start) = trace {
            crate::timing::finish(&c.cmd_id, start, outcome.is_ok());
        }
        match outcome {
            Ok(observed) => {
                let real_action = observed
                    .get("via")
                    .and_then(|v| v.as_str())
                    .is_some_and(|via| !matches!(via, "noop" | "overlay" | "none"));
                if real_action {
                    let posted = match (input_posted, ax_posted) {
                        (Some(t), None) | (None, Some(t)) if t >= pre_run && t <= post_run => t,
                        _ => post_run,
                    };
                    self.last_action_posted_at = Some(posted);
                }
                CommandResult {
                    cmd_id: c.cmd_id.clone(),
                    ok: true,
                    at,
                    error: None,
                    observed: Some(observed),
                }
            }
            Err(error) => {
                // Report explicit zero-delivery receipt on FinalReviewGate vetoes
                // so the brain distinguishes guaranteed non-delivery from unknown outcomes.
                let zero_delivery = input_posted.is_none()
                    && ax_posted.is_none()
                    && ((error == "stale_target" && c.confirm_token.is_some())
                        || matches!(
                            error.as_str(),
                            "readonly_mode"
                                | "stale_context"
                                | "local_ax_guard_confirm"
                                | "local_ax_guard_cancelled"
                                | "local_ax_guard_timeout"
                        ));
                CommandResult {
                    cmd_id: c.cmd_id.clone(),
                    ok: false,
                    at,
                    error: Some(error),
                    observed: zero_delivery.then(|| match &self.review {
                        Some(r) => {
                            json!({"via":"none","posted":"0","confirm_token":r.token,"confirm_summary":r.summary})
                        }
                        None => json!({"via":"none","posted":"0"}),
                    }),
                }
            }
        }
    }

    fn begin_pointer_overlay(&mut self, c: &WireCommand) -> Option<(u64, &'static str)> {
        if c.readonly_mode == Some(true) || !self.cfg.pointer_visual || self.stopped || self.b.overlay.is_none() {
            return None;
        }
        let mode = c.mode.unwrap_or(self.cfg.mode);
        if !matches!(mode, Mode::Drive | Mode::Background) {
            return None;
        }
        let parsed = lines::parse(&c.line).ok()?;
        let (x, y, verb): (f64, f64, &'static str) = match parsed {
            Line::Click { x, y, count, .. } => (x as f64, y as f64, if count >= 2 { "double" } else { "click" }),
            Line::Double { x, y } => (x as f64, y as f64, "double"),
            Line::Move { x, y } => (x as f64, y as f64, "move"),
            Line::Drag { x2, y2, .. } => (x2 as f64, y2 as f64, "drag"),
            Line::Scroll { x, y, .. } => (x as f64, y as f64, "scroll"),
            _ => return None,
        };
        let mapping = c
            .frame_seq
            .and_then(|s| self.frames.iter().rev().find(|(seq, _)| *seq == s).map(|(_, m)| *m))
            .or_else(|| self.frames.back().map(|(_, m)| *m))?;
        self.pointer_serial = self.pointer_serial.saturating_add(1);
        let serial = self.pointer_serial;
        let live = mode == Mode::Drive;
        if let Some(overlay) = self.b.overlay.as_mut() {
            overlay.begin_pointer(serial, mapping.region, mapping.frame, x, y, verb, live);
        }
        Some((serial, verb))
    }

    fn live_ax_matches_last_table(&mut self, target: TargetBinding, mapping: Mapping) -> bool {
        let Ok(live_tree) = self.b.ax.tree(target, mapping.region, mapping.frame) else {
            return false;
        };
        let (rows, truncated) = privacy::element_table(&live_tree, target, mapping.frame);
        let sources: Vec<_> = rows.iter().map(|e| self.b.ax.element_source(e)).collect();
        !truncated
            && self.tables.back().is_some_and(|last| {
                !last.truncated && last.size == mapping.frame && last.rows == rows && last.sources == sources
            })
    }

    fn maybe_bind_text(
        &mut self,
        c: &WireCommand,
        receipt: Value,
        target: TargetBinding,
        mapping: Mapping,
        point: [f64; 2],
        no_held_before: bool,
    ) -> Result<Value, String> {
        if receipt.get("via").and_then(Value::as_str) != Some("pid-events")
            || !self.bound_type_active()
            || c.cmd_id.is_empty()
        {
            return Ok(receipt);
        }
        if self.stopped || self.poll_user()? != Decision::Ignore {
            return Err("bad_command: interrupted by the user".into());
        }
        let display = self.cfg.scope.display();
        if !no_held_before
            || !self.b.input.held().is_empty()
            || !self.unreported_buttons.is_empty()
            || self.guard.tripped().is_some()
            || self.b.probe.start_time(target.pid) != Some(target.start_time)
        {
            return Ok(receipt);
        }
        let Some(keep) = self.live_single_window(display, mapping) else {
            return Ok(receipt);
        };
        if point[0] < keep[0] || point[0] >= keep[0] + keep[2] || point[1] < keep[1] || point[1] >= keep[1] + keep[3] {
            return Ok(receipt);
        }
        let bound = match self.b.ax.bind_text(target, mapping, point) {
            Ok(Some(bound)) => bound,
            Ok(None) => {
                self.bound_text = None;
                return Ok(receipt);
            }
            Err(err) => {
                self.fail_bound_text();
                return Err(err);
            }
        };
        let caret = bound.caret();
        if !valid_text_caret(caret, mapping.frame) {
            self.fail_bound_text();
            return Err("focus_unverified".into());
        }
        match self.poll_user() {
            Ok(Decision::Ignore) if !self.stopped => {}
            Ok(_) => {
                self.fail_bound_text();
                return Err("bad_command: interrupted by the user".into());
            }
            Err(err) => {
                self.fail_bound_text();
                return Err(err);
            }
        }
        self.bound_text = Some(BoundTextSlot::Active(BoundField {
            cmd_id: c.cmd_id.clone(),
            click_seq: self.seq,
            target,
            display,
            mapping,
            keep,
            post_chain_started: false,
            text: bound,
        }));
        Ok(json!({
            "via": "pid-events",
            "text_target": "bound",
            "text_caret": caret,
        }))
    }

    fn run_bound_type(&mut self, c: &WireCommand) -> (Result<Value, String>, Option<Instant>) {
        let prior = self.bound_text.take();
        if prior.is_some() && self.bound_type_active() {
            self.bound_text = Some(BoundTextSlot::Lost);
        }
        if !self.bound_type_active()
            || c.mode != Some(Mode::Background)
            || c.single_window.is_some()
            || c.private_click_seq.is_some()
            || c.element.is_some()
            || c.target.is_some()
            || c.open_folder.is_some()
            || c.confirm_handoff.is_some()
            || c.confirm_token.is_some()
            || self.guard.tripped().is_some()
            || !self.b.input.held().is_empty()
            || !self.unreported_buttons.is_empty()
        {
            return (Err("focus_unverified".into()), None);
        }
        if c.readonly_mode == Some(true) {
            self.final_gate.record_veto(FinalReviewVetoGate::Gate2ReadOnlyOrTarget);
            self.lose_bound_text();
            return (Err("readonly_mode".into()), None);
        }
        if self.stopped {
            return (Err("bad_command: stopped by the user".into()), None);
        }
        let Some(BoundTextSlot::Active(bound)) = prior else {
            return (Err("focus_unverified".into()), None);
        };
        let Some(after_click) = c.after_click.as_deref() else {
            return (Err("focus_unverified".into()), None);
        };
        if after_click.is_empty() || after_click != bound.cmd_id {
            return (Err("focus_unverified".into()), None);
        }
        let Ok(Line::Type { text }) = lines::parse(&c.line) else {
            return (Err("focus_unverified".into()), None);
        };
        let (Some(seq), Some(frame_seq)) = (c.seq, c.frame_seq) else {
            return (Err("focus_unverified".into()), None);
        };
        if seq == 0 || seq != frame_seq || seq != self.seq || seq <= bound.click_seq {
            return (Err("focus_unverified".into()), None);
        }
        let Some(chain) = self.private_chain else {
            return (Err("focus_unverified".into()), None);
        };
        let Some(target) = self.binding().filter(|&t| t == bound.target) else {
            return (Err("focus_unverified".into()), None);
        };
        let display = self.cfg.scope.display();
        if chain.first_seq <= bound.click_seq
            || seq < chain.first_seq
            || chain.last_seq != self.seq
            || chain.target != target
            || chain.display != display
            || chain.display != bound.display
            || chain.mapping != bound.mapping
            || chain.keep != bound.keep
            || chain.table_serial != self.table_serial
            || !self
                .frames
                .back()
                .is_some_and(|(s, m)| *s == self.seq && *m == chain.mapping)
        {
            return (Err("focus_unverified".into()), None);
        }
        if self.b.probe.start_time(target.pid) != Some(target.start_time) {
            self.invalidate_private_frames();
            return (Err("focus_unverified".into()), None);
        }
        if safety::check_mode(self.cfg.mode, c.mode, true).is_err() {
            return (Err("focus_unverified".into()), None);
        }
        if self.live_single_window(display, chain.mapping) != Some(chain.keep)
            || !self.live_ax_matches_last_table(target, chain.mapping)
        {
            self.invalidate_private_frames();
            return (Err("focus_unverified".into()), None);
        }
        match self.poll_user() {
            Ok(Decision::Ignore) if !self.stopped => {}
            Ok(_) => {
                self.invalidate_private_frames();
                return (Err("bad_command: interrupted by the user".into()), None);
            }
            Err(err) => {
                self.invalidate_private_frames();
                return (Err(err), None);
            }
        }
        if !self.b.input.held().is_empty()
            || !self.unreported_buttons.is_empty()
            || self.b.probe.start_time(target.pid) != Some(target.start_time)
            || !bound.text.valid()
        {
            self.invalidate_private_frames();
            return (Err("focus_unverified".into()), None);
        }
        self.invalidate_private_frames();
        match bound.text.insert(&text) {
            Ok(written_at) => (
                Ok(json!({
                    "via": "ax-value",
                    "ax_result": "insertion_verified",
                })),
                Some(written_at),
            ),
            Err(err) => (Err(err), None),
        }
    }

    fn run_private_click(&mut self, c: &WireCommand, raw_latest: &Value) -> Result<Value, String> {
        let latest = parse_private_click_seq(raw_latest).ok_or("stale_target")?;
        if c.single_window.is_some()
            || c.element.is_some()
            || c.target.is_some()
            || c.open_folder.is_some()
            || c.after_click.is_some()
            || c.confirm_handoff.is_some()
            || c.confirm_token.is_some()
            || !self.private_click_active()
            || c.mode != Some(Mode::Background)
            || self.guard.tripped().is_some()
            || !self.b.input.held().is_empty()
            || !self.unreported_buttons.is_empty()
        {
            return Err("stale_target".into());
        }
        if c.readonly_mode == Some(true) {
            self.final_gate.record_veto(FinalReviewVetoGate::Gate2ReadOnlyOrTarget);
            self.lose_bound_text();
            return Err("readonly_mode".into());
        }
        if self.stopped {
            return Err("bad_command: stopped by the user".into());
        }
        let line = lines::parse(&c.line).map_err(|_| "stale_target")?;
        if !is_canonical_left_click(&c.line, &line) {
            return Err("stale_target".into());
        }
        let (Some(source), Some(frame_seq)) = (c.seq, c.frame_seq) else {
            return Err("stale_target".into());
        };
        if source == 0 || source != frame_seq || latest != self.seq || latest <= source {
            return Err("stale_target".into());
        }
        let target = self.binding().ok_or("stale_target")?;
        if self.b.probe.start_time(target.pid) != Some(target.start_time) {
            self.invalidate_private_frames();
            return Err("stale_target".into());
        }
        safety::check_mode(self.cfg.mode, c.mode, true)?;
        let display = self.cfg.scope.display();
        let Some(chain) = self.private_chain else {
            return Err("stale_target".into());
        };
        if source < chain.first_seq
            || latest != chain.last_seq
            || chain.target != target
            || chain.display != display
            || chain.table_serial != self.table_serial
            || !self.frames.iter().any(|(s, m)| *s == source && *m == chain.mapping)
            || !self
                .frames
                .back()
                .is_some_and(|(s, m)| *s == latest && *m == chain.mapping)
        {
            return Err("stale_target".into());
        }

        if self.live_single_window(display, chain.mapping) != Some(chain.keep) {
            self.invalidate_private_frames();
            return Err("stale_target".into());
        }

        let events = plan::plan(&line, &chain.mapping).map_err(|_| "stale_target")?;
        let [
            plan::PlannedEvent::MouseMove { x: gx, y: gy },
            plan::PlannedEvent::MouseDown {
                button: lines::Button::Left,
            },
            plan::PlannedEvent::MouseUp {
                button: lines::Button::Left,
            },
        ] = events.as_slice()
        else {
            return Err("stale_target".into());
        };
        if *gx < chain.keep[0]
            || *gx >= chain.keep[0] + chain.keep[2]
            || *gy < chain.keep[1]
            || *gy >= chain.keep[1] + chain.keep[3]
        {
            return Err("stale_target".into());
        }

        if !self.live_ax_matches_last_table(target, chain.mapping) {
            self.invalidate_private_frames();
            return Err("stale_target".into());
        }
        if self.stopped || self.poll_user()? != Decision::Ignore {
            self.invalidate_private_frames();
            return Err("bad_command: interrupted by the user".into());
        }
        if !self.b.input.held().is_empty()
            || !self.unreported_buttons.is_empty()
            || self.b.probe.start_time(target.pid) != Some(target.start_time)
        {
            self.invalidate_private_frames();
            return Err("stale_target".into());
        }

        self.show_pointer(*gx, *gy);
        let outcome = self.b.input.guarded_click(&events, target, source, latest);
        self.invalidate_private_frames();
        let receipt = self.finish_post(c, &events, outcome)?;
        self.maybe_bind_text(c, receipt, target, chain.mapping, [*gx, *gy], true)
    }

    fn finish_post(
        &mut self,
        c: &WireCommand,
        events: &[plan::PlannedEvent],
        outcome: Result<&'static str, String>,
    ) -> Result<Value, String> {
        match outcome {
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
                    && let Some(hint) = refusal_hint(events)
                {
                    self.refusals.push(InputRefusal {
                        cmd_id: c.cmd_id.clone(),
                        hint,
                    });
                }
                Err(e)
            }
        }
    }

    fn run(&mut self, c: &WireCommand, approved: Option<LocalReview>) -> Result<Value, String> {
        if let Some(raw_latest) = c.private_click_seq.as_ref() {
            let res = self.run_private_click(c, raw_latest);
            if res.is_err() {
                self.lose_bound_text();
            }
            return res;
        }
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
                    || c.confirm_handoff.is_some()
                    || c.confirm_token.is_some()
                    || !self.b.input.held().is_empty()))
        {
            self.lose_bound_text();
            return Err("stale_target".into());
        }
        if c.after_click.is_some() {
            return self.run_bound_type(c).0;
        }
        if self.stopped {
            return Err("bad_command: stopped by the user".into());
        }
        // Gate 1: temporal & epoch fence (<0.1 ms, blocks stale commands from interrupted/superseded turns).
        let captured_ts = (c.frame_ts.is_some() || c.epoch.is_some() || self.seed_live)
            .then(|| self.captured_ts_for(c.frame_seq.or(c.seq)))
            .flatten();
        let record_epoch = c.frame_seq.or(c.seq).is_none() || captured_ts.is_some();
        let gate1 = self
            .final_gate
            .check_temporal_and_epoch(c.frame_ts, captured_ts, c.epoch, record_epoch);
        if let Some(err) = gate1.error_code() {
            self.final_gate.record_veto(FinalReviewVetoGate::Gate1TemporalEpoch);
            self.lose_bound_text();
            // A late command cannot own the current turn's held input.
            // Its own turn was unwound when it was superseded.
            return Err(err.into());
        }
        let line = match lines::parse(&c.line) {
            Ok(line) => line,
            Err(e) => return self.annotation(c, format!("bad_command: {e}")),
        };
        if c.readonly_mode == Some(true)
            && (line.posts_input() || matches!(line, Line::Move { .. } | Line::Release { .. }))
        {
            self.final_gate.record_veto(FinalReviewVetoGate::Gate2ReadOnlyOrTarget);
            self.lose_bound_text();
            return Err("readonly_mode".into());
        }
        if matches!(line, Line::Type { .. }) && self.bound_text.is_some() {
            if self.bound_type_active() {
                self.bound_text = Some(BoundTextSlot::Lost);
                return Err("focus_unverified".into());
            }
            self.bound_text = None;
        }
        // A frame can arrive on this client before its metadata reaches the
        // brain. An unguarded click may only refer to the still-current image.
        if matches!(
            line,
            Line::Click {
                button: lines::Button::Left,
                count: 1,
                ..
            }
        ) && self.private_click_active()
            && (c.frame_seq != Some(self.seq) || c.seq != Some(self.seq))
        {
            self.lose_bound_text();
            return Err("stale_target".into());
        }
        if c.single_window.is_some()
            && !matches!(&line, Line::Press{keys} if keys.len()==1 && matches!(keys[0].as_str(),"left"|"right"|"up"|"down"))
        {
            self.lose_bound_text();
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
            self.lose_bound_text();
            return Err("stale_target".into());
        }
        if !line.posts_input() {
            if let Line::Wait { ms } = line {
                let _ = self.final_gate.evaluate_action(&ActionReviewContext {
                    is_mutating: false,
                    wait_ms: Some(ms),
                    elapsed_credit_ms: c.elapsed_credit_ms,
                    ..Default::default()
                });
            }
            return Ok(json!({ "via": "noop" }));
        }
        // Only run_private_click and run_bound_type may consume the chain/binding.
        // Any other input can change focus, including earlier commands in this batch.
        if self.private_chain.is_some() || self.bound_text.is_some() {
            self.invalidate_private_frames();
        }
        let target = self.binding();
        self.b.capture.verify_display()?;
        let can_bind = target.is_some() || (self.cfg.owner_token.is_some() && self.b.input.screen_background());
        safety::check_mode(self.cfg.mode, c.mode, can_bind)?;
        if line.is_element() || c.open_folder.is_some() {
            return self.run_element(c, &line);
        }
        if matches!(&line, Line::Release { key } if key == "all") {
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
        // Gate 3 (<0.5 ms): 64x64 local ROI mutation check before pointer clicks/drags.
        let roi_point = match &line {
            Line::Click { x, y, .. } | Line::Double { x, y } | Line::Drag { x1: x, y1: y, .. } => Some((*x, *y)),
            _ => None,
        };
        if let Some((fx, fy)) = roi_point
            && self.b.capture.check_roi_mutated(
                seq,
                fx.clamp(i32::MIN as i64, i32::MAX as i64) as i32,
                fy.clamp(i32::MIN as i64, i32::MAX as i64) as i32,
                FinalReviewGate::DEFAULT_ROI_PATCH_RADIUS,
            )
        {
            self.final_gate.record_veto(FinalReviewVetoGate::Gate3SurfaceMutation);
            return Err("stale_target".into());
        }
        // Gate 4 (50 ms local single-point UIA/AX high-risk review, strictly aligned
        // with macOS `reviewAct = acting && config.confirmations`).
        let direct_review =
            self.seed_live || c.epoch.is_some() || c.sensitive_intent == Some(true) || c.confirm_handoff == Some(true);
        if self.cfg.confirm_risky && direct_review || approved.is_some() {
            let held = self.b.input.held();
            let chord = match &line {
                Line::Press { keys } => ax_guard::match_risk_key_chord(keys, &held),
                Line::Hold { key } => ax_guard::match_risk_key_chord(std::slice::from_ref(key), &held),
                _ => None,
            };
            let click = matches!(line, Line::Click { .. } | Line::Double { .. });
            let point = events.iter().find_map(|e| match e {
                plan::PlannedEvent::MouseMove { x, y } if click => Some((x.round() as i32, y.round() as i32)),
                _ => None,
            });
            if let Some(r) = approved {
                if point != r.point || mapping != r.mapping || !self.unchanged(&r) {
                    return Err("stale_target".into());
                }
            } else {
                let sensitive = c.sensitive_intent == Some(true);
                let outcome = if let Some((x, y)) = point {
                    Some(self.b.ax.review_point(x as f64, y as f64, target))
                } else if chord.is_none() && ax_guard::needs_focus_review(&line, &held) {
                    Some(self.b.ax.review_focused(target))
                } else {
                    None
                };
                let veto = if chord.is_some() {
                    Some("local_ax_guard_cancelled")
                } else {
                    outcome.and_then(|v| {
                        match ax_guard::evaluate_outcome(&v, click, ax_guard::is_return_submit(&line, &held), sensitive)
                        {
                            LocalRiskDecision::RequireReview { refusal_error, .. } => Some(refusal_error),
                            _ => None,
                        }
                    })
                };
                if let Some(error) = veto {
                    self.final_gate.record_veto(FinalReviewVetoGate::Gate4HighRiskSemantic);
                    if c.confirm_handoff != Some(true) || !self.local_review_enabled() || self.queue.len() > 1 {
                        return Err(error.into());
                    }
                    let last_interrupt = self.final_gate.last_interrupt_ts();
                    let stamp = self
                        .b
                        .capture
                        .review_stamp(self.cfg.scope.display(), point)
                        .ok_or("stale_target")?;
                    let summary = if error == "local_ax_guard_timeout" {
                        "敏感目标核验超时，确认仅执行本次操作？"
                    } else if click {
                        "点击可能触发支付、删除或外发，确认仅点击一次？"
                    } else {
                        "高风险按键可能提交或删除内容，确认仅执行本次操作？"
                    };
                    let now = Instant::now();
                    self.review = Some(LocalReview {
                        id: format!("local-{}", c.cmd_id),
                        token: owner::random_hex()?,
                        line: c.line.clone(),
                        epoch: c.epoch,
                        held,
                        summary,
                        mapping,
                        point,
                        stamp,
                        last_interrupt,
                        deadline: now + Duration::from_secs(30),
                        checked: now,
                        shown: false,
                        approved: false,
                    });
                    return Err("local_ax_guard_confirm".into());
                }
            }
        }
        // An earlier cancellation may already have released this key.
        // A legacy release can still name the pre-interrupt frame.
        let captured_ts = if self.held_since.is_none() && matches!(line, Line::Release { .. }) {
            self.captured_ts_for(c.frame_seq.or(c.seq))
        } else {
            captured_ts
        };
        // Final sub-microsecond Gate 1 re-check right before OS dispatch in case
        // an interrupt fired during the <= 50 ms Gate 4 UIA read.
        if let Some(err) = self
            .final_gate
            .check_temporal_and_epoch(c.frame_ts, captured_ts, c.epoch, false)
            .error_code()
        {
            self.final_gate.record_veto(FinalReviewVetoGate::Gate1TemporalEpoch);
            return Err(err.into());
        }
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
                Mode::Background if bare => return Err("bad_command: release mouse needs a held button".into()),
                Mode::Background => events,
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
        if c.single_window.is_some() {
            let via = self.b.input.guarded_arrow(&events, target.ok_or("stale_target")?)?;
            return Ok(json!({"via":via}));
        }
        let no_held_before = self.b.input.held().is_empty() && self.unreported_buttons.is_empty();
        let holding_at = matches!(line, Line::Hold { .. }).then(|| self.now());
        let outcome = if self.bound_type_active() {
            self.b
                .input
                .post_native_background(&events, target.ok_or("stale_target")?)
        } else {
            self.b.input.post(&events, self.cfg.mode, target)
        };
        let receipt = self
            .finish_post(c, &events, outcome)
            .inspect(|_| self.note_posted_buttons(&events))?;
        if let Some(at) = holding_at {
            let (first, epoch) = self.held_since.filter(|_| !no_held_before).unwrap_or((at, None));
            self.held_since = Some((first, c.epoch.or(epoch)));
        } else if self.held_since.is_some()
            && matches!(line, Line::Release { .. })
            && self.b.input.held().is_empty()
            && self.unreported_buttons.is_empty()
        {
            self.held_since = None;
        }
        if let (
            Some(target),
            true,
            [
                plan::PlannedEvent::MouseMove { x: gx, y: gy },
                plan::PlannedEvent::MouseDown {
                    button: lines::Button::Left,
                },
                plan::PlannedEvent::MouseUp {
                    button: lines::Button::Left,
                },
            ],
        ) = (target, is_canonical_left_click(&c.line, &line), events.as_slice())
        {
            return self.maybe_bind_text(c, receipt, target, mapping, [*gx, *gy], no_held_before);
        }
        Ok(receipt)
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
        self.review = None;
        self.invalidate_private_frames();
        self.release(true)
    }

    /// Release active OS screen-capture streams (so system indicators like the
    /// Windows WGC yellow border disappear when a run finishes or stops) while
    /// keeping the session connection reusable.
    pub fn stop_capture(&mut self) {
        self.review = None;
        self.invalidate_private_frames();
        self.last_frame_captured_at = None;
        self.b.capture.stop_capture();
    }

    fn try_release(&mut self, back: bool) -> Result<Vec<String>, String> {
        self.held_since = None;
        self.unreported_buttons.clear();
        if back {
            self.b.input.let_go()
        } else {
            self.b.input.release_all()
        }
    }

    fn release(&mut self, back: bool) -> Vec<String> {
        match self.try_release(back) {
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
        self.check_waiting_review();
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

    /// `open "name"`: no input events. A native activation must not escape a private binding.
    fn open(&mut self, name: &str) -> Result<Value, String> {
        let app = |s: &str| s.trim().to_lowercase().trim_end_matches(".exe").to_string();
        if let CaptureScope::Private { name: target, .. } = &self.cfg.scope
            && app(name) != app(target)
        {
            return Err("off_target_app".into());
        }
        if self.cfg.mode == Mode::Drive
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
    /// flight or the agent holds a key or button, and not in background mode
    /// (the user keeps working elsewhere there). Esc twice applies in every
    /// mode. Both let go of whatever the agent holds.
    pub fn on_user_event(&mut self, e: UserEvent) -> Result<Decision, String> {
        if e.tag != safety::EVENT_TAG && matches!(e.kind, safety::UserEventKind::KeyDown { escape: true }) {
            // A failed feedback write must not suppress the second-Esc kill switch.
            let _ = self.dismiss_ink();
        }
        if e.tag != safety::EVENT_TAG
            && matches!(
                e.kind,
                safety::UserEventKind::KeyDown { .. }
                    | safety::UserEventKind::MouseDown
                    | safety::UserEventKind::Scroll
            )
        {
            self.review = None;
        }
        let interrupts = self.cfg.mode == Mode::Drive;
        let busy = interrupts
            && (!self.queue.is_empty() || !self.b.input.held().is_empty() || !self.unreported_buttons.is_empty());
        let d = self.arbiter.observe(e, busy);
        let scope = match d {
            Decision::Ignore => return Ok(d),
            Decision::Interrupt => {
                self.interrupted = true;
                NackScope::UserInput
            }
            Decision::KillAll => {
                self.stopped = true;
                NackScope::Escape
            }
        };
        let released = self.release_input();
        self.flush_voice();
        self.wake = None;
        let cmd_ids: Vec<String> = self.queue.drain(..).map(|c| c.cmd_id).collect();
        let at = self.now();
        self.final_gate.record_interrupt(at, true);
        if let Some(overlay) = self.b.overlay.as_mut() {
            overlay.clear();
        }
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
        self.reset_private_state();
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
            let r = c.run(&press("t1"), None).map(|v| v["via"].clone());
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
        assert!(c.run(&press("t2"), None).is_ok());
        assert_eq!(tables[0]["elements"], tables[2]["elements"]);
        assert_eq!(tables[0]["elements"][0].get("window"), None, "never sent");
    }

    struct PrivateState {
        order: Vec<String>,
        observed: Vec<(TargetBinding, [f64; 4], u32)>,
        resets: usize,
        guarded: Vec<(Vec<plan::PlannedEvent>, TargetBinding, u32, u32)>,
        guarded_result: Result<&'static str, String>,
        windows: Vec<privacy::WindowInfo>,
        detached_ime: Option<privacy::WindowInfo>,
        frame_size: [u32; 2],
        bounds: Option<[f64; 4]>,
        verify_ok: bool,
        grab_ok: bool,
        ax_ok: bool,
        last_single_window_captured_at: FrameCaptureTime,
        input_posted_at: std::cell::Cell<Option<Instant>>,
        ax_posted_at: std::cell::Cell<Option<Instant>>,
        last_dispatched_at: std::cell::Cell<Option<Instant>>,
        supports_private_click: bool,
        supports_bound_type: bool,
        post_via_override: Option<&'static str>,
        bind_calls: Vec<(TargetBinding, Mapping, [f64; 2])>,
        bind_results: VecDeque<Result<Option<FakeBoundHandle>, String>>,
    }

    #[derive(Clone)]
    struct FakeBoundHandle {
        caret: [u32; 4],
        valid: std::rc::Rc<std::cell::Cell<bool>>,
        valid_calls: std::rc::Rc<std::cell::Cell<usize>>,
        inserted: std::rc::Rc<std::cell::RefCell<Vec<String>>>,
        insert_at: std::rc::Rc<std::cell::Cell<Option<Instant>>>,
        insert_error: Option<String>,
        dropped: std::rc::Rc<std::cell::Cell<bool>>,
    }

    impl FakeBoundHandle {
        fn new(caret: [u32; 4]) -> Self {
            Self {
                caret,
                valid: std::rc::Rc::new(std::cell::Cell::new(true)),
                valid_calls: std::rc::Rc::new(std::cell::Cell::new(0)),
                inserted: std::rc::Rc::new(std::cell::RefCell::new(Vec::new())),
                insert_at: Default::default(),
                insert_error: None,
                dropped: std::rc::Rc::new(std::cell::Cell::new(false)),
            }
        }
    }

    struct FakeBoundText(FakeBoundHandle);

    impl crate::backend::BoundText for FakeBoundText {
        fn caret(&self) -> [u32; 4] {
            self.0.caret
        }
        fn valid(&self) -> bool {
            self.0.valid_calls.set(self.0.valid_calls.get() + 1);
            self.0.valid.get()
        }
        fn insert(self: Box<Self>, text: &str) -> Result<Instant, String> {
            self.0.inserted.borrow_mut().push(text.to_string());
            match &self.0.insert_error {
                Some(err) => Err(err.clone()),
                None => {
                    let at = Instant::now();
                    self.0.insert_at.set(Some(at));
                    Ok(at)
                }
            }
        }
    }

    impl Drop for FakeBoundText {
        fn drop(&mut self) {
            self.0.dropped.set(true);
        }
    }

    struct CaptureWrap(
        Box<dyn crate::backend::Capture>,
        std::rc::Rc<std::cell::RefCell<PrivateState>>,
    );

    impl crate::backend::Capture for CaptureWrap {
        fn verify_display(&self) -> Result<(), String> {
            self.1
                .borrow()
                .verify_ok
                .then_some(())
                .ok_or_else(|| "display_changed".into())
        }
        fn displays(&self) -> Vec<DisplayInfo> {
            self.0.displays()
        }
        fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
            (display == 1).then(|| self.1.borrow().bounds).flatten()
        }
        fn windows(&self) -> Vec<privacy::WindowInfo> {
            let s = self.1.borrow();
            s.windows.iter().chain(&s.detached_ime).cloned().collect()
        }
        fn bound_capture_windows(&self) -> Vec<privacy::WindowInfo> {
            self.1.borrow().windows.clone()
        }
        fn grab(&mut self, display: u32, plan: &privacy::CapturePlan) -> Result<crate::backend::Frame, String> {
            let (ok, [width, height]) = {
                let mut s = self.1.borrow_mut();
                let n = s.order.iter().filter(|e| e.starts_with("grab:")).count() + 1;
                s.order.push(format!("grab:{n}"));
                (s.grab_ok, s.frame_size)
            };
            if !ok {
                return Err("grab failed".into());
            }
            let mut frame = self.0.grab(display, plan)?;
            frame.width = width;
            frame.height = height;
            Ok(frame)
        }
        fn grab_with_time(
            &mut self,
            display: u32,
            plan: &privacy::CapturePlan,
        ) -> Result<(crate::backend::Frame, FrameCaptureTime), String> {
            let frame = self.grab(display, plan)?;
            Ok((frame, self.1.borrow().last_single_window_captured_at))
        }
    }

    struct AxWrap(
        Box<dyn crate::backend::Accessibility>,
        std::rc::Rc<std::cell::RefCell<PrivateState>>,
    );

    impl crate::backend::Accessibility for AxWrap {
        fn supports_bound_type(&self) -> bool {
            self.1.borrow().supports_bound_type
        }
        fn bind_text(
            &mut self,
            target: TargetBinding,
            mapping: Mapping,
            point: [f64; 2],
        ) -> Result<Option<Box<dyn crate::backend::BoundText>>, String> {
            let mut s = self.1.borrow_mut();
            s.bind_calls.push((target, mapping, point));
            match s.bind_results.pop_front() {
                Some(Ok(Some(handle))) => Ok(Some(Box::new(FakeBoundText(handle)))),
                Some(Ok(None)) | None => Ok(None),
                Some(Err(err)) => Err(err),
            }
        }
        fn tree(
            &mut self,
            target: TargetBinding,
            region: [f64; 4],
            frame: [u32; 2],
        ) -> Result<Vec<privacy::AxNode>, String> {
            if !self.1.borrow().ax_ok {
                return Err("ax failed".into());
            }
            self.0.tree(target, region, frame)
        }
        fn act(
            &mut self,
            target: TargetBinding,
            element: &AxElement,
            action: &AxAction,
        ) -> Result<&'static str, String> {
            let out = self.0.act(target, element, action);
            if out.is_ok() {
                let at = Instant::now();
                let s = self.1.borrow();
                s.ax_posted_at.set(Some(at));
                s.last_dispatched_at.set(Some(at));
            }
            out
        }
        fn take_posted_at(&mut self) -> Option<Instant> {
            self.1.borrow().ax_posted_at.take()
        }
    }

    struct InputWrap(
        Box<dyn crate::backend::Input>,
        std::rc::Rc<std::cell::RefCell<PrivateState>>,
    );

    impl crate::backend::Input for InputWrap {
        fn supports_private_click(&self) -> bool {
            self.1.borrow().supports_private_click
        }
        fn observe_private_frame(&mut self, target: TargetBinding, region: [f64; 4], seq: u32) {
            let mut s = self.1.borrow_mut();
            s.order.push(format!("observe:{seq}"));
            s.observed.push((target, region, seq));
        }
        fn reset_private_frames(&mut self) {
            self.1.borrow_mut().resets += 1;
        }
        fn post_native_background(
            &mut self,
            events: &[plan::PlannedEvent],
            target: TargetBinding,
        ) -> Result<&'static str, String> {
            self.1.borrow_mut().order.push("native-window".into());
            self.post(events, Mode::Background, Some(target))
        }
        fn guarded_click(
            &mut self,
            events: &[plan::PlannedEvent],
            target: TargetBinding,
            source: u32,
            latest: u32,
        ) -> Result<&'static str, String> {
            let mut s = self.1.borrow_mut();
            s.guarded.push((events.to_vec(), target, source, latest));
            let out = s.guarded_result.clone();
            if out.is_ok() {
                let at = Instant::now();
                s.input_posted_at.set(Some(at));
                s.last_dispatched_at.set(Some(at));
            }
            out
        }
        fn name(&self) -> &'static str {
            self.0.name()
        }
        fn post(
            &mut self,
            events: &[plan::PlannedEvent],
            mode: Mode,
            target: Option<TargetBinding>,
        ) -> Result<&'static str, String> {
            let via = self.0.post(events, mode, target)?;
            let at = Instant::now();
            let s = self.1.borrow();
            s.input_posted_at.set(Some(at));
            s.last_dispatched_at.set(Some(at));
            Ok(s.post_via_override.unwrap_or(via))
        }
        fn held(&self) -> Vec<String> {
            self.0.held()
        }
        fn release_all(&mut self) -> Result<Vec<String>, String> {
            self.0.release_all()
        }
        fn take_posted_at(&mut self) -> Option<Instant> {
            self.1.borrow().input_posted_at.take()
        }
    }

    fn private_click_client(
        handshake: bool,
    ) -> (
        Client<MemTransport>,
        MemTransport,
        FakeHandles,
        std::rc::Rc<std::cell::RefCell<PrivateState>>,
    ) {
        use std::cell::RefCell;
        use std::rc::Rc;

        let (mut backends, handles) = fakes::backends(Some(APP));
        handles.tree.borrow_mut().push(save(Some(0xA0)));
        let state = Rc::new(RefCell::new(PrivateState {
            order: Vec::new(),
            observed: Vec::new(),
            resets: 0,
            guarded: Vec::new(),
            guarded_result: Ok("pid-events"),
            windows: backends.capture.windows(),
            detached_ime: None,
            frame_size: fakes::FIXTURE_SIZE,
            bounds: backends.capture.display_bounds(1),
            verify_ok: true,
            grab_ok: true,
            ax_ok: true,
            last_single_window_captured_at: FrameCaptureTime::Unsupported,
            input_posted_at: std::cell::Cell::new(None),
            ax_posted_at: std::cell::Cell::new(None),
            last_dispatched_at: std::cell::Cell::new(None),
            supports_private_click: true,
            supports_bound_type: false,
            post_via_override: None,
            bind_calls: Vec::new(),
            bind_results: VecDeque::new(),
        }));
        backends.capture = Box::new(CaptureWrap(backends.capture, state.clone()));
        backends.ax = Box::new(AxWrap(backends.ax, state.clone()));
        backends.input = Box::new(InputWrap(backends.input, state.clone()));

        let mut cfg = ClientConfig::new("stardive-windows/0.1");
        cfg.mode = Mode::Background;
        cfg.owner_token = Some("owner-secret".into());
        cfg.scope = CaptureScope::Private {
            display: 1,
            binding: APP,
            name: "FixtureApp".into(),
        };
        let (end, mut peer) = mem_pair();
        let mut client = Client::new(cfg, end, backends);
        if handshake {
            let server = std::thread::spawn(move || {
                let Some(Incoming::Text(line)) = peer.recv(Duration::from_secs(1)).unwrap() else {
                    panic!("missing session.create");
                };
                let msg: Value = serde_json::from_str(&line).unwrap();
                let nonce = msg["data"]["owner_nonce"].as_str().unwrap();
                let proof = owner::proof("owner-secret", owner::Role::Brain, nonce);
                peer.send_text(encode(
                    ev::SESSION_CREATED,
                    Some("s1"),
                    0.0,
                    1,
                    &json!({"session": "s1", "brain": "test", "owner_proof": proof}),
                ))
                .unwrap();
                peer
            });
            client.start(Duration::from_secs(1)).unwrap();
            peer = server.join().unwrap();
        }
        (client, peer, handles, state)
    }

    fn drain(peer: &mut MemTransport) -> Vec<Value> {
        let mut out = Vec::new();
        while let Some(msg) = peer.recv(Duration::ZERO).unwrap() {
            if let Incoming::Text(text) = msg {
                out.push(serde_json::from_str(&text).unwrap());
            }
        }
        out
    }

    fn send_cmd(client: &mut Client<MemTransport>, peer: &mut MemTransport, cmds: Value) -> Vec<Value> {
        peer.send_text(encode(ev::COMMANDS, Some("s1"), 1.0, 99, &json!({"cmds": cmds})))
            .unwrap();
        client.pump(Duration::from_millis(200)).unwrap();
        drain(peer)
            .into_iter()
            .filter(|m| m["type"] == ev::COMMAND_RESULTS)
            .flat_map(|m| m["data"]["results"].as_array().cloned().unwrap_or_default())
            .collect()
    }

    fn pclick(id: &str, src: u32, latest: u32) -> Value {
        json!({"cmd_id":id,"line":"click 640 400","seq":src,"frame_seq":src,"private_click_seq":latest,"mode":"background"})
    }

    #[test]
    fn private_click_that_ages_in_transit_cannot_be_downgraded() {
        let (mut c, mut peer, h, s) = private_click_client(true);
        c.start_seed_live("Raixis-Qwen").unwrap();
        assert!(c.capture_once().unwrap() && c.capture_once().unwrap());
        drain(&mut peer);
        let plain = |seq| json!({"cmd_id":format!("c{seq}"),"line":"click 640 400","seq":seq,"frame_seq":seq,"mode":"background"});
        let results = send_cmd(&mut c, &mut peer, json!([plain(1), plain(2)]));
        assert_eq!(results[0]["error"], "stale_target");
        assert_eq!(results[1]["ok"], true);
        assert_eq!(h.posted.borrow().len(), 3);
        assert!(s.borrow().guarded.is_empty());
    }

    #[test]
    fn private_click_does_not_span_a_release_or_an_intervening_input() {
        for boundary in ["Listening", "release_input", "press tab", "release all"] {
            let (mut c, mut peer, _, s) = private_click_client(true);
            c.start_seed_live("Raixis-Qwen").unwrap();
            assert!(c.capture_once().unwrap() && c.capture_once().unwrap());
            drain(&mut peer);
            let resets = s.borrow().resets;
            let mut batch = vec![];
            match boundary {
                "Listening" => {
                    peer.send_text(encode(
                        ev::LABEL_UPDATED,
                        Some("s1"),
                        1.0,
                        2,
                        &json!({"label":boundary}),
                    ))
                    .unwrap();
                    c.pump(Duration::from_millis(100)).unwrap();
                }
                "release_input" => assert!(c.release_input().is_empty()),
                line => batch.push(json!({"cmd_id":"change","line":line,"seq":2,"frame_seq":2,"mode":"background"})),
            }
            batch.push(pclick("old", 1, 2));
            let results = send_cmd(&mut c, &mut peer, json!(batch));
            assert_eq!(results.len(), batch.len());
            if results.len() == 2 {
                assert_eq!(results[0]["ok"], true, "{boundary} {results:?}");
            }
            assert_eq!(results.last().unwrap()["error"], "stale_target", "{boundary}");
            assert!(s.borrow().resets > resets && s.borrow().guarded.is_empty());
            assert!(c.capture_once().unwrap());
            assert_eq!(
                send_cmd(&mut c, &mut peer, json!([pclick("mixed", 2, 3)]))[0]["error"],
                "stale_target"
            );
            assert!(c.capture_once().unwrap());
            assert_eq!(
                send_cmd(&mut c, &mut peer, json!([pclick("fresh", 3, 4)]))[0]["ok"],
                true
            );
            assert_eq!(s.borrow().guarded.len(), 1);
        }
    }

    #[test]
    fn private_click_positive_path_observes_before_grab_and_never_replays() {
        let (mut c, mut peer, h, s) = private_click_client(true);
        // Frame 1 before Raixis-Qwen live starts: must not observe private frame.
        assert!(c.capture_once().unwrap());
        assert!(s.borrow().observed.is_empty());

        let resets_before = s.borrow().resets;
        c.start_seed_live("Raixis-Qwen").unwrap();
        assert!(s.borrow().resets > resets_before);
        s.borrow_mut().order.clear();

        assert!(c.capture_once().unwrap()); // seq 2
        assert!(c.capture_once().unwrap()); // seq 3
        drain(&mut peer);

        assert_eq!(s.borrow().order, ["observe:2", "grab:1", "observe:3", "grab:2"]);
        assert_eq!(
            s.borrow().observed,
            [
                (APP, [92.0, 92.0, 816.0, 516.0], 2),
                (APP, [92.0, 92.0, 816.0, 516.0], 3),
            ]
        );

        // Frame 1 predates Raixis-Qwen live, so source=1..latest=3 must fail.
        assert_eq!(
            send_cmd(&mut c, &mut peer, json!([pclick("pre", 1, 3)]))[0]["error"],
            "stale_target"
        );
        assert!(s.borrow().guarded.is_empty() && h.posted.borrow().is_empty());

        // Valid guarded click on unbroken live frames 2 -> 3.
        let r = send_cmd(&mut c, &mut peer, json!([pclick("ok1", 2, 3)]));
        assert_eq!(r[0]["ok"], true, "{r:?}");
        assert_eq!(r[0]["observed"]["via"], "pid-events");
        assert!(h.posted.borrow().is_empty());
        assert_eq!(s.borrow().guarded.len(), 1);
        let (events, target, source, latest) = &s.borrow().guarded[0];
        assert_eq!((*target, *source, *latest), (APP, 2, 3));
        assert!(matches!(
            events.as_slice(),
            [
                plan::PlannedEvent::MouseMove { .. },
                plan::PlannedEvent::MouseDown {
                    button: lines::Button::Left
                },
                plan::PlannedEvent::MouseUp {
                    button: lines::Button::Left
                }
            ]
        ));

        // Once sent, the same sequence cannot replay.
        assert_eq!(
            send_cmd(&mut c, &mut peer, json!([pclick("replay", 2, 3)]))[0]["error"],
            "stale_target"
        );
        assert_eq!(s.borrow().guarded.len(), 1);
        assert!(h.posted.borrow().is_empty());
    }

    #[test]
    fn private_click_requires_verified_handshake_and_active_raixis_qwen() {
        // Without handshake, even Raixis-Qwen never observes or clicks.
        let (mut c, mut peer, h, s) = private_click_client(false);
        c.start_seed_live("Raixis-Qwen").unwrap();
        assert!(c.capture_once().unwrap() && c.capture_once().unwrap());
        assert!(s.borrow().observed.is_empty());
        assert_eq!(
            send_cmd(&mut c, &mut peer, json!([pclick("c1", 1, 2)]))[0]["error"],
            "stale_target"
        );
        assert!(s.borrow().guarded.is_empty() && h.posted.borrow().is_empty());

        // Non-Qwen routes never observe or allow private_click_seq.
        for route in ["Raixis-Realtime", "Raixis-Live", "Seed-Realtime"] {
            let (mut c, mut peer, h, s) = private_click_client(true);
            c.start_seed_live(route).unwrap();
            assert!(c.capture_once().unwrap() && c.capture_once().unwrap());
            assert!(s.borrow().observed.is_empty(), "{route}");
            assert_eq!(
                send_cmd(&mut c, &mut peer, json!([pclick("c1", 1, 2)]))[0]["error"],
                "stale_target"
            );
            assert!(s.borrow().guarded.is_empty() && h.posted.borrow().is_empty());
        }

        // Stopping Raixis-Qwen resets private frames and blocks further private clicks.
        let (mut c, mut peer, _, s) = private_click_client(true);
        c.start_seed_live("Raixis-Qwen").unwrap();
        assert!(c.capture_once().unwrap() && c.capture_once().unwrap());
        let resets = s.borrow().resets;
        c.stop_seed_live().unwrap();
        assert!(s.borrow().resets > resets);
        assert_eq!(
            send_cmd(&mut c, &mut peer, json!([pclick("c1", 1, 2)]))[0]["error"],
            "stale_target"
        );
        assert!(s.borrow().guarded.is_empty());

        // Mutating owner_token after handshake invalidates private_click.
        let (mut c, mut peer, _, s) = private_click_client(true);
        c.start_seed_live("Raixis-Qwen").unwrap();
        assert!(c.capture_once().unwrap() && c.capture_once().unwrap());
        c.cfg.owner_token = Some("other-token".into());
        assert_eq!(
            send_cmd(&mut c, &mut peer, json!([pclick("c1", 1, 2)]))[0]["error"],
            "stale_target"
        );
        assert!(s.borrow().guarded.is_empty());
    }

    #[test]
    fn private_click_resets_on_pause_restart_stop_failure_and_multi_window() {
        // 1. Paused label resets.
        let (mut c, mut peer, _, s) = private_click_client(true);
        c.start_seed_live("Raixis-Qwen").unwrap();
        assert!(c.capture_once().unwrap() && c.capture_once().unwrap());
        let before = s.borrow().resets;
        peer.send_text(encode(
            ev::LABEL_UPDATED,
            Some("s1"),
            1.0,
            2,
            &json!({"label": "Paused"}),
        ))
        .unwrap();
        c.pump(Duration::from_millis(100)).unwrap();
        assert!(s.borrow().resets > before);
        assert_eq!(
            send_cmd(&mut c, &mut peer, json!([pclick("p", 1, 2)]))[0]["error"],
            "stale_target"
        );

        // 2. Restarting Raixis-Qwen resets prior frames.
        let (mut c, mut peer, _, s) = private_click_client(true);
        c.start_seed_live("Raixis-Qwen").unwrap();
        assert!(c.capture_once().unwrap());
        let before = s.borrow().resets;
        c.start_seed_live("Raixis-Qwen").unwrap();
        assert!(s.borrow().resets > before);
        assert!(c.capture_once().unwrap());
        assert_eq!(
            send_cmd(&mut c, &mut peer, json!([pclick("r", 1, 2)]))[0]["error"],
            "stale_target"
        );

        // 3. Grab failure resets observed frame.
        let (mut c, mut peer, _, s) = private_click_client(true);
        c.start_seed_live("Raixis-Qwen").unwrap();
        assert!(c.capture_once().unwrap());
        s.borrow_mut().grab_ok = false;
        let before = s.borrow().resets;
        assert!(c.capture_once().is_err());
        assert!(s.borrow().resets > before);
        s.borrow_mut().grab_ok = true;
        assert!(c.capture_once().unwrap());
        assert_eq!(
            send_cmd(&mut c, &mut peer, json!([pclick("f", 1, 2)]))[0]["error"],
            "stale_target"
        );

        // 4. Multi-window (cross-window) resets and refuses to observe.
        let (mut c, mut peer, _, s) = private_click_client(true);
        c.start_seed_live("Raixis-Qwen").unwrap();
        assert!(c.capture_once().unwrap());
        s.borrow_mut().windows.push(privacy::WindowInfo {
            owner: APP,
            rect: [950.0, 100.0, 200.0, 200.0],
            on_screen: true,
        });
        let (before, obs_before) = (s.borrow().resets, s.borrow().observed.len());
        assert!(c.capture_once().unwrap());
        assert!(s.borrow().resets > before && s.borrow().observed.len() == obs_before);
        assert_eq!(
            send_cmd(&mut c, &mut peer, json!([pclick("m", 1, 2)]))[0]["error"],
            "stale_target"
        );

        // 5. Window move resets old region, then consecutive frames at new region succeed.
        let (mut c, mut peer, _, s) = private_click_client(true);
        c.start_seed_live("Raixis-Qwen").unwrap();
        assert!(c.capture_once().unwrap());
        s.borrow_mut().windows[0].rect = [120.0, 110.0, 800.0, 500.0];
        let before = s.borrow().resets;
        assert!(c.capture_once().unwrap());
        assert!(s.borrow().resets > before);
        assert!(c.capture_once().unwrap());
        let r = send_cmd(&mut c, &mut peer, json!([pclick("old", 1, 3), pclick("new", 2, 3)]));
        assert_eq!(
            (r[0]["error"].as_str(), r[1]["ok"].as_bool()),
            (Some("stale_target"), Some(true))
        );
        assert_eq!(s.borrow().guarded.len(), 1);
    }

    #[test]
    fn private_click_rejects_bad_lines_seq_mixed_fields_and_evicted_source() {
        let (mut c, mut peer, h, s) = private_click_client(true);
        c.start_seed_live("Raixis-Qwen").unwrap();
        for _ in 0..3 {
            assert!(c.capture_once().unwrap());
        }
        drain(&mut peer);

        let bad_cmds = vec![
            json!({"cmd_id":"v1","line":"click 640 400","seq":1,"frame_seq":1,"private_click_seq":null,"mode":"background"}),
            json!({"cmd_id":"v2","line":"click 640 400","seq":1,"frame_seq":1,"private_click_seq":false,"mode":"background"}),
            json!({"cmd_id":"v3","line":"click 640 400","seq":1,"frame_seq":1,"private_click_seq":true,"mode":"background"}),
            json!({"cmd_id":"v4","line":"click 640 400","seq":1,"frame_seq":1,"private_click_seq":0,"mode":"background"}),
            json!({"cmd_id":"v5","line":"click 640 400","seq":1,"frame_seq":1,"private_click_seq":-1,"mode":"background"}),
            json!({"cmd_id":"v6","line":"click 640 400","seq":1,"frame_seq":1,"private_click_seq":"3","mode":"background"}),
            json!({"cmd_id":"v7","line":"click 640 400","seq":1,"frame_seq":1,"private_click_seq":3.0,"mode":"background"}),
            json!({"cmd_id":"v8","line":"click 640 400","seq":1,"frame_seq":1,"private_click_seq":4294967296_u64,"mode":"background"}),
            json!({"cmd_id":"m1","line":"click 640 400","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background","single_window":true}),
            json!({"cmd_id":"m2","line":"click 640 400","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background","element":{"table":"t1","n":1}}),
            json!({"cmd_id":"m3","line":"click 640 400","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background","target":{"x":640,"y":400,"display":1}}),
            json!({"cmd_id":"m4","line":"click 640 400","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background","open_folder":{"table":"t1","n":1}}),
            json!({"cmd_id":"m5","line":"click 640 400","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background","after_click":"c0"}),
            json!({"cmd_id":"m6","line":"click 640 400","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background","confirm_handoff":true}),
            json!({"cmd_id":"m7","line":"click 640 400","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background","confirm_token":"cfm_test"}),
            json!({"cmd_id":"s1","line":"click 640 400","frame_seq":1,"private_click_seq":3,"mode":"background"}),
            json!({"cmd_id":"s2","line":"click 640 400","seq":1,"private_click_seq":3,"mode":"background"}),
            json!({"cmd_id":"s3","line":"click 640 400","seq":0,"frame_seq":0,"private_click_seq":3,"mode":"background"}),
            json!({"cmd_id":"s4","line":"click 640 400","seq":1,"frame_seq":2,"private_click_seq":3,"mode":"background"}),
            json!({"cmd_id":"s5","line":"click 640 400","seq":3,"frame_seq":3,"private_click_seq":3,"mode":"background"}),
            json!({"cmd_id":"s6","line":"click 640 400","seq":2,"frame_seq":2,"private_click_seq":1,"mode":"background"}),
            json!({"cmd_id":"s7","line":"click 640 400","seq":1,"frame_seq":1,"private_click_seq":2,"mode":"background"}),
            json!({"cmd_id":"s8","line":"click 640 400","seq":1,"frame_seq":1,"private_click_seq":4,"mode":"background"}),
            json!({"cmd_id":"l1","line":"click 640 400 left","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background"}),
            json!({"cmd_id":"l2","line":"click 640 400 x1","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background"}),
            json!({"cmd_id":"l3","line":"click 640 400 x2","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background"}),
            json!({"cmd_id":"l4","line":"click 640 400 right","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background"}),
            json!({"cmd_id":"l5","line":"click 640, 400","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background"}),
            json!({"cmd_id":"l6","line":"click 640  400","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background"}),
            json!({"cmd_id":"l7","line":"CLICK 640 400","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background"}),
            json!({"cmd_id":"l8","line":" click 640 400","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background"}),
            json!({"cmd_id":"l9","line":"click 640 400 ","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background"}),
            json!({"cmd_id":"l10","line":"click 640.0 400","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background"}),
            json!({"cmd_id":"l11","line":"click 0640 400","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background"}),
            json!({"cmd_id":"l12","line":"double 640 400","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background"}),
            json!({"cmd_id":"l13","line":"move 640 400","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background"}),
            json!({"cmd_id":"l14","line":"wait 10000","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background"}),
            json!({"cmd_id":"l15","line":"say \"hi\"","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background"}),
            json!({"cmd_id":"d1","line":"click 640 400","seq":1,"frame_seq":1,"private_click_seq":3}),
            json!({"cmd_id":"d2","line":"click 640 400","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"drive"}),
            json!({"cmd_id":"b1","line":"click 2000 400","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background"}),
            json!({"cmd_id":"b2","line":"click 1 1","seq":1,"frame_seq":1,"private_click_seq":3,"mode":"background"}),
        ];
        let results = send_cmd(&mut c, &mut peer, json!(bad_cmds));
        assert_eq!(results.len(), bad_cmds.len());
        for res in &results {
            assert_eq!(
                (res["ok"].as_bool(), res["error"].as_str()),
                (Some(false), Some("stale_target")),
                "{res}"
            );
        }
        assert!(s.borrow().guarded.is_empty() && h.posted.borrow().is_empty());

        for _ in 0..KEEP_FRAMES {
            assert!(c.capture_once().unwrap());
        }
        drain(&mut peer);
        let latest = c.seq;
        assert_eq!(
            send_cmd(&mut c, &mut peer, json!([pclick("evicted", 1, latest)]))[0]["error"],
            "stale_target"
        );
        assert!(s.borrow().guarded.is_empty());
    }

    #[test]
    fn private_click_rechecks_layout_ax_truncation_held_stop_and_never_falls_back() {
        // Live layout moved or display-clamped edge shift changed keep rect.
        for (before, after) in [
            ([100.0, 100.0, 800.0, 500.0], [105.0, 100.0, 800.0, 500.0]),
            ([0.0, 0.0, 400.0, 300.0], [4.0, 4.0, 396.0, 296.0]),
        ] {
            let (mut c, mut peer, h, s) = private_click_client(true);
            s.borrow_mut().windows[0].rect = before;
            c.start_seed_live("Raixis-Qwen").unwrap();
            assert!(c.capture_once().unwrap() && c.capture_once().unwrap());
            s.borrow_mut().windows[0].rect = after;
            assert_eq!(
                send_cmd(&mut c, &mut peer, json!([pclick("mv", 1, 2)]))[0]["error"],
                "stale_target"
            );
            assert!(s.borrow().guarded.is_empty() && h.posted.borrow().is_empty());
        }

        // AX intermediate flicker (A -> B -> A) and live AX mutation before click.
        let (mut c, mut peer, h, s) = private_click_client(true);
        c.start_seed_live("Raixis-Qwen").unwrap();
        assert!(c.capture_once().unwrap());
        h.tree.borrow_mut()[0].rect[0] = 610;
        assert!(c.capture_once().unwrap());
        h.tree.borrow_mut()[0].rect[0] = 600;
        assert!(c.capture_once().unwrap());
        assert_eq!(
            send_cmd(&mut c, &mut peer, json!([pclick("flk", 1, 3)]))[0]["error"],
            "stale_target"
        );
        assert!(s.borrow().guarded.is_empty());

        let (mut c, mut peer, h, s) = private_click_client(true);
        c.start_seed_live("Raixis-Qwen").unwrap();
        assert!(c.capture_once().unwrap() && c.capture_once().unwrap());
        h.tree.borrow_mut()[0].title = Some("Delete".into());
        assert_eq!(
            send_cmd(&mut c, &mut peer, json!([pclick("ax", 1, 2)]))[0]["error"],
            "stale_target"
        );
        assert!(s.borrow().guarded.is_empty());

        // Truncated AX disqualifies private click both during capture and on live re-read,
        // and SentTable tracks truncation changes even when the 150 kept rows are identical.
        let many = |n: usize| -> Vec<privacy::AxNode> {
            (0..n)
                .map(|i| privacy::AxNode {
                    rect: [(i % 20) as i64 * 10, (i / 20) as i64 * 10, 8, 8],
                    ..save(Some(0xA0))
                })
                .collect()
        };
        let (mut c, mut peer, h, s) = private_click_client(true);
        *h.tree.borrow_mut() = many(privacy::MAX_ELEMENTS + 1);
        c.start_seed_live("Raixis-Qwen").unwrap();
        assert!(c.capture_once().unwrap() && c.capture_once().unwrap());
        assert_eq!(
            send_cmd(&mut c, &mut peer, json!([pclick("t1", 1, 2)]))[0]["error"],
            "stale_target"
        );
        *h.tree.borrow_mut() = many(privacy::MAX_ELEMENTS);
        assert!(c.capture_once().unwrap() && c.capture_once().unwrap()); // seq 3, 4 non-truncated
        assert_eq!(send_cmd(&mut c, &mut peer, json!([pclick("t2", 3, 4)]))[0]["ok"], true);
        assert_eq!(s.borrow().guarded.len(), 1);
        assert!(c.capture_once().unwrap() && c.capture_once().unwrap()); // seq 5, 6 non-truncated
        *h.tree.borrow_mut() = many(privacy::MAX_ELEMENTS + 1);
        assert_eq!(
            send_cmd(&mut c, &mut peer, json!([pclick("t3", 5, 6)]))[0]["error"],
            "stale_target"
        );
        assert_eq!(s.borrow().guarded.len(), 1);

        // Held key, PID reuse, frame size change, verify/bounds/ax failure all reject.
        let (mut c, mut peer, h, s) = private_click_client(true);
        c.start_seed_live("Raixis-Qwen").unwrap();
        assert!(c.capture_once().unwrap() && c.capture_once().unwrap());
        h.held
            .borrow_mut()
            .apply(&plan::PlannedEvent::KeyDown { key: "shift".into() });
        assert_eq!(
            send_cmd(&mut c, &mut peer, json!([pclick("held", 1, 2)]))[0]["error"],
            "stale_target"
        );
        h.held.borrow_mut().clear();
        h.alive.borrow_mut().insert(APP.pid, 999);
        assert_eq!(
            send_cmd(&mut c, &mut peer, json!([pclick("pid", 1, 2)]))[0]["error"],
            "stale_target"
        );
        assert!(s.borrow().guarded.is_empty() && h.posted.borrow().is_empty());

        for kind in ["size", "verify", "bounds", "ax"] {
            let (mut c, mut peer, h, s) = private_click_client(true);
            c.start_seed_live("Raixis-Qwen").unwrap();
            assert!(c.capture_once().unwrap());
            if kind == "size" {
                s.borrow_mut().frame_size = [640, 400];
            }
            assert!(c.capture_once().unwrap());
            match kind {
                "verify" => s.borrow_mut().verify_ok = false,
                "bounds" => s.borrow_mut().bounds = None,
                "ax" => s.borrow_mut().ax_ok = false,
                _ => {}
            }
            assert_eq!(
                send_cmd(&mut c, &mut peer, json!([pclick(kind, 1, 2)]))[0]["error"],
                "stale_target",
                "{kind}"
            );
            assert!(s.borrow().guarded.is_empty() && h.posted.borrow().is_empty());
        }

        // Esc twice during live AX re-read stops without posting or duplicating CommandResult.
        let (mut c, mut peer, h, s) = private_click_client(true);
        c.start_seed_live("Raixis-Qwen").unwrap();
        assert!(c.capture_once().unwrap() && c.capture_once().unwrap());
        drain(&mut peer);
        let reads = h.ax_reads.clone();
        let mut esc = vec![
            safety::UserEvent {
                kind: safety::UserEventKind::KeyDown { escape: true },
                tag: 0,
                t: 1.0,
            },
            safety::UserEvent {
                kind: safety::UserEventKind::KeyDown { escape: true },
                tag: 0,
                t: 1.1,
            },
        ];
        c.set_user_monitor(Box::new(move || {
            if reads.borrow().len() >= 3 {
                std::mem::take(&mut esc)
            } else {
                vec![]
            }
        }));
        let plain = json!({"cmd_id":"stop2","line":"click 640 400","seq":2,"frame_seq":2,"mode":"background"});
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            1.0,
            5,
            &json!({"cmds":[pclick("stop1", 1, 2), plain]}),
        ))
        .unwrap();
        c.pump(Duration::from_millis(200)).unwrap();
        let wire = drain(&mut peer);
        assert!(c.stopped() && s.borrow().guarded.is_empty() && h.posted.borrow().is_empty());
        assert!(
            wire.iter()
                .any(|m| m["type"] == ev::INPUT_NACK && m["data"]["scope"] == "escape")
        );
        let results: Vec<Value> = wire
            .iter()
            .filter(|m| m["type"] == ev::COMMAND_RESULTS)
            .flat_map(|m| m["data"]["results"].as_array().cloned().unwrap_or_default())
            .collect();
        assert_eq!(results.len(), 2, "{results:?}");

        // Backend error never falls back to post, and ordinary click keeps using Input::post.
        let (mut c, mut peer, h, s) = private_click_client(true);
        c.start_seed_live("Raixis-Qwen").unwrap();
        assert!(c.capture_once().unwrap() && c.capture_once().unwrap());
        s.borrow_mut().guarded_result = Err("off_target_window".into());
        let r = send_cmd(&mut c, &mut peer, json!([pclick("err1", 1, 2)]));
        assert_eq!(
            (r[0]["ok"].as_bool(), r[0]["error"].as_str()),
            (Some(false), Some("off_target_window"))
        );
        assert_eq!(
            (
                s.borrow().guarded.len(),
                h.posted.borrow().len(),
                c.refusal_hints().count()
            ),
            (1, 0, 1)
        );
        let plain = json!({"cmd_id":"plain","line":"click 640 400","seq":2,"frame_seq":2,"mode":"background"});
        assert_eq!(send_cmd(&mut c, &mut peer, json!([plain]))[0]["ok"], true);
        assert_eq!((s.borrow().guarded.len(), h.posted.borrow().len()), (1, 3));
    }

    fn last_frame_meta(peer: &mut MemTransport) -> Value {
        drain(peer)
            .into_iter()
            .rfind(|m| m["type"] == ev::FRAME_META)
            .expect("missing media.frame.meta")["data"]
            .clone()
    }

    #[test]
    fn single_window_captured_at_bounds_conservative_time_and_rejects_invalid() {
        let started = Instant::now();
        let grab_started = started + Duration::from_millis(200);
        let post_grab = started + Duration::from_millis(210);

        assert_eq!(
            single_window_captured_at(
                started,
                grab_started,
                post_grab,
                FrameCaptureTime::Known(started + Duration::from_millis(100)),
            ),
            0.1
        );
        assert_eq!(
            single_window_captured_at(
                started,
                grab_started,
                post_grab,
                FrameCaptureTime::Known(started + Duration::from_millis(205)),
            ),
            0.2
        );
        assert_eq!(
            single_window_captured_at(started, grab_started, post_grab, FrameCaptureTime::Unsupported),
            0.2
        );
        assert_eq!(
            single_window_captured_at(started, grab_started, post_grab, FrameCaptureTime::Unavailable),
            0.0
        );
        assert_eq!(
            single_window_captured_at(
                started,
                grab_started,
                post_grab,
                FrameCaptureTime::Known(post_grab + Duration::from_millis(1)),
            ),
            0.0
        );
        if let Some(before_session) = started.checked_sub(Duration::from_millis(50)) {
            assert_eq!(
                single_window_captured_at(
                    started,
                    grab_started,
                    post_grab,
                    FrameCaptureTime::Known(before_session)
                ),
                0.0
            );
        }
    }

    #[test]
    fn single_window_wgc_capture_time_bounds_meta_captured_and_preserves_other_modes() {
        let (mut c, mut peer, _, s) = private_click_client(true);
        let started = Instant::now() - Duration::from_secs(1);
        c.started = started;
        c.start_seed_live("Raixis-Qwen").unwrap();

        let stale = started + Duration::from_millis(100);
        s.borrow_mut().last_single_window_captured_at = FrameCaptureTime::Known(stale);
        assert!(c.capture_once().unwrap());
        assert_eq!(last_frame_meta(&mut peer)["captured"].as_f64().unwrap(), 0.1);

        let click = json!({"cmd_id":"c1","line":"click 640 400","seq":1,"frame_seq":1,"mode":"background"});
        let res = send_cmd(&mut c, &mut peer, json!([click]));
        assert_eq!(res[0]["ok"], true);
        let cmd_at = res[0]["at"].as_f64().unwrap();
        assert!(cmd_at >= 1.0, "{cmd_at}");

        // Stale frame and repeated empty-pool reuse keep the same pre-input timestamp.
        assert!(c.capture_once().unwrap());
        let stale_cap = last_frame_meta(&mut peer)["captured"].as_f64().unwrap();
        assert!(c.capture_once().unwrap());
        let reused_cap = last_frame_meta(&mut peer)["captured"].as_f64().unwrap();
        assert_eq!((stale_cap, reused_cap), (0.1, 0.1));
        assert!(reused_cap <= cmd_at);

        // Fresh post-input frame is not falsely rejected.
        let fresh = Instant::now();
        s.borrow_mut().last_single_window_captured_at = FrameCaptureTime::Known(fresh);
        assert!(c.capture_once().unwrap());
        let fresh_cap = last_frame_meta(&mut peer)["captured"].as_f64().unwrap();
        assert!(fresh_cap > cmd_at, "{fresh_cap} > {cmd_at}");

        // Unavailable or future timestamps never masquerade as fresh frames.
        for bad in [
            FrameCaptureTime::Unavailable,
            FrameCaptureTime::Known(Instant::now() + Duration::from_secs(60)),
        ] {
            s.borrow_mut().last_single_window_captured_at = bad;
            assert!(c.capture_once().unwrap());
            assert_eq!(last_frame_meta(&mut peer)["captured"].as_f64().unwrap(), 0.0);
        }

        // Unsupported backend and multi-window plans keep the pre-grab timestamp.
        s.borrow_mut().last_single_window_captured_at = FrameCaptureTime::Unsupported;
        assert!(c.capture_once().unwrap());
        assert!(last_frame_meta(&mut peer)["captured"].as_f64().unwrap() >= cmd_at);

        s.borrow_mut().last_single_window_captured_at = FrameCaptureTime::Unavailable;
        s.borrow_mut().windows.push(privacy::WindowInfo {
            owner: APP,
            rect: [950.0, 100.0, 200.0, 200.0],
            on_screen: true,
        });
        assert!(c.capture_once().unwrap());
        assert!(last_frame_meta(&mut peer)["captured"].as_f64().unwrap() >= cmd_at);

        // Non-negotiated, non-Qwen live, and ordinary sessions keep pre-grab timestamps.
        for (handshake, route) in [
            (false, Some("Raixis-Qwen")),
            (true, Some("Raixis-Realtime")),
            (true, None),
        ] {
            let (mut c2, mut peer2, _, s2) = private_click_client(handshake);
            c2.started = Instant::now() - Duration::from_secs(1);
            if let Some(r) = route {
                c2.start_seed_live(r).unwrap();
            }
            s2.borrow_mut().last_single_window_captured_at = FrameCaptureTime::Unavailable;
            assert!(c2.capture_once().unwrap());
            let cap2 = last_frame_meta(&mut peer2)["captured"].as_f64().unwrap();
            assert!(cap2 >= 1.0, "handshake={handshake} route={route:?} cap={cap2}");
        }
    }

    #[test]
    fn command_ack_at_uses_posted_instant_within_bounds_and_falls_back() {
        let started = Instant::now();
        let pre_run = started + Duration::from_millis(100);
        let validation_frame = started + Duration::from_millis(120);
        let posted = started + Duration::from_millis(130);
        let in_action_repaint = started + Duration::from_millis(145);
        let post_run = started + Duration::from_millis(160);

        // Validation-phase frame <= at < in-action repaint < post_run.
        for ack in [
            command_ack_at(started, pre_run, post_run, Some(posted), None),
            command_ack_at(started, pre_run, post_run, None, Some(posted)),
        ] {
            let val_cap =
                single_window_captured_at(started, post_run, post_run, FrameCaptureTime::Known(validation_frame));
            let repaint_cap =
                single_window_captured_at(started, post_run, post_run, FrameCaptureTime::Known(in_action_repaint));
            assert_eq!(ack, 0.13);
            assert!(val_cap <= ack && repaint_cap > ack);
        }
        assert_eq!(command_ack_at(started, pre_run, post_run, None, None), 0.16);
        assert_eq!(
            command_ack_at(
                started,
                pre_run,
                post_run,
                Some(started + Duration::from_millis(99)),
                None
            ),
            0.16
        );
        assert_eq!(
            command_ack_at(
                started,
                pre_run,
                post_run,
                None,
                Some(post_run + Duration::from_millis(1))
            ),
            0.16
        );
        assert_eq!(
            command_ack_at(started, pre_run, post_run, Some(posted), Some(posted)),
            0.16
        );
    }

    #[test]
    fn command_ack_at_tracks_dispatch_instant_for_active_private_qwen_only() {
        let (mut c, mut peer, _, s) = private_click_client(true);
        c.started = Instant::now() - Duration::from_secs(1);
        c.start_seed_live("Raixis-Qwen").unwrap();
        assert!(c.capture_once().unwrap() && c.capture_once().unwrap());
        drain(&mut peer);

        // Active Raixis-Qwen: UIA act, plain post, and guarded_click report the exact posted instant.
        for cmd in [
            json!({"cmd_id":"ax1","line":"press #1","frame_seq":2,"mode":"background","element":{"table":"t1","n":1}}),
            json!({"cmd_id":"post1","line":"click 640 400","seq":2,"frame_seq":2,"mode":"background"}),
            pclick("g1", 3, 4),
        ] {
            if cmd["cmd_id"] == "g1" {
                assert!(c.capture_once().unwrap() && c.capture_once().unwrap());
                drain(&mut peer);
            }
            s.borrow().last_dispatched_at.set(None);
            let res = send_cmd(&mut c, &mut peer, json!([cmd]));
            assert_eq!(res[0]["ok"], true, "{res:?}");
            let expected = s
                .borrow()
                .last_dispatched_at
                .get()
                .unwrap()
                .saturating_duration_since(c.started)
                .as_secs_f64();
            assert_eq!(res[0]["at"].as_f64().unwrap(), expected);
            assert!(s.borrow().input_posted_at.get().is_none() && s.borrow().ax_posted_at.get().is_none());
        }

        // Pre-existing posted_at never leaks into a noop or failed command.
        let stale = c.started + Duration::from_millis(50);
        s.borrow().input_posted_at.set(Some(stale));
        let noop = send_cmd(&mut c, &mut peer, json!([{"cmd_id":"n1","line":"say \"ok\""}]));
        assert_eq!(noop[0]["ok"], true);
        assert!(noop[0]["at"].as_f64().unwrap() >= 1.0);
        assert!(s.borrow().input_posted_at.get().is_none());

        s.borrow_mut().guarded_result = Err("off_target_window".into());
        assert!(c.capture_once().unwrap() && c.capture_once().unwrap());
        drain(&mut peer);
        s.borrow().input_posted_at.set(Some(stale));
        let fail_seq = c.seq;
        let failed = send_cmd(&mut c, &mut peer, json!([pclick("fail1", fail_seq - 1, fail_seq)]));
        assert_eq!(failed[0]["ok"], false);
        assert!(failed[0]["at"].as_f64().unwrap() >= 1.0);
        assert!(s.borrow().input_posted_at.get().is_none());

        // Non-target scopes (no handshake, non-Qwen live, ordinary session) ignore posted_at and drain it.
        for (handshake, route) in [
            (false, Some("Raixis-Qwen")),
            (true, Some("Raixis-Realtime")),
            (true, None),
        ] {
            let (mut c2, mut peer2, _, s2) = private_click_client(handshake);
            c2.started = Instant::now() - Duration::from_secs(1);
            if let Some(r) = route {
                c2.start_seed_live(r).unwrap();
            }
            assert!(c2.capture_once().unwrap());
            drain(&mut peer2);
            let res2 = send_cmd(
                &mut c2,
                &mut peer2,
                json!([{"cmd_id":"other1","line":"press #1","frame_seq":1,"mode":"background","element":{"table":"t1","n":1}}]),
            );
            assert_eq!(res2[0]["ok"], true);
            let dispatched = s2
                .borrow()
                .last_dispatched_at
                .get()
                .unwrap()
                .saturating_duration_since(c2.started)
                .as_secs_f64();
            assert!(res2[0]["at"].as_f64().unwrap() >= dispatched);
            assert!(s2.borrow().ax_posted_at.get().is_none());
        }
    }

    fn btype(id: &str, text: &str, seq: u32, after_click: &str) -> Value {
        json!({"cmd_id":id,"line":format!("type \"{text}\""),"mode":"background","seq":seq,"frame_seq":seq,"after_click":after_click})
    }

    fn bare_type(id: &str, text: &str, seq: u32) -> Value {
        json!({"cmd_id":id,"line":format!("type \"{text}\""),"mode":"background","seq":seq,"frame_seq":seq})
    }

    fn plain_click(id: &str, seq: u32) -> Value {
        json!({"cmd_id":id,"line":"click 640 400","seq":seq,"frame_seq":seq,"mode":"background"})
    }

    fn posted_unicode(h: &FakeHandles) -> usize {
        h.posted
            .borrow()
            .iter()
            .filter(|(_, e)| matches!(e, plan::PlannedEvent::Unicode { .. }))
            .count()
    }

    fn bound_type_client() -> (
        Client<MemTransport>,
        MemTransport,
        FakeHandles,
        std::rc::Rc<std::cell::RefCell<PrivateState>>,
    ) {
        let (mut c, mut peer, h, s) = private_click_client(true);
        s.borrow_mut().supports_bound_type = true;
        c.start_seed_live("Raixis-Qwen").unwrap();
        assert!(c.capture_once().unwrap());
        drain(&mut peer);
        (c, peer, h, s)
    }

    fn bind_at_seq1() -> (
        Client<MemTransport>,
        MemTransport,
        FakeHandles,
        std::rc::Rc<std::cell::RefCell<PrivateState>>,
        FakeBoundHandle,
    ) {
        let (mut c, mut peer, h, s) = bound_type_client();
        let handle = FakeBoundHandle::new([100, 100, 2, 20]);
        s.borrow_mut().bind_results.push_back(Ok(Some(handle.clone())));
        assert_eq!(
            send_cmd(&mut c, &mut peer, json!([plain_click("c1", 1)]))[0]["observed"]["text_target"],
            "bound"
        );
        drain(&mut peer);
        (c, peer, h, s, handle)
    }

    #[test]
    fn bound_capture_uses_the_same_window_filter_for_frames_and_click_rechecks() {
        let (mut c, mut peer, _, s) = bound_type_client();
        let bounds = s.borrow().bounds.unwrap();
        let before = c.capture_plan(bounds).unwrap();
        s.borrow_mut().detached_ime = Some(privacy::WindowInfo {
            owner: APP,
            rect: [950.0, 620.0, 160.0, 40.0],
            on_screen: true,
        });
        assert_eq!(c.capture_plan(bounds).unwrap(), before);
        assert!(c.capture_once().unwrap());
        assert_eq!(s.borrow().observed.len(), 2);
        let result = send_cmd(&mut c, &mut peer, json!([plain_click("live", 2)]));
        assert_eq!(result[0]["ok"], true);
        assert_eq!(s.borrow().bind_calls.len(), 1);
        c.stop_seed_live().unwrap();
        assert_eq!(c.capture_plan(bounds).unwrap().windows, Some(2));
        c.start_seed_live("Raixis-Realtime").unwrap();
        assert_eq!(c.capture_plan(bounds).unwrap().windows, Some(2));
    }

    #[test]
    fn bound_live_input_keeps_current_frame_clicks_on_the_native_window() {
        let (mut c, mut peer, h, s) = bound_type_client();
        s.borrow_mut().order.clear();
        let result = send_cmd(&mut c, &mut peer, json!([plain_click("live", 1)]));
        assert_eq!(result[0]["ok"], true);
        assert_eq!(s.borrow().order, ["native-window"]);
        assert_eq!(s.borrow().bind_calls.len(), 1);
        assert_eq!(h.posted.borrow().len(), 3);

        c.stop_seed_live().unwrap();
        drain(&mut peer);
        s.borrow_mut().order.clear();
        s.borrow_mut().post_via_override = Some("hid-events");
        let other = send_cmd(&mut c, &mut peer, json!([plain_click("ordinary", 1)]));
        assert_eq!(other[0]["observed"]["via"], "hid-events");
        assert!(s.borrow().order.is_empty());
        assert_eq!(s.borrow().bind_calls.len(), 1);
    }

    #[test]
    fn bound_type_negotiation_and_positive_wire_at_paths() {
        let check_cap = |mutator: &dyn Fn(&mut ClientConfig, &mut PrivateState), want: bool| {
            let (mut c, mut peer, _, s) = private_click_client(false);
            s.borrow_mut().supports_bound_type = true;
            mutator(&mut c.cfg, &mut s.borrow_mut());
            let tok = c.cfg.owner_token.clone();
            let server = std::thread::spawn(move || {
                let Some(Incoming::Text(line)) = peer.recv(Duration::from_secs(1)).unwrap() else {
                    panic!("missing session.create");
                };
                let msg: Value = serde_json::from_str(&line).unwrap();
                let mut created = json!({"session": "s1", "brain": "test"});
                if let (Some(t), Some(n)) = (tok.as_deref(), msg["data"]["owner_nonce"].as_str()) {
                    created["owner_proof"] = json!(owner::proof(t, owner::Role::Brain, n));
                }
                peer.send_text(encode(ev::SESSION_CREATED, Some("s1"), 0.0, 1, &created))
                    .unwrap();
                msg["data"].clone()
            });
            c.start(Duration::from_secs(1)).unwrap();
            let create = server.join().unwrap();
            let caps = create["capabilities"].as_array().unwrap();
            assert_eq!(caps.contains(&json!("input.bound_type")), want);
            if want {
                assert!(caps.contains(&json!("input.private_click")) && create.get("capture") == Some(&json!("app")));
            }
        };
        check_cap(&|_, _| {}, true);
        check_cap(&|_, s| s.supports_bound_type = false, false);
        check_cap(&|_, s| s.supports_private_click = false, false);
        check_cap(&|c, _| c.platform = Some("linux".into()), false);
        check_cap(&|c, _| c.owner_token = None, false);
        check_cap(&|c, _| c.owner_token = Some(" ".into()), false);
        check_cap(&|c, _| c.scope = CaptureScope::FullScreen { display: 1 }, false);
        check_cap(&|c, _| c.mode = Mode::Drive, false);

        // Unverified handshake or non-Qwen route never binds and refuses after_click.
        for (handshake, route) in [
            (false, Some("Raixis-Qwen")),
            (true, None),
            (true, Some("Raixis-Realtime")),
        ] {
            let (mut c, mut peer, h, s) = private_click_client(handshake);
            s.borrow_mut().supports_bound_type = true;
            if let Some(r) = route {
                c.start_seed_live(r).unwrap();
            }
            assert!(c.capture_once().unwrap());
            s.borrow_mut()
                .bind_results
                .push_back(Ok(Some(FakeBoundHandle::new([130, 62, 2, 24]))));
            assert_eq!(
                send_cmd(&mut c, &mut peer, json!([plain_click("c1", 1)]))[0]["observed"],
                json!({"via": "pid-events"})
            );
            assert!(s.borrow().bind_calls.is_empty());
            assert!(c.capture_once().unwrap());
            assert_eq!(
                send_cmd(&mut c, &mut peer, json!([btype("t1", "hi", 2, "c1")]))[0]["error"],
                "focus_unverified"
            );
            assert_eq!(h.posted.borrow().len(), 3);
        }

        // Positive plain click -> multi-frame chain -> latest-seq after_click + wire CommandResult.at proof.
        let (mut c, mut peer, h, s) = private_click_client(true);
        s.borrow_mut().supports_bound_type = true;
        let started = Instant::now() - Duration::from_secs(1);
        c.started = started;
        c.start_seed_live("Raixis-Qwen").unwrap();
        assert!(c.capture_once().unwrap() && c.capture_once().unwrap()); // seq 1, 2
        drain(&mut peer);

        let h1 = FakeBoundHandle::new([130, 62, 2, 24]);
        s.borrow_mut().bind_results.push_back(Ok(Some(h1.clone())));
        let r = send_cmd(&mut c, &mut peer, json!([plain_click("c_plain", 2)]));
        assert_eq!(
            r[0]["observed"],
            json!({"via": "pid-events", "text_target": "bound", "text_caret": [130, 62, 2, 24]})
        );
        assert!(c.capture_once().unwrap() && c.capture_once().unwrap()); // seq 3, 4
        assert_eq!(h1.valid_calls.get(), 2);
        drain(&mut peer);

        let posted_before = h.posted.borrow().len();
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            1.0,
            101,
            &json!({"cmds": [btype("t1", "hello", 4, "c_plain")]}),
        ))
        .unwrap();
        c.pump(Duration::from_millis(200)).unwrap();
        let pkt = drain(&mut peer)
            .into_iter()
            .find(|m| m["type"] == ev::COMMAND_RESULTS)
            .expect("missing computer.command.results");
        let res = &pkt["data"]["results"][0];
        assert_eq!(
            (res["ok"].as_bool(), res["at"].as_f64()),
            (
                Some(true),
                Some(h1.insert_at.get().unwrap().duration_since(started).as_secs_f64())
            ),
            "{pkt}"
        );
        assert_eq!(
            res["observed"],
            json!({"via": "ax-value", "ax_result": "insertion_verified"})
        );
        assert!(c.now() >= 1.0 && *h1.inserted.borrow() == ["hello"] && h1.dropped.get());
        assert_eq!(h.posted.borrow().len(), posted_before);
        // Replay and bare type after consumed after_click both fail without bare keys.
        let r = send_cmd(
            &mut c,
            &mut peer,
            json!([btype("dup", "x", 4, "c_plain"), bare_type("after_ok", "x", 4)]),
        );
        assert_eq!(
            (r[0]["error"].as_str(), r[1]["error"].as_str()),
            (Some("focus_unverified"), Some("focus_unverified"))
        );
        assert_eq!((h.posted.borrow().len(), posted_unicode(&h)), (posted_before, 0));

        // Guarded click binds without click's own invalidation killing it.
        assert!(c.capture_once().unwrap() && c.capture_once().unwrap()); // seq 5, 6
        let h2 = FakeBoundHandle::new([10, 20, 4, 128]);
        s.borrow_mut().bind_results.push_back(Ok(Some(h2.clone())));
        assert_eq!(
            send_cmd(&mut c, &mut peer, json!([pclick("c_guard", 5, 6)]))[0]["observed"],
            json!({"via": "pid-events", "text_target": "bound", "text_caret": [10, 20, 4, 128]})
        );
        assert!(!h2.dropped.get() && c.capture_once().unwrap()); // seq 7
        assert_eq!(
            send_cmd(&mut c, &mut peer, json!([btype("t2", "world", 7, "c_guard")]))[0]["observed"],
            json!({"via": "ax-value", "ax_result": "insertion_verified"})
        );
        assert!(*h2.inserted.borrow() == ["world"] && h.posted.borrow().len() == posted_before);

        // Trusted Ok(None) clears Lost back to bare type; Err / bad carets enter Lost from unbound;
        // non-canonical left clicks and non-left/double/hid/held/multi-window clicks skip bind_text
        // while keeping ordinary click semantics and never clearing Lost.
        assert!(c.capture_once().unwrap()); // seq 8
        let confirm_non_text = |c: &mut Client<MemTransport>, peer: &mut MemTransport, id: &str| {
            s.borrow_mut().bind_results.push_back(Ok(None));
            assert_eq!(
                send_cmd(c, peer, json!([plain_click(id, 8)]))[0]["observed"],
                json!({"via": "pid-events"})
            );
            assert_eq!(send_cmd(c, peer, json!([bare_type("ok", "ok", 8)]))[0]["ok"], true);
        };
        confirm_non_text(&mut c, &mut peer, "c_none");
        let mut unicode = posted_unicode(&h);
        assert_eq!(unicode, 1);

        s.borrow_mut().bind_results.push_back(Err("secure_field".into()));
        let r = send_cmd(
            &mut c,
            &mut peer,
            json!([plain_click("c_err", 8), bare_type("bs", "x", 8)]),
        );
        assert_eq!(
            (r[0]["error"].as_str(), r[1]["error"].as_str()),
            (Some("secure_field"), Some("focus_unverified"))
        );
        confirm_non_text(&mut c, &mut peer, "c_none2");
        unicode += 1;
        assert_eq!(posted_unicode(&h), unicode);
        for bad in [
            [10, 20, 0, 20],
            [10, 20, 5, 20],
            [10, 20, 2, 0],
            [10, 20, 2, 129],
            [1279, 20, 2, 20],
        ] {
            s.borrow_mut()
                .bind_results
                .push_back(Ok(Some(FakeBoundHandle::new(bad))));
            let r = send_cmd(
                &mut c,
                &mut peer,
                json!([plain_click("bad_c", 8), bare_type("bc", "x", 8)]),
            );
            assert_eq!(
                (r[0]["error"].as_str(), r[1]["error"].as_str()),
                (Some("focus_unverified"), Some("focus_unverified")),
                "{bad:?}"
            );
        }
        let calls = s.borrow().bind_calls.len();
        for variant in [
            "click 640 400 left",
            "click 640 400 x1",
            "click 640  400",
            "CLICK 640 400",
            " click 640 400",
            "click 640 400 ",
            "click 640, 400",
            "click 640.0 400",
            "click 0640 400",
            "click 640 400 right",
            "double 640 400",
        ] {
            let posted = h.posted.borrow().len();
            s.borrow_mut()
                .bind_results
                .push_back(Ok(Some(FakeBoundHandle::new([100, 100, 2, 20]))));
            let res = send_cmd(
                &mut c,
                &mut peer,
                json!([{"cmd_id":"nc","line":variant,"seq":8,"frame_seq":8,"mode":"background"}]),
            );
            assert_eq!(res[0]["observed"], json!({"via": "pid-events"}), "{variant}");
            assert!(h.posted.borrow().len() > posted, "{variant}");
            s.borrow_mut().bind_results.clear();
        }
        s.borrow_mut().post_via_override = Some("hid-events");
        send_cmd(&mut c, &mut peer, json!([plain_click("hid", 8)]));
        s.borrow_mut().post_via_override = None;
        h.held
            .borrow_mut()
            .apply(&plan::PlannedEvent::KeyDown { key: "shift".into() });
        send_cmd(&mut c, &mut peer, json!([plain_click("held", 8)]));
        h.held.borrow_mut().clear();
        s.borrow_mut().windows.push(privacy::WindowInfo {
            owner: APP,
            rect: [950.0, 100.0, 200.0, 200.0],
            on_screen: true,
        });
        send_cmd(&mut c, &mut peer, json!([plain_click("mw", 8)]));
        assert_eq!(s.borrow().bind_calls.len(), calls);
        assert_eq!(
            send_cmd(&mut c, &mut peer, json!([bare_type("still_lost", "x", 8)]))[0]["error"],
            "focus_unverified"
        );
        assert_eq!(posted_unicode(&h), unicode);
    }

    #[test]
    fn bound_type_refuses_bad_after_click_null_omitted_stale_and_insert_errors() {
        let bound_at_2 = || {
            let (mut c, mut peer, h, s, handle) = bind_at_seq1();
            assert!(c.capture_once().unwrap()); // seq 2
            drain(&mut peer);
            (c, peer, h, s, handle)
        };

        let bad_cases = [
            json!({"cmd_id":"omit","line":"type \"bare\"","mode":"background","seq":2,"frame_seq":2}),
            json!({"cmd_id":"null","line":"type \"bare\"","mode":"background","seq":2,"frame_seq":2,"after_click":null}),
            json!({"cmd_id":"empty","line":"type \"x\"","mode":"background","seq":2,"frame_seq":2,"after_click":""}),
            json!({"cmd_id":"wrong","line":"type \"x\"","mode":"background","seq":2,"frame_seq":2,"after_click":"c2"}),
            json!({"cmd_id":"ax","line":"type \"x\"","mode":"background","seq":2,"frame_seq":2,"after_click":"c1","ax_only":true}),
            json!({"cmd_id":"img","line":"type \"x\"","mode":"background","seq":2,"frame_seq":2,"after_click":"c1","image":{"png":""}}),
            json!({"cmd_id":"tgt","line":"type \"x\"","mode":"background","seq":2,"frame_seq":2,"after_click":"c1","target":null}),
            json!({"cmd_id":"nofs","line":"type \"x\"","mode":"background","seq":2,"after_click":"c1"}),
            json!({"cmd_id":"noseq","line":"type \"x\"","mode":"background","frame_seq":2,"after_click":"c1"}),
            json!({"cmd_id":"drv","line":"type \"x\"","mode":"drive","seq":2,"frame_seq":2,"after_click":"c1"}),
            json!({"cmd_id":"s1","line":"type \"x\"","mode":"background","seq":1,"frame_seq":1,"after_click":"c1"}),
            json!({"cmd_id":"sdiff","line":"type \"x\"","mode":"background","seq":1,"frame_seq":2,"after_click":"c1"}),
            json!({"cmd_id":"sfut","line":"type \"x\"","mode":"background","seq":3,"frame_seq":3,"after_click":"c1"}),
            json!({"cmd_id":"clk","line":"click 640 400","mode":"background","seq":2,"frame_seq":2,"after_click":"c1"}),
            json!({"cmd_id":"prs","line":"press return","mode":"background","seq":2,"frame_seq":2,"after_click":"c1"}),
            json!({"cmd_id":"el","line":"type #1 \"x\"","mode":"background","seq":2,"frame_seq":2,"after_click":"c1"}),
            json!({"cmd_id":"wt","line":"wait 10000","mode":"background","seq":2,"frame_seq":2,"after_click":"c1"}),
            json!({"cmd_id":"say","line":"say \"hi\"","mode":"background","seq":2,"frame_seq":2,"after_click":"c1"}),
        ];
        for bad in bad_cases {
            let (mut c, mut peer, h, _, handle) = bound_at_2();
            let before = h.posted.borrow().len();
            peer.send_text(encode(
                ev::COMMANDS,
                Some("s1"),
                1.0,
                99,
                &json!({"frame_seq": 2, "cmds": [bad.clone()]}),
            ))
            .unwrap();
            c.pump(Duration::from_millis(200)).unwrap();
            let r: Vec<Value> = drain(&mut peer)
                .into_iter()
                .filter(|m| m["type"] == ev::COMMAND_RESULTS)
                .flat_map(|m| m["data"]["results"].as_array().cloned().unwrap_or_default())
                .collect();
            assert_eq!(r[0]["error"], "focus_unverified", "{bad}");
            assert!(handle.inserted.borrow().is_empty() && handle.dropped.get(), "{bad}");
            assert_eq!(h.posted.borrow().len(), before, "{bad}");
        }

        // Unbound explicit null cannot bypass, while unbound bare type keeps the original channel.
        let (mut c, mut peer, h, _) = bound_type_client();
        let r = send_cmd(
            &mut c,
            &mut peer,
            json!([
                {"cmd_id":"n","line":"type \"x\"","mode":"background","seq":1,"frame_seq":1,"after_click":null},
                bare_type("u1", "ok", 1),
            ]),
        );
        assert_eq!(
            (r[0]["error"].as_str(), r[1]["ok"].as_bool(), posted_unicode(&h)),
            (Some("focus_unverified"), Some(true), 1)
        );

        // Cross-frame contract: client at seq 7 on unbroken chain 2..=7 (same table) rejects old seq 2..7.
        for old_seq in 2..7 {
            let (mut c, mut peer, h, _, handle) = bind_at_seq1();
            for _ in 2..=7 {
                assert!(c.capture_once().unwrap());
            }
            drain(&mut peer);
            let r = send_cmd(
                &mut c,
                &mut peer,
                json!([btype("old", "x", old_seq, "c1"), bare_type("bare", "x", 7)]),
            );
            assert_eq!(
                (r[0]["error"].as_str(), r[1]["error"].as_str(), posted_unicode(&h)),
                (Some("focus_unverified"), Some("focus_unverified"), 0),
                "old_seq={old_seq}"
            );
            assert!(handle.inserted.borrow().is_empty() && handle.dropped.get());
        }

        // Evicted seq fails; insert() Err keeps Lost and never falls back to bare keys.
        let (mut c, mut peer, h, _, handle) = bound_at_2();
        for _ in 0..KEEP_FRAMES {
            assert!(c.capture_once().unwrap());
        }
        let before = h.posted.borrow().len();
        assert_eq!(
            send_cmd(&mut c, &mut peer, json!([btype("ev", "x", 2, "c1")]))[0]["error"],
            "focus_unverified"
        );
        assert!(handle.dropped.get() && h.posted.borrow().len() == before);

        let (mut c, mut peer, h, s) = bound_type_client();
        let mut handle = FakeBoundHandle::new([100, 100, 2, 20]);
        handle.insert_error = Some("insertion_unverified".into());
        s.borrow_mut().bind_results.push_back(Ok(Some(handle.clone())));
        send_cmd(&mut c, &mut peer, json!([plain_click("c1", 1)]));
        assert!(c.capture_once().unwrap());
        let before = h.posted.borrow().len();
        let r = send_cmd(
            &mut c,
            &mut peer,
            json!([btype("ie", "x", 2, "c1"), bare_type("after_ie", "x", 2)]),
        );
        assert_eq!(
            (r[0]["error"].as_str(), r[1]["error"].as_str()),
            (Some("insertion_unverified"), Some("focus_unverified"))
        );
        assert!(handle.dropped.get() && h.posted.borrow().len() == before && posted_unicode(&h) == 0);
    }

    #[test]
    fn bound_type_invalidates_on_valid_false_chain_break_inputs_interrupt_and_mode_change() {
        // valid() == false drops immediately and blocks both after_click and bare type.
        let (mut c, mut peer, h, _, handle) = bind_at_seq1();
        handle.valid.set(false);
        assert!(c.capture_once().unwrap() && handle.dropped.get() && handle.valid_calls.get() == 1);
        let before = h.posted.borrow().len();
        let r = send_cmd(
            &mut c,
            &mut peer,
            json!([btype("t1", "x", 2, "c1"), bare_type("t2", "bare", 2)]),
        );
        assert_eq!(
            (r[0]["error"].as_str(), r[1]["error"].as_str()),
            (Some("focus_unverified"), Some("focus_unverified"))
        );
        assert_eq!((h.posted.borrow().len(), posted_unicode(&h)), (before, 0));

        // Command-driven invalidations reuse one client by re-binding after each step.
        let (mut c, mut peer, h, s) = bound_type_client();
        for (cmd, want_err) in [
            (
                json!({"cmd_id":"p","line":"press tab","mode":"background","seq":2,"frame_seq":2}),
                None,
            ),
            (
                json!({"cmd_id":"r","line":"release all","mode":"background","seq":2,"frame_seq":2}),
                None,
            ),
            (
                json!({"cmd_id":"o","line":"open \"OtherApp\"","mode":"background","seq":2,"frame_seq":2}),
                Some("off_target_app"),
            ),
            (
                json!({"cmd_id":"p9","line":"press #999","mode":"background","frame_seq":2,"element":{"table":"t1","n":999}}),
                Some("stale_target"),
            ),
            (
                json!({"cmd_id":"mv","line":"move 640 400","mode":"background"}),
                Some("no_frame_mapping"),
            ),
            (pclick("pc_early", 1, 99), Some("stale_target")),
        ] {
            let click_seq = c.seq;
            let handle = FakeBoundHandle::new([100, 100, 2, 20]);
            s.borrow_mut().bind_results.push_back(Ok(Some(handle.clone())));
            assert_eq!(
                send_cmd(&mut c, &mut peer, json!([plain_click("c1", click_seq)]))[0]["observed"]["text_target"],
                "bound"
            );
            assert!(c.capture_once().unwrap());
            let seq = c.seq;
            let mut cmd = cmd;
            if cmd.get("seq").is_some() && cmd.get("private_click_seq").is_none() {
                cmd["seq"] = json!(seq);
            }
            if cmd.get("frame_seq").is_some() && cmd.get("private_click_seq").is_none() {
                cmd["frame_seq"] = json!(seq);
            }
            let r = send_cmd(
                &mut c,
                &mut peer,
                json!([cmd.clone(), btype("t1", "x", seq, "c1"), bare_type("b1", "x", seq)]),
            );
            assert_eq!(
                (
                    r[0]["error"].as_str(),
                    r[1]["error"].as_str(),
                    r[2]["error"].as_str(),
                    posted_unicode(&h)
                ),
                (want_err, Some("focus_unverified"), Some("focus_unverified"), 0),
                "{cmd}"
            );
            assert!(handle.inserted.borrow().is_empty() && handle.dropped.get(), "{cmd}");
        }

        // State/environment invalidations keep Lost (0 Unicode) while mode exits restore bare type.
        for kind in [
            "ax_break",
            "Paused",
            "Listening",
            "release_input",
            "private_click_late_fail",
            "private_click_post_fail",
            "stop_live",
            "restart_live",
            "switch_route",
            "held",
            "move_window",
            "multi_window",
            "pid_reuse",
        ] {
            let (mut c, mut peer, h, s, handle) = bind_at_seq1();
            assert!(c.capture_once().unwrap()); // seq 2
            match kind {
                "ax_break" => {
                    h.tree.borrow_mut()[0].rect[0] = 610;
                    assert!(c.capture_once().unwrap());
                }
                "Paused" | "Listening" => {
                    peer.send_text(encode(ev::LABEL_UPDATED, Some("s1"), 1.0, 2, &json!({"label": kind})))
                        .unwrap();
                    c.pump(Duration::from_millis(100)).unwrap();
                }
                "release_input" => assert!(c.release_input().is_empty()),
                "private_click_late_fail" => {
                    assert!(c.capture_once().unwrap()); // seq 3
                    s.borrow_mut().windows[0].rect = [120.0, 110.0, 800.0, 500.0];
                    assert_eq!(
                        send_cmd(&mut c, &mut peer, json!([pclick("pc2", 2, 3)]))[0]["error"],
                        "stale_target"
                    );
                }
                "private_click_post_fail" => {
                    assert!(c.capture_once().unwrap()); // seq 3
                    s.borrow_mut().guarded_result = Err("off_target_window".into());
                    assert_eq!(
                        send_cmd(&mut c, &mut peer, json!([pclick("pc3", 2, 3)]))[0]["error"],
                        "off_target_window"
                    );
                }
                "stop_live" => c.stop_seed_live().unwrap(),
                "restart_live" => c.start_seed_live("Raixis-Qwen").unwrap(),
                "switch_route" => c.start_seed_live("Raixis-Realtime").unwrap(),
                "held" => h
                    .held
                    .borrow_mut()
                    .apply(&plan::PlannedEvent::KeyDown { key: "shift".into() }),
                "move_window" => {
                    s.borrow_mut().windows[0].rect = [120.0, 110.0, 800.0, 500.0];
                    assert!(c.capture_once().unwrap());
                }
                "multi_window" => {
                    s.borrow_mut().windows.push(privacy::WindowInfo {
                        owner: APP,
                        rect: [950.0, 100.0, 200.0, 200.0],
                        on_screen: true,
                    });
                    assert!(c.capture_once().unwrap());
                }
                "pid_reuse" => {
                    h.alive.borrow_mut().insert(APP.pid, 999);
                }
                _ => unreachable!(),
            }
            let after_ev = h.posted.borrow().len();
            let seq = c.seq;
            let r = send_cmd(
                &mut c,
                &mut peer,
                json!([btype("t1", "x", seq, "c1"), bare_type("b1", "x", seq)]),
            );
            assert_eq!(r[0]["error"], "focus_unverified", "{kind}");
            assert!(handle.inserted.borrow().is_empty() && handle.dropped.get(), "{kind}");
            if matches!(kind, "stop_live" | "restart_live" | "switch_route") {
                assert_eq!((r[1]["ok"].as_bool(), posted_unicode(&h)), (Some(true), 1), "{kind}");
            } else {
                assert_eq!(
                    (r[1]["error"].as_str(), h.posted.borrow().len(), posted_unicode(&h)),
                    (Some("focus_unverified"), after_ev, 0),
                    "{kind}"
                );
            }
        }

        // Esc twice during live AX re-read stops without insert or bare keys.
        let (mut c, mut peer, h, _, handle) = bind_at_seq1();
        assert!(c.capture_once().unwrap());
        drain(&mut peer);
        let reads_before = h.ax_reads.borrow().len();
        let reads = h.ax_reads.clone();
        let mut esc = vec![
            safety::UserEvent {
                kind: safety::UserEventKind::KeyDown { escape: true },
                tag: 0,
                t: 1.0,
            },
            safety::UserEvent {
                kind: safety::UserEventKind::KeyDown { escape: true },
                tag: 0,
                t: 1.1,
            },
        ];
        c.set_user_monitor(Box::new(move || {
            if reads.borrow().len() > reads_before {
                std::mem::take(&mut esc)
            } else {
                vec![]
            }
        }));
        let before = h.posted.borrow().len();
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            1.0,
            7,
            &json!({"cmds": [btype("s", "x", 2, "c1")]}),
        ))
        .unwrap();
        c.pump(Duration::from_millis(200)).unwrap();
        let wire = drain(&mut peer);
        assert!(
            c.stopped()
                && handle.inserted.borrow().is_empty()
                && handle.dropped.get()
                && h.posted.borrow().len() == before
        );
        assert!(
            wire.iter()
                .any(|m| m["type"] == ev::INPUT_NACK && m["data"]["scope"] == "escape")
        );

        // Mode switch cancels binding while preserving Drive mode.
        let (mut c, mut peer, h, _, handle) = bind_at_seq1();
        assert!(c.capture_once().unwrap());
        c.cfg.mode = Mode::Drive;
        assert_eq!(
            send_cmd(&mut c, &mut peer, json!([btype("t1", "x", 2, "c1")]))[0]["error"],
            "focus_unverified"
        );
        assert!(handle.dropped.get());
        assert_eq!(
            send_cmd(
                &mut c,
                &mut peer,
                json!([{"cmd_id":"d","line":"type \"ok\"","mode":"drive","seq":2,"frame_seq":2}])
            )[0]["ok"],
            true
        );
        assert!(h.posted.borrow().iter().any(|(m, _)| *m == Mode::Drive));
    }

    #[test]
    fn send_text_with_live_provider_attaches_field_only_when_present() {
        let (mut c, mut peer, _, _) = private_click_client(true);
        drain(&mut peer);

        c.send_text("plain command").unwrap();
        c.send_text_with_live_provider("qwen command", Some("raixis-realtime:qwen3.8-omni-flash-realtime"))
            .unwrap();
        c.send_text_with_live_provider("blank spec", Some("   ")).unwrap();

        let frames = drain(&mut peer);
        assert_eq!(frames.len(), 3);
        assert_eq!(frames[0]["type"], ev::INPUT_TEXT_APPEND);
        assert_eq!(frames[0]["data"]["text"], "plain command");
        assert!(frames[0]["data"].get("live_provider").is_none());

        assert_eq!(frames[1]["type"], ev::INPUT_TEXT_APPEND);
        assert_eq!(frames[1]["data"]["text"], "qwen command");
        assert_eq!(
            frames[1]["data"]["live_provider"],
            "raixis-realtime:qwen3.8-omni-flash-realtime"
        );

        assert_eq!(frames[2]["type"], ev::INPUT_TEXT_APPEND);
        assert_eq!(frames[2]["data"]["text"], "blank spec");
        assert!(frames[2]["data"].get("live_provider").is_none());
    }

    #[test]
    fn single_window_rejects_confirm_handoff_and_confirm_token() {
        struct GuardedArrowInput(Box<dyn crate::backend::Input>, std::rc::Rc<std::cell::Cell<usize>>);
        impl crate::backend::Input for GuardedArrowInput {
            fn supports_guarded_keys(&self) -> bool {
                true
            }
            fn guarded_arrow(
                &mut self,
                _events: &[plan::PlannedEvent],
                _target: TargetBinding,
            ) -> Result<&'static str, String> {
                self.1.set(self.1.get() + 1);
                Ok("guarded-arrow")
            }
            fn name(&self) -> &'static str {
                self.0.name()
            }
            fn post(
                &mut self,
                events: &[plan::PlannedEvent],
                mode: Mode,
                target: Option<TargetBinding>,
            ) -> Result<&'static str, String> {
                self.0.post(events, mode, target)
            }
            fn held(&self) -> Vec<String> {
                self.0.held()
            }
            fn release_all(&mut self) -> Result<Vec<String>, String> {
                self.0.release_all()
            }
        }

        let (mut backends, handles) = fakes::backends(Some(APP));
        handles.tree.borrow_mut().push(save(Some(0xA0)));
        let arrows = std::rc::Rc::new(std::cell::Cell::new(0usize));
        backends.input = Box::new(GuardedArrowInput(backends.input, arrows.clone()));
        let mut cfg = ClientConfig::new("stardive-windows/0.1");
        cfg.mode = Mode::Background;
        cfg.scope = CaptureScope::Private {
            display: 1,
            binding: APP,
            name: "FixtureApp".into(),
        };
        let (end, mut peer) = mem_pair();
        let mut c = Client::new(cfg, end, backends);
        assert!(c.capture_once().unwrap());
        drain(&mut peer);

        // Positive control: plain single_window arrow succeeds
        let ok = send_cmd(
            &mut c,
            &mut peer,
            json!([{"cmd_id":"sw_ok","line":"press left","seq":1,"frame_seq":1,"mode":"background","single_window":true}]),
        );
        assert_eq!(ok[0]["ok"], true);
        assert_eq!(arrows.get(), 1);

        // With confirm_handoff or confirm_token, single_window must reject with stale_target and post 0 events
        let bad = send_cmd(
            &mut c,
            &mut peer,
            json!([
                {"cmd_id":"sw_h","line":"press left","seq":1,"frame_seq":1,"mode":"background","single_window":true,"confirm_handoff":true},
                {"cmd_id":"sw_t","line":"press left","seq":1,"frame_seq":1,"mode":"background","single_window":true,"confirm_token":"cfm_test"}
            ]),
        );
        assert_eq!(bad[0]["ok"], false);
        assert_eq!(bad[0]["error"], "stale_target");
        assert_eq!(bad[1]["ok"], false);
        assert_eq!(bad[1]["error"], "stale_target");
        assert_eq!(arrows.get(), 1);
    }

    type RecordedChunks = Arc<std::sync::Mutex<Vec<(u32, Vec<u8>)>>>;

    struct RecordingVoice {
        chunks: RecordedChunks,
        flushes: Arc<std::sync::atomic::AtomicUsize>,
    }

    impl VoiceOutput for RecordingVoice {
        fn push_pcm16(&mut self, _ts: f64, seq: u32, pcm: &[u8]) {
            self.chunks.lock().unwrap().push((seq, pcm.to_vec()));
        }
        fn flush(&mut self) {
            self.flushes.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        }
    }

    #[test]
    fn session_declares_live_and_voice_out_and_handles_binary_audio_and_memory_set() {
        let (backends, _) = fakes::backends(None);
        let (client_t, mut peer) = mem_pair();
        let mut cfg = ClientConfig::new("stardive-windows/0.2");
        assert!(
            !cfg.advertise_live,
            "CLI default must not advertise live unless opted in"
        );
        cfg.advertise_live = true;
        let mut c = Client::new(cfg, client_t, backends);
        let chunks = Arc::new(std::sync::Mutex::new(Vec::new()));
        let flushes = Arc::new(std::sync::atomic::AtomicUsize::new(0));
        c.set_voice_output(Box::new(RecordingVoice {
            chunks: Arc::clone(&chunks),
            flushes: Arc::clone(&flushes),
        }));

        // Drive session.create / session.created handshake.
        let created = json!({
            "session": "s_live_audio",
            "brain": "freefall/0.2",
            "provider": "raixis:doubao-seed-2-2-turbo",
        });
        peer.send_text(encode(ev::SESSION_CREATED, Some("s_live_audio"), 0.0, 1, &created))
            .unwrap();
        let got = c.start(Duration::from_secs(1)).unwrap();
        assert_eq!(got.session, "s_live_audio");

        let create_msg = match peer.recv(Duration::ZERO).unwrap().unwrap() {
            Incoming::Text(t) => serde_json::from_str::<Value>(&t).unwrap(),
            other => panic!("expected session.create, got {other:?}"),
        };
        let caps = create_msg["data"]["capabilities"].as_array().unwrap();
        assert!(caps.contains(&json!("live")));
        assert!(caps.contains(&json!("voice.out")));

        // Uplink 20 ms AudioIn (kind 2, 960 B) encodes 13-byte header + payload.
        let pcm_up = vec![0x2Au8; 960];
        c.send_audio_pcm16(11, &pcm_up).unwrap();
        let up_bin = match peer.recv(Duration::ZERO).unwrap().unwrap() {
            Incoming::Binary(b) => b,
            other => panic!("expected binary audio_in, got {other:?}"),
        };
        let (kind, _ts, seq, payload) = media::decode(&up_bin).unwrap();
        assert_eq!(kind, MediaKind::AudioIn);
        assert_eq!(seq, 11);
        assert_eq!(payload, pcm_up.as_slice());

        // Downlink VoiceOut (kind 3) streams into VoiceOutput instead of being dropped.
        let pcm_down = vec![0x55u8; 960];
        peer.send_binary(media::encode(MediaKind::VoiceOut, 0.5, 3, &pcm_down))
            .unwrap();
        assert_eq!(c.pump(Duration::ZERO).unwrap(), None);
        assert_eq!(c.voice_frames_received(), 1);
        assert_eq!(chunks.lock().unwrap().as_slice(), &[(3, pcm_down)]);

        // LiveActivity interrupted=true flushes downlink playback immediately.
        peer.send_text(encode(
            ev::LIVE_ACTIVITY,
            Some("s_live_audio"),
            0.6,
            2,
            &json!({"who": "user", "active": true, "interrupted": true}),
        ))
        .unwrap();
        let ev = c.pump(Duration::ZERO).unwrap();
        assert!(matches!(ev, Some(BrainEvent::LiveActivity(a)) if a.interrupted == Some(true)));
        assert_eq!(flushes.load(std::sync::atomic::Ordering::Relaxed), 1);

        // memory.set sync and cascade clear ("").
        c.send_memory_set("Stated preferences: 默认中文", Some(true), None)
            .unwrap();
        c.send_memory_set("", None, None).unwrap();
        c.send_memory_set("", Some(true), Some(true)).unwrap();
        let frames = drain(&mut peer);
        assert_eq!(frames.len(), 3);
        assert_eq!(frames[0]["type"], ev::MEMORY_SET);
        assert_eq!(
            frames[0]["data"],
            json!({"text": "Stated preferences: 默认中文", "enabled": true})
        );
        assert_eq!(frames[1]["type"], ev::MEMORY_SET);
        assert_eq!(frames[1]["data"], json!({"text": ""}));
        assert_eq!(frames[2]["type"], ev::MEMORY_SET);
        assert_eq!(frames[2]["data"], json!({"text": "", "enabled": true, "clear": true}));
    }

    #[test]
    fn hosted_qwen_live_text_enables_mapping_floor_without_flipping_seed_live() {
        let (wire, mut peer) = crate::transport::mem_pair();
        let (backends, _) = crate::fakes::backends(None);
        let mut cfg = ClientConfig::new("stardive-windows/test");
        cfg.mode = Mode::Drive;
        cfg.scope = CaptureScope::FullScreen { display: 1 };
        let mut c = Client::new(cfg, wire, backends);
        c.session = Some("s".into());

        // Plain text task does not advertise mapping_floor.
        c.send_text("plain").unwrap();
        assert!(c.capture_once().unwrap());
        assert!(last_frame_meta(&mut peer).get("mapping_floor").is_none());
        assert!(!c.seed_live);

        // Hosted Raixis Qwen live text task advertises mapping_floor so server click_history activates,
        // without misrepresenting voice live session state (`seed_live`).
        c.send_text_with_live_provider("open calc", Some("raixis-realtime:qwen3.8-omni-flash-realtime"))
            .unwrap();
        assert!(!c.seed_live);
        assert!(c.capture_once().unwrap());
        assert_eq!(last_frame_meta(&mut peer)["mapping_floor"], 0);

        // Switching back to a plain text task clears hosted_qwen_text cleanly.
        c.send_text("plain again").unwrap();
        assert!(c.capture_once().unwrap());
        assert!(last_frame_meta(&mut peer).get("mapping_floor").is_none());
    }

    #[test]
    fn slow_planner_turn_retains_frame_mapping_beyond_old_16_frame_window() {
        let (wire, mut peer) = crate::transport::mem_pair();
        let (backends, _) = crate::fakes::backends(None);
        let mut cfg = ClientConfig::new("stardive-windows/test");
        cfg.mode = Mode::Drive;
        cfg.scope = CaptureScope::FullScreen { display: 1 };
        let mut c = Client::new(cfg, wire, backends);
        c.session = Some("s".into());

        assert!(c.capture_once().unwrap()); // seq 1
        // Simulate a slow ~18 s HTTP planner turn at ~3.3 FPS (60 intervening frames).
        for _ in 0..60 {
            assert!(c.capture_once().unwrap());
        }
        drain(&mut peer);
        let results = send_cmd(
            &mut c,
            &mut peer,
            json!([{"cmd_id": "slow_click", "line": "click 640 360", "frame_seq": 1, "mode": "drive"}]),
        );
        assert_eq!(results[0]["ok"], true, "{results:?}");
    }

    #[test]
    fn live_activity_interrupt_clears_queue_releases_held_and_fences_gate() {
        let (end, mut peer) = mem_pair();
        let (backends, h) = fakes::backends(None);
        let mut cfg = ClientConfig::new("stardive-windows/0.1");
        cfg.mode = Mode::Drive;
        let mut c = Client::new(cfg, end, backends);
        assert!(c.capture_once().unwrap());
        drain(&mut peer);

        // Hold shift, then queue wait 5000 + click so queue is non-empty and shift is held.
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            1.0,
            10,
            &json!({"cmds": [
                {"cmd_id": "h1", "line": "hold shift", "mode": "drive", "seq": 1, "frame_seq": 1},
                {"cmd_id": "w1", "line": "wait 5000", "mode": "drive", "seq": 1, "frame_seq": 1},
                {"cmd_id": "c1", "line": "click 10 20", "mode": "drive", "seq": 1, "frame_seq": 1}
            ]}),
        ))
        .unwrap();
        c.pump(Duration::from_millis(200)).unwrap();
        assert_eq!(h.held.borrow().names(), vec!["shift"]);
        assert_eq!(c.queue.len(), 2);

        // Playback-only interruption (interrupted=true, cancel_actions=false) must NOT clear queue,
        // release held keys, or fence FinalReviewGate.
        peer.send_text(encode(
            ev::LIVE_ACTIVITY,
            Some("s1"),
            1.1,
            11,
            &json!({"who": "agent", "active": false, "interrupted": true, "cancel_actions": false}),
        ))
        .unwrap();
        c.pump(Duration::from_millis(100)).unwrap();
        assert_eq!(h.held.borrow().names(), vec!["shift"]);
        assert_eq!(c.queue.len(), 2);
        assert_eq!(c.final_gate().last_interrupt_ts(), 0.0);

        // manual_input acknowledgement must NOT fence or cancel queued actions either.
        peer.send_text(encode(
            ev::LIVE_ACTIVITY,
            Some("s1"),
            1.15,
            12,
            &json!({"who": "user", "active": false, "manual_input": true, "cancel_actions": true}),
        ))
        .unwrap();
        c.pump(Duration::from_millis(100)).unwrap();
        assert_eq!(h.held.borrow().names(), vec!["shift"]);
        assert_eq!(c.queue.len(), 2);
        assert_eq!(c.final_gate().last_interrupt_ts(), 0.0);

        // Full interrupt (interrupted=true, cancel_actions=true + epoch) clears queue, releases shift,
        // and advances FinalReviewGate interrupt watermark and epoch floor.
        peer.send_text(encode(
            ev::LIVE_ACTIVITY,
            Some("s1"),
            1.2,
            13,
            &json!({"who": "agent", "active": false, "interrupted": true, "cancel_actions": true, "epoch": 4}),
        ))
        .unwrap();
        c.pump(Duration::from_millis(100)).unwrap();
        assert!(
            h.held.borrow().is_empty(),
            "held modifier must be released on live.activity interrupt"
        );
        assert!(
            c.queue.is_empty(),
            "queued commands must be cleared on live.activity interrupt"
        );
        assert!(c.wake.is_none());
        let fence_ts = c.final_gate().last_interrupt_ts();
        assert!(fence_ts > 0.0);
        assert_eq!(c.final_gate().min_accepted_epoch(), 4);

        // A stale command referencing pre-interrupt frame_ts or older epoch is vetoed with zero delivery.
        drain(&mut peer);
        let posted_before = h.posted.borrow().len();
        let res = send_cmd(
            &mut c,
            &mut peer,
            json!([
                {"cmd_id": "stale_ts", "line": "click 10 20", "mode": "drive", "seq": 1, "frame_seq": 1, "frame_ts": (fence_ts - 0.001).max(0.0), "epoch": 4},
                {"cmd_id": "stale_ep", "line": "click 10 20", "mode": "drive", "seq": 1, "frame_seq": 1, "frame_ts": fence_ts + 1.0, "epoch": 3}
            ]),
        );
        assert_eq!(res[0]["ok"], false);
        assert_eq!(res[0]["error"], "stale_context");
        assert_eq!(res[0]["observed"]["posted"], "0");
        assert_eq!(res[1]["ok"], false);
        assert_eq!(res[1]["error"], "stale_context");
        assert_eq!(res[1]["observed"]["posted"], "0");
        assert_eq!(h.posted.borrow().len(), posted_before);

        // Capture a fresh post-interrupt frame, then hold ctrl; default cancel_actions (omitted)
        // with interrupted=true also cancels actions & releases held keys.
        assert!(c.capture_once().unwrap());
        drain(&mut peer);
        let r_hold = send_cmd(
            &mut c,
            &mut peer,
            json!([{"cmd_id": "h2", "line": "hold ctrl", "mode": "drive", "seq": 2, "frame_seq": 2, "frame_ts": fence_ts + 1.0, "epoch": 4}]),
        );
        assert_eq!(r_hold[0]["ok"], true);
        assert_eq!(h.held.borrow().names(), vec!["ctrl"]);
        peer.send_text(encode(
            ev::LIVE_ACTIVITY,
            Some("s1"),
            1.3,
            14,
            &json!({"who": "agent", "active": false, "interrupted": true}),
        ))
        .unwrap();
        c.pump(Duration::from_millis(100)).unwrap();
        assert!(h.held.borrow().is_empty());
    }

    #[test]
    fn batch_readonly_blocks_regular_override_private_click_after_click_and_single_window() {
        // 1. Regular command attempting readonly_mode: false inside readonly_mode: true batch.
        let (end, mut peer) = mem_pair();
        let (backends, h) = fakes::backends(None);
        let mut cfg = ClientConfig::new("stardive-windows/0.1");
        cfg.mode = Mode::Drive;
        let mut c = Client::new(cfg, end, backends);
        assert!(c.capture_once().unwrap());
        drain(&mut peer);
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            1.0,
            1,
            &json!({
                "readonly_mode": true,
                "cmds": [
                    {"cmd_id": "override_try", "line": "click 10 20", "mode": "drive", "seq": 1, "frame_seq": 1, "readonly_mode": false}
                ]
            }),
        ))
        .unwrap();
        c.pump(Duration::from_millis(200)).unwrap();
        let results = drain(&mut peer);
        let r = &results[0]["data"]["results"][0];
        assert_eq!(r["ok"], false);
        assert_eq!(r["error"], "readonly_mode");
        assert_eq!(r["observed"]["posted"], "0");
        assert!(h.posted.borrow().is_empty());

        // 2. Guarded private_click_seq inside readonly_mode: true batch.
        let (mut c, mut peer, h, _) = private_click_client(true);
        c.start_seed_live("Raixis-Qwen").unwrap();
        assert!(c.capture_once().unwrap()); // seq 1
        assert!(c.capture_once().unwrap()); // seq 2
        drain(&mut peer);
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            1.0,
            2,
            &json!({
                "readonly_mode": true,
                "cmds": [
                    {"cmd_id": "pc1", "line": "click 10 20", "mode": "background", "seq": 1, "frame_seq": 1, "private_click_seq": 2}
                ]
            }),
        ))
        .unwrap();
        c.pump(Duration::from_millis(200)).unwrap();
        let results = drain(&mut peer);
        let r = &results[0]["data"]["results"][0];
        assert_eq!(r["ok"], false);
        assert_eq!(r["error"], "readonly_mode");
        assert_eq!(r["observed"]["posted"], "0");
        assert!(h.posted.borrow().is_empty());

        // 3. Bound after_click inside readonly_mode: true batch.
        let (mut c, mut peer, _h, _, handle) = bind_at_seq1();
        assert!(c.capture_once().unwrap()); // seq 2
        drain(&mut peer);
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            1.0,
            3,
            &json!({
                "readonly_mode": true,
                "cmds": [btype("bt1", "hello", 2, "c1")]
            }),
        ))
        .unwrap();
        c.pump(Duration::from_millis(200)).unwrap();
        let results = drain(&mut peer);
        let r = &results[0]["data"]["results"][0];
        assert_eq!(r["ok"], false);
        assert_eq!(r["error"], "readonly_mode");
        assert_eq!(r["observed"]["posted"], "0");
        assert!(handle.inserted.borrow().is_empty());

        // 4. single_window: true arrow inside readonly_mode: true batch.
        struct SwInput(Box<dyn crate::backend::Input>, std::rc::Rc<std::cell::Cell<usize>>);
        impl crate::backend::Input for SwInput {
            fn supports_guarded_keys(&self) -> bool {
                true
            }
            fn guarded_arrow(
                &mut self,
                _events: &[plan::PlannedEvent],
                _target: TargetBinding,
            ) -> Result<&'static str, String> {
                self.1.set(self.1.get() + 1);
                Ok("guarded-arrow")
            }
            fn name(&self) -> &'static str {
                self.0.name()
            }
            fn post(
                &mut self,
                events: &[plan::PlannedEvent],
                mode: Mode,
                target: Option<TargetBinding>,
            ) -> Result<&'static str, String> {
                self.0.post(events, mode, target)
            }
            fn held(&self) -> Vec<String> {
                self.0.held()
            }
            fn release_all(&mut self) -> Result<Vec<String>, String> {
                self.0.release_all()
            }
        }
        let (mut backends, handles) = fakes::backends(Some(APP));
        handles.tree.borrow_mut().push(save(Some(0xA0)));
        let arrows = std::rc::Rc::new(std::cell::Cell::new(0usize));
        backends.input = Box::new(SwInput(backends.input, arrows.clone()));
        let mut cfg = ClientConfig::new("stardive-windows/0.1");
        cfg.mode = Mode::Background;
        cfg.scope = CaptureScope::Private {
            display: 1,
            binding: APP,
            name: "FixtureApp".into(),
        };
        let (end, mut peer) = mem_pair();
        let mut c = Client::new(cfg, end, backends);
        assert!(c.capture_once().unwrap());
        drain(&mut peer);
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            1.0,
            4,
            &json!({
                "readonly_mode": true,
                "cmds": [
                    {"cmd_id": "sw_ro", "line": "press left", "seq": 1, "frame_seq": 1, "mode": "background", "single_window": true}
                ]
            }),
        ))
        .unwrap();
        c.pump(Duration::from_millis(200)).unwrap();
        let results = drain(&mut peer);
        let r = &results[0]["data"]["results"][0];
        assert_eq!(r["ok"], false);
        assert_eq!(r["error"], "readonly_mode");
        assert_eq!(r["observed"]["posted"], "0");
        assert_eq!(arrows.get(), 0);
    }

    #[test]
    fn readonly_mode_skips_pointer_overlay_animation() {
        struct CountingOverlay {
            begins: std::rc::Rc<std::cell::Cell<usize>>,
            finishes: std::rc::Rc<std::cell::Cell<usize>>,
        }
        impl crate::backend::Overlay for CountingOverlay {
            fn draw(&mut self, _ink: &InkDraw, _region: [f64; 4], _frame: Option<[u32; 2]>) {}
            fn begin_pointer(
                &mut self,
                _serial: u64,
                _region: [f64; 4],
                _frame: [u32; 2],
                _x: f64,
                _y: f64,
                _verb: &str,
                _live: bool,
            ) {
                self.begins.set(self.begins.get() + 1);
            }
            fn finish_pointer(&mut self, _serial: u64, _ok: bool, _verb: &str) {
                self.finishes.set(self.finishes.get() + 1);
            }
            fn clear(&mut self) {}
        }

        let begins = std::rc::Rc::new(std::cell::Cell::new(0usize));
        let finishes = std::rc::Rc::new(std::cell::Cell::new(0usize));
        let (end, mut peer) = mem_pair();
        let (mut backends, h) = fakes::backends(None);
        backends.overlay = Some(Box::new(CountingOverlay {
            begins: begins.clone(),
            finishes: finishes.clone(),
        }));
        let mut cfg = ClientConfig::new("stardive-windows/0.1");
        cfg.mode = Mode::Drive;
        cfg.pointer_visual = true;
        let mut c = Client::new(cfg, end, backends);
        assert!(c.capture_once().unwrap());
        drain(&mut peer);

        // Read-only command must be rejected and must NEVER trigger pointer overlay animations.
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            1.0,
            1,
            &json!({
                "readonly_mode": true,
                "cmds": [
                    {"cmd_id": "ro_click", "line": "click 10 20", "mode": "drive", "seq": 1, "frame_seq": 1}
                ]
            }),
        ))
        .unwrap();
        c.pump(Duration::from_millis(200)).unwrap();
        let results = drain(&mut peer);
        let r = &results[0]["data"]["results"][0];
        assert_eq!(r["ok"], false);
        assert_eq!(r["error"], "readonly_mode");
        assert!(h.posted.borrow().is_empty());
        assert_eq!(begins.get(), 0);
        assert_eq!(finishes.get(), 0);

        // Normal (non-readonly) command still starts & finishes the pointer overlay.
        peer.send_text(encode(
            ev::COMMANDS,
            Some("s1"),
            2.0,
            2,
            &json!({
                "cmds": [
                    {"cmd_id": "ok_click", "line": "click 10 20", "mode": "drive", "seq": 1, "frame_seq": 1}
                ]
            }),
        ))
        .unwrap();
        c.pump(Duration::from_millis(200)).unwrap();
        let results = drain(&mut peer);
        let r = &results[0]["data"]["results"][0];
        assert_eq!(r["ok"], true);
        assert_eq!(begins.get(), 1);
        assert_eq!(finishes.get(), 1);
    }

    #[test]
    fn stop_capture_releases_os_streams_and_allows_reusing_session() {
        let (backends, handles) = fakes::backends(None);
        let cfg = ClientConfig::new("stardive-windows/0.1");
        let (end, mut peer) = mem_pair();
        let mut c = Client::new(cfg, end, backends);
        assert!(c.capture_once().unwrap());
        assert_eq!(*handles.grabs.borrow(), 1);
        assert!(c.last_frame_captured_at().is_some());
        drain(&mut peer);

        c.stop_capture();
        assert_eq!(*handles.stops.borrow(), 1);
        assert!(c.last_frame_captured_at().is_none());

        assert!(c.capture_once().unwrap());
        assert_eq!(*handles.grabs.borrow(), 2);
        assert!(c.last_frame_captured_at().is_some());
    }
}
