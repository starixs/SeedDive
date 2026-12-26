//! Client <-> brain wire contract, v1, shared by the Rust clients and the
//! Rust brain. The source of truth is `protocol/freefall-protocol.v1.json`;
//! `clients/core/tests/spec.rs` checks the client side of this file against
//! it and `clients/protocol/tests/spec.rs` the brain side ([`brain`]).
//!
//! The client payload types below are what the Windows and Linux clients
//! send (a subset of each schema). [`brain`] holds what the brain receives:
//! every field of every client-to-brain payload.

pub mod brain;

use serde::{Deserialize, Serialize};
use serde_json::Value;

pub const SESSION_PATH: &str = "/v1/session";
pub const DEFAULT_BRAIN_URL: &str = "ws://127.0.0.1:8765/v1/session";

pub mod ev {
    // client -> brain
    pub const SESSION_CREATE: &str = "session.create";
    pub const INPUT_TEXT_APPEND: &str = "input.text.append";
    pub const INPUT_AUDIO_END: &str = "input.audio.end";
    pub const COMMAND_RESULTS: &str = "computer.command.results";
    pub const INPUT_NACK: &str = "computer.input.nack";
    pub const TASK_ACTIVATE: &str = "task.activate";
    pub const TASK_DISMISS: &str = "task.dismiss";
    pub const TASK_FINISH: &str = "task.finish";
    pub const CONFIRM_REPLY: &str = "confirm.reply";
    pub const CLIENT_STATE: &str = "client.state";
    pub const FRAME_META: &str = "media.frame.meta";
    pub const LIVE_START: &str = "live.start";
    pub const LIVE_STOP: &str = "live.stop";
    pub const AX_RESULT: &str = "ax.result";
    pub const AX_ELEMENTS: &str = "ax.elements";
    /// macOS app companion events; this skeleton does not send them yet.
    pub const MEMORY_SET: &str = "memory.set";
    pub const ROUTINES_SET: &str = "routines.set";
    pub const ANSWER_INSERT: &str = "answer.insert";
    /// TODO(draw): drawing feedback (docs/draw.md); sent only by clients with
    /// the `draw` capability, which this client does not have yet.
    pub const DRAW_EVENT: &str = "draw.event";
    /// Structured user interaction emitted from an active micro-surface.
    pub const UI_ACTION: &str = "ui.action";
    // brain -> client
    pub const SESSION_CREATED: &str = "session.created";
    pub const LABEL_UPDATED: &str = "computer.label.updated";
    pub const COMMANDS: &str = "computer.commands";
    pub const SAFETY_STARTED: &str = "computer.safety.started";
    pub const SAFETY_FINISHED: &str = "computer.safety.finished";
    pub const CONFIRM_REQUEST: &str = "confirm.request";
    pub const INK_DRAW: &str = "ink.draw";
    pub const SAY: &str = "say";
    pub const TASK_UPDATED: &str = "task.updated";
    pub const CLOCK_REPORT: &str = "clock.report";
    pub const ERROR: &str = "error";
    pub const LIVE_STATE: &str = "live.state";
    pub const LIVE_TRANSCRIPT: &str = "live.transcript";
    pub const LIVE_ACTIVITY: &str = "live.activity";
    pub const AX_QUERY: &str = "ax.query";
    pub const FRAME_REQUEST: &str = "frame.request";
    pub const UI_SURFACE: &str = "ui.surface";
    pub const UI_SURFACE_CLOSE: &str = "ui.surface.close";
}

pub const CLIENT_TO_BRAIN: [&str; 20] = [
    ev::SESSION_CREATE,
    ev::INPUT_TEXT_APPEND,
    ev::INPUT_AUDIO_END,
    ev::COMMAND_RESULTS,
    ev::INPUT_NACK,
    ev::TASK_ACTIVATE,
    ev::TASK_DISMISS,
    ev::TASK_FINISH,
    ev::CONFIRM_REPLY,
    ev::CLIENT_STATE,
    ev::FRAME_META,
    ev::LIVE_START,
    ev::LIVE_STOP,
    ev::AX_RESULT,
    ev::AX_ELEMENTS,
    ev::MEMORY_SET,
    ev::ROUTINES_SET,
    ev::ANSWER_INSERT,
    ev::DRAW_EVENT,
    ev::UI_ACTION,
];
pub const BRAIN_TO_CLIENT: [&str; 18] = [
    ev::SESSION_CREATED,
    ev::LABEL_UPDATED,
    ev::COMMANDS,
    ev::SAFETY_STARTED,
    ev::SAFETY_FINISHED,
    ev::CONFIRM_REQUEST,
    ev::INK_DRAW,
    ev::SAY,
    ev::TASK_UPDATED,
    ev::CLOCK_REPORT,
    ev::ERROR,
    ev::LIVE_STATE,
    ev::LIVE_TRANSCRIPT,
    ev::LIVE_ACTIVITY,
    ev::AX_QUERY,
    ev::FRAME_REQUEST,
    ev::UI_SURFACE,
    ev::UI_SURFACE_CLOSE,
];

/// Capabilities supported by the Rust client core.
pub const CAPABILITIES: [&str; 4] = ["ax.query", "ax.elements", "live", "voice.out"];

#[derive(Serialize, Deserialize, Debug, Clone, Copy, PartialEq, Eq, Default)]
#[serde(rename_all = "kebab-case")]
pub enum Mode {
    /// Post real foreground input with physical takeover (default).
    #[default]
    Drive,
    /// Act on the bound target app only, without moving the user's pointer.
    Background,
}

impl Mode {
    pub fn as_str(self) -> &'static str {
        match self {
            Mode::Drive => "drive",
            Mode::Background => "background",
        }
    }
    pub fn parse(s: &str) -> Option<Mode> {
        match s {
            "drive" => Some(Mode::Drive),
            "background" => Some(Mode::Background),
            _ => None,
        }
    }
}

/// `platform` in session.create: which keyboard the planner writes for
/// (ctrl shortcuts on Windows and Linux, cmd on macOS).
pub const PLATFORMS: [&str; 3] = ["macos", "windows", "linux"];

/// The platform a client binary declares, from its name: "stardive-windows/…"
/// is windows, "stardive-linux/…" linux. Other names (tests) declare none and
/// the brain assumes macOS.
pub fn platform_of(client_name: &str) -> Option<&'static str> {
    let base = client_name.split('/').next().unwrap_or_default();
    match base {
        "stardive-windows" | "freefall-windows" => Some("windows"),
        "stardive-linux" | "freefall-linux" => Some("linux"),
        _ => None,
    }
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct Envelope {
    #[serde(rename = "type")]
    pub kind: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub session: Option<String>,
    #[serde(default)]
    pub ts: f64,
    pub data: Value,
}

impl Envelope {
    fn parse(text: &str) -> Result<Self, String> {
        // Serde also accepts structs as positional arrays. The wire schema requires an object.
        if !text.trim_start().starts_with('{') {
            return Err("bad envelope: expected an object".into());
        }
        serde_json::from_str(text).map_err(|e| format!("bad envelope: {e}"))
    }
}

// ------------------------------------------------------------------ client -> brain

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct DisplayInfo {
    pub id: u32,
    pub width_pt: f64,
    pub height_pt: f64,
    pub scale: f64,
    pub origin: [f64; 2],
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct SessionCreate {
    pub client: String,
    pub displays: Vec<DisplayInfo>,
    pub modes: Vec<Mode>,
    pub mode: Mode,
    pub input_backend: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub target_app: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub capture: Option<brain::Capture>,
    pub capabilities: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub confirmations: Option<bool>,
    /// macos, windows or linux; absent: the brain assumes its own OS.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub platform: Option<String>,
    /// The owner proof of a client whose launcher started the brain: a
    /// fresh nonce and HMAC-SHA256(token, "freefall owner app\n" + nonce).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub owner_nonce: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub owner_proof: Option<String>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct FrameMeta {
    pub seq: u32,
    pub width: u32,
    pub height: u32,
    pub display: u32,
    pub scale: f64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub changed_rect: Option<Vec<i64>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub region: Option<[f64; 4]>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub windows: Option<u32>,
    /// When the pixels were captured (session clock, never after the frame's
    /// ts). The brain counts a frame captured after a command's `at` as
    /// showing it, even when the frame arrives before the acknowledgement.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub captured: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub mapping_floor: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tile_grid: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tile_diff_ratio: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tile_rgb_diff_ratio: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub diff_tiles: Option<Vec<[u32; 5]>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub diff_tile_overflow: Option<bool>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct CommandResult {
    pub cmd_id: String,
    pub ok: bool,
    pub at: f64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub observed: Option<Value>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct CommandResults {
    pub results: Vec<CommandResult>,
}

#[derive(Serialize, Deserialize, Debug, Clone, Copy, PartialEq, Eq)]
#[serde(rename_all = "kebab-case")]
pub enum NackScope {
    UserInput,
    Escape,
    Permission,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct InputNack {
    pub scope: NackScope,
    pub cmd_ids: Vec<String>,
    pub released: Vec<String>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct ConfirmReply {
    pub confirm_id: String,
    pub approved: bool,
}

#[derive(Serialize, Deserialize, Debug, Clone, Copy, PartialEq)]
pub struct Point {
    pub x: f64,
    pub y: f64,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct ClientState {
    pub held: Vec<String>,
    /// The target's name when it is frontmost, else null: never another app's name.
    pub frontmost_app: Option<String>,
    pub pointer: Point,
}

/// The client's identity for a control's nearest enclosing row. Only
/// equality matters. A row outside the frame may have a private ID.
#[derive(Clone, PartialEq, Eq)]
pub struct LocalRowId(std::sync::Arc<str>);

impl From<&str> for LocalRowId {
    fn from(id: &str) -> Self {
        Self(id.into())
    }
}

impl std::fmt::Debug for LocalRowId {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("LocalRowId")
    }
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Default)]
pub struct AxElement {
    /// Local comparison only. Never send this ID or accept one from the wire.
    #[serde(skip)]
    pub local_row: Option<LocalRowId>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub n: Option<u32>,
    pub role: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub title: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub label: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub placeholder: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub value: Option<String>,
    /// `Some(false)` for a disabled element; omitted when enabled.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub enabled: Option<bool>,
    /// False when the client cannot insert text with `type #N`.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub can_type: Option<bool>,
    /// Title and text of the dialog, sheet or alert the element sits in
    /// (`Delete "Report 12"? This cannot be undone.`), for the brain's
    /// safety gate; omitted outside a dialog.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub dialog: Option<String>,
    /// The top-level window the element was read from, when the backend knows
    /// it. For the client's own check before it acts: never on the wire.
    #[serde(skip)]
    pub window: Option<i64>,
    pub x: i64,
    pub y: i64,
    pub w: i64,
    pub h: i64,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct AxElements {
    pub table: String,
    pub frame_seq: u32,
    pub frame: [u32; 2],
    #[serde(skip_serializing_if = "Option::is_none")]
    pub elements: Option<Vec<AxElement>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub truncated: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub unchanged: Option<bool>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct AxResult {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub controls_table: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub directory_options: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub directory_status: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub directory_token: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub open_state: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub windows: Vec<[i64; 4]>,
    pub query_id: String,
    pub app: Option<String>,
    pub elements: Vec<AxElement>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub frame: Option<[u32; 2]>,
}

// ------------------------------------------------------------------ brain -> client

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct SessionCreated {
    pub session: String,
    pub brain: String,
    /// Owner-only opt-in for segmented views. Absent for single-display clients.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub display_segments: Option<bool>,
    /// Echo the push-to-talk end event ID on a speech fallback request.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub speech_fallback_id: Option<bool>,
    #[serde(default)]
    pub provider: Option<String>,
    #[serde(default)]
    pub decider: Option<String>,
    /// The brain's speech-to-text spec. Absent from older brains.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub stt: Option<String>,
    /// Speech-to-text runs on this computer. Absent from older brains.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub voice_local: Option<bool>,
    /// The brain's answer to the owner proof: HMAC-SHA256(token,
    /// "freefall owner brain\n" + nonce). Absent when no proof was asked or
    /// the brain holds no token.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub owner_proof: Option<String>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct LabelUpdated {
    pub label: String,
    #[serde(default)]
    pub detail: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub nack_id: Option<String>,
}

#[derive(Serialize, Deserialize, Debug, Clone, Copy, PartialEq)]
pub struct Target {
    pub x: f64,
    pub y: f64,
    #[serde(default)]
    pub display: Option<u32>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct ElementRef {
    pub table: String,
    pub n: u32,
}

// A plain Option would turn an explicit null into an absent guard. Preserve
// every supplied value so unsupported clients can refuse that command.
fn present_guard<'de, D: serde::Deserializer<'de>>(d: D) -> Result<Option<Value>, D::Error> {
    Value::deserialize(d).map(Some)
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct WireCommand {
    pub cmd_id: String,
    pub line: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub after_click: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub open_folder: Option<ElementRef>,
    #[serde(default, deserialize_with = "present_guard", skip_serializing_if = "Option::is_none")]
    pub single_window: Option<Value>,
    #[serde(default, deserialize_with = "present_guard", skip_serializing_if = "Option::is_none")]
    pub private_click_seq: Option<Value>,
    #[serde(default)]
    pub seq: Option<u32>,
    #[serde(default)]
    pub frame_seq: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub frame_ts: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub epoch: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub elapsed_credit_ms: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub readonly_mode: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sensitive_intent: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub confirm_handoff: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub confirm_token: Option<String>,
    #[serde(default)]
    pub mode: Option<Mode>,
    #[serde(default)]
    pub target: Option<Target>,
    #[serde(default)]
    pub element: Option<ElementRef>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct Commands {
    pub cmds: Vec<WireCommand>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub frame_seq: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub frame_ts: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub epoch: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub readonly_mode: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub sensitive_intent: Option<bool>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct ConfirmRequest {
    pub confirm_id: String,
    #[serde(default)]
    pub cmd_id: Option<String>,
    pub summary: String,
    pub countdown_s: f64,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct Say {
    pub text: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub kind: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub options: Option<Vec<String>>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct ErrorEvent {
    pub code: String,
    pub message: String,
    /// Push to talk only: the brain could not transcribe the recording, so a
    /// client may transcribe its own copy on device (the Mac app does).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub speech_fallback: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub audio_end_id: Option<String>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct AxQuery {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub controls_frame: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub directory_choice: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub directory_frame: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub directory_names: Option<Vec<String>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub directory_side: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub directory_app: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub directory_token: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub directory_gesture: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub open_cmd_id: Option<String>,
    pub query_id: String,
    #[serde(default)]
    pub app: Option<String>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct TaskUpdated {
    pub task_id: Value,
    pub state: String,
    pub title: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub origin: Option<String>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct InkDraw {
    pub shape: String,
    #[serde(default)]
    pub params: Value,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub frame_seq: Option<u32>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub coord_space: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub frame_ts: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub epoch: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub color: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ttl_ms: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub id: Option<String>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq, Default)]
pub struct LiveActivity {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub who: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub active: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub interrupted: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub cancel_actions: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub manual_input: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub epoch: Option<u64>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct UiAction {
    pub surface_id: String,
    pub action: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub epoch: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub context: Option<serde_json::Map<String, Value>>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct UiSurface {
    pub surface_id: String,
    pub op: String,
    pub placement: String,
    pub lifecycle: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub epoch: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ttl_ms: Option<u64>,
    pub fallback_text: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub components: Option<Vec<serde_json::Map<String, Value>>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub data: Option<serde_json::Map<String, Value>>,
}

#[derive(Serialize, Deserialize, Debug, Clone, PartialEq)]
pub struct UiSurfaceClose {
    pub surface_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub include_pinned: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
}

/// A decoded brain event. Events this skeleton does not act on stay `Other`.
#[derive(Debug, Clone, PartialEq)]
pub enum BrainEvent {
    SessionCreated(SessionCreated),
    Label(LabelUpdated),
    Commands(Commands),
    ConfirmRequest(ConfirmRequest),
    InkDraw(InkDraw),
    Say(Say),
    Error(ErrorEvent),
    AxQuery(AxQuery),
    TaskUpdated(TaskUpdated),
    LiveState(brain::LiveState),
    LiveTranscript(brain::LiveTranscript),
    LiveActivity(LiveActivity),
    UiSurface(UiSurface),
    UiSurfaceClose(UiSurfaceClose),
    Other(String),
}

impl BrainEvent {
    pub fn parse(text: &str) -> Result<BrainEvent, String> {
        let env = Envelope::parse(text)?;
        // Known events include Other. Leave unknown event names to the match below.
        if !env.data.is_object() && BRAIN_TO_CLIENT.contains(&env.kind.as_str()) {
            return Err(format!("bad {} data: expected an object", env.kind));
        }
        fn data<T: serde::de::DeserializeOwned>(env: &Envelope) -> Result<T, String> {
            serde_json::from_value(env.data.clone()).map_err(|e| format!("bad {} data: {e}", env.kind))
        }
        Ok(match env.kind.as_str() {
            ev::SESSION_CREATED => BrainEvent::SessionCreated(data(&env)?),
            ev::LABEL_UPDATED => BrainEvent::Label(data(&env)?),
            ev::COMMANDS => {
                let mut batch: Commands = data(&env)?;
                for (i, cmd) in batch.cmds.iter_mut().enumerate() {
                    let raw = env.data["cmds"][i].as_object();
                    if cmd.private_click_seq.is_some() {
                        // A guarded click must stand on its own. Don't let a batch default
                        // or fields dropped by serde (e.g. ax_only) change its meaning.
                        const FIELDS: [&str; 6] = ["cmd_id", "line", "mode", "seq", "frame_seq", "private_click_seq"];
                        if !raw.is_some_and(|m| {
                            m.len() == FIELDS.len() && FIELDS.iter().all(|field| m.contains_key(*field))
                        }) {
                            // Keep the guard present so this command gets a refusal receipt.
                            cmd.private_click_seq = Some(Value::Null);
                        }
                    } else if cmd.after_click.is_some() || raw.is_some_and(|m| m.contains_key("after_click")) {
                        const FIELDS: [&str; 6] = ["cmd_id", "line", "mode", "seq", "frame_seq", "after_click"];
                        if !raw.is_some_and(|m| {
                            m.len() == FIELDS.len()
                                && FIELDS.iter().all(|field| m.contains_key(*field))
                                && m["after_click"].as_str().is_some_and(|s| !s.is_empty())
                                && m["mode"].as_str() == Some("background")
                                && m["seq"].is_u64()
                                && m["frame_seq"].is_u64()
                        }) {
                            // Keep after_click present so explicit null or extra keys are refused.
                            cmd.after_click = Some(String::new());
                        }
                    } else if cmd.single_window.is_none() {
                        if let Some(seq) = batch.frame_seq {
                            cmd.frame_seq.get_or_insert(seq);
                        }
                        if let Some(ts) = batch.frame_ts {
                            cmd.frame_ts.get_or_insert(ts);
                        }
                        if let Some(epoch) = batch.epoch {
                            cmd.epoch.get_or_insert(epoch);
                        }
                        if let Some(ro) = batch.readonly_mode {
                            cmd.readonly_mode.get_or_insert(ro);
                        }
                        if let Some(si) = batch.sensitive_intent {
                            cmd.sensitive_intent.get_or_insert(si);
                        }
                    }
                    // Batch-level safety locks are strictly monotonic (ADR 0001): once set to
                    // true on the batch, they apply to every command (including guarded
                    // private clicks, bound-type after_click, and single_window arrows) and
                    // cannot be relaxed by a per-command `false`.
                    if batch.readonly_mode == Some(true) {
                        cmd.readonly_mode = Some(true);
                    }
                    if batch.sensitive_intent == Some(true) {
                        cmd.sensitive_intent = Some(true);
                    }
                }
                BrainEvent::Commands(batch)
            }
            ev::CONFIRM_REQUEST => BrainEvent::ConfirmRequest(data(&env)?),
            ev::INK_DRAW => BrainEvent::InkDraw(data(&env)?),
            ev::SAY => BrainEvent::Say(data(&env)?),
            ev::ERROR => BrainEvent::Error(data(&env)?),
            ev::AX_QUERY => BrainEvent::AxQuery(data(&env)?),
            ev::TASK_UPDATED => BrainEvent::TaskUpdated(data(&env)?),
            ev::LIVE_STATE => BrainEvent::LiveState(data(&env)?),
            ev::LIVE_TRANSCRIPT => BrainEvent::LiveTranscript(data(&env)?),
            ev::LIVE_ACTIVITY => BrainEvent::LiveActivity(data(&env)?),
            ev::UI_SURFACE => BrainEvent::UiSurface(data(&env)?),
            ev::UI_SURFACE_CLOSE => BrainEvent::UiSurfaceClose(data(&env)?),
            other if BRAIN_TO_CLIENT.contains(&other) => BrainEvent::Other(other.to_string()),
            other => return Err(format!("unknown event {other}")),
        })
    }
}

/// One client envelope as JSON text.
pub fn encode(kind: &str, session: Option<&str>, ts: f64, id: u64, data: &impl Serialize) -> String {
    let env = Envelope {
        kind: kind.to_string(),
        id: Some(format!("evt_{id:016x}")),
        session: session.map(str::to_string),
        ts,
        data: serde_json::to_value(data).expect("payload serializes"),
    };
    serde_json::to_string(&env).expect("envelope serializes")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn modes_use_wire_names() {
        assert_eq!(serde_json::to_string(&Mode::Drive).unwrap(), "\"drive\"");
        assert_eq!(serde_json::to_string(&Mode::Background).unwrap(), "\"background\"");
        assert_eq!(Mode::parse("drive"), Some(Mode::Drive));
        assert_eq!(Mode::parse("background"), Some(Mode::Background));
        assert_eq!(Mode::parse("dry-run"), None);
        assert_eq!(Mode::parse("guide"), None);
        assert_eq!(Mode::default(), Mode::Drive);
    }

    #[test]
    fn platform_comes_from_the_client_binary() {
        assert_eq!(platform_of("freefall-windows/0.1"), Some("windows"));
        assert_eq!(platform_of("freefall-linux/0.1"), Some("linux"));
        assert_eq!(platform_of("stardive-windows/0.1"), Some("windows"));
        assert_eq!(platform_of("stardive-linux/0.1"), Some("linux"));
        assert_eq!(platform_of("freefall-test/0.1"), None);
        assert_eq!(platform_of("stardive-windows-evil/0.1"), None);
        assert!(PLATFORMS.contains(&"windows"));
    }

    #[test]
    fn guarded_click_needs_its_own_frame_and_no_other_instructions() {
        use serde_json::json;
        let click = json!({"cmd_id":"c", "line":"click 10 20", "mode":"background",
            "seq":3, "frame_seq":3, "private_click_seq":4});
        let batch = |cmd: Value| {
            let packet = json!({"type":"computer.commands", "id":"e", "session":"s", "ts":1,
                "data":{"frame_seq":3, "cmds":[cmd, {"cmd_id":"w","line":"wait 1"}]}});
            let BrainEvent::Commands(mut commands) = BrainEvent::parse(&packet.to_string()).unwrap() else {
                panic!("expected commands")
            };
            assert_eq!(commands.cmds[1].frame_seq, Some(3));
            commands.cmds.remove(0).private_click_seq
        };
        assert_eq!(batch(click.clone()), Some(json!(4)));
        let mut missing = click.clone();
        missing.as_object_mut().unwrap().remove("frame_seq");
        assert_eq!(batch(missing), Some(Value::Null));
        for (key, value) in [
            ("ax_only", json!(true)),
            ("image", json!({"png":""})),
            ("target", Value::Null),
            ("private_click_seq", Value::Null),
        ] {
            let mut mixed = click.clone();
            mixed[key] = value;
            assert_eq!(batch(mixed), Some(Value::Null), "{key}");
        }
    }

    #[test]
    fn after_click_needs_its_six_fields_and_rejects_explicit_null() {
        use serde_json::json;
        let typed = json!({"cmd_id":"t", "line":"type \"hi\"", "mode":"background",
            "seq":3, "frame_seq":3, "after_click":"c1"});
        let parse_one = |cmd: Value| {
            let packet = json!({"type":"computer.commands", "id":"e", "session":"s", "ts":1,
                "data":{"frame_seq":3, "cmds":[cmd, {"cmd_id":"w","line":"wait 1"}]}});
            let BrainEvent::Commands(mut commands) = BrainEvent::parse(&packet.to_string()).unwrap() else {
                panic!("expected commands")
            };
            assert_eq!(commands.cmds[1].frame_seq, Some(3));
            commands.cmds.remove(0)
        };
        assert_eq!(parse_one(typed.clone()).after_click.as_deref(), Some("c1"));
        let mut missing = typed.clone();
        missing.as_object_mut().unwrap().remove("frame_seq");
        let parsed = parse_one(missing);
        assert_eq!((parsed.after_click.as_deref(), parsed.frame_seq), (Some(""), None));
        for (key, value) in [
            ("after_click", Value::Null),
            ("after_click", json!("")),
            ("mode", json!("drive")),
            ("seq", Value::Null),
            ("ax_only", json!(true)),
            ("image", json!({"png":""})),
            ("target", Value::Null),
        ] {
            let mut mixed = typed.clone();
            mixed[key] = value;
            assert_eq!(parse_one(mixed).after_click.as_deref(), Some(""), "{key}");
        }
    }

    #[test]
    fn parses_commands_and_rejects_unknown_events() {
        let text = r#"{"type":"computer.commands","id":"e","session":"s","ts":1,
            "data":{"cmds":[{"cmd_id":"c1","line":"click 10 20","seq":3,"frame_seq":3,"mode":"drive",
            "target":{"x":10,"y":20,"display":1}}]}}"#;
        match BrainEvent::parse(text).unwrap() {
            BrainEvent::Commands(c) => {
                assert_eq!(c.cmds[0].mode, Some(Mode::Drive));
                assert_eq!(c.cmds[0].target.unwrap().display, Some(1));
            }
            other => panic!("{other:?}"),
        }
        assert!(BrainEvent::parse(r#"{"type":"nope","data":{}}"#).is_err());
        assert_eq!(
            BrainEvent::parse(r#"{"type":"clock.report","data":{"cmd_id":"c"}}"#).unwrap(),
            BrainEvent::Other("clock.report".into())
        );
    }

    #[test]
    fn batch_readonly_and_sensitive_tighten_monotonically_across_all_command_kinds() {
        use serde_json::json;
        let packet = json!({
            "type": "computer.commands",
            "id": "e",
            "session": "s",
            "ts": 1.0,
            "data": {
                "frame_seq": 4,
                "readonly_mode": true,
                "sensitive_intent": true,
                "cmds": [
                    {"cmd_id": "reg", "line": "click 10 20", "readonly_mode": false, "sensitive_intent": false},
                    {"cmd_id": "sw", "line": "press left", "mode": "background", "seq": 4, "frame_seq": 4, "single_window": true, "readonly_mode": false},
                    {"cmd_id": "pc", "line": "click 10 20", "mode": "background", "seq": 3, "frame_seq": 3, "private_click_seq": 4},
                    {"cmd_id": "ac", "line": "type \"hi\"", "mode": "background", "seq": 4, "frame_seq": 4, "after_click": "pc"},
                    {"cmd_id": "pc_bad", "line": "click 10 20", "mode": "background", "seq": 3, "frame_seq": 3, "private_click_seq": 4, "ax_only": true}
                ]
            }
        });
        let BrainEvent::Commands(batch) = BrainEvent::parse(&packet.to_string()).unwrap() else {
            panic!("expected commands")
        };
        for cmd in &batch.cmds {
            assert_eq!(cmd.readonly_mode, Some(true), "cmd {}", cmd.cmd_id);
            assert_eq!(cmd.sensitive_intent, Some(true), "cmd {}", cmd.cmd_id);
        }
        // Strict raw-JSON whitelist for guarded commands remains intact.
        assert_eq!(batch.cmds[2].private_click_seq, Some(json!(4)));
        assert_eq!(batch.cmds[3].after_click.as_deref(), Some("pc"));
        assert_eq!(batch.cmds[4].private_click_seq, Some(Value::Null));

        // Batch false never relaxes per-command true.
        let relaxed = json!({
            "type": "computer.commands",
            "id": "e2",
            "session": "s",
            "ts": 1.0,
            "data": {
                "readonly_mode": false,
                "sensitive_intent": false,
                "cmds": [
                    {"cmd_id": "keep", "line": "click 10 20", "readonly_mode": true, "sensitive_intent": true}
                ]
            }
        });
        let BrainEvent::Commands(kept) = BrainEvent::parse(&relaxed.to_string()).unwrap() else {
            panic!("expected commands")
        };
        assert_eq!(kept.cmds[0].readonly_mode, Some(true));
        assert_eq!(kept.cmds[0].sensitive_intent, Some(true));
    }

    #[test]
    fn live_activity_decodes_full_and_partial_payloads() {
        let full = r#"{"type":"live.activity","id":"e1","session":"s","ts":1.0,"data":{"who":"agent","active":false,"interrupted":true,"cancel_actions":true,"epoch":7}}"#;
        match BrainEvent::parse(full).unwrap() {
            BrainEvent::LiveActivity(a) => {
                assert_eq!(a.who.as_deref(), Some("agent"));
                assert_eq!(a.active, Some(false));
                assert_eq!(a.interrupted, Some(true));
                assert_eq!(a.cancel_actions, Some(true));
                assert_eq!(a.epoch, Some(7));
            }
            other => panic!("unexpected {other:?}"),
        }
        let minimal = r#"{"type":"live.activity","data":{"interrupted":true}}"#;
        match BrainEvent::parse(minimal).unwrap() {
            BrainEvent::LiveActivity(a) => {
                assert_eq!(a.who, None);
                assert_eq!(a.active, None);
                assert_eq!(a.interrupted, Some(true));
                assert_eq!(a.cancel_actions, None);
                assert_eq!(a.epoch, None);
            }
            other => panic!("unexpected {other:?}"),
        }
    }
}
