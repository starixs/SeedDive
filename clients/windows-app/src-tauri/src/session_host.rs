//! Embedded Rust Core session host for Windows Tauri (`StarDiveDesktop.exe`).
//!
//! Runs `Client<PrioritizedWsTransport>` on a dedicated worker thread connected
//! directly to `BrainManager`'s resident local WebSocket endpoint
//! (`ws://127.0.0.1:<port>/v1/session`) so `task`, `live`, frames, 20 ms raw
//! WASAPI audio, native WASAPI voice playback, and `memory.set` all share one
//! persistent authenticated WebSocket connection:
//! - Zero probe EXE or external `stardive-windows.exe` cold spawns.
//! - Bidirectional `owner_nonce` / `owner_proof` HMAC-SHA256 handshake + recipient
//!   disclosure check on connect.
//! - Strict control-over-media backpressure isolation (`max_in_flight_video = 16`,
//!   `max_in_flight_audio = 64`), with explicit error propagation and reconnect.
//! - Uplink 20 ms (960 B) raw PCM16LE directly over WS binary kind 2 (`MediaKind::AudioIn`).
//! - Downlink agent voice directly over WS binary kind 3 (`MediaKind::VoiceOut`) into
//!   in-process `NativeVoicePlayer` (WASAPI render thread) — zero 500 ms Base64 chunks
//!   and zero WebView2 `AudioContext` playback.
//! - Native multi-turn context inside the resident Brain synced via `memory.set`
//!   (no `struct Context` or `STARDIVE_CONTEXT_PIPE` process-to-process shuffling).

#![allow(dead_code)]

use std::collections::{BTreeMap, HashSet};
use std::fs::{self, OpenOptions};
use std::io::Write as _;
use std::os::windows::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, Ordering};
use std::sync::{Arc, Condvar, Mutex, mpsc};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use freefall_client_core::backend::SampleResult;
use freefall_client_core::backpressure::{BackpressureConfig, PrioritizedSender, PrioritizedWsTransport};
use freefall_client_core::disclosure;
use freefall_client_core::pacing::{Decision as PaceDecision, FramePacer, LOCAL_SAMPLE_INTERVAL};
use freefall_client_core::privacy::{CaptureScope, TargetBinding};
use freefall_client_core::protocol::brain::Speaker;
use freefall_client_core::protocol::{BrainEvent, Mode, SessionCreated};
use freefall_client_core::safety::{ConfirmPolicy, PointerTolerance};
use freefall_client_core::session::{Client, ClientConfig};
use freefall_windows::win::audio::{NativeAudioService, NativeVoicePlayer, SharedVoiceOutput};
use freefall_windows::win::overlay::NativeOverlayService;
use serde_json::{Value, json};
use tauri::{AppHandle, Emitter, Manager};
use windows::Win32::Foundation::{HLOCAL, LocalFree};
use windows::Win32::Security::Cryptography::{
    CRYPT_INTEGER_BLOB, CRYPTPROTECT_UI_FORBIDDEN, CryptProtectData, CryptUnprotectData,
};

use crate::brain_manager::{BrainFingerprint, BrainManager, BrainRuntimePaths};
use crate::{desktop_enum, island, journal};

const RAIXIS_SEED: &str = "raixis:doubao-seed-2-2-turbo";
const RAIXIS_QWEN_LIVE: &str = "raixis-realtime:qwen3.8-omni-flash-realtime";
const RAIXIS_REALTIME_LIVE: &str = "raixis-realtime:1.3.0.0";
const CONNECT_TIMEOUT: Duration = Duration::from_secs(5);
const LIVE_START_TIMEOUT: Duration = Duration::from_secs(15);
const LIVE_STOP_DRAIN_TIMEOUT: Duration = Duration::from_millis(500);
const SHUTDOWN_JOIN_TIMEOUT: Duration = Duration::from_millis(1500);
const TASK_TIMEOUT: Duration = Duration::from_secs(150);
const ACTION_IDLE_CONFIRM: Duration = Duration::from_millis(80);
const HISTORY_LIMIT: usize = 60;
const MEMORY_ENTRY_LIMIT: usize = 12;
const MAX_DPAPI_MEMORY_BYTES: u64 = 256 * 1024;
const MAX_TASK_HISTORY_BYTES: u64 = 512 * 1024;
const MAX_SPEAKER_PROFILE_BYTES: u64 = 64 * 1024;
const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x400;
const WINDOWS_SPEAKER_PROFILE_FILE: &str = "speaker-eres2netv2-v1.bin";

static TMP_FILE_SEQ: AtomicU64 = AtomicU64::new(1);

/// Fail-closed hard defense ensuring `local-live` (on-device offline transcription)
/// can NEVER enter `SessionHost::execute_live` and stream raw audio to the cloud.
pub(crate) fn validate_live_speech_mode(speech: &str) -> Result<(), String> {
    match speech.trim() {
        "raixis-live" => Ok(()),
        "local-live" => Err("本机离线转写模式禁止经由云端直连通道上传音频。".into()),
        _ => Err("StarDive 仅支持通过锐识网关使用连续语音。".into()),
    }
}

fn is_symlink_or_reparse(path: &Path) -> bool {
    fs::symlink_metadata(path)
        .is_ok_and(|m| m.file_type().is_symlink() || (m.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0)
}

/// Zero a byte slice using volatile stores + compiler fence so LTO / dead-store
/// elimination cannot optimize away scrubbing of decrypted secrets or memory payloads.
fn zeroize_bytes(buf: &mut [u8]) {
    for byte in buf.iter_mut() {
        // SAFETY: `byte` is a valid mutable reference to an element of `buf`.
        unsafe { std::ptr::write_volatile(byte, 0) };
    }
    std::sync::atomic::compiler_fence(Ordering::SeqCst);
}

/// Validate `req["speaker"]` (`"off"` / `"session"` / `"saved"`) consistently with `bridge.py`.
/// Python `session.py:_windows_speaker_encoder` dynamically reads `profile.enabled` from the
/// DPAPI profile on each `live.start`, so speaker changes never require restarting the resident Brain.
pub(crate) fn validate_speaker_mode(req: &Value, service_home: &Path) -> Result<String, String> {
    let speaker = match req.get("speaker") {
        None | Some(Value::Null) => "off",
        Some(Value::String(s)) => s.trim(),
        Some(_) => return Err("请重新选择说话人校验模式。".into()),
    };
    if !matches!(speaker, "off" | "session" | "saved") {
        return Err("请重新选择说话人校验模式。".into());
    }
    if speaker == "saved" {
        let dir = service_home.join(".stardive");
        let profile = dir.join(WINDOWS_SPEAKER_PROFILE_FILE);
        if is_symlink_or_reparse(service_home) || is_symlink_or_reparse(&dir) || is_symlink_or_reparse(&profile) {
            return Err("声纹文件目录异常，请重新录入声纹。".into());
        }
        let Ok(meta) = fs::symlink_metadata(&profile) else {
            return Err("请先在语音设置里录入声纹，或改为仅本次通话。".into());
        };
        if !meta.is_file() || meta.len() == 0 || meta.len() > MAX_SPEAKER_PROFILE_BYTES {
            return Err("请先在语音设置里录入声纹，或改为仅本次通话。".into());
        }
    }
    Ok(speaker.to_string())
}

/// Cached Raixis account status synced from `whoami` / `login` / `logout`.
#[derive(Debug, Clone, Default)]
pub struct RaixisProfile {
    pub signed: bool,
    pub expired: bool,
    pub realtime: bool,
    pub qwen_realtime: bool,
    pub credits: i64,
    pub debt: i64,
}

impl RaixisProfile {
    pub fn from_bridge_value(v: &Value) -> Self {
        Self {
            signed: v["signed"].as_bool().unwrap_or(false),
            expired: v["expired"].as_bool().unwrap_or(false),
            realtime: v["realtime"].as_bool().unwrap_or(false),
            qwen_realtime: v["qwenRealtime"].as_bool().unwrap_or(false),
            credits: v["credits"].as_i64().unwrap_or(0),
            debt: v["debt"].as_i64().unwrap_or(0),
        }
    }

    fn same_access(&self, other: &Self) -> bool {
        self.signed == other.signed
            && self.expired == other.expired
            && self.realtime == other.realtime
            && self.qwen_realtime == other.qwen_realtime
            && self.can_spend() == other.can_spend()
    }

    fn can_spend(&self) -> bool {
        self.credits > 0 && self.debt <= 0
    }

    pub fn validate_for_run(&self) -> Result<(), String> {
        if !self.signed {
            return Err(if self.expired {
                "登录已过期，请重新登录锐识账号。".into()
            } else {
                "请先登录锐识账号".into()
            });
        }
        if !self.can_spend() {
            return Err("锐识积分不足或存在欠费，请检查账号。".into());
        }
        Ok(())
    }
}

#[derive(Clone, Copy)]
pub(crate) struct AccountLookup {
    revision: u64,
    order: u64,
}

/// Login and logout invalidate old reads. Within a login, remember the newest successful request.
#[derive(Default)]
struct AccountState {
    revision: u64,
    issued: u64,
    accepted: u64,
    profile: Option<RaixisProfile>,
}

impl AccountState {
    fn begin(&mut self) -> AccountLookup {
        self.issued += 1;
        AccountLookup {
            revision: self.revision,
            order: self.issued,
        }
    }

    fn check(&self, expected: u64) -> Result<(), String> {
        if self.revision != expected {
            return Err("账号已更改，请重新开始。".into());
        }
        Ok(())
    }

    fn finish(&mut self, lookup: AccountLookup, profile: Option<RaixisProfile>) -> Result<(), String> {
        self.check(lookup.revision)?;
        let Some(incoming) = profile else {
            return Ok(());
        };
        if lookup.order <= self.accepted {
            // A concurrent page refresh must not reject a usable task just because its balance changed.
            if self.profile.as_ref().is_some_and(|p| p.same_access(&incoming)) {
                return Ok(());
            }
            return Err("账号状态已更新，请重新检查。".into());
        }
        self.accepted = lookup.order;
        self.profile = Some(incoming);
        Ok(())
    }

    fn replace(&mut self, profile: Option<RaixisProfile>) {
        self.revision = self.revision.wrapping_add(1);
        self.profile = profile;
    }
}

/// Active direct 20 ms WS binary audio uplink handle used by the WASAPI capture thread.
/// Uses a dedicated per-live-run bounded error channel (`SyncSender<String>`) instead of
/// cloning `HostCmd`'s `cmd_tx`, so dropping `SessionHost.cmd_tx` on shutdown always closes
/// the worker command channel cleanly without deadlocking.
struct LiveAudioBridge {
    stream_id: String,
    sender: PrioritizedSender,
    started: Instant,
    seq: AtomicU32,
    active: AtomicBool,
    error_tx: mpsc::SyncSender<String>,
}

impl LiveAudioBridge {
    fn send_20ms(&self, stream_id: &str, pcm: &[u8]) {
        if stream_id != self.stream_id
            || !self.active.load(Ordering::Acquire)
            || pcm.len() != freefall_windows::audio::LIVE_PACKET_BYTES
        {
            return;
        }
        let seq = self.seq.fetch_add(1, Ordering::Relaxed).wrapping_add(1).max(1);
        let ts = self.started.elapsed().as_secs_f64();
        if let Err(err) = self.sender.send_audio_pcm16(ts, seq, pcm) {
            self.active.store(false, Ordering::Release);
            let _ = self.error_tx.try_send(err);
        }
    }
}

enum HostCmd {
    RunTask {
        app: AppHandle,
        req: Value,
        reply: mpsc::SyncSender<Result<Value, String>>,
    },
    RunLive {
        app: AppHandle,
        req: Value,
        reply: mpsc::SyncSender<Result<Value, String>>,
    },
    Stop,
    LiveAudio {
        stream_id: String,
        active: bool,
    },
    LiveText {
        stream_id: String,
        text: String,
    },
    DismissInk {
        latest: bool,
    },
    ConfirmDecision {
        confirm_id: String,
        approved: bool,
    },
    UiAction {
        action: freefall_client_core::protocol::UiAction,
    },
    AnswerInsert {
        text: String,
    },
    MemorySync {
        text: String,
        enabled: Option<bool>,
        clear: Option<bool>,
    },
    Disconnect,
    Shutdown,
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct SessionKey {
    brain_pid: u32,
    ws_url: String,
    mode: Mode,
    scope_tag: String,
    confirm_risky: bool,
    pointer_tolerance: String,
    pointer_visual: bool,
}

struct PersistentSession {
    key: SessionKey,
    client: Client<PrioritizedWsTransport>,
    sender: PrioritizedSender,
    provider: String,
    provider_spec: String,
    created: SessionCreated,
}

/// Tauri Managed State hosting the persistent Rust Core WebSocket session.
pub struct SessionHost {
    official: bool,
    cmd_tx: Mutex<Option<mpsc::Sender<HostCmd>>>,
    worker: Mutex<Option<JoinHandle<()>>>,
    worker_done: Arc<(Mutex<bool>, Condvar)>,
    busy: Arc<AtomicBool>,
    shutdown_flag: Arc<AtomicBool>,
    live_audio: Arc<Mutex<Option<Arc<LiveAudioBridge>>>>,
    voice_player: Arc<NativeVoicePlayer>,
    voice_enabled: Arc<AtomicBool>,
    raixis_profile: Arc<Mutex<AccountState>>,
}

impl SessionHost {
    pub fn new(official: bool, overlay: NativeOverlayService) -> Self {
        let busy = Arc::new(AtomicBool::new(false));
        let shutdown_flag = Arc::new(AtomicBool::new(false));
        let worker_done = Arc::new((Mutex::new(false), Condvar::new()));
        let live_audio = Arc::new(Mutex::new(None));
        let voice_player = Arc::new(NativeVoicePlayer::new());
        let voice_enabled = Arc::new(AtomicBool::new(true));
        let raixis_profile = Arc::new(Mutex::new(AccountState::default()));

        let (tx, rx) = mpsc::channel::<HostCmd>();
        let busy_w = Arc::clone(&busy);
        let shutdown_w = Arc::clone(&shutdown_flag);
        let done_w = Arc::clone(&worker_done);
        let live_w = Arc::clone(&live_audio);
        let vp_w = Arc::clone(&voice_player);
        let ve_w = Arc::clone(&voice_enabled);
        let prof_w = Arc::clone(&raixis_profile);

        let handle = thread::Builder::new()
            .name("stardive-session-host".into())
            .spawn(move || {
                run_session_worker(official, overlay, rx, busy_w, shutdown_w, live_w, vp_w, ve_w, prof_w);
                let (lock, cv) = &*done_w;
                if let Ok(mut done) = lock.lock() {
                    *done = true;
                    cv.notify_all();
                }
            })
            .expect("spawn stardive-session-host thread");

        Self {
            official,
            cmd_tx: Mutex::new(Some(tx)),
            worker: Mutex::new(Some(handle)),
            worker_done,
            busy,
            shutdown_flag,
            live_audio,
            voice_player,
            voice_enabled,
            raixis_profile,
        }
    }

    pub fn is_busy(&self) -> bool {
        self.busy.load(Ordering::Acquire)
    }

    pub fn has_live_stream(&self, stream_id: &str) -> bool {
        self.live_audio
            .lock()
            .ok()
            .and_then(|g| g.as_ref().map(|b| b.stream_id == stream_id))
            .unwrap_or(false)
    }

    pub fn replace_account(&self, profile: Option<RaixisProfile>) -> Result<(), String> {
        self.raixis_profile
            .lock()
            .map_err(|_| "账号状态暂时无法确认")?
            .replace(profile);
        Ok(())
    }

    pub fn begin_lookup(&self) -> Result<AccountLookup, String> {
        Ok(self.raixis_profile.lock().map_err(|_| "账号状态暂时无法确认")?.begin())
    }

    pub fn finish_lookup(&self, lookup: AccountLookup, result: &Result<Value, String>) -> Result<(), String> {
        let profile = result.as_ref().ok().map(RaixisProfile::from_bridge_value);
        self.raixis_profile
            .lock()
            .map_err(|_| "账号状态暂时无法确认")?
            .finish(lookup, profile)
    }

    pub fn account_status(&self) -> Result<(u64, bool), String> {
        let account = self.raixis_profile.lock().map_err(|_| "账号状态暂时无法确认")?;
        Ok((account.revision, account.profile.as_ref().is_some_and(|p| p.signed)))
    }

    pub fn check_account(&self, expected: u64) -> Result<(), String> {
        self.raixis_profile
            .lock()
            .map_err(|_| "账号状态暂时无法确认")?
            .check(expected)
    }

    fn try_reserve(&self, app: &AppHandle, account: Option<u64>) -> Result<bool, String> {
        // Check and reserve under the same short admission lock used by login/logout.
        let running = app.state::<crate::Running>();
        let guard = running.0.lock().map_err(|_| "任务状态异常")?;
        if guard.is_some() {
            return Ok(false);
        }
        if let Some(expected) = account {
            self.check_account(expected)?;
        }
        Ok(!self.busy.swap(true, Ordering::AcqRel))
    }

    /// Execute a desktop `task` request over the persistent WS session.
    pub fn run_task(&self, app: AppHandle, req: Value, account: Option<u64>) -> Result<Value, String> {
        if self.shutdown_flag.load(Ordering::Acquire) {
            return Err("本机桌面会话已关闭。".into());
        }
        if !self.try_reserve(&app, account)? {
            return Err("请先停止当前任务".into());
        }
        let (reply_tx, reply_rx) = mpsc::sync_channel(1);
        let sent = self.send_cmd(HostCmd::RunTask {
            app,
            req,
            reply: reply_tx,
        });
        if sent.is_err() {
            self.busy.store(false, Ordering::Release);
            return Err("本机桌面会话不可用，请重试。".into());
        }
        let outcome = reply_rx.recv().unwrap_or_else(|_| Err("本机桌面会话已中断。".into()));
        self.busy.store(false, Ordering::Release);
        outcome
    }

    /// Execute a desktop `live` voice call over the persistent WS session.
    pub fn run_live(&self, app: AppHandle, req: Value, account: Option<u64>) -> Result<Value, String> {
        if self.shutdown_flag.load(Ordering::Acquire) {
            return Err("本机桌面会话已关闭。".into());
        }
        let speech = match req.get("speech") {
            None | Some(Value::Null) => "raixis-live",
            Some(Value::String(s)) => s.as_str(),
            Some(_) => "",
        };
        validate_live_speech_mode(speech)?;
        if !self.try_reserve(&app, account)? {
            return Err("请先停止当前任务".into());
        }
        let (reply_tx, reply_rx) = mpsc::sync_channel(1);
        let sent = self.send_cmd(HostCmd::RunLive {
            app,
            req,
            reply: reply_tx,
        });
        if sent.is_err() {
            self.busy.store(false, Ordering::Release);
            return Err("本机桌面会话不可用，请重试。".into());
        }
        let outcome = reply_rx.recv().unwrap_or_else(|_| Err("本机桌面会话已中断。".into()));
        self.busy.store(false, Ordering::Release);
        outcome
    }

    /// Forward one raw 20 ms (960 B) PCM16LE mic frame straight to the WS audio lane.
    /// Returns `true` if `stream_id` is currently owned by `SessionHost`.
    pub fn push_live_pcm20ms(&self, stream_id: &str, pcm: &[u8]) -> bool {
        let bridge = self.live_audio.lock().ok().and_then(|g| g.clone());
        if let Some(b) = bridge
            && b.stream_id == stream_id
        {
            b.send_20ms(stream_id, pcm);
            return true;
        }
        false
    }

    /// Stop any active task or live call immediately (flushes WASAPI playback and
    /// enqueues high-priority `input.nack(escape)` / `live.stop`).
    pub fn stop_active(&self) {
        self.voice_player.flush();
        if let Ok(guard) = self.live_audio.lock()
            && let Some(b) = guard.as_ref()
        {
            b.active.store(false, Ordering::Release);
            b.sender.clear_pending_media();
        }
        let _ = self.send_cmd(HostCmd::Stop);
    }

    /// Mute or unmute the live microphone over the persistent WS control lane.
    pub fn set_live_audio(&self, stream_id: String, active: bool) -> Result<(), String> {
        if !active {
            self.voice_player.flush();
            if let Ok(guard) = self.live_audio.lock()
                && let Some(b) = guard.as_ref()
                && b.stream_id == stream_id
            {
                b.active.store(false, Ordering::Release);
                b.sender.clear_pending_media();
            }
        }
        self.send_cmd(HostCmd::LiveAudio { stream_id, active })
    }

    /// Submit a live text reply (e.g. option chip click) over the persistent WS control lane.
    pub fn send_live_text(&self, stream_id: String, text: String) -> Result<(), String> {
        self.send_cmd(HostCmd::LiveText { stream_id, text })
    }

    pub fn dismiss_ink(&self, latest: bool) {
        let _ = self.send_cmd(HostCmd::DismissInk { latest });
    }

    /// Submit a user confirmation decision from the island overlay over the WS control lane.
    pub fn reply_confirm(&self, confirm_id: String, approved: bool) -> Result<(), String> {
        self.send_cmd(HostCmd::ConfirmDecision { confirm_id, approved })
    }

    /// Submit a structured `ui.action` emitted from an island or pinned micro-surface.
    pub fn send_ui_action(&self, action: freefall_client_core::protocol::UiAction) -> Result<(), String> {
        self.send_cmd(HostCmd::UiAction { action })
    }

    /// Submit an `answer.insert` request from a KeyValue micro-surface row.
    pub fn send_answer_insert(&self, text: String) -> Result<(), String> {
        self.send_cmd(HostCmd::AnswerInsert { text })
    }

    /// Synchronize memory state (`memory.set`) with the resident Brain immediately.
    /// When memory is turned off or cleared, passes `text = ""` (and `clear = Some(true)`
    /// for explicit clear) to trigger cascade clearing of short-term history,
    /// `VoiceContext`, and the Skydive 4-table cold/hot store.
    pub fn sync_memory(&self, text: String, enabled: Option<bool>, clear: Option<bool>) {
        let _ = self.send_cmd(HostCmd::MemorySync { text, enabled, clear });
    }

    /// Close the active persistent WS session (e.g. after logout, API key update, or hotfix).
    pub fn disconnect(&self) {
        self.voice_player.flush();
        if let Ok(mut guard) = self.live_audio.lock() {
            *guard = None;
        }
        let _ = self.send_cmd(HostCmd::Disconnect);
    }

    /// Shut down the worker thread and native voice player cleanly on app exit.
    pub fn shutdown(&self) {
        self.shutdown_flag.store(true, Ordering::Release);
        self.stop_active();
        let _ = self.send_cmd(HostCmd::Shutdown);
        if let Ok(mut tx) = self.cmd_tx.lock() {
            *tx = None;
        }
        let finished = {
            let (lock, cv) = &*self.worker_done;
            let guard = lock.lock().unwrap_or_else(|e| e.into_inner());
            let (guard, _) = cv
                .wait_timeout_while(guard, SHUTDOWN_JOIN_TIMEOUT, |done| !*done)
                .unwrap_or_else(|e| e.into_inner());
            *guard
        };
        if finished
            && let Ok(mut w) = self.worker.lock()
            && let Some(handle) = w.take()
        {
            let _ = handle.join();
        }
        self.voice_player.shutdown();
    }

    fn send_cmd(&self, cmd: HostCmd) -> Result<(), String> {
        let guard = self.cmd_tx.lock().map_err(|_| "会话状态异常".to_string())?;
        guard
            .as_ref()
            .ok_or_else(|| "会话宿主已关闭".to_string())?
            .send(cmd)
            .map_err(|_| "会话宿主不可用".to_string())
    }
}

impl Drop for SessionHost {
    fn drop(&mut self) {
        self.shutdown();
    }
}

// ---------------------------------------------------------------------------
// Dedicated session worker thread
// ---------------------------------------------------------------------------

#[allow(clippy::too_many_arguments)]
fn run_session_worker(
    official: bool,
    overlay: NativeOverlayService,
    rx: mpsc::Receiver<HostCmd>,
    _busy: Arc<AtomicBool>,
    shutdown_flag: Arc<AtomicBool>,
    live_audio: Arc<Mutex<Option<Arc<LiveAudioBridge>>>>,
    voice_player: Arc<NativeVoicePlayer>,
    voice_enabled: Arc<AtomicBool>,
    raixis_profile: Arc<Mutex<AccountState>>,
) {
    let _com = freefall_windows::win::init().ok();

    let mut session: Option<PersistentSession> = None;

    loop {
        if shutdown_flag.load(Ordering::Acquire) {
            if let Ok(mut g) = live_audio.lock() {
                *g = None;
            }
            session.take();
            // SAFETY: worker thread owns `STARDIVE_DISPLAY` lifetime for embedded sessions.
            unsafe { std::env::remove_var("STARDIVE_DISPLAY") };
            break;
        }
        match rx.recv_timeout(Duration::from_millis(120)) {
            Ok(HostCmd::Shutdown) => {
                shutdown_flag.store(true, Ordering::Release);
                if let Ok(mut g) = live_audio.lock() {
                    *g = None;
                }
                session.take();
                // SAFETY: worker thread owns `STARDIVE_DISPLAY` lifetime for embedded sessions.
                unsafe { std::env::remove_var("STARDIVE_DISPLAY") };
                break;
            }
            Ok(HostCmd::Disconnect) => {
                if let Some(ref mut s) = session {
                    s.client.stop_capture();
                }
                overlay.clear();
                if let Ok(mut g) = live_audio.lock() {
                    *g = None;
                }
                session.take();
                unsafe { std::env::remove_var("STARDIVE_DISPLAY") };
            }
            Ok(HostCmd::DismissInk { latest }) => {
                if let Some(s) = &mut session {
                    let _ = if latest {
                        s.client.dismiss_latest()
                    } else {
                        s.client.dismiss_ink()
                    };
                }
            }
            Ok(HostCmd::Stop) => {
                if let Some(ref mut s) = session {
                    let _ = s.client.release_input();
                    s.client.stop_capture();
                    if s.client.send_user_stop().is_err() {
                        session = None;
                    }
                }
                overlay.clear();
            }
            Ok(HostCmd::MemorySync { text, enabled, clear }) => {
                if let Some(ref mut s) = session
                    && s.client.send_memory_set(&text, enabled, clear).is_err()
                {
                    session = None;
                }
            }
            Ok(HostCmd::UiAction { action }) => {
                if let Some(ref mut s) = session
                    && s.client.send_ui_action(&action).is_err()
                {
                    session = None;
                }
            }
            Ok(HostCmd::AnswerInsert { text }) => {
                if let Some(ref mut s) = session
                    && s.client.send_answer_insert(&text).is_err()
                {
                    session = None;
                }
            }
            Ok(HostCmd::LiveAudio { .. }) | Ok(HostCmd::LiveText { .. }) | Ok(HostCmd::ConfirmDecision { .. }) => {
                // Late control messages arriving after a run already exited are safely ignored.
            }
            Ok(HostCmd::RunTask { app, req, reply }) => {
                let started = SystemTime::now();
                let res = execute_task(
                    &mut session,
                    official,
                    &overlay,
                    &app,
                    &req,
                    &rx,
                    &shutdown_flag,
                    &voice_player,
                    &voice_enabled,
                    &raixis_profile,
                );
                if let Some(ref mut s) = session {
                    s.client.stop_capture();
                }
                overlay.clear();
                let (status_str, result_str) = match &res {
                    Ok(val) => (
                        if val["needs_input"] == true {
                            "needs_input"
                        } else {
                            "done"
                        },
                        val["text"].as_str().unwrap_or("").to_string(),
                    ),
                    Err(err) => (
                        if err.starts_with("已停止") || err.starts_with("已取消") || err.starts_with("已连续")
                        {
                            "stopped"
                        } else {
                            "error"
                        },
                        err.clone(),
                    ),
                };
                if let Ok(paths) = BrainRuntimePaths::discover_desktop() {
                    record_task_history(&paths.service_home, &req, status_str, &result_str, started);
                }
                let _ = app.emit_to("main", "memory-changed", ());
                let _ = reply.send(res);
                if shutdown_flag.load(Ordering::Acquire) {
                    session.take();
                    unsafe { std::env::remove_var("STARDIVE_DISPLAY") };
                    break;
                }
            }
            Ok(HostCmd::RunLive { app, req, reply }) => {
                let res = execute_live(
                    &mut session,
                    official,
                    &overlay,
                    &app,
                    &req,
                    &rx,
                    &shutdown_flag,
                    &live_audio,
                    &voice_player,
                    &voice_enabled,
                    &raixis_profile,
                );
                if let Some(ref mut s) = session {
                    s.client.stop_capture();
                }
                overlay.clear();
                if let Ok(mut g) = live_audio.lock() {
                    *g = None;
                }
                app.state::<NativeAudioService>().stop(None);
                voice_player.flush();
                let _ = app.emit_to("main", "memory-changed", ());
                let _ = reply.send(res);
                if shutdown_flag.load(Ordering::Acquire) {
                    session.take();
                    unsafe { std::env::remove_var("STARDIVE_DISPLAY") };
                    break;
                }
            }
            Err(mpsc::RecvTimeoutError::Timeout) => {
                // Idle keepalive: drain pings or detect disconnected resident Brain cleanly.
                if session.as_mut().is_some_and(|s| {
                    s.sender.is_closed() || s.sender.fatal_error().is_some() || s.client.pump(Duration::ZERO).is_err()
                }) {
                    session = None;
                }
            }
            Err(mpsc::RecvTimeoutError::Disconnected) => {
                session.take();
                unsafe { std::env::remove_var("STARDIVE_DISPLAY") };
                break;
            }
        }
    }
}

struct ResolvedService {
    provider: String,
    spec: String,
    base_url: Option<String>,
    keys: BTreeMap<String, String>,
}

struct ResolvedScope {
    private: Option<(TargetBinding, String)>,
    description: String,
    scope_tag: String,
}

#[allow(clippy::too_many_arguments)]
fn ensure_connected_session<'a>(
    slot: &'a mut Option<PersistentSession>,
    official: bool,
    overlay: &NativeOverlayService,
    app: &AppHandle,
    req: &Value,
    service: &ResolvedService,
    shutdown_flag: &AtomicBool,
    voice_player: &Arc<NativeVoicePlayer>,
    voice_enabled: &Arc<AtomicBool>,
) -> Result<(&'a mut PersistentSession, ResolvedScope), String> {
    if shutdown_flag.load(Ordering::Acquire) {
        return Err("已停止。".into());
    }
    let mode_str = req["mode"].as_str().unwrap_or("drive");
    let mode = Mode::parse(mode_str).ok_or_else(|| "请检查操作模式。".to_string())?;
    let confirm_risky = req["confirmRisky"].as_bool().unwrap_or(true);
    let tolerance_str = req["tolerance"].as_str().unwrap_or("standard").to_string();
    let pointer_visual = req["pointer"].as_bool().unwrap_or(true);

    let scope = resolve_scope(req, mode)?;
    if mode == Mode::Drive {
        // Dispatch window style update onto the UI thread instead of calling
        // synchronous cross-thread `SetWindowPos` from the worker thread (avoids AB-BA deadlock).
        let app_ui = app.clone();
        let _ = app.run_on_main_thread(move || {
            if let Some(island_win) = app_ui.get_webview_window("island") {
                island::set_no_activate(&island_win, true);
            }
        });
        if let Some(required_pid) = island::restore_target_pid(req) {
            app.state::<island::FocusTracker>().restore_external_focus(required_pid);
        }
    }

    let mut fp = BrainFingerprint::new(service.spec.clone(), official);
    fp.base_url = service.base_url.clone();
    fp.extra_args = vec!["--stt".into(), "off".into()];
    if let Some(lang) = req["speechLanguage"].as_str().map(str::trim).filter(|s| !s.is_empty()) {
        fp.extra_env.insert("STARDIVE_SPEECH_LANGUAGE".into(), lang.to_string());
    }
    if let Some(pace) = req["pace"].as_u64() {
        let clamped = pace.min(2);
        fp.extra_env.insert("STARDIVE_PACE".into(), clamped.to_string());
    }
    if req["op"].as_str() == Some("live") && req["speech"].as_str().map(str::trim) == Some("local-live") {
        let asr_spec = resolve_windows_asr_model(req)?;
        fp.extra_env.insert("STARDIVE_LIVE".into(), "1".into());
        fp.extra_env.insert("STARDIVE_WINDOWS_ASR".into(), asr_spec);
        if let Some(profile) = std::env::var_os("USERPROFILE") {
            let blurt = std::path::PathBuf::from(profile).join(".blurt/models/qwen3-asr-0.6b-int8");
            fp.extra_env
                .insert("STARDIVE_BLURT_ASR".into(), blurt.to_string_lossy().into_owned());
        }
    }

    let _ = app.emit("progress", json!({"event": "status", "text": "正在连接本机服务"}));
    let endpoint = app
        .state::<BrainManager>()
        .ensure_running_with_keys(fp, &service.keys)?;
    crate::log_bridge_note(
        "INFO",
        "session_brain_ready",
        None,
        None,
        Some(i64::from(endpoint.port)),
    );

    if shutdown_flag.load(Ordering::Acquire) {
        return Err("已停止。".into());
    }

    let desired_key = SessionKey {
        brain_pid: endpoint.pid,
        ws_url: endpoint.ws_url.clone(),
        mode,
        scope_tag: scope.scope_tag.clone(),
        confirm_risky,
        pointer_tolerance: tolerance_str.clone(),
        pointer_visual,
    };

    let reusable = slot
        .as_ref()
        .is_some_and(|s| s.key == desired_key && !s.sender.is_closed() && s.sender.fatal_error().is_none());

    // Keep the input guard on the same monitor as capture for the entire session.
    let display_key = scope.scope_tag.strip_prefix("screen:");
    if let Some(disp_key) = display_key {
        // SAFETY: only the single session-host worker mutates `STARDIVE_DISPLAY`.
        unsafe { std::env::set_var("STARDIVE_DISPLAY", disp_key) };
    } else {
        unsafe { std::env::remove_var("STARDIVE_DISPLAY") };
    }

    if !reusable {
        *slot = None;

        let mut backends = freefall_windows::win::backends_with_overlay(
            scope.private.as_ref().map(|(binding, _)| *binding),
            mode == Mode::Background,
            Some(overlay.clone()),
            display_key,
        )?;

        if mode == Mode::Drive && scope.private.is_none() {
            backends.input = Box::new(freefall_windows::win::input::WinInput::desktop());
            freefall_windows::win::catalog::prewarm_async();
        }

        let monitor = freefall_windows::win::monitor::Monitor::start()?;
        let transport =
            PrioritizedWsTransport::connect(&endpoint.ws_url, CONNECT_TIMEOUT, BackpressureConfig::default())?;
        let sender = transport.sender();

        let mut cfg = ClientConfig::new(freefall_windows::CLIENT_NAME);
        cfg.mode = mode;
        cfg.scope = scope.capture_scope(backends.capture.selected_display())?;
        cfg.confirm = ConfirmPolicy::Defer;
        cfg.confirm_risky = confirm_risky;
        cfg.confirmations = Some(confirm_risky);
        cfg.advertise_live = true;
        cfg.advertise_ui_surface = true;
        cfg.advertise_ui_pinned = true;
        cfg.pointer_visual = pointer_visual;
        cfg.owner_token = Some(endpoint.owner_token.clone());

        let mut client = Client::new(cfg, transport, backends);
        client.set_voice_output(Box::new(SharedVoiceOutput::new(
            Arc::clone(voice_player),
            Arc::clone(voice_enabled),
        )));
        if mode == Mode::Drive {
            client.set_pointer_tolerance(match tolerance_str.as_str() {
                "sensitive" => PointerTolerance::Sensitive,
                "assistive" => PointerTolerance::Assistive,
                _ => PointerTolerance::Standard,
            });
        }
        client.set_user_monitor(Box::new(move || monitor.drain_with_status().0));

        // Bidirectional owner_nonce / owner_proof HMAC-SHA256 handshake (cancels probe EXE).
        crate::log_bridge_note("INFO", "session_ws_connected", None, None, None);
        let created = client.start(CONNECT_TIMEOUT)?;
        crate::log_bridge_note("INFO", "session_created", None, None, None);
        verify_disclosure(&created, service)?;

        // Sync initial local DPAPI memory via `memory.set` (replaces STARDIVE_CONTEXT_PIPE).
        if let Ok(paths) = BrainRuntimePaths::discover_desktop()
            && matches!(service.provider.as_str(), "raixis" | "ark")
            && let Ok(mem) = load_dpapi_memory(&paths.service_home, &service.provider)
        {
            if mem.enabled {
                let _ = client.send_memory_set(&mem.format_context(), Some(true), None);
            } else {
                let _ = client.send_memory_set("", Some(false), None);
            }
        }

        *slot = Some(PersistentSession {
            key: desired_key,
            client,
            sender,
            provider: service.provider.clone(),
            provider_spec: service.spec.clone(),
            created,
        });
    }

    Ok((slot.as_mut().expect("session just initialized"), scope))
}

#[allow(clippy::too_many_arguments)]
fn execute_task(
    slot: &mut Option<PersistentSession>,
    official: bool,
    overlay: &NativeOverlayService,
    app: &AppHandle,
    req: &Value,
    rx: &mpsc::Receiver<HostCmd>,
    shutdown_flag: &AtomicBool,
    voice_player: &Arc<NativeVoicePlayer>,
    voice_enabled: &Arc<AtomicBool>,
    raixis_profile: &Arc<Mutex<AccountState>>,
) -> Result<Value, String> {
    let text = req["text"]
        .as_str()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .ok_or_else(|| "请输入指令。".to_string())?
        .to_string();
    let journal_id = req["journalId"].as_str().unwrap_or("").to_string();
    journal::append(&journal_id, json!({"event": "embedded_task_start"}));

    let service = resolve_service(req, official)?;
    let profile = if service.provider == "raixis" {
        let prof = raixis_profile.lock().ok().and_then(|g| g.profile.clone());
        if let Some(ref p) = prof {
            p.validate_for_run()?;
        }
        prof
    } else {
        None
    };

    let (session, scope) = ensure_connected_session(
        slot,
        official,
        overlay,
        app,
        req,
        &service,
        shutdown_flag,
        voice_player,
        voice_enabled,
    )?;
    session.client.reset_stopped_for_new_run();

    let _ = app.emit(
        "progress",
        json!({"event": "status", "text": format!("正在处理 · {}", scope.description)}),
    );

    if let Err(err) = session.client.capture_once() {
        *slot = None;
        return Err(format!("无法继续捕获所选范围：{err}"));
    }
    if session.client.stopped() {
        return Err("已连续按两次 Esc 停止。".into());
    }

    let live_provider = if service.provider == "raixis" && profile.as_ref().is_some_and(|p| p.qwen_realtime) {
        Some(RAIXIS_QWEN_LIVE)
    } else {
        None
    };
    let live_text = live_provider.is_some();

    if let Err(err) = session.client.send_text_with_live_provider(&text, live_provider) {
        *slot = None;
        return Err(format!("本机执行连接中断：{err}"));
    }

    let started = Instant::now();
    let mut pacer = FramePacer::default();
    pacer.note_sent(started, session.client.last_frame_captured_at());
    let mut last_sample = started;
    let mut action_armed_at: Option<Instant> = None;

    let mut answers: Vec<String> = Vec::new();
    let mut needs_input = false;
    let mut question_options: Vec<String> = Vec::new();
    let mut our_task_id: Option<Value> = None;
    let mut task_state: Option<String> = None;
    let mut busy_seen = false;
    let mut last_error: Option<String> = None;
    let mut drop_session = false;
    let mut pending_confirm: Option<(String, Instant)> = None;

    let outcome: Result<(), String> = loop {
        if shutdown_flag.load(Ordering::Acquire) {
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm);
            let _ = session.client.send_user_stop();
            drop_session = true;
            break Err("已停止。".into());
        }
        if started.elapsed() >= TASK_TIMEOUT {
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm);
            let _ = session.client.send_user_stop();
            break Err("任务超时，操作结果待核对。".into());
        }

        // Enforce strict Rust-side fail-closed confirmation timeout.
        if let Some((ref cid, deadline)) = pending_confirm
            && (Instant::now() >= deadline || (cid.starts_with("local-") && !session.client.review_active(cid)))
        {
            let expired_id = cid.clone();
            pending_confirm = None;
            freefall_windows::win::monitor::set_confirm_window(0);
            let _ = app.emit_to("island", "confirm_dismiss", json!({"confirmId": expired_id}));
            if let Err(err) = session.client.send_confirm_reply(&expired_id, false) {
                drop_session = true;
                break Err(format!("确认超时回传失败：{err}"));
            }
        }

        // Drain urgent host commands without blocking.
        let mut stop_err: Option<String> = None;
        loop {
            match rx.try_recv() {
                Ok(HostCmd::Stop) => {
                    fail_closed_confirm(app, &mut session.client, &mut pending_confirm);
                    let _ = session.client.send_user_stop();
                    stop_err = Some("已停止。".into());
                    break;
                }
                Ok(HostCmd::DismissInk { latest }) => {
                    let _ = if latest {
                        session.client.dismiss_latest()
                    } else {
                        session.client.dismiss_ink()
                    };
                }
                Ok(HostCmd::ConfirmDecision { confirm_id, approved }) => {
                    let valid = pending_confirm
                        .as_ref()
                        .is_some_and(|(cid, dl)| cid == &confirm_id && Instant::now() < *dl);
                    if valid {
                        pending_confirm = None;
                        freefall_windows::win::monitor::set_confirm_window(0);
                        let _ = app.emit_to("island", "confirm_dismiss", json!({"confirmId": confirm_id}));
                        if let Err(err) = session.client.send_confirm_reply(&confirm_id, approved) {
                            drop_session = true;
                            stop_err = Some(format!("确认回传失败：{err}"));
                            break;
                        }
                    }
                }
                Ok(HostCmd::MemorySync {
                    text: m,
                    enabled,
                    clear,
                }) => {
                    let _ = session.client.send_memory_set(&m, enabled, clear);
                }
                Ok(HostCmd::UiAction { action }) => {
                    let _ = session.client.send_ui_action(&action);
                }
                Ok(HostCmd::AnswerInsert { text: insert_text }) => {
                    let _ = session.client.send_answer_insert(&insert_text);
                }
                Ok(HostCmd::Disconnect) => {
                    fail_closed_confirm(app, &mut session.client, &mut pending_confirm);
                    let _ = session.client.send_user_stop();
                    drop_session = true;
                    stop_err = Some("已停止。".into());
                    break;
                }
                Ok(HostCmd::Shutdown) | Err(mpsc::TryRecvError::Disconnected) => {
                    // Propagate shutdown via `shutdown_flag` so outer `run_session_worker` exits immediately.
                    shutdown_flag.store(true, Ordering::Release);
                    fail_closed_confirm(app, &mut session.client, &mut pending_confirm);
                    let _ = session.client.send_user_stop();
                    drop_session = true;
                    stop_err = Some("已停止。".into());
                    break;
                }
                Err(mpsc::TryRecvError::Empty) => break,
                Ok(_) => {}
            }
        }
        if let Some(err) = stop_err {
            break Err(err);
        }

        if let Err(err) = session.client.poll_user() {
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm);
            drop_session = true;
            break Err(format!("键鼠安全监控异常：{err}"));
        }
        if session.client.stopped() {
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm);
            let _ = app.emit_to("island", "ui_surface_escape", json!({}));
            let _ = app.emit_to("pinned", "ui_surface_escape", json!({}));
            break Err("已连续按两次 Esc 停止。".into());
        }

        let now = Instant::now();
        let mut wait = LOCAL_SAMPLE_INTERVAL
            .saturating_sub(now.saturating_duration_since(last_sample))
            .min(Duration::from_millis(25));
        if let Some(due) = pacer.next_due_in(now) {
            wait = wait.min(due);
        }

        let prev_results = session.client.results.len();
        let ev = match session.client.pump(wait) {
            Ok(ev) => ev,
            Err(err) => {
                drop_session = true;
                break Err(format!("本机执行连接中断：{err}"));
            }
        };
        if session.client.stopped() {
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm);
            let _ = app.emit_to("island", "ui_surface_escape", json!({}));
            let _ = app.emit_to("pinned", "ui_surface_escape", json!({}));
            break Err("已连续按两次 Esc 停止。".into());
        }

        if let Some(ref event) = ev {
            match event {
                BrainEvent::UiSurface(surface) => {
                    let target = if surface.lifecycle == "pinned" || surface.placement == "corner_pill" {
                        "pinned"
                    } else {
                        "island"
                    };
                    let _ = app.emit_to(target, "ui_surface", surface);
                }
                BrainEvent::UiSurfaceClose(close) => {
                    let _ = app.emit_to("island", "ui_surface_close", close);
                    let _ = app.emit_to("pinned", "ui_surface_close", close);
                }
                BrainEvent::Say(s) => {
                    let is_q = s.kind.as_deref() == Some("question");
                    if is_q {
                        needs_input = true;
                        question_options = clean_options(s.options.as_deref());
                    } else {
                        question_options.clear();
                    }
                    answers.push(s.text.clone());
                    let _ = app.emit(
                        "progress",
                        json!({"event": "answer", "text": s.text, "question": is_q, "options": question_options}),
                    );
                }
                BrainEvent::LiveTranscript(tr) if tr.role == Speaker::Agent && tr.is_final == Some(true) => {
                    let is_q = tr.kind.as_deref() == Some("question");
                    if is_q {
                        needs_input = true;
                        question_options = clean_options(tr.options.as_deref());
                    }
                    if !tr.text.trim().is_empty() {
                        answers.push(tr.text.clone());
                        let _ = app.emit("progress", json!({"event": "answer", "text": tr.text}));
                    }
                }
                BrainEvent::ConfirmRequest(r) => {
                    begin_island_confirm(
                        app,
                        &mut session.client,
                        &mut pending_confirm,
                        &scope.description,
                        &r.confirm_id,
                        &r.summary,
                        r.countdown_s,
                    );
                }
                BrainEvent::Error(e) => {
                    last_error = Some(friendly_problem(&e.message, &service.provider));
                    if task_state.is_none() && (e.code == "missing_key" || (live_text && e.code == "task")) {
                        break Err(last_error.clone().unwrap());
                    }
                }
                BrainEvent::Label(l) => {
                    let _ = app.emit("progress", json!({"event": "status", "text": label_cn(&l.label)}));
                    if l.label == "Paused" {
                        let was_busy = std::mem::take(&mut busy_seen);
                        if live_text && task_state.is_none() {
                            break Err(last_error.clone().unwrap_or_else(|| "任务已停止。".into()));
                        }
                        if was_busy {
                            match task_state.as_deref() {
                                Some("done") => break Ok(()),
                                Some("stopped") => {
                                    break Err(last_error.clone().unwrap_or_else(|| "任务已停止。".into()));
                                }
                                _ => {}
                            }
                        }
                    } else if l.label == "Listening" {
                        if std::mem::take(&mut busy_seen) {
                            if live_text && task_state.is_none() {
                                break Ok(());
                            }
                            match task_state.as_deref() {
                                Some("done") => break Ok(()),
                                Some("stopped") => {
                                    break Err(last_error.clone().unwrap_or_else(|| "任务已停止。".into()));
                                }
                                _ => {}
                            }
                        }
                    } else {
                        busy_seen = true;
                    }
                }
                BrainEvent::TaskUpdated(t) => {
                    if our_task_id.is_none() && t.origin.as_deref() == Some("model") {
                        // Ignore unrelated model tasks.
                    } else {
                        if our_task_id.is_none() && t.state == "active" && t.title == text {
                            our_task_id = Some(t.task_id.clone());
                        }
                        let mine = match &our_task_id {
                            Some(id) => *id == t.task_id,
                            None => t.title == text,
                        };
                        if mine && (our_task_id.is_some() || matches!(t.state.as_str(), "done" | "stopped")) {
                            task_state = Some(t.state.clone());
                        }
                        if mine && !busy_seen {
                            match task_state.as_deref() {
                                Some("done") => break Ok(()),
                                Some("stopped") => {
                                    break Err(last_error.clone().unwrap_or_else(|| "任务已停止。".into()));
                                }
                                _ => {}
                            }
                        }
                    }
                }
                _ => {}
            }
        }

        // Frame pacing refresh while task executes.
        if let Err(err) = step_frame_pacer(
            &mut session.client,
            &mut pacer,
            &mut last_sample,
            &mut action_armed_at,
            prev_results,
            ev.as_ref(),
        ) {
            drop_session = true;
            break Err(format!("画面捕获中断：{err}"));
        }
    };

    if let Some(ref mut s) = *slot {
        fail_closed_confirm(app, &mut s.client, &mut pending_confirm);
        let _ = s.client.release_input();
    } else if let Some((cid, _)) = pending_confirm.take() {
        freefall_windows::win::monitor::set_confirm_window(0);
        let _ = app.emit_to("island", "confirm_dismiss", json!({"confirmId": cid}));
    }
    if drop_session {
        *slot = None;
    }
    journal::append(
        &journal_id,
        json!({"event": "embedded_task_exit", "ok": outcome.is_ok()}),
    );

    outcome?;

    // Record completed user task into local DPAPI memory so Settings UI stays in sync.
    if let Ok(paths) = BrainRuntimePaths::discover_desktop()
        && matches!(service.provider.as_str(), "raixis" | "ark")
        && let Ok(mut mem) = load_dpapi_memory(&paths.service_home, &service.provider)
        && mem.record_task(&text)
    {
        let _ = save_dpapi_memory(&paths.service_home, &service.provider, &mem);
        if let Some(ref mut s) = *slot {
            let _ = s.client.send_memory_set(&mem.format_context(), Some(mem.enabled), None);
        }
    }

    let mut out = json!({
        "text": if answers.is_empty() {
            "任务已结束，请核对结果。".to_string()
        } else {
            answers.join("\n")
        },
        "needs_input": needs_input,
    });
    if !question_options.is_empty() {
        out["options"] = json!(question_options);
    }
    Ok(out)
}

#[allow(clippy::too_many_arguments)]
fn execute_live(
    slot: &mut Option<PersistentSession>,
    official: bool,
    overlay: &NativeOverlayService,
    app: &AppHandle,
    req: &Value,
    rx: &mpsc::Receiver<HostCmd>,
    shutdown_flag: &AtomicBool,
    live_audio: &Arc<Mutex<Option<Arc<LiveAudioBridge>>>>,
    voice_player: &Arc<NativeVoicePlayer>,
    voice_enabled: &Arc<AtomicBool>,
    raixis_profile: &Arc<Mutex<AccountState>>,
) -> Result<Value, String> {
    let stream_id = req["stream"]
        .as_str()
        .filter(|s| s.len() == 36)
        .ok_or_else(|| "实时语音会话标识无效。".to_string())?
        .to_string();
    let provider_name = req["provider"].as_str().unwrap_or("raixis");
    if provider_name != "raixis" {
        return Err("StarDive 仅支持通过锐识网关使用连续语音，请从小岛使用前台或后台模式。".into());
    }
    let speech = match req.get("speech") {
        None | Some(Value::Null) => "raixis-live",
        Some(Value::String(s)) => s.as_str(),
        Some(_) => "",
    };
    // Second hard defense (fail-closed): never allow `local-live` on the raw-audio WS host.
    validate_live_speech_mode(speech)?;

    let paths = BrainRuntimePaths::discover_desktop()?;
    let _speaker = validate_speaker_mode(req, &paths.service_home)?;

    let profile = raixis_profile.lock().ok().and_then(|g| g.profile.clone());
    if let Some(ref p) = profile {
        p.validate_for_run()?;
    }

    let (live_provider, speak_voice, hosted) =
        if speech == "raixis-live" && profile.as_ref().is_some_and(|p| p.signed && p.realtime) {
            if profile.as_ref().is_some_and(|p| p.qwen_realtime) {
                // Fast-brain (ADR 0002): Audio In Only (`speak: false`).
                (RAIXIS_QWEN_LIVE, false, true)
            } else {
                // Seed-Realtime: native WASAPI streaming downlink voice (`speak: true`).
                (RAIXIS_REALTIME_LIVE, true, true)
            }
        } else {
            (RAIXIS_SEED, false, false)
        };

    voice_enabled.store(speak_voice, Ordering::Release);
    let _ = app.emit_to(
        "island",
        "live",
        json!({"stream": stream_id, "kind": "route", "hosted": hosted}),
    );

    let service = resolve_service(req, official)?;
    let (session, scope) = ensure_connected_session(
        slot,
        official,
        overlay,
        app,
        req,
        &service,
        shutdown_flag,
        voice_player,
        voice_enabled,
    )?;
    session.client.reset_stopped_for_new_run();

    if let Err(err) = session.client.capture_once() {
        *slot = None;
        return Err(format!("无法继续捕获所选范围：{err}"));
    }
    crate::log_bridge_note("INFO", "live_capture_ok", Some("live"), None, None);
    if session.client.stopped() {
        return Err("已连续按两次 Esc 停止。".into());
    }

    // Bind 20 ms raw WASAPI capture directly to `PrioritizedSender` (kind 2 binary frames)
    // with a dedicated per-run error channel decoupled from `HostCmd`.
    let (audio_err_tx, audio_err_rx) = mpsc::sync_channel::<String>(1);
    let bridge = Arc::new(LiveAudioBridge {
        stream_id: stream_id.clone(),
        sender: session.sender.clone(),
        started: session.client.started_at(),
        seq: AtomicU32::new(0),
        active: AtomicBool::new(false),
        error_tx: audio_err_tx,
    });
    if let Ok(mut g) = live_audio.lock() {
        *g = Some(Arc::clone(&bridge));
    }

    let _ = app.emit("progress", json!({"event": "status", "text": "正在启动语音"}));
    // Drain any stray idle events before starting a new live turn.
    while let Ok(Some(_)) = session.client.pump(Duration::ZERO) {}
    if let Err(err) = session.client.start_live(Some(live_provider), speak_voice) {
        *slot = None;
        return Err(format!("实时语音启动失败：{err}"));
    }
    crate::log_bridge_note("INFO", "live_start_sent", Some("live"), None, None);

    let started = Instant::now();
    let mut saw_live_state = false;
    let mut resuming_audio = false;
    let mut need_stop_drain = false;
    let mut pacer = FramePacer::default();
    pacer.note_sent(started, session.client.last_frame_captured_at());
    let mut last_sample = started;
    let mut action_armed_at: Option<Instant> = None;
    let mut task_active = false;
    let mut muted = false;
    let mut last_answers: Vec<String> = Vec::new();
    let mut end_error: Option<String> = None;
    let mut ended_muted = false;
    let live_max = freefall_client_core::runner::live_max_duration();
    let mut hit_limit = false;
    let mut pending_confirm: Option<(String, Instant)> = None;
    let mut card_audio_floor = u32::MAX;

    loop {
        if shutdown_flag.load(Ordering::Acquire) {
            bridge.active.store(false, Ordering::Release);
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm);
            let _ = session.client.stop_live(false);
            let _ = session.client.release_input();
            *slot = None;
            return Err("已停止。".into());
        }
        if let Ok(error) = audio_err_rx.try_recv() {
            bridge.active.store(false, Ordering::Release);
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm);
            let _ = session.client.release_input();
            *slot = None;
            return Err(format!("实时音频通道已断开：{error}"));
        }
        if !saw_live_state && started.elapsed() >= LIVE_START_TIMEOUT {
            crate::log_bridge_note("WARNING", "live_start_timeout", Some("live"), None, None);
            bridge.active.store(false, Ordering::Release);
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm);
            let _ = session.client.stop_live(false);
            let _ = session.client.release_input();
            *slot = None;
            return Err("实时语音启动超时，请重试。".into());
        }
        if live_max.is_some_and(|limit| started.elapsed() >= limit) {
            hit_limit = true;
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm);
            let _ = session.client.stop_live(false);
            need_stop_drain = true;
            break;
        }

        // Enforce strict Rust-side fail-closed confirmation timeout.
        if let Some((ref cid, deadline)) = pending_confirm
            && (Instant::now() >= deadline || (cid.starts_with("local-") && !session.client.review_active(cid)))
        {
            let expired_id = cid.clone();
            pending_confirm = None;
            freefall_windows::win::monitor::set_confirm_window(0);
            let _ = app.emit_to("island", "confirm_dismiss", json!({"confirmId": expired_id}));
            if let Err(err) = session.client.send_confirm_reply(&expired_id, false) {
                let _ = session.client.release_input();
                *slot = None;
                return Err(format!("确认超时回传失败：{err}"));
            }
        }

        // Process urgent host commands (`Stop`, `LiveAudio`, `LiveText`, `ConfirmDecision`, `MemorySync`).
        let mut stop_now = false;
        loop {
            match rx.try_recv() {
                Ok(HostCmd::Stop) => {
                    bridge.active.store(false, Ordering::Release);
                    fail_closed_confirm(app, &mut session.client, &mut pending_confirm);
                    let _ = session.client.stop_live(false);
                    let _ = session.client.send_user_stop();
                    need_stop_drain = true;
                    stop_now = true;
                    break;
                }
                Ok(HostCmd::LiveAudio { stream_id: sid, active }) if sid == stream_id => {
                    if !active {
                        muted = true;
                        resuming_audio = false;
                        bridge.active.store(false, Ordering::Release);
                        bridge.sender.clear_pending_media();
                        voice_player.flush();
                        let keep = task_active;
                        if let Err(err) = session.client.stop_live(keep) {
                            fail_closed_confirm(app, &mut session.client, &mut pending_confirm);
                            let _ = session.client.release_input();
                            *slot = None;
                            return Err(format!("实时语音控制失败：{err}"));
                        }
                        if keep {
                            let _ = app.emit_to(
                                "island",
                                "live",
                                json!({"stream": stream_id, "kind": "audio_paused", "paused": true}),
                            );
                        } else {
                            ended_muted = true;
                            let _ = app.emit_to(
                                "island",
                                "live",
                                json!({"stream": stream_id, "kind": "state", "on": false}),
                            );
                            need_stop_drain = true;
                            stop_now = true;
                            break;
                        }
                    } else if let Err(err) = session.client.start_live(Some(live_provider), speak_voice) {
                        // Roll back muted state when resuming audio fails so UI and host stay in sync.
                        muted = true;
                        resuming_audio = false;
                        bridge.active.store(false, Ordering::Release);
                        let _ = app.emit_to(
                            "island",
                            "live",
                            json!({
                                "stream": stream_id,
                                "kind": "audio_paused",
                                "paused": true,
                                "error": format!("恢复收音失败：{err}")
                            }),
                        );
                    } else {
                        // Wait for Brain `live.state(on=True)` before enabling uplink PCM frames.
                        muted = false;
                        resuming_audio = true;
                    }
                }
                Ok(HostCmd::LiveText { stream_id: sid, text }) if sid == stream_id => {
                    if let Err(err) = session.client.send_text(&text) {
                        fail_closed_confirm(app, &mut session.client, &mut pending_confirm);
                        let _ = session.client.release_input();
                        *slot = None;
                        return Err(format!("实时文本发送失败：{err}"));
                    }
                }
                Ok(HostCmd::DismissInk { latest }) => {
                    let _ = if latest {
                        session.client.dismiss_latest()
                    } else {
                        session.client.dismiss_ink()
                    };
                }
                Ok(HostCmd::ConfirmDecision { confirm_id, approved }) => {
                    let valid = pending_confirm
                        .as_ref()
                        .is_some_and(|(cid, dl)| cid == &confirm_id && Instant::now() < *dl);
                    if valid {
                        pending_confirm = None;
                        freefall_windows::win::monitor::set_confirm_window(0);
                        let _ = app.emit_to("island", "confirm_dismiss", json!({"confirmId": confirm_id}));
                        if let Err(err) = session.client.send_confirm_reply(&confirm_id, approved) {
                            let _ = session.client.release_input();
                            *slot = None;
                            return Err(format!("确认回传失败：{err}"));
                        }
                    }
                }
                Ok(HostCmd::MemorySync {
                    text: m,
                    enabled,
                    clear,
                }) => {
                    let _ = session.client.send_memory_set(&m, enabled, clear);
                }
                Ok(HostCmd::UiAction { action }) => {
                    let _ = session.client.send_ui_action(&action);
                }
                Ok(HostCmd::AnswerInsert { text: insert_text }) => {
                    let _ = session.client.send_answer_insert(&insert_text);
                }
                Ok(HostCmd::Disconnect) => {
                    bridge.active.store(false, Ordering::Release);
                    fail_closed_confirm(app, &mut session.client, &mut pending_confirm);
                    let _ = session.client.stop_live(false);
                    let _ = session.client.release_input();
                    *slot = None;
                    return Err("已停止。".into());
                }
                Ok(HostCmd::Shutdown) | Err(mpsc::TryRecvError::Disconnected) => {
                    // Propagate shutdown via `shutdown_flag` so outer `run_session_worker` exits immediately.
                    shutdown_flag.store(true, Ordering::Release);
                    bridge.active.store(false, Ordering::Release);
                    fail_closed_confirm(app, &mut session.client, &mut pending_confirm);
                    let _ = session.client.stop_live(false);
                    let _ = session.client.release_input();
                    *slot = None;
                    return Err("已停止。".into());
                }
                Err(mpsc::TryRecvError::Empty) => break,
                Ok(_) => {}
            }
        }
        if stop_now {
            break;
        }

        if let Err(err) = session.client.poll_user() {
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm);
            let _ = session.client.release_input();
            *slot = None;
            return Err(format!("键鼠安全监控异常：{err}"));
        }
        if session.client.stopped() {
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm);
            let _ = app.emit_to("island", "ui_surface_escape", json!({}));
            let _ = app.emit_to("pinned", "ui_surface_escape", json!({}));
            let _ = session.client.stop_live(false);
            let _ = session.client.release_input();
            if !drain_live_stop_ack(&mut session.client, LIVE_STOP_DRAIN_TIMEOUT) {
                *slot = None;
            }
            return Err("已连续按两次 Esc 停止。".into());
        }

        let now = Instant::now();
        let mut wait = LOCAL_SAMPLE_INTERVAL
            .saturating_sub(now.saturating_duration_since(last_sample))
            .min(Duration::from_millis(20));
        if let Some(due) = pacer.next_due_in(now) {
            wait = wait.min(due);
        }

        let prev_results = session.client.results.len();
        let ev = match session.client.pump(wait) {
            Ok(ev) => ev,
            Err(err) => {
                if let Some((cid, _)) = pending_confirm.take() {
                    freefall_windows::win::monitor::set_confirm_window(0);
                    let _ = app.emit_to("island", "confirm_dismiss", json!({"confirmId": cid}));
                }
                let _ = session.client.release_input();
                *slot = None;
                return Err(format!("实时连接已断开：{err}"));
            }
        };
        if session.client.stopped() {
            fail_closed_confirm(app, &mut session.client, &mut pending_confirm);
            let _ = app.emit_to("island", "ui_surface_escape", json!({}));
            let _ = app.emit_to("pinned", "ui_surface_escape", json!({}));
            let _ = session.client.stop_live(false);
            let _ = session.client.release_input();
            if !drain_live_stop_ack(&mut session.client, LIVE_STOP_DRAIN_TIMEOUT) {
                *slot = None;
            }
            return Err("已连续按两次 Esc 停止。".into());
        }

        if let Some(ref event) = ev {
            match event {
                BrainEvent::UiSurface(surface) => {
                    let target = if surface.lifecycle == "pinned" || surface.placement == "corner_pill" {
                        "pinned"
                    } else {
                        "island"
                    };
                    let _ = app.emit_to(target, "ui_surface", surface);
                }
                BrainEvent::UiSurfaceClose(close) => {
                    let _ = app.emit_to("island", "ui_surface_close", close);
                    let _ = app.emit_to("pinned", "ui_surface_close", close);
                }
                BrainEvent::LiveState(st) => {
                    saw_live_state = true;
                    crate::log_bridge_note(
                        "INFO",
                        if st.on { "live_state_on" } else { "live_state_off" },
                        Some("live"),
                        None,
                        None,
                    );
                    if !st.on && st.task_active == Some(true) {
                        muted = true;
                        resuming_audio = false;
                        bridge.active.store(false, Ordering::Release);
                        let _ = app.emit_to(
                            "island",
                            "live",
                            json!({"stream": stream_id, "kind": "audio_paused", "paused": true}),
                        );
                    } else {
                        let live_on = st.on;
                        if let Some(active) = st.task_active {
                            task_active = active;
                        }
                        bridge.active.store(live_on && !muted, Ordering::Release);
                        if live_on && !muted && resuming_audio {
                            resuming_audio = false;
                            let _ = app.emit_to(
                                "island",
                                "live",
                                json!({"stream": stream_id, "kind": "audio_paused", "paused": false}),
                            );
                        }
                        let _ = app.emit_to(
                            "island",
                            "live",
                            json!({"stream": stream_id, "kind": "state", "on": live_on}),
                        );
                        if !live_on {
                            if let Some(err) = st.error.as_deref().filter(|e| !e.is_empty()) {
                                end_error = Some(friendly_problem(err, "raixis"));
                            } else if muted {
                                ended_muted = true;
                            }
                            break;
                        }
                    }
                }
                BrainEvent::LiveTranscript(tr) if tr.confirm_id.is_some() => {
                    if let Some((id, deadline)) = &pending_confirm
                        && Instant::now() < *deadline
                        && session.client.review_active(id)
                        && bridge.active.load(Ordering::Acquire)
                        && let Some(approved) =
                            spoken_decision(tr, id, card_audio_floor, bridge.seq.load(Ordering::Acquire))
                    {
                        let id = id.clone();
                        pending_confirm = None;
                        freefall_windows::win::monitor::set_confirm_window(0);
                        let _ = app.emit_to("island", "confirm_dismiss", json!({"confirmId":id}));
                        if let Err(err) = session.client.send_confirm_reply(&id, approved) {
                            let _ = session.client.release_input();
                            *slot = None;
                            return Err(format!("确认回传失败：{err}"));
                        }
                    }
                }
                BrainEvent::LiveTranscript(tr) => {
                    let role = match tr.role {
                        Speaker::User => "user",
                        Speaker::Agent => "agent",
                    };
                    let is_final = tr.is_final == Some(true);
                    let is_question = role == "agent" && tr.kind.as_deref() == Some("question");
                    let options = if is_question {
                        clean_options(tr.options.as_deref())
                    } else {
                        Vec::new()
                    };
                    if role == "agent" && is_final && !tr.text.trim().is_empty() {
                        last_answers.push(tr.text.clone());
                    }
                    let mut payload = json!({
                        "stream": stream_id,
                        "kind": "transcript",
                        "role": role,
                        "final": is_final,
                        "text": tr.text.chars().take(400).collect::<String>(),
                    });
                    if is_question {
                        payload["question"] = json!(true);
                        if !options.is_empty() {
                            payload["options"] = json!(options);
                        }
                    }
                    if tr.after_reply == Some(true) {
                        payload["after_reply"] = json!(true);
                    }
                    if tr.acting == Some(true) {
                        payload["acting"] = json!(true);
                    }
                    let _ = app.emit_to("island", "live", payload);
                }
                BrainEvent::LiveActivity(act) => {
                    if act.interrupted == Some(true) {
                        let _ = app.emit_to("island", "live", json!({"stream": stream_id, "kind": "interrupted"}));
                    } else if act.who.as_deref() == Some("user") && act.active == Some(false) {
                        let _ = app.emit_to("island", "live", json!({"stream": stream_id, "kind": "user_turn"}));
                    }
                }
                BrainEvent::TaskUpdated(t) => {
                    task_active = t.state == "active";
                    let _ = app.emit_to(
                        "island",
                        "live",
                        json!({"stream": stream_id, "kind": "task", "state": t.state}),
                    );
                }
                BrainEvent::Label(l) => {
                    if matches!(l.label.as_str(), "Listening" | "Working") {
                        let _ = app.emit_to(
                            "island",
                            "live",
                            json!({"stream": stream_id, "kind": "status", "label": l.label}),
                        );
                    }
                }
                BrainEvent::Say(s) => {
                    if !s.text.trim().is_empty() {
                        last_answers.push(s.text.clone());
                        let is_q = s.kind.as_deref() == Some("question");
                        let options = if is_q {
                            clean_options(s.options.as_deref())
                        } else {
                            Vec::new()
                        };
                        let mut payload = json!({
                            "stream": stream_id,
                            "kind": "transcript",
                            "role": "agent",
                            "final": true,
                            "text": s.text.chars().take(400).collect::<String>(),
                        });
                        if is_q {
                            payload["question"] = json!(true);
                            if !options.is_empty() {
                                payload["options"] = json!(options);
                            }
                        }
                        let _ = app.emit_to("island", "live", payload);
                    }
                }
                BrainEvent::ConfirmRequest(r) => {
                    // No speech already in flight can authorize this card. Discard 300 ms of settling audio.
                    voice_player.flush();
                    card_audio_floor = bridge.seq.load(Ordering::Acquire).saturating_add(15);
                    begin_island_confirm(
                        app,
                        &mut session.client,
                        &mut pending_confirm,
                        &scope.description,
                        &r.confirm_id,
                        &r.summary,
                        r.countdown_s,
                    );
                }
                BrainEvent::Error(e) => {
                    let msg = friendly_problem(&e.message, "raixis");
                    let _ = app.emit_to(
                        "island",
                        "live",
                        json!({"stream": stream_id, "kind": "turn_error", "text": msg}),
                    );
                }
                _ => {}
            }
        }

        if let Err(err) = step_frame_pacer(
            &mut session.client,
            &mut pacer,
            &mut last_sample,
            &mut action_armed_at,
            prev_results,
            ev.as_ref(),
        ) {
            *slot = None;
            return Err(format!("画面捕获中断：{err}"));
        }
    }

    bridge.active.store(false, Ordering::Release);
    fail_closed_confirm(app, &mut session.client, &mut pending_confirm);
    let _ = session.client.release_input();
    if need_stop_drain && !drain_live_stop_ack(&mut session.client, LIVE_STOP_DRAIN_TIMEOUT) {
        *slot = None;
    }

    if let Some(err) = end_error {
        return Err(err);
    }
    if hit_limit {
        return Ok(json!({
            "text": "本次通话已达到设定时限，已停止共享。请核对最后一步。",
            "limit": true,
        }));
    }
    if ended_muted {
        return Ok(json!({
            "text": if last_answers.is_empty() {
                "已暂停聆听，停止语音和画面共享。".to_string()
            } else {
                last_answers.join("\n")
            },
            "muted": true,
        }));
    }
    Ok(json!({
        "text": if last_answers.is_empty() {
            "已停止语音和画面共享。".to_string()
        } else {
            last_answers.join("\n")
        }
    }))
}

fn step_frame_pacer(
    client: &mut Client<PrioritizedWsTransport>,
    pacer: &mut FramePacer,
    last_sample: &mut Instant,
    action_armed_at: &mut Option<Instant>,
    prev_results: usize,
    ev: Option<&BrainEvent>,
) -> Result<(), String> {
    let now = Instant::now();
    let mut flush_now = false;
    if let Some(posted) = client.take_action_posted_at() {
        *action_armed_at = Some(posted);
        if pacer.note_boundary(Some(posted), true) {
            flush_now = true;
        }
    } else if prev_results != client.results.len() {
        *action_armed_at = Some(now);
        if pacer.note_boundary(Some(now), true) {
            flush_now = true;
        }
    }
    if matches!(ev, Some(BrainEvent::Label(l)) if matches!(l.label.as_str(), "Listening" | "Thinking"))
        && pacer.note_boundary(None, false)
    {
        flush_now = true;
    }

    if flush_now {
        pacer.note_attempt(now);
        let _ = client.capture_once()?;
        let done = Instant::now();
        pacer.note_sent(done, client.last_frame_captured_at());
        *action_armed_at = None;
        *last_sample = done;
        return Ok(());
    }

    if now.saturating_duration_since(*last_sample) >= LOCAL_SAMPLE_INTERVAL
        || pacer.next_due_in(now).is_some_and(|d| d.is_zero())
        || action_armed_at.is_some()
    {
        *last_sample = now;
        match client.sample_for_pacing()? {
            SampleResult::Unsupported => {
                if pacer.next_due_in(now).is_some_and(|d| d.is_zero()) {
                    pacer.note_attempt(now);
                    let _ = client.capture_once()?;
                    let done = Instant::now();
                    pacer.note_sent(done, client.last_frame_captured_at());
                }
            }
            SampleResult::Sampled {
                changed, captured_at, ..
            } => {
                let effective = captured_at.or(Some(now));
                if pacer.on_sample(changed, now, effective, false) == PaceDecision::SendNow {
                    pacer.note_attempt(now);
                    let _ = client.capture_once()?;
                    let done = Instant::now();
                    pacer.note_sent(done, client.last_frame_captured_at().or(effective));
                    if !pacer.has_action_boundary() {
                        *action_armed_at = None;
                    }
                }
            }
            SampleResult::Idle { captured_at } => {
                let confirmed_idle = action_armed_at
                    .filter(|&posted| now.saturating_duration_since(posted) >= ACTION_IDLE_CONFIRM)
                    .map(|_| now);
                if pacer.on_idle(now, confirmed_idle.or(captured_at)) == PaceDecision::SendNow {
                    pacer.note_attempt(now);
                    let _ = client.capture_once()?;
                    let done = Instant::now();
                    pacer.note_sent(done, client.last_frame_captured_at().or(confirmed_idle));
                    if !pacer.has_action_boundary() {
                        *action_armed_at = None;
                    }
                }
            }
        }
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// Service / Scope / Disclosure / DPAPI / Memory / Confirm helpers
// ---------------------------------------------------------------------------

fn resolve_service(req: &Value, official: bool) -> Result<ResolvedService, String> {
    let provider = req["provider"].as_str().unwrap_or("raixis").trim();
    if provider == "raixis" {
        return Ok(ResolvedService {
            provider: "raixis".into(),
            spec: RAIXIS_SEED.into(),
            base_url: None,
            keys: BTreeMap::new(),
        });
    }
    if official {
        return Err("官方版仅支持锐识账号接入，请先登录锐识账号。".into());
    }
    let paths = BrainRuntimePaths::discover_desktop()?;
    resolve_oss_service(provider, req, &paths.service_home)
}

fn resolve_oss_service(provider: &str, req: &Value, service_home: &Path) -> Result<ResolvedService, String> {
    let base_url = req["baseUrl"]
        .as_str()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(validate_base_url)
        .transpose()?;

    if provider == "ollama" {
        let raw_model = req["model"]
            .as_str()
            .filter(|s| !s.trim().is_empty())
            .or_else(|| req["ollamaModel"].as_str())
            .unwrap_or("");
        let model = validate_model_id("ollama", raw_model)?;
        return Ok(ResolvedService {
            provider: "ollama".into(),
            spec: format!("ollama:{model}"),
            base_url,
            keys: BTreeMap::new(),
        });
    }

    let (label, default_model, key_env, key_optional) = match provider {
        "ark" => ("火山方舟北京区", "coze-2-2-turbo-261215", "ARK_API_KEY", false),
        "deepseek" => ("DeepSeek", "deepseek-flash", "DEEPSEEK_API_KEY", false),
        "bailian" => ("千问", "qwen3-vl-plus", "DASHSCOPE_API_KEY", false),
        "openai" => ("OpenAI", "gpt-6-luna", "OPENAI_API_KEY", false),
        "anthropic" => ("Anthropic", "claude-haiku-5-5", "ANTHROPIC_API_KEY", false),
        "gemini" => ("Gemini", "gemini-3.1-flash-lite", "GEMINI_API_KEY", false),
        "openrouter" => ("OpenRouter", "anthropic/claude-haiku-5.5", "OPENROUTER_API_KEY", false),
        "openai-compatible" => ("自定义（OpenAI 兼容）", "", "OPENAI_COMPATIBLE_API_KEY", true),
        _ => return Err("请重新选择模型服务。".into()),
    };

    if provider == "openai-compatible" && base_url.is_none() {
        return Err("请填写自定义（OpenAI 兼容）服务的接口地址（Base URL）。".into());
    }
    let raw_model = req["model"].as_str().unwrap_or("").trim();
    let model = if raw_model.is_empty() {
        if default_model.is_empty() {
            return Err(format!("请填写{label}的模型 ID，例如 gpt-4o-mini。"));
        }
        default_model.to_string()
    } else {
        validate_model_id(provider, raw_model)?
    };

    let key = read_dpapi_api_key(service_home, provider)?;
    if key.is_none() && !key_optional {
        return Err(format!("请先在「模型与语音」保存 {label} API Key。"));
    }
    let mut keys = BTreeMap::new();
    if let Some(k) = key {
        keys.insert(key_env.to_string(), k);
    }

    Ok(ResolvedService {
        provider: provider.to_string(),
        spec: format!("{provider}:{model}"),
        base_url,
        keys,
    })
}

fn validate_model_id(provider: &str, raw: &str) -> Result<String, String> {
    let model = raw.trim();
    if model.is_empty() || model.len() > 128 {
        return Err(if provider == "ollama" {
            "请填写本机 Ollama 的视觉模型名称，例如 qwen3-vl:4b-instruct。".into()
        } else {
            "模型 ID 格式无效。".into()
        });
    }
    let valid = if provider == "ollama" {
        !model.to_ascii_lowercase().ends_with("-cloud")
            && !model.to_ascii_lowercase().ends_with(":cloud")
            && model
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-' | b'/' | b':'))
    } else {
        model
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b':' | b'@' | b'/' | b'+' | b'-'))
    };
    if !valid {
        return Err("模型 ID 仅支持字母、数字及 . _ : @ / + -，且不能包含空格或换行。".into());
    }
    Ok(model.to_string())
}

fn resolve_windows_asr_model(req: &Value) -> Result<String, String> {
    let raw = req["asrModel"].as_str().map(str::trim).unwrap_or("");
    let spec = if raw.is_empty() { "sensevoice:small" } else { raw };
    if matches!(spec, "sensevoice:small" | "qwen3-asr:0.6b" | "qwen3-asr:1.7b") {
        Ok(spec.to_string())
    } else {
        Err("请选择支持的本机语音模型。".into())
    }
}

/// Briefly drain incoming WS events after sending `live.stop(false)` so the
/// matching `live.state(on=False)` acknowledgement is consumed before the
/// persistent session is reused for the next live run. Returns `true` if the
/// stop ack arrived cleanly, or `false` if the caller should drop and reconnect
/// the session to avoid stale state leaking into a subsequent run.
fn drain_live_stop_ack<T: freefall_client_core::transport::Transport>(
    client: &mut Client<T>,
    timeout: Duration,
) -> bool {
    let deadline = Instant::now() + timeout;
    loop {
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return false;
        }
        match client.pump(left.min(Duration::from_millis(50))) {
            Ok(Some(BrainEvent::LiveState(st))) if !st.on => return true,
            Ok(_) => {}
            Err(_) => return false,
        }
    }
}

fn validate_base_url(raw: &str) -> Result<String, String> {
    let url = raw.trim();
    if url.len() > 2048 || url.bytes().any(|b| b <= 32 || b == 127) {
        return Err("接口地址包含无效字符或长度超限。".into());
    }
    let lower = url.to_ascii_lowercase();
    if !(lower.starts_with("https://") || lower.starts_with("http://")) {
        return Err("接口地址无效：请使用 https://（本机地址可用 http://）。".into());
    }
    let rest = url.split_once("://").map(|(_, r)| r).unwrap_or("");
    let authority = rest.split(['/', '?', '#']).next().unwrap_or("");
    if authority.is_empty() || authority.contains('@') {
        return Err("接口地址无效：不能包含用户名或密码。".into());
    }
    if lower.starts_with("http://") {
        let host = if authority.starts_with('[') {
            authority.split(']').next().unwrap_or("").trim_start_matches('[')
        } else {
            authority.split(':').next().unwrap_or("")
        };
        let is_loopback =
            host.eq_ignore_ascii_case("localhost") || host.parse::<std::net::IpAddr>().is_ok_and(|ip| ip.is_loopback());
        if !is_loopback {
            return Err("接口地址无效：非本机地址必须使用 https://。".into());
        }
    }
    Ok(url.trim_end_matches('/').to_string())
}

impl ResolvedScope {
    fn capture_scope(&self, selected_display: Option<u32>) -> Result<CaptureScope, String> {
        if let Some((binding, name)) = &self.private {
            return Ok(CaptureScope::Private {
                display: 1,
                binding: *binding,
                name: name.clone(),
            });
        }
        // A Windows HMONITOR is not the one-based display index used by capture.
        let display = selected_display.ok_or("请重新选择共享范围。")?;
        Ok(CaptureScope::FullScreen { display })
    }
}

fn resolve_scope(req: &Value, mode: Mode) -> Result<ResolvedScope, String> {
    let kind = req["scope"].as_str().unwrap_or("screen");
    let target = req["target"].as_str().unwrap_or("pointer");
    if kind == "app" {
        let apps = desktop_enum::apps()?;
        let found = apps
            .into_iter()
            .find(|a| a.key == target)
            .ok_or_else(|| "所选应用已关闭或重启，请重新选择。".to_string())?;
        let (pid_s, st_s) = found
            .key
            .split_once(',')
            .ok_or_else(|| "所选应用标识无效，请重新选择。".to_string())?;
        let expected = TargetBinding {
            pid: pid_s.parse().map_err(|_| "所选应用标识无效。".to_string())?,
            start_time: st_s.parse().map_err(|_| "所选应用标识无效。".to_string())?,
        };
        let binding = freefall_windows::win::prepare_target(&found.exec, Some(expected), mode == Mode::Background)?;
        if binding != expected {
            return Err("所选应用已变化，请重新选择。".into());
        }
        return Ok(ResolvedScope {
            private: Some((binding, found.exec)),
            description: format!("仅共享应用 {} 的窗口", found.display_name),
            scope_tag: format!("app:{}", found.key),
        });
    }
    if kind == "screen" {
        let screens = desktop_enum::screens()?;
        let chosen = if target == "pointer" {
            screens.iter().find(|s| s.pointer).or_else(|| screens.first())
        } else {
            screens.iter().find(|s| s.key == target)
        }
        .ok_or_else(|| "请重新选择共享范围。".to_string())?;
        return Ok(ResolvedScope {
            private: None,
            description: format!("{} 上所有可见内容（可跨应用）", chosen.label),
            scope_tag: format!("screen:{}", chosen.key),
        });
    }
    Err("请重新选择共享范围。".into())
}

fn verify_disclosure(created: &SessionCreated, service: &ResolvedService) -> Result<(), String> {
    let provider_on_wire = created.provider.as_deref().map(str::trim).unwrap_or("");
    if provider_on_wire != service.spec {
        return Err("本机服务模型配置不符，已取消共享。".into());
    }
    let env_lookup = |name: &str| -> Option<String> {
        let expected_env = format!(
            "FREEFALL_{}_BASE_URL",
            service.provider.to_ascii_uppercase().replace('-', "_")
        );
        if name == expected_env {
            service.base_url.clone()
        } else {
            None
        }
    };
    let line = disclosure::line(created, &env_lookup);
    if !line.starts_with("hosted services") {
        return Err("本机服务接收方声明无效，已取消共享。".into());
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// DPAPI decryption / encryption (compatible with raixis_auth._windows_session_bytes)
// ---------------------------------------------------------------------------

pub(crate) fn dpapi_unprotect(encrypted: &[u8]) -> Result<Vec<u8>, String> {
    if encrypted.is_empty() {
        return Err("DPAPI 密文为空".into());
    }
    let in_blob = CRYPT_INTEGER_BLOB {
        cbData: u32::try_from(encrypted.len()).map_err(|_| "DPAPI 数据过大".to_string())?,
        pbData: encrypted.as_ptr() as *mut u8,
    };
    let mut out_blob = CRYPT_INTEGER_BLOB::default();
    // SAFETY: valid input buffer and out-blob; Windows allocates `out_blob.pbData` freed via `LocalFree`.
    unsafe {
        CryptUnprotectData(
            &in_blob,
            None,
            None,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            &mut out_blob,
        )
        .map_err(|_| "无法解密本机 DPAPI 数据".to_string())?;
        let result = if out_blob.cbData > 0 && !out_blob.pbData.is_null() {
            let len = out_blob.cbData as usize;
            let copied = std::slice::from_raw_parts(out_blob.pbData, len).to_vec();
            for idx in 0..len {
                std::ptr::write_volatile(out_blob.pbData.add(idx), 0);
            }
            std::sync::atomic::compiler_fence(Ordering::SeqCst);
            copied
        } else {
            Vec::new()
        };
        if !out_blob.pbData.is_null() {
            let _ = LocalFree(Some(HLOCAL(out_blob.pbData.cast())));
        }
        Ok(result)
    }
}

pub(crate) fn dpapi_protect(plain: &[u8]) -> Result<Vec<u8>, String> {
    // DPAPI requires a valid input pointer even when cbData is zero.
    let mut empty = 0u8;
    let in_blob = CRYPT_INTEGER_BLOB {
        cbData: u32::try_from(plain.len()).map_err(|_| "DPAPI 数据过大".to_string())?,
        pbData: if plain.is_empty() {
            &raw mut empty
        } else {
            plain.as_ptr() as *mut u8
        },
    };
    let mut out_blob = CRYPT_INTEGER_BLOB::default();
    // SAFETY: valid input buffer and out-blob; Windows allocates `out_blob.pbData` freed via `LocalFree`.
    unsafe {
        CryptProtectData(
            &in_blob,
            None,
            None,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            &mut out_blob,
        )
        .map_err(|_| "无法加密本机 DPAPI 数据".to_string())?;
        let result = if out_blob.cbData > 0 && !out_blob.pbData.is_null() {
            let len = out_blob.cbData as usize;
            std::slice::from_raw_parts(out_blob.pbData, len).to_vec()
        } else {
            Vec::new()
        };
        if !out_blob.pbData.is_null() {
            let _ = LocalFree(Some(HLOCAL(out_blob.pbData.cast())));
        }
        if result.is_empty() {
            return Err("DPAPI 加密输出为空".into());
        }
        Ok(result)
    }
}

fn read_dpapi_api_key(service_home: &Path, provider: &str) -> Result<Option<String>, String> {
    let dir = service_home.join(".stardive");
    let path = dir.join(format!("{provider}_key.bin"));
    if is_symlink_or_reparse(service_home) || is_symlink_or_reparse(&dir) || is_symlink_or_reparse(&path) {
        return Err("密钥目录异常。".into());
    }
    let Ok(meta) = fs::symlink_metadata(&path) else {
        return Ok(None);
    };
    if !meta.is_file() || meta.len() == 0 || meta.len() > 8192 {
        return Ok(None);
    }
    let bytes = fs::read(&path).map_err(|_| "无法读取密钥文件".to_string())?;
    let Ok(mut raw) = dpapi_unprotect(&bytes) else {
        return Ok(None);
    };
    let prefix = format!("stardive-{provider}-v1\0");
    let parsed = raw
        .strip_prefix(prefix.as_bytes())
        .and_then(|rest| std::str::from_utf8(rest).ok())
        .filter(|key| !key.is_empty() && key.len() <= 4096 && key.bytes().all(|b| (0x21..=0x7E).contains(&b)))
        .map(str::to_string);
    zeroize_bytes(&mut raw);
    Ok(parsed)
}

// ---------------------------------------------------------------------------
// Local DPAPI Memory store (exact format parity with windows_memory.py)
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct LocalMemory {
    pub enabled: bool,
    pub tasks: Vec<String>,
    pub preferences: Vec<String>,
}

impl Default for LocalMemory {
    fn default() -> Self {
        Self {
            enabled: true,
            tasks: Vec::new(),
            preferences: Vec::new(),
        }
    }
}

impl LocalMemory {
    /// Format memory context identically to `windows_memory.py::Memory.context()`.
    pub fn format_context(&self) -> String {
        if !self.enabled {
            return String::new();
        }
        let mut lines = Vec::new();
        if !self.preferences.is_empty() {
            lines.push(format!("Stated preferences: {}", self.preferences.join(" | ")));
        }
        if !self.tasks.is_empty() {
            lines.push(format!("Recent tasks (newest first): {}", self.tasks.join(" | ")));
        }
        lines.join("\n").chars().take(1500).collect()
    }

    /// Format memory context directly from a `bridge.py` `op == "memory"` JSON snapshot.
    pub fn format_from_snapshot(val: &Value) -> (String, bool) {
        let enabled = val["enabled"].as_bool().unwrap_or(false);
        let to_vec = |arr: &Value| -> Vec<String> {
            arr.as_array()
                .map(|a| a.iter().filter_map(|v| v.as_str().map(str::to_string)).collect())
                .unwrap_or_default()
        };
        let mem = LocalMemory {
            enabled,
            tasks: to_vec(&val["tasks"]),
            preferences: to_vec(&val["preferences"]),
        };
        (mem.format_context(), enabled)
    }

    pub fn record_task(&mut self, title: &str) -> bool {
        if !self.enabled {
            return false;
        }
        let cleaned = clean_memory_text(title, 200);
        if cleaned.is_empty() {
            return false;
        }
        push_recent(&mut self.tasks, cleaned);
        true
    }
}

fn push_recent(items: &mut Vec<String>, text: String) {
    let key = text.to_lowercase();
    items.retain(|existing| existing.to_lowercase() != key);
    items.insert(0, text);
    items.truncate(MEMORY_ENTRY_LIMIT);
}

fn clean_memory_text(text: &str, limit: usize) -> String {
    let lower = text.to_lowercase();
    for bad in [
        "password",
        "passwd",
        "passcode",
        "api key",
        "api_key",
        "api-key",
        "secret",
        "token",
        "private key",
        "private_key",
        "credential",
        "密码",
        "口令",
        "验证码",
        "密钥",
        "令牌",
        "私钥",
        "助记词",
        "银行卡号",
        "身份证号",
        "sk-",
        "ghp_",
        "gho_",
        "github_pat_",
        "akia",
        "eyj",
    ] {
        if lower.contains(bad) {
            return String::new();
        }
    }
    let words: Vec<&str> = text
        .split_whitespace()
        .filter(|w| {
            let core = w.trim_matches(|c: char| ".,:;()[]{}'\"<>，。；：！“”".contains(c));
            !(core.len() >= 20
                && core.chars().all(|c| c.is_ascii_alphanumeric() || "_./+=-".contains(c))
                && core.chars().any(|c| c.is_ascii_alphabetic())
                && core.chars().any(|c| c.is_ascii_digit()))
        })
        .collect();
    words.join(" ").chars().take(limit).collect()
}

fn unique_temp_path(dir: &Path, stem: &str) -> PathBuf {
    let seq = TMP_FILE_SEQ.fetch_add(1, Ordering::Relaxed);
    dir.join(format!(".{stem}-{}-{seq}.tmp", std::process::id()))
}

fn atomic_write_file_no_symlink(dir: &Path, path: &Path, stem: &str, bytes: &[u8]) -> Result<(), String> {
    if dir.parent().is_some_and(is_symlink_or_reparse) || is_symlink_or_reparse(dir) || is_symlink_or_reparse(path) {
        return Err("目标路径包含符号链接，已拒绝写入".into());
    }
    fs::create_dir_all(dir).map_err(|_| "无法创建数据目录".to_string())?;
    if dir.parent().is_some_and(is_symlink_or_reparse) || is_symlink_or_reparse(dir) || is_symlink_or_reparse(path) {
        return Err("目标路径包含符号链接，已拒绝写入".into());
    }
    let tmp = unique_temp_path(dir, stem);
    if is_symlink_or_reparse(&tmp) {
        return Err("临时路径异常".into());
    }
    let write_res = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(&tmp)
        .and_then(|mut f| {
            f.write_all(bytes)?;
            f.flush()
        });
    if write_res.is_err() {
        let _ = fs::remove_file(&tmp);
        return Err("无法写入临时文件".into());
    }
    if is_symlink_or_reparse(path) {
        let _ = fs::remove_file(&tmp);
        return Err("目标路径包含符号链接，已拒绝替换".into());
    }
    if fs::rename(&tmp, path).is_err() {
        if is_symlink_or_reparse(path) {
            let _ = fs::remove_file(&tmp);
            return Err("目标路径包含符号链接，已拒绝替换".into());
        }
        let _ = fs::remove_file(path);
        if fs::rename(&tmp, path).is_err() {
            let _ = fs::remove_file(&tmp);
            return Err("无法替换目标文件".into());
        }
    }
    Ok(())
}

fn load_dpapi_memory(service_home: &Path, provider: &str) -> Result<LocalMemory, String> {
    let dir = service_home.join(".stardive");
    let path = dir.join(format!("memory-{provider}.bin"));
    if is_symlink_or_reparse(service_home) || is_symlink_or_reparse(&dir) || is_symlink_or_reparse(&path) {
        return Err("记忆目录或文件异常".into());
    }
    let meta = match fs::symlink_metadata(&path) {
        Ok(m) => m,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(LocalMemory::default()),
        Err(_) => return Err("无法读取本机记忆".into()),
    };
    if !meta.is_file() || meta.len() > MAX_DPAPI_MEMORY_BYTES {
        return Err("本机记忆文件异常或超出大小上限".into());
    }
    let bytes = fs::read(&path).map_err(|_| "无法读取本机记忆".to_string())?;
    let mut raw = dpapi_unprotect(&bytes)?;
    let tag = format!("stardive-memory-{provider}-v1\0");
    let parsed = raw
        .strip_prefix(tag.as_bytes())
        .ok_or_else(|| "记忆校验标记不符".to_string())
        .and_then(|body| serde_json::from_slice::<Value>(body).map_err(|_| "记忆格式异常".to_string()));
    zeroize_bytes(&mut raw);
    let val = parsed?;
    let to_vec = |arr: &Value| -> Vec<String> {
        arr.as_array()
            .map(|a| {
                a.iter()
                    .filter_map(|v| v.as_str().map(str::to_string))
                    .take(MEMORY_ENTRY_LIMIT)
                    .collect()
            })
            .unwrap_or_default()
    };
    Ok(LocalMemory {
        enabled: val["enabled"].as_bool().unwrap_or(true),
        tasks: to_vec(&val["tasks"]),
        preferences: to_vec(&val["preferences"]),
    })
}

fn save_dpapi_memory(service_home: &Path, provider: &str, mem: &LocalMemory) -> Result<(), String> {
    let dir = service_home.join(".stardive");
    let path = dir.join(format!("memory-{provider}.bin"));
    if is_symlink_or_reparse(service_home) || is_symlink_or_reparse(&dir) || is_symlink_or_reparse(&path) {
        return Err("记忆目录或文件异常".into());
    }
    if mem.enabled && mem.tasks.is_empty() && mem.preferences.is_empty() {
        let _ = fs::remove_file(&path);
        return Ok(());
    }
    let mut payload = format!("stardive-memory-{provider}-v1\0").into_bytes();
    let mut json_bytes = serde_json::to_vec(&json!({
        "enabled": mem.enabled,
        "tasks": mem.tasks,
        "preferences": mem.preferences,
    }))
    .map_err(|_| "无法序列化记忆".to_string())?;
    payload.extend_from_slice(&json_bytes);
    zeroize_bytes(&mut json_bytes);
    let encrypted = dpapi_protect(&payload);
    zeroize_bytes(&mut payload);
    let encrypted = encrypted?;
    if encrypted.len() as u64 > MAX_DPAPI_MEMORY_BYTES {
        return Err("本机记忆超出大小上限".into());
    }
    atomic_write_file_no_symlink(&dir, &path, &format!("memory-{provider}"), &encrypted)
}

// ---------------------------------------------------------------------------
// Island overlay confirmation (non-blocking, fail-closed) + history + errors
// ---------------------------------------------------------------------------

fn spoken_decision(
    tr: &freefall_client_core::protocol::brain::LiveTranscript,
    id: &str,
    floor: u32,
    latest: u32,
) -> Option<bool> {
    if tr.role != Speaker::User
        || tr.is_final != Some(true)
        || tr.confirm_id.as_deref() != Some(id)
        || !tr.audio_seq.is_some_and(|seq| seq > floor && seq <= latest)
    {
        return None;
    }
    match tr.text.as_str() {
        "确认" | "允许本次" | "allow once" => Some(true),
        "取消" | "拒绝" => Some(false),
        _ => None,
    }
}

fn begin_island_confirm(
    app: &AppHandle,
    client: &mut Client<PrioritizedWsTransport>,
    pending: &mut Option<(String, Instant)>,
    scope_note: &str,
    confirm_id: &str,
    summary: &str,
    countdown_s: f64,
) {
    fail_closed_confirm(app, client, pending);
    if confirm_id.starts_with("local-") && !client.review_active(confirm_id) {
        let _ = client.send_confirm_reply(confirm_id, false);
        return;
    }
    let secs = countdown_s.clamp(1.0, 60.0);
    let deadline = Instant::now() + Duration::from_secs_f64(secs);
    *pending = Some((confirm_id.to_string(), deadline));
    if confirm_id.starts_with("local-")
        && let Some(w) = app.get_webview_window("island")
        && let Ok(hwnd) = w.hwnd()
    {
        freefall_windows::win::monitor::set_confirm_window(hwnd.0 as isize);
    }
    let app_ui = app.clone();
    let _ = app.run_on_main_thread(move || {
        if let Some(island_win) = app_ui.get_webview_window("island") {
            crate::island::set_no_activate(&island_win, true);
            if let Ok(hwnd) = island_win.hwnd() {
                // SAFETY: the owned island is shown without activating it.
                use windows::Win32::UI::WindowsAndMessaging::{SW_SHOWNOACTIVATE, ShowWindow};
                unsafe {
                    let _ = ShowWindow(windows::Win32::Foundation::HWND(hwnd.0 as _), SW_SHOWNOACTIVATE);
                }
            }
        }
    });
    let _ = app.emit(
        "progress",
        json!({"event": "status", "text": "等待操作确认 · 请核对目标"}),
    );
    let _ = app.emit_to(
        "island",
        "confirm_request",
        json!({
            "confirmId": confirm_id,
            "scope": scope_note,
            "summary": summary,
            "countdownS": secs.round() as u32,
        }),
    );
}

fn fail_closed_confirm(
    app: &AppHandle,
    client: &mut Client<PrioritizedWsTransport>,
    pending: &mut Option<(String, Instant)>,
) {
    if let Some((cid, _)) = pending.take() {
        freefall_windows::win::monitor::set_confirm_window(0);
        let _ = app.emit_to("island", "confirm_dismiss", json!({"confirmId": cid}));
        let _ = client.send_confirm_reply(&cid, false);
    }
}

fn record_task_history(service_home: &Path, req: &Value, status: &str, result: &str, started: SystemTime) {
    let title = req["text"].as_str().unwrap_or("").trim();
    if title.is_empty() {
        return;
    }
    let started_ms = started.duration_since(UNIX_EPOCH).unwrap_or_default().as_millis() as u64;
    let duration_ms = started.elapsed().unwrap_or_default().as_millis() as u64;
    let entry = json!({
        "id": format!("{started_ms}-{}", std::process::id()),
        "title": title.chars().take(200).collect::<String>(),
        "status": status,
        "mode": req["mode"].as_str().unwrap_or("drive"),
        "provider": req["provider"].as_str().unwrap_or("raixis"),
        "scope": req["label"].as_str().or_else(|| req["scope"].as_str()).unwrap_or(""),
        "result": result.chars().take(600).collect::<String>(),
        "startedAt": started_ms,
        "durationMs": duration_ms,
    });
    let dir = service_home.join(".stardive");
    let path = dir.join("task-history.json");
    if is_symlink_or_reparse(service_home) || is_symlink_or_reparse(&dir) || is_symlink_or_reparse(&path) {
        return;
    }
    let mut items: Vec<Value> = match fs::symlink_metadata(&path) {
        Ok(meta) if meta.is_file() && meta.len() <= MAX_TASK_HISTORY_BYTES => fs::read_to_string(&path)
            .ok()
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or_default(),
        _ => Vec::new(),
    };
    items.insert(0, entry);
    items.truncate(HISTORY_LIMIT);
    if let Ok(bytes) = serde_json::to_vec_pretty(&items)
        && bytes.len() as u64 <= MAX_TASK_HISTORY_BYTES
    {
        let _ = atomic_write_file_no_symlink(&dir, &path, "task-history", &bytes);
    }
}

fn clean_options(raw: Option<&[String]>) -> Vec<String> {
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    for item in raw.unwrap_or(&[]) {
        let cleaned: String = item.split_whitespace().collect::<Vec<_>>().join(" ");
        if cleaned.is_empty() || cleaned.chars().count() > 64 {
            continue;
        }
        let key = cleaned.to_lowercase();
        if seen.insert(key) {
            out.push(cleaned);
            if out.len() >= 4 {
                break;
            }
        }
    }
    out
}

fn label_cn(label: &str) -> String {
    match label {
        "Listening" => "已就绪".into(),
        "Thinking" => "正在思考".into(),
        "Working" => "正在执行".into(),
        "Paused" => "已暂停".into(),
        other => other.to_string(),
    }
}

fn friendly_problem(message: &str, provider: &str) -> String {
    let trimmed = message.trim();
    if provider == "ollama" {
        return "请检查 Ollama 服务是否已启动、接口地址是否正确，以及所选模型是否支持看图。".into();
    }
    if trimmed.contains("401") {
        return if provider == "raixis" {
            "请重新验证锐识登录状态。".into()
        } else {
            "模型服务鉴权失败（401），请在「模型与语音」核对 API Key。".into()
        };
    }
    if trimmed.contains("402") || trimmed.contains("积分") {
        return "请检查账号积分或余额。".into();
    }
    if !trimmed.is_empty() && trimmed.chars().count() <= 160 {
        trimmed.to_string()
    } else {
        "模型请求未完成，请检查网络和服务状态。".into()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn full_screen_requires_the_display_pinned_by_capture() {
        let scope = ResolvedScope {
            private: None,
            description: String::new(),
            scope_tag: "screen:65539,-1280,0,0,720".into(),
        };
        assert!(matches!(
            scope.capture_scope(Some(2)),
            Ok(CaptureScope::FullScreen { display: 2 })
        ));
        assert!(scope.capture_scope(None).is_err());
    }

    #[test]
    fn an_old_account_reply_cannot_replace_a_login_or_restore_a_logout() {
        for signed_in in [false, true] {
            let mut account = AccountState::default();
            let first = account.begin();
            let old = account.begin();
            let previous = RaixisProfile {
                signed: true,
                credits: 0,
                ..Default::default()
            };
            account.finish(first, Some(previous.clone())).unwrap();
            let next = signed_in.then(|| RaixisProfile {
                signed: true,
                credits: 1,
                ..Default::default()
            });
            account.replace(next);
            assert!(account.finish(old, Some(previous)).is_err());
            assert!(account.check(old.revision).is_err());
            assert_eq!(account.profile.as_ref().map(|p| p.credits), signed_in.then_some(1));

            let current = account.begin();
            account.finish(current, Some(RaixisProfile::default())).unwrap();
            assert!(!account.profile.unwrap().signed);
        }
    }

    #[test]
    fn newer_failed_queries_do_not_cancel_a_pending_account_check() {
        let mut account = AccountState::default();
        let first = account.begin();
        let second = account.begin();
        account.finish(second, None).unwrap();
        assert!(account.profile.is_none());
        let ready = RaixisProfile {
            signed: true,
            credits: 8,
            ..Default::default()
        };
        account.finish(first, Some(ready)).unwrap();
        let third = account.begin();
        account.finish(third, None).unwrap();
        assert_eq!(account.profile.unwrap().credits, 8);
    }

    #[test]
    fn a_late_lookup_can_agree_with_but_never_replace_a_newer_balance() {
        let mut account = AccountState::default();
        let old_denial = account.begin();
        let old_balance = account.begin();
        let newest = account.begin();
        let profile = |credits| RaixisProfile {
            signed: true,
            credits,
            ..Default::default()
        };
        account.finish(newest, Some(profile(7))).unwrap();
        account.finish(old_balance, Some(profile(8))).unwrap();
        assert!(account.finish(old_denial, Some(profile(0))).is_err());
        assert_eq!(account.profile.as_ref().unwrap().credits, 7);

        let old_success = account.begin();
        let signed_out = account.begin();
        account.finish(signed_out, Some(RaixisProfile::default())).unwrap();
        assert!(account.finish(old_success, Some(profile(8))).is_err());
        assert!(!account.profile.unwrap().signed);
    }

    #[test]
    fn ws_uplink_rejects_muted_stale_and_partial_audio_without_advancing_sequence() {
        use freefall_client_core::media::{self, MediaKind};
        use freefall_client_core::transport::{Incoming, Transport, mem_pair};
        let (client, mut peer) = mem_pair();
        let transport = PrioritizedWsTransport::from_transport(client, BackpressureConfig::default());
        let (error_tx, errors) = mpsc::sync_channel(1);
        let bridge = LiveAudioBridge {
            stream_id: "current".into(),
            sender: transport.sender(),
            started: Instant::now(),
            seq: AtomicU32::new(0),
            active: AtomicBool::new(false),
            error_tx,
        };
        let pcm = [0x55; freefall_windows::audio::LIVE_PACKET_BYTES];
        bridge.send_20ms("current", &pcm);
        bridge.active.store(true, Ordering::Release);
        bridge.send_20ms("previous", &pcm);
        bridge.send_20ms("current", &pcm[..pcm.len() - 2]);
        bridge.send_20ms("current", &pcm);
        let Some(Incoming::Binary(frame)) = peer.recv(Duration::from_secs(2)).unwrap() else {
            panic!("missing audio frame");
        };
        let (kind, _, seq, bytes) = media::decode(&frame).unwrap();
        assert_eq!(kind, MediaKind::AudioIn);
        assert_eq!(seq, 1);
        assert_eq!(bytes, pcm);
        assert_eq!(bridge.seq.load(Ordering::Relaxed), 1);
        assert!(errors.try_recv().is_err());
    }

    #[test]
    fn local_live_is_explicitly_rejected_fail_closed_by_session_host() {
        assert!(validate_live_speech_mode("raixis-live").is_ok());
        let err = validate_live_speech_mode("local-live").unwrap_err();
        assert!(err.contains("禁止"), "unexpected error: {err}");
        assert!(validate_live_speech_mode("whisper-local").is_err());
        assert!(validate_live_speech_mode("").is_err());
    }

    #[test]
    fn speaker_mode_validation_matches_bridge_contract() {
        let temp = std::env::temp_dir().join(format!("stardive-sh-spk-{}", std::process::id()));
        let _ = fs::remove_dir_all(&temp);
        fs::create_dir_all(temp.join(".stardive")).unwrap();

        assert_eq!(validate_speaker_mode(&json!({}), &temp).unwrap(), "off");
        assert_eq!(validate_speaker_mode(&json!({"speaker": "off"}), &temp).unwrap(), "off");
        assert_eq!(
            validate_speaker_mode(&json!({"speaker": "session"}), &temp).unwrap(),
            "session"
        );
        assert!(validate_speaker_mode(&json!({"speaker": "invalid"}), &temp).is_err());
        assert!(validate_speaker_mode(&json!({"speaker": 123}), &temp).is_err());

        // `saved` fails closed until the profile file exists and is non-empty.
        assert!(validate_speaker_mode(&json!({"speaker": "saved"}), &temp).is_err());
        fs::write(temp.join(".stardive").join(WINDOWS_SPEAKER_PROFILE_FILE), b"profile").unwrap();
        assert_eq!(
            validate_speaker_mode(&json!({"speaker": "saved"}), &temp).unwrap(),
            "saved"
        );
        let _ = fs::remove_dir_all(&temp);
    }

    #[test]
    fn shutdown_signal_propagates_out_of_nested_drain_without_deadlock() {
        let shutdown_flag = Arc::new(AtomicBool::new(false));
        let (tx, rx) = mpsc::channel::<HostCmd>();
        let flag_w = Arc::clone(&shutdown_flag);
        let worker = thread::spawn(move || {
            // Simulate an active inner run loop consuming HostCmd::Shutdown, then returning
            // to the outer worker loop which checks `shutdown_flag` instead of blocking on `rx`.
            let inner_stopped = loop {
                match rx.try_recv() {
                    Ok(HostCmd::Shutdown) | Err(mpsc::TryRecvError::Disconnected) => {
                        flag_w.store(true, Ordering::Release);
                        break true;
                    }
                    Err(mpsc::TryRecvError::Empty) => thread::sleep(Duration::from_millis(5)),
                    Ok(_) => {}
                }
            };
            assert!(inner_stopped);
            assert!(flag_w.load(Ordering::Acquire));
        });
        tx.send(HostCmd::Shutdown).unwrap();
        drop(tx);
        worker.join().unwrap();
        assert!(shutdown_flag.load(Ordering::Acquire));
    }

    #[test]
    fn official_edition_blocks_non_raixis_providers_and_oss_allows_custom_models() {
        let req_ark = json!({"provider": "ark", "model": "coze-2-2-turbo-261215"});
        assert!(resolve_service(&req_ark, true).is_err());

        let req_raixis = json!({"provider": "raixis"});
        let resolved = resolve_service(&req_raixis, true).unwrap();
        assert_eq!(resolved.spec, RAIXIS_SEED);
        assert!(resolved.base_url.is_none());
        assert!(resolved.keys.is_empty());

        let temp = std::env::temp_dir().join(format!("stardive-sh-test-{}", std::process::id()));
        let _ = fs::create_dir_all(&temp);
        let ollama = resolve_oss_service(
            "ollama",
            &json!({"model": "qwen3-vl:4b-instruct", "baseUrl": "http://127.0.0.1:11434/v1"}),
            &temp,
        )
        .unwrap();
        assert_eq!(ollama.spec, "ollama:qwen3-vl:4b-instruct");
        assert_eq!(ollama.base_url.as_deref(), Some("http://127.0.0.1:11434/v1"));
        assert!(validate_base_url("http://example.com/v1").is_err());
        assert!(validate_base_url("https://example.com/v1").is_ok());
        let _ = fs::remove_dir_all(&temp);
    }

    #[test]
    fn dpapi_round_trip_and_memory_formatting_match_python_contract() {
        let sample = b"stardive-memory-ark-v1\0{\"enabled\":true}";
        let protected = dpapi_protect(sample).unwrap();
        assert_ne!(protected.as_slice(), sample);
        let restored = dpapi_unprotect(&protected).unwrap();
        assert_eq!(restored.as_slice(), sample);

        let snap = json!({
            "enabled": true,
            "preferences": ["默认用中文回复"],
            "tasks": ["打开记事本"]
        });
        let (ctx, on) = LocalMemory::format_from_snapshot(&snap);
        assert!(on);
        assert_eq!(
            ctx,
            "Stated preferences: 默认用中文回复\nRecent tasks (newest first): 打开记事本"
        );

        let mut mem = LocalMemory::default();
        assert!(!mem.record_task("记住我的密码是123456"));
        assert!(mem.record_task("整理今天会议纪要"));
        assert_eq!(mem.tasks, vec!["整理今天会议纪要"]);

        // Empty ciphertext is rejected cleanly without UB; empty plaintext round-trips safely.
        assert!(dpapi_unprotect(&[]).is_err());
        let protected_empty = dpapi_protect(&[]).unwrap();
        assert!(dpapi_unprotect(&protected_empty).unwrap().is_empty());

        // Oversized memory file is rejected cleanly.
        let temp = std::env::temp_dir().join(format!("stardive-sh-mem-{}", std::process::id()));
        let _ = fs::remove_dir_all(&temp);
        fs::create_dir_all(temp.join(".stardive")).unwrap();
        let huge = vec![0u8; MAX_DPAPI_MEMORY_BYTES as usize + 16];
        fs::write(temp.join(".stardive").join("memory-ark.bin"), huge).unwrap();
        assert!(load_dpapi_memory(&temp, "ark").is_err());
        let _ = fs::remove_dir_all(&temp);
    }

    #[test]
    fn resolve_windows_asr_model_validates_supported_specs() {
        assert_eq!(resolve_windows_asr_model(&json!({})).unwrap(), "sensevoice:small");
        assert_eq!(
            resolve_windows_asr_model(&json!({"asrModel": "qwen3-asr:0.6b"})).unwrap(),
            "qwen3-asr:0.6b"
        );
        assert_eq!(
            resolve_windows_asr_model(&json!({"asrModel": "qwen3-asr:1.7b"})).unwrap(),
            "qwen3-asr:1.7b"
        );
        assert!(resolve_windows_asr_model(&json!({"asrModel": "evil:model"})).is_err());
    }

    #[test]
    fn drain_live_stop_ack_consumes_matching_off_state_and_times_out_cleanly() {
        use freefall_client_core::fakes;
        use freefall_client_core::transport::{Transport, mem_pair};

        let (backends, _) = fakes::backends(None);
        let (end, mut peer) = mem_pair();
        let mut client = Client::new(ClientConfig::new("stardive-windows/0.1"), end, backends);

        peer.send_text(r#"{"type":"live.transcript","data":{"role":"agent","text":"tail"}}"#.into())
            .unwrap();
        peer.send_text(r#"{"type":"live.state","data":{"on":false}}"#.into())
            .unwrap();
        assert!(drain_live_stop_ack(&mut client, Duration::from_millis(200)));

        // Without an ack, drain returns false so caller drops the stale session.
        assert!(!drain_live_stop_ack(&mut client, Duration::from_millis(40)));
    }
}

#[test]
fn spoken_authority_is_final_exact_and_bound_to_fresh_microphone_audio() {
    let mut tr: freefall_client_core::protocol::brain::LiveTranscript = serde_json::from_value(
        json!({"role":"user","text":"确认","final":true,"confirm_id":"local-c1","audio_seq":50}),
    )
    .unwrap();
    let decide = |t: &freefall_client_core::protocol::brain::LiveTranscript| spoken_decision(t, "local-c1", 30, 70);
    assert_eq!(decide(&tr), Some(true));
    tr.text = "取消".into();
    assert_eq!(decide(&tr), Some(false));
    tr.text = "不确认".into();
    assert_eq!(decide(&tr), None);
    tr.text = "确认".into();
    for seq in [None, Some(30), Some(71)] {
        tr.audio_seq = seq;
        assert_eq!(decide(&tr), None);
    }
    tr.audio_seq = Some(50);
    tr.role = Speaker::Agent;
    assert_eq!(decide(&tr), None);
    tr.role = Speaker::User;
    tr.is_final = Some(false);
    assert_eq!(decide(&tr), None);
    tr.is_final = Some(true);
    tr.confirm_id = Some("old".into());
    assert_eq!(decide(&tr), None);
}
