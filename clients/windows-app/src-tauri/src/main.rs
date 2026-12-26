#![windows_subsystem = "windows"]

mod brain_manager;
mod desktop_enum;
mod island;
mod journal;
mod session_host;
mod voice_shortcut;

use freefall_windows::draw as native_draw;
use freefall_windows::win::audio as native_audio;
use freefall_windows::win::overlay as native_overlay;

use serde_json::{Value, json};
use std::{
    collections::VecDeque,
    io::{BufRead, BufReader, Write},
    os::windows::io::AsRawHandle,
    os::windows::process::CommandExt,
    path::PathBuf,
    process::{Child, ChildStdin, Command, Stdio},
    sync::atomic::{AtomicBool, AtomicU64, Ordering},
    sync::{Arc, Condvar, Mutex},
    time::Duration,
};
use tauri::{AppHandle, Emitter, Manager, PhysicalPosition, WebviewWindow};
use tauri_plugin_global_shortcut::{GlobalShortcutExt, ShortcutState};

#[derive(Default)]
struct Running(Mutex<Option<ChildStdin>>);

// Covers island-side microphone acquisition before a native session starts.
// Like the session host, this flag lives for one application process only.
#[derive(Default)]
struct IslandActivity(AtomicBool);

#[tauri::command]
fn island_activity(app: AppHandle, window: WebviewWindow, active: Option<bool>) -> Result<bool, String> {
    let activity = app.state::<IslandActivity>();
    match (window.label(), active) {
        ("island", Some(value)) => activity.0.store(value, Ordering::Release),
        ("main", None) => {}
        _ => return Err("拒绝请求".into()),
    }
    Ok(activity.0.load(Ordering::Acquire) || app.state::<session_host::SessionHost>().is_busy())
}

#[derive(Default)]
struct ActiveChild(Mutex<Option<u32>>);

impl ActiveChild {
    fn set(&self, pid: u32) {
        let mut guard = self.0.lock().unwrap_or_else(|e| e.into_inner());
        *guard = Some(pid);
    }

    fn clear_if(&self, pid: u32) {
        let mut guard = self.0.lock().unwrap_or_else(|e| e.into_inner());
        if *guard == Some(pid) {
            *guard = None;
        }
    }

    /// Last-resort kill used only when `Running.0` is stuck behind a full 4 KB pipe
    /// on a hung child during `stop()`, breaking the pipe so the control writer unblocks.
    fn terminate_if_running(&self) {
        let pid = self.0.lock().unwrap_or_else(|e| e.into_inner()).take();
        let Some(pid) = pid else { return };
        use windows::Win32::{
            Foundation::CloseHandle,
            System::Threading::{OpenProcess, PROCESS_TERMINATE, TerminateProcess},
        };
        // SAFETY: terminates only the bridge child PID spawned by this process.
        unsafe {
            if let Ok(proc_h) = OpenProcess(PROCESS_TERMINATE, false, pid) {
                let _ = TerminateProcess(proc_h, 2);
                let _ = CloseHandle(proc_h);
            }
        }
    }
}

/// Process-lifetime Windows Job Object configured with
/// `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK` so
/// managed bridge/service/client child trees exit automatically if
/// `StarDiveDesktop.exe` crashes or exits, while third-party user apps,
/// browsers, and installers can break away via `CREATE_BREAKAWAY_FROM_JOB`.
pub(crate) struct ChildJob(windows::Win32::Foundation::HANDLE);

// SAFETY: Win32 Job Object HANDLEs are thread-safe kernel objects.
unsafe impl Send for ChildJob {}
unsafe impl Sync for ChildJob {}

impl ChildJob {
    pub(crate) fn create() -> Option<Self> {
        use windows::Win32::{
            Foundation::CloseHandle,
            System::JobObjects::{
                CreateJobObjectW, JOB_OBJECT_LIMIT_BREAKAWAY_OK, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
                JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JobObjectExtendedLimitInformation, SetInformationJobObject,
            },
        };
        use windows::core::PCWSTR;
        // SAFETY: creates an unnamed kernel job object owned by `ChildJob`.
        unsafe {
            let job = CreateJobObjectW(None, PCWSTR::null()).ok()?;
            let mut info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
            info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK;
            if SetInformationJobObject(
                job,
                JobObjectExtendedLimitInformation,
                (&info as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast(),
                std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            )
            .is_err()
            {
                let _ = CloseHandle(job);
                return None;
            }
            Some(Self(job))
        }
    }

    pub(crate) fn assign(&self, child: &Child) -> Result<(), i32> {
        use windows::Win32::{Foundation::HANDLE, System::JobObjects::AssignProcessToJobObject};
        let proc_handle = HANDLE(child.as_raw_handle());
        // SAFETY: `self.0` is a valid job handle and `proc_handle` is alive for `child`.
        unsafe { AssignProcessToJobObject(self.0, proc_handle).map_err(|e| e.code().0) }
    }
}

impl Drop for ChildJob {
    fn drop(&mut self) {
        if !self.0.is_invalid() {
            // SAFETY: owns the handle created in `create()`.
            unsafe {
                let _ = windows::Win32::Foundation::CloseHandle(self.0);
            }
        }
    }
}

struct ChildJobState(Option<Arc<ChildJob>>);

/// Tracks the active `local-live` stream ID when `bridge.py` owns the on-device
/// continuous transcription session (keeping raw audio strictly local).
#[derive(Clone, Default)]
struct BridgeLiveStream(Arc<Mutex<Option<String>>>);

impl BridgeLiveStream {
    fn set(&self, stream: String) {
        let mut guard = self.0.lock().unwrap_or_else(|e| e.into_inner());
        *guard = Some(stream);
    }

    fn matches(&self, stream: &str) -> bool {
        self.0.lock().unwrap_or_else(|e| e.into_inner()).as_deref() == Some(stream)
    }

    fn clear_if(&self, stream: &str) {
        let mut guard = self.0.lock().unwrap_or_else(|e| e.into_inner());
        if guard.as_deref() == Some(stream) {
            *guard = None;
        }
    }

    fn clear(&self) {
        let mut guard = self.0.lock().unwrap_or_else(|e| e.into_inner());
        *guard = None;
    }
}

const BRIDGE_AUDIO_QUEUE_CAP: usize = 12;

fn encode_base64_standard(input: &[u8]) -> String {
    const TABLE: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity(input.len().div_ceil(3) * 4);
    for chunk in input.chunks(3) {
        let b0 = chunk[0] as u32;
        let b1 = if chunk.len() > 1 { chunk[1] as u32 } else { 0 };
        let b2 = if chunk.len() > 2 { chunk[2] as u32 } else { 0 };
        let n = (b0 << 16) | (b1 << 8) | b2;
        out.push(TABLE[((n >> 18) & 0x3F) as usize] as char);
        out.push(TABLE[((n >> 12) & 0x3F) as usize] as char);
        out.push(if chunk.len() > 1 {
            TABLE[((n >> 6) & 0x3F) as usize] as char
        } else {
            '='
        });
        out.push(if chunk.len() > 2 {
            TABLE[(n & 0x3F) as usize] as char
        } else {
            '='
        });
    }
    out
}

#[derive(Default)]
struct BridgeAudioQueue {
    stream_id: Option<String>,
    pending_pcm: Vec<u8>,
    frames: VecDeque<(u64, String, String)>,
    dropped: u64,
    generation: u64,
    closed: bool,
}

impl BridgeAudioQueue {
    /// Accumulate 20 ms (`960 B`) PCM16LE slices into exact `PACKET_BYTES` (`2048 B`)
    /// chunks encoded as 2732-char base64 JSON lines for `bridge.py` / `windows_ui.py`.
    fn push_pcm(&mut self, stream: &str, pcm: &[u8]) -> usize {
        if self.closed || pcm.is_empty() {
            return 0;
        }
        if self.stream_id.as_deref() != Some(stream) {
            self.stream_id = Some(stream.to_string());
            self.pending_pcm.clear();
        }
        self.pending_pcm.extend_from_slice(pcm);
        let mut emitted = 0usize;
        while self.pending_pcm.len() >= freefall_windows::audio::PACKET_BYTES {
            let chunk: Vec<u8> = self
                .pending_pcm
                .drain(..freefall_windows::audio::PACKET_BYTES)
                .collect();
            let b64 = encode_base64_standard(&chunk);
            while self.frames.len() >= BRIDGE_AUDIO_QUEUE_CAP {
                self.frames.pop_front();
                self.dropped = self.dropped.saturating_add(1);
            }
            let gen_id = self.generation;
            self.frames.push_back((
                gen_id,
                stream.to_string(),
                json!({"stream": stream, "pcm": b64}).to_string(),
            ));
            emitted += 1;
        }
        emitted
    }

    fn clear_and_take_dropped(&mut self) -> u64 {
        self.generation = self.generation.wrapping_add(1);
        self.pending_pcm.fill(0);
        self.pending_pcm.clear();
        self.stream_id = None;
        self.frames.clear();
        std::mem::replace(&mut self.dropped, 0)
    }
}

/// Worker loop shared between production (`BridgeAudioForwarder`) and offline unit tests.
/// Intentionally does NOT gate on `NativeMicGate.open`: native WASAPI already checks its
/// gate before enqueuing, whereas WebView `getUserMedia` fallback (`invoke("live_pcm")`)
/// runs with `NativeMicGate.open == false` and must still reach `bridge.py`.
fn run_bridge_audio_worker<F>(
    queue: Arc<(Mutex<BridgeAudioQueue>, Condvar)>,
    bridge_live: BridgeLiveStream,
    mut write_line: F,
) where
    F: FnMut(&str),
{
    let (lock, cv) = &*queue;
    loop {
        let item = {
            let mut q = lock.lock().unwrap_or_else(|e| e.into_inner());
            while q.frames.is_empty() && !q.closed {
                q = cv.wait(q).unwrap_or_else(|e| e.into_inner());
            }
            if q.closed {
                return;
            }
            q.frames
                .pop_front()
                .map(|(gen_id, stream_id, line)| (gen_id, q.generation, stream_id, line))
        };
        let Some((frame_gen, cur_gen, frame_stream, line)) = item else {
            continue;
        };
        if frame_gen != cur_gen || !bridge_live.matches(&frame_stream) {
            continue;
        }
        write_line(&line);
    }
}

/// Non-blocking bounded PCM forwarder for on-device `local-live` bridge runs so
/// the WASAPI capture thread never blocks on the 4 KB bridge stdin pipe.
struct BridgeAudioForwarder {
    queue: Arc<(Mutex<BridgeAudioQueue>, Condvar)>,
    worker: Mutex<Option<std::thread::JoinHandle<()>>>,
}

impl Default for BridgeAudioForwarder {
    fn default() -> Self {
        Self {
            queue: Arc::new((Mutex::new(BridgeAudioQueue::default()), Condvar::new())),
            worker: Mutex::new(None),
        }
    }
}

impl BridgeAudioForwarder {
    fn ensure_worker(&self, app: &AppHandle) {
        let mut w = self.worker.lock().unwrap_or_else(|e| e.into_inner());
        if w.is_some() {
            return;
        }
        let queue = Arc::clone(&self.queue);
        let bridge_live = app.state::<BridgeLiveStream>().inner().clone();
        let app = app.clone();
        if let Ok(handle) = std::thread::Builder::new()
            .name("stardive-bridge-audio-writer".into())
            .spawn(move || {
                run_bridge_audio_worker(queue, bridge_live, move |line| {
                    let running = app.state::<Running>();
                    let mut lock = running.0.lock().unwrap_or_else(|e| e.into_inner());
                    if let Some(pipe) = lock.as_mut()
                        && let Err(err) = writeln!(pipe, "{line}").and_then(|()| pipe.flush())
                    {
                        log_bridge_note("WARNING", "audio_pipe_write", None, err.raw_os_error(), None);
                    }
                });
            })
        {
            *w = Some(handle);
        }
    }

    fn push_pcm20ms(&self, app: &AppHandle, stream: &str, pcm: &[u8]) {
        self.ensure_worker(app);
        let (lock, cv) = &*self.queue;
        let mut q = lock.lock().unwrap_or_else(|e| e.into_inner());
        if q.push_pcm(stream, pcm) > 0 {
            cv.notify_one();
        }
    }

    fn clear(&self) {
        let (lock, cv) = &*self.queue;
        let dropped = {
            let mut q = lock.lock().unwrap_or_else(|e| e.into_inner());
            let d = q.clear_and_take_dropped();
            cv.notify_all();
            d
        };
        if dropped > 0 {
            log_bridge_note("WARNING", "audio_pipe_dropped", None, None, Some(dropped as i64));
        }
    }

    fn shutdown(&self) {
        let (lock, cv) = &*self.queue;
        {
            let mut q = lock.lock().unwrap_or_else(|e| e.into_inner());
            q.closed = true;
            let _ = q.clear_and_take_dropped();
            cv.notify_all();
        }
        if let Ok(mut w) = self.worker.lock()
            && let Some(handle) = w.take()
        {
            let _ = handle.join();
        }
    }
}

impl Drop for BridgeAudioForwarder {
    fn drop(&mut self) {
        self.shutdown();
    }
}

/// Returns true when a `live` request must stay on the on-device `bridge.py`
/// offline transcription path instead of streaming raw audio over `SessionHost`.
fn live_uses_bridge(req: &Value) -> bool {
    req["speech"].as_str().map(str::trim) == Some("local-live")
}

/// RAII guard ensuring `Running.0`, `ActiveChild`, and any `local-live` bridge
/// stream slot are always cleared even if `execute()` returns early or unwinds.
struct RunningSlotGuard<'a> {
    runtime: &'a Running,
    active_child: &'a ActiveChild,
    bridge_live: &'a BridgeLiveStream,
    audio_fwd: &'a BridgeAudioForwarder,
    pid: Option<u32>,
    live_stream: Option<String>,
}

impl Drop for RunningSlotGuard<'_> {
    fn drop(&mut self) {
        if let Some(ref stream) = self.live_stream {
            self.bridge_live.clear_if(stream);
            self.audio_fwd.clear();
        }
        if let Some(pid) = self.pid {
            self.runtime.0.lock().unwrap_or_else(|e| e.into_inner()).take();
            self.active_child.clear_if(pid);
        }
    }
}

#[derive(Default)]
struct NativeMicGate {
    open: Arc<AtomicBool>,
    stream: Mutex<Option<String>>,
}

static ASR_INSTALL: Mutex<()> = Mutex::new(());
static UPDATE_DOWNLOAD: Mutex<()> = Mutex::new(());

// Compiled with the shell. A webview or a runtime environment cannot select the edition.
#[tauri::command]
fn official_build() -> bool {
    option_env!("STARDIVE_EDITION").is_some_and(|v| v.trim().eq_ignore_ascii_case("official"))
}

fn key_operation(op: &str) -> bool {
    matches!(
        op.split_once('_'),
        Some((
            "ark" | "deepseek" | "bailian" | "openai" | "anthropic" | "gemini" | "openrouter" | "openai-compatible",
            "status" | "save" | "verify" | "remove"
        ))
    )
}

fn set_window_capture_excluded(window: &WebviewWindow, exclude: bool) -> bool {
    use windows::Win32::{
        Foundation::HWND,
        UI::WindowsAndMessaging::{SetWindowDisplayAffinity, WDA_EXCLUDEFROMCAPTURE, WDA_NONE},
    };
    let Ok(raw) = window.hwnd() else {
        return false;
    };
    let affinity = if exclude { WDA_EXCLUDEFROMCAPTURE } else { WDA_NONE };
    unsafe { SetWindowDisplayAffinity(HWND(raw.0), affinity).is_ok() }
}

// 设置页和悬浮窗都可能在 setup 注册原生浮层前发来偏好。
#[derive(Default)]
struct OverlayVisibility(AtomicBool);

fn apply_overlay_visibility(app: &AppHandle, visible_to_model: bool) {
    app.state::<OverlayVisibility>()
        .0
        .store(visible_to_model, Ordering::Release);
    sync_overlay_visibility(app);
}

/// Apply capture visibility to StarDive's floating island and native DirectComposition overlay.
/// The Settings (`main`) window intentionally remains capturable for feedback screenshots
/// and remote desktop / streaming sessions.
fn sync_overlay_visibility(app: &AppHandle) -> bool {
    let Some(overlay) = app.try_state::<native_overlay::NativeOverlayService>() else {
        return false;
    };
    let exclude = !app.state::<OverlayVisibility>().0.load(Ordering::Acquire);
    let mut ok = true;
    if let Some(main) = app.get_webview_window("main") {
        ok &= set_window_capture_excluded(&main, false);
    }
    if let Some(island) = app.get_webview_window("island") {
        ok &= set_window_capture_excluded(&island, exclude);
    }
    if let Some(pinned) = app.get_webview_window("pinned") {
        ok &= set_window_capture_excluded(&pinned, exclude);
    }
    overlay.set_exclude_capture(exclude);
    ok
}

fn clear_overlay(app: &AppHandle) {
    if let Some(overlay) = app.try_state::<native_overlay::NativeOverlayService>() {
        overlay.clear();
    }
}

#[tauri::command]
fn set_overlay_visible(app: AppHandle, window: WebviewWindow, visible: bool) -> Result<bool, String> {
    if !matches!(window.label(), "main" | "island") {
        return Err("拒绝请求".into());
    }
    apply_overlay_visibility(&app, visible);
    Ok(visible)
}

#[tauri::command]
fn set_voice_shortcut(window: WebviewWindow, spec: String) -> Result<String, String> {
    if !matches!(window.label(), "main" | "island") {
        return Err("拒绝请求".into());
    }
    voice_shortcut::set_binding(&spec)
}

#[tauri::command]
fn set_voice_shortcut_suspended(window: WebviewWindow, suspended: bool) -> Result<(), String> {
    if window.label() != "main" {
        return Err("拒绝请求".into());
    }
    voice_shortcut::set_suspended(suspended);
    Ok(())
}

fn show(app: &AppHandle, label: &str) {
    app.state::<island::FocusTracker>().observe_foreground();
    if let Some(window) = app.get_webview_window(label) {
        if label == "island" {
            island::set_no_activate(&window, false);
        }
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
    }
}

static BRIDGE_LOG_LOCK: Mutex<()> = Mutex::new(());

fn service_home_dir() -> Option<PathBuf> {
    Some(
        PathBuf::from(std::env::var_os("LOCALAPPDATA")?)
            .join("StarDiveIslandTest007")
            .join("Service"),
    )
}

const CREATE_NO_WINDOW: u32 = 0x0800_0000;
const CREATE_BREAKAWAY_FROM_JOB: u32 = 0x0100_0000;
const ERROR_ACCESS_DENIED: i32 = 5;

fn spawn_breakaway_with<T, F>(base_flags: u32, mut attempt: F) -> std::io::Result<T>
where
    F: FnMut(u32) -> std::io::Result<T>,
{
    match attempt(base_flags | CREATE_BREAKAWAY_FROM_JOB) {
        Err(err) if err.raw_os_error() == Some(ERROR_ACCESS_DENIED) => attempt(base_flags),
        other => other,
    }
}

fn spawn_breakaway(cmd: &mut Command, base_flags: u32) -> std::io::Result<Child> {
    spawn_breakaway_with(base_flags, |flags| cmd.creation_flags(flags).spawn())
}

fn system32_exe(name: &str) -> PathBuf {
    PathBuf::from(std::env::var_os("SystemRoot").unwrap_or_else(|| "C:\\Windows".into()))
        .join("System32")
        .join(name)
}

fn sanitize_log_token(raw: &str) -> String {
    let cleaned: String = raw
        .chars()
        .filter(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '-' | '.'))
        .take(40)
        .collect();
    if cleaned.is_empty() { "unknown".into() } else { cleaned }
}

fn append_bridge_log_line(line: &str) {
    let Some(home) = service_home_dir() else { return };
    let _guard = BRIDGE_LOG_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let dir = home.join(".stardive").join("logs");
    if std::fs::create_dir_all(&dir).is_err() {
        return;
    }
    let log = dir.join("desktop-bridge.log");
    if let Ok(meta) = std::fs::metadata(&log)
        && meta.len() > 262_144
    {
        let backup = dir.join("desktop-bridge.1.log");
        let _ = std::fs::remove_file(&backup);
        let _ = std::fs::rename(&log, &backup);
    }
    if let Ok(mut file) = std::fs::OpenOptions::new().create(true).append(true).open(&log) {
        let _ = writeln!(file, "{line}");
    }
}

pub(crate) fn log_bridge_note(level: &str, stage: &str, op: Option<&str>, os_err: Option<i32>, code: Option<i64>) {
    let mut parts = vec![format!("{level} stardive {}", sanitize_log_token(stage))];
    if let Some(op) = op {
        parts.push(format!("op={}", sanitize_log_token(op)));
    }
    if let Some(err) = os_err {
        parts.push(format!("os_err={err}"));
    }
    if let Some(c) = code {
        parts.push(format!("code={c}"));
    }
    append_bridge_log_line(&parts.join(" "));
}

pub(crate) fn log_bridge_error(stage: &str, op: Option<&str>, os_err: Option<i32>, exit_code: Option<i32>) {
    log_bridge_note("ERROR", stage, op, os_err, exit_code.map(i64::from));
}

fn notify(app: &AppHandle, msg: Value) {
    let line = msg.to_string();
    let running = app.state::<Running>();
    let mut lock = running.0.lock().unwrap_or_else(|e| e.into_inner());
    if let Some(pipe) = lock.as_mut()
        && let Err(err) = writeln!(pipe, "{line}").and_then(|()| pipe.flush())
    {
        log_bridge_note("WARNING", "control_pipe_write", None, err.raw_os_error(), None);
    }
}

fn notify_stop(app: &AppHandle) {
    let payload = json!({"stop": true}).to_string();
    let running = app.state::<Running>();
    let deadline = std::time::Instant::now() + Duration::from_millis(150);
    loop {
        match running.0.try_lock() {
            Ok(mut lock) => {
                if let Some(pipe) = lock.as_mut()
                    && let Err(err) = writeln!(pipe, "{payload}").and_then(|()| pipe.flush())
                {
                    log_bridge_note("WARNING", "stop_pipe_write", None, err.raw_os_error(), None);
                }
                return;
            }
            Err(std::sync::TryLockError::Poisoned(e)) => {
                let mut lock = e.into_inner();
                if let Some(pipe) = lock.as_mut() {
                    let _ = writeln!(pipe, "{payload}").and_then(|()| pipe.flush());
                }
                return;
            }
            Err(std::sync::TryLockError::WouldBlock) => {
                if std::time::Instant::now() >= deadline {
                    // The control writer is blocked on a full 4 KB pipe to a hung child.
                    // Terminate the child so the pipe breaks immediately without freezing the UI thread.
                    log_bridge_note("WARNING", "stop_pipe_stalled_kill", None, None, None);
                    app.state::<ActiveChild>().terminate_if_running();
                    return;
                }
                std::thread::sleep(Duration::from_millis(10));
            }
        }
    }
}

static SHUTTING_DOWN: AtomicBool = AtomicBool::new(false);

fn stop(app: &AppHandle) {
    // Gate new samples and signal stops immediately without blocking the main UI thread.
    // Joining WASAPI capture/loopback threads or writing to a stalled bridge pipe on the
    // main UI thread can AB-BA deadlock against cross-thread WebView/Win32 dispatches.
    app.state::<NativeMicGate>().open.store(false, Ordering::Release);
    app.state::<BridgeAudioForwarder>().clear();
    app.state::<BridgeLiveStream>().clear();
    app.state::<session_host::SessionHost>().stop_active();
    let _ = app.emit_to("island", "confirm_dismiss", json!({}));
    let _ = app.emit_to("island", "ui_surface_escape", json!({}));
    let _ = app.emit_to("pinned", "ui_surface_escape", json!({}));
    let _ = app.emit("cancel", ());
    clear_overlay(app);
    let bg = app.clone();
    let _ = std::thread::Builder::new().name("stardive-stop".into()).spawn(move || {
        bg.state::<native_audio::NativeAudioService>().stop(None);
        notify_stop(&bg);
    });
}

/// Ordered, idempotent desktop exit sequence (runs synchronously on a worker
/// thread or during process exit):
/// 1. Cancel any in-flight 30 s resident Brain startup wait lock-free;
/// 2. Gate mic, clear bridge queues/streams, stop active session, stop native audio,
///    and synchronously break any stalled 4 KB bridge pipe via `notify_stop`;
/// 3. Join the bridge audio writer thread;
/// 4. Join the Rust `SessionHost` worker thread;
/// 5. Stop the resident Python Brain cleanly.
fn shutdown_app_services(app: &AppHandle) {
    app.state::<brain_manager::BrainManager>().request_shutdown();
    app.state::<NativeMicGate>().open.store(false, Ordering::Release);
    app.state::<BridgeAudioForwarder>().clear();
    app.state::<BridgeLiveStream>().clear();
    app.state::<session_host::SessionHost>().stop_active();
    let _ = app.emit_to("island", "confirm_dismiss", json!({}));
    let _ = app.emit("cancel", ());
    clear_overlay(app);
    app.state::<native_audio::NativeAudioService>().stop(None);
    notify_stop(app);
    app.state::<BridgeAudioForwarder>().shutdown();
    app.state::<session_host::SessionHost>().shutdown();
    app.state::<brain_manager::BrainManager>().shutdown();
}

fn begin_quit(app: &AppHandle) {
    if SHUTTING_DOWN.swap(true, Ordering::AcqRel) {
        return;
    }
    // Immediately abort any 30 s resident Brain startup wait and gate UI/audio
    // before handing blocking joins off the main UI thread.
    app.state::<brain_manager::BrainManager>().request_shutdown();
    app.state::<NativeMicGate>().open.store(false, Ordering::Release);
    app.state::<BridgeAudioForwarder>().clear();
    app.state::<BridgeLiveStream>().clear();
    app.state::<session_host::SessionHost>().stop_active();
    let _ = app.emit_to("island", "confirm_dismiss", json!({}));
    let _ = app.emit("cancel", ());
    clear_overlay(app);
    let bg = app.clone();
    let _ = std::thread::Builder::new().name("stardive-quit".into()).spawn(move || {
        // Hard failsafe: never leave a zombie unresponsive window if a Win32/OS call stalls.
        let _ = std::thread::Builder::new()
            .name("stardive-quit-watchdog".into())
            .spawn(|| {
                std::thread::sleep(Duration::from_millis(3500));
                std::process::exit(0);
            });
        shutdown_app_services(&bg);
        bg.exit(0);
    });
}

fn panel_inner(app: AppHandle, action: &str) -> Result<(), String> {
    match action {
        "stop" => stop(&app),
        "cancel-login" => notify(&app, json!({"cancel_login":true})),
        "settings" => show(&app, "main"),
        "voice-settings" => {
            show(&app, "main");
            let _ = app.emit_to("main", "voice-settings", ());
        }
        "history" => {
            show(&app, "main");
            let _ = app.emit_to("main", "open-history", ());
        }
        "check-update" => {
            show(&app, "main");
            let _ = app.emit_to("main", "open-update", ());
        }
        "input" => {
            show(&app, "island");
            let _ = app.emit_to("island", "input", ());
        }
        "hide" => {
            let _ = app.emit_to("main", "cancel-recording", ());
            if let Some(main_win) = app.get_webview_window("main") {
                let _ = main_win.hide();
            }
            app.state::<island::FocusTracker>().restore_external_focus(None);
        }
        "dismiss-latest" => app.state::<session_host::SessionHost>().dismiss_ink(true),
        "clear" | "dismiss-ink" | "fade" => {
            if action != "fade" {
                clear_overlay(&app);
            }
            if action == "dismiss-ink" {
                app.state::<session_host::SessionHost>().dismiss_ink(false);
                notify(&app, json!({"action":"clear"}));
            }
        }
        "quit" => {
            begin_quit(&app);
        }
        _ => return Err("未知命令".into()),
    }
    Ok(())
}

#[tauri::command]
fn panel(app: AppHandle, window: WebviewWindow, action: &str) -> Result<(), String> {
    if !matches!(window.label(), "main" | "island") {
        return Err("拒绝请求".into());
    }
    panel_inner(app, action)
}

#[tauri::command]
fn confirm_reply(app: AppHandle, window: WebviewWindow, confirm_id: String, approved: bool) -> Result<(), String> {
    if window.label() != "island" || confirm_id.is_empty() || confirm_id.len() > 128 {
        return Err("拒绝请求".into());
    }
    app.state::<session_host::SessionHost>()
        .reply_confirm(confirm_id, approved)
}

#[tauri::command]
fn ui_action(
    app: AppHandle,
    window: WebviewWindow,
    surface_id: String,
    action: String,
    epoch: Option<u64>,
    context: Option<serde_json::Map<String, Value>>,
) -> Result<(), String> {
    if !matches!(window.label(), "island" | "pinned")
        || surface_id.is_empty()
        || surface_id.len() > 64
        || action.is_empty()
        || action.len() > 64
    {
        return Err("拒绝请求".into());
    }
    app.state::<session_host::SessionHost>()
        .send_ui_action(freefall_client_core::protocol::UiAction {
            surface_id,
            action,
            epoch,
            context,
        })
}

#[tauri::command]
fn answer_insert(app: AppHandle, window: WebviewWindow, text: String) -> Result<(), String> {
    if !matches!(window.label(), "island" | "pinned") || text.trim().is_empty() || text.chars().count() > 2000 {
        return Err("拒绝请求".into());
    }
    app.state::<session_host::SessionHost>().send_answer_insert(text)
}

#[tauri::command]
fn island_resize(window: WebviewWindow, height: u32) -> Result<(), String> {
    if window.label() != "island" {
        return Err("拒绝请求".into());
    }
    let clamped = height.clamp(82, 360) as f64;
    let _ = window.set_size(tauri::LogicalSize::new(540.0, clamped));
    Ok(())
}

#[tauri::command]
fn pinned_layout(window: WebviewWindow, visible: bool, height: u32) -> Result<(), String> {
    if window.label() != "pinned" {
        return Err("拒绝请求".into());
    }
    if !visible {
        let _ = window.hide();
        return Ok(());
    }
    let was_visible = window.is_visible().unwrap_or(false);
    let clamped = height.clamp(68, 420) as f64;
    let _ = window.set_size(tauri::LogicalSize::new(320.0, clamped));
    if !was_visible {
        if let Ok(Some(m)) = window.primary_monitor() {
            let scale = m.scale_factor();
            let width_px = (320.0 * scale).round() as i32;
            let margin_x = (16.0 * scale).round() as i32;
            let margin_y = (14.0 * scale).round() as i32;
            let _ = window.set_position(PhysicalPosition::new(
                m.position().x + m.size().width as i32 - width_px - margin_x,
                m.position().y + margin_y,
            ));
        }
        island::set_no_activate(&window, true);
        let _ = window.show();
    }
    Ok(())
}

fn open_bridge_stderr(home: &std::path::Path) -> Stdio {
    let _guard = BRIDGE_LOG_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let dir = home.join(".stardive").join("logs");
    if std::fs::create_dir_all(&dir).is_err() {
        return Stdio::null();
    }
    let log = dir.join("desktop-bridge.log");
    if let Ok(meta) = std::fs::metadata(&log)
        && meta.len() > 262_144
    {
        let backup = dir.join("desktop-bridge.1.log");
        let _ = std::fs::remove_file(&backup);
        let _ = std::fs::rename(&log, &backup);
    }
    match std::fs::OpenOptions::new().create(true).append(true).open(&log) {
        Ok(file) => Stdio::from(file),
        Err(_) => Stdio::null(),
    }
}

fn launch(root: &std::path::Path, use_boot: bool) -> Result<Command, String> {
    let home = PathBuf::from(std::env::var_os("LOCALAPPDATA").ok_or("无法确定本机用户目录")?)
        .join("StarDiveIslandTest007")
        .join("Service");
    std::fs::create_dir_all(&home).map_err(|_| "无法打开账号目录")?;
    let mut cmd = Command::new(root.join("brain/python/python.exe"));
    for (key, _) in std::env::vars_os() {
        let name = key.to_string_lossy().to_ascii_uppercase();
        if ["STARDIVE_", "FREEFALL_", "SEEDDIVE_", "RAIXIS_", "PYTHON"]
            .iter()
            .any(|s| name.starts_with(s))
            || name.ends_with("_BASE_URL")
            || name.ends_with("_API_KEY")
            || name == "BROWSER"
        {
            cmd.env_remove(key);
        }
    }
    if official_build() {
        cmd.env("STARDIVE_EDITION", "official");
    }
    let mut args = vec!["-I", "-B", "-X", "utf8", "-u"];
    if use_boot && root.join("brain/boot.py").is_file() {
        args.push("brain/boot.py");
    }
    args.push("bridge.py");
    cmd.current_dir(root)
        .args(args)
        .env("STARDIVE_DESKTOP_UI", "1")
        .env("HOME", &home)
        .env("USERPROFILE", &home)
        .creation_flags(0x08000000)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(open_bridge_stderr(&home));
    if let Some(profile) = std::env::var_os("USERPROFILE") {
        cmd.env(
            "STARDIVE_BLURT_ASR",
            PathBuf::from(profile).join(".blurt/models/qwen3-asr-0.6b-int8"),
        );
    }
    Ok(cmd)
}

fn execute(app: AppHandle, mut req: Value) -> Result<Value, String> {
    if let Some(fields) = req.as_object_mut() {
        fields.remove("_previous");
    }
    let operation = req["op"].clone();
    let op = operation.as_str().ok_or("缺少操作")?;
    if op == "screens" {
        return desktop_enum::screens_json();
    }
    if op == "apps" {
        return desktop_enum::apps_json();
    }
    if op == "task" {
        if app.state::<Running>().0.lock().is_ok_and(|l| l.is_some()) {
            return Err("请先停止当前任务".into());
        }
        if req["provider"].as_str().unwrap_or("raixis") == "raixis"
            && app
                .state::<session_host::SessionHost>()
                .cached_raixis_profile()
                .is_none_or(|p| !p.signed)
            && let Ok(val) = execute(app.clone(), json!({"op": "whoami"}))
        {
            app.state::<session_host::SessionHost>()
                .update_raixis_profile(Some(session_host::RaixisProfile::from_bridge_value(&val)));
        }
        // Re-check after `whoami` to close the TOCTOU window with a concurrent `local-live` start.
        if app.state::<Running>().0.lock().is_ok_and(|l| l.is_some()) {
            return Err("请先停止当前任务".into());
        }
        return app.state::<session_host::SessionHost>().run_task(app.clone(), req);
    }
    if op == "live" && !live_uses_bridge(&req) {
        if app.state::<Running>().0.lock().is_ok_and(|l| l.is_some()) {
            return Err("请先停止当前任务".into());
        }
        if req["provider"].as_str().unwrap_or("raixis") == "raixis"
            && app
                .state::<session_host::SessionHost>()
                .cached_raixis_profile()
                .is_none_or(|p| !p.signed)
        {
            let val = execute(app.clone(), json!({"op": "whoami"}))?;
            app.state::<session_host::SessionHost>()
                .update_raixis_profile(Some(session_host::RaixisProfile::from_bridge_value(&val)));
        }
        // Re-check after `whoami` to close the TOCTOU window with a concurrent `local-live` start.
        if app.state::<Running>().0.lock().is_ok_and(|l| l.is_some()) {
            return Err("请先停止当前任务".into());
        }
        return app.state::<session_host::SessionHost>().run_live(app.clone(), req);
    }
    let key_op = key_operation(op);
    let _download = if op == "asr_model" && req["action"] == "install" {
        Some(ASR_INSTALL.try_lock().map_err(|_| "已有模型正在下载")?)
    } else {
        None
    };
    let _update_dl = if op == "update_download" {
        Some(UPDATE_DOWNLOAD.try_lock().map_err(|_| "已有更新安装包正在下载")?)
    } else {
        None
    };
    if !matches!(
        op,
        "screens"
            | "apps"
            | "memory"
            | "notes"
            | "speaker"
            | "login"
            | "logout"
            | "whoami"
            | "recharge"
            | "task"
            | "live"
            | "voice"
            | "voice_profile"
            | "asr_model"
            | "version_info"
            | "update_check"
            | "update_apply"
            | "update_download"
            | "history"
            | "diagnostic_report"
            | "feedback_qr"
    ) && (!key_op || official_build())
    {
        return Err("未知操作".into());
    }
    // An automatic account lookup must not occupy the island's task/stop pipe.
    let memory_op = matches!(op, "memory" | "notes");
    let read_memory = (memory_op || op == "speaker") && req["action"] == "read";
    let job = !(read_memory
        || (key_op && op.ends_with("_status"))
        || (op == "voice_profile" && req["action"] == "status")
        || matches!(
            op,
            "screens"
                | "apps"
                | "whoami"
                | "asr_model"
                | "version_info"
                | "update_check"
                | "update_download"
                | "history"
                | "diagnostic_report"
                | "feedback_qr"
        ));
    let runtime = app.state::<Running>();
    let exe = std::env::current_exe().map_err(|_| "无法定位客户端")?;
    let use_boot = !matches!(
        op,
        "version_info" | "update_check" | "update_apply" | "update_download" | "feedback_qr"
    );
    let mut cmd = launch(exe.parent().ok_or("无法定位本机服务")?, use_boot)?;
    let journal_id = if matches!(op, "voice" | "live") {
        req.get("journalId").and_then(Value::as_str).unwrap_or("").to_owned()
    } else {
        String::new()
    };
    if journal::append(&journal_id, json!({"event":"bridge_start","mode":op})) {
        cmd.env("STARDIVE_JOURNAL", "1");
    }
    if op == "live" {
        cmd.env("STARDIVE_ISLAND_INPUT", "1");
    }
    let mut lock = runtime.0.lock().map_err(|_| "任务状态异常")?;
    if job && (lock.is_some() || app.state::<session_host::SessionHost>().is_busy()) {
        return Err("请先停止当前任务".into());
    }
    if op == "live" && req["mode"] == "drive" {
        if let Some(island_win) = app.get_webview_window("island") {
            island::set_no_activate(&island_win, true);
        }
        if let Some(required_pid) = island::restore_target_pid(&req) {
            app.state::<island::FocusTracker>().restore_external_focus(required_pid);
        }
    }
    let mut child = cmd.spawn().map_err(|err| {
        log_bridge_error("bridge_spawn", Some(op), err.raw_os_error(), None);
        "找不到内置 Python 服务".to_string()
    })?;
    let job_state = app.state::<ChildJobState>();
    if let Some(job_obj) = job_state.0.as_ref()
        && let Err(hr) = job_obj.assign(&child)
    {
        log_bridge_note("WARNING", "job_assign_failed", Some(op), Some(hr), None);
    }
    let mut pipe = child.stdin.take().ok_or_else(|| {
        let _ = child.kill();
        let _ = child.wait();
        log_bridge_error("bridge_stdin_missing", Some(op), None, None);
        "无法提交指令".to_string()
    })?;
    if let Err(err) = writeln!(pipe, "{req}").and_then(|()| pipe.flush()) {
        log_bridge_error("bridge_stdin_write", Some(op), err.raw_os_error(), None);
        drop(pipe);
        let _ = child.kill();
        let _ = child.wait();
        return Err("无法提交指令".into());
    }
    let active_child = app.state::<ActiveChild>();
    let bridge_live = app.state::<BridgeLiveStream>();
    let audio_fwd = app.state::<BridgeAudioForwarder>();
    let child_pid = child.id();
    let live_stream = if op == "live" {
        req["stream"].as_str().map(str::to_string)
    } else {
        None
    };
    let _running_guard = if job {
        *lock = Some(pipe);
        active_child.set(child_pid);
        if let Some(ref stream) = live_stream {
            audio_fwd.clear();
            bridge_live.set(stream.clone());
        }
        RunningSlotGuard {
            runtime: &runtime,
            active_child: &active_child,
            bridge_live: &bridge_live,
            audio_fwd: &audio_fwd,
            pid: Some(child_pid),
            live_stream,
        }
    } else {
        drop(pipe);
        RunningSlotGuard {
            runtime: &runtime,
            active_child: &active_child,
            bridge_live: &bridge_live,
            audio_fwd: &audio_fwd,
            pid: None,
            live_stream: None,
        }
    };
    drop(lock);
    let mut result = Err("操作已停止或本机服务意外退出".to_string());
    if let Some(stdout) = child.stdout.take() {
        let mut reader = BufReader::new(stdout);
        let mut raw_line = Vec::new();
        loop {
            raw_line.clear();
            match reader.read_until(b'\n', &mut raw_line) {
                Ok(0) => break,
                Ok(_) => {
                    let line = String::from_utf8_lossy(&raw_line);
                    let trimmed = line.trim_end_matches(&['\r', '\n'][..]);
                    let Ok(msg) = serde_json::from_str::<Value>(trimmed) else {
                        continue;
                    };
                    match msg["event"].as_str() {
                        Some("journal") => {
                            journal::append(&journal_id, msg["row"].clone());
                        }
                        Some("voice_model_progress") if op == "voice_profile" => {
                            let _ = app.emit_to("main", "voice-model-progress", &msg);
                        }
                        Some("asr_progress") if op == "asr_model" => {
                            let _ = app.emit_to("main", "asr-progress", &msg);
                        }
                        Some("update_progress") if op == "update_download" => {
                            let _ = app.emit_to("main", "update-progress", &msg);
                        }
                        Some("live") if op == "live" => {
                            let _ = app.emit_to("island", "live", &msg);
                        }
                        Some("draw") => {
                            let ev = &msg["drawing"];
                            let ok = native_draw::RawDrawEvent::from_desktop(ev).is_ok_and(|raw| {
                                app.try_state::<native_overlay::NativeOverlayService>()
                                    .is_some_and(|overlay| overlay.draw(raw))
                            });
                            notify(&app, json!({"draw": ev["id"], "ok": ok}));
                        }
                        Some("result") => result = Ok(msg["value"].clone()),
                        Some("failure") => result = Err(msg["text"].as_str().unwrap_or("操作失败").to_string()),
                        Some("status" | "answer" | "step") => {
                            let _ = app.emit("progress", msg);
                        }
                        _ => {}
                    }
                }
                Err(err) => {
                    log_bridge_error("bridge_stdout_read", Some(op), err.raw_os_error(), None);
                    break;
                }
            }
        }
    }
    let status = child.wait().ok().and_then(|s| s.code());
    // Clear the tracked child PID immediately after wait() reaps it so a recycled
    // OS PID can never be targeted while writing logs or journal rows below.
    if job {
        active_child.clear_if(child_pid);
    }
    if status != Some(0) || result.is_err() {
        log_bridge_note("WARNING", "bridge_exit", Some(op), None, status.map(i64::from));
    }
    journal::append(
        &journal_id,
        json!({"event":"bridge_exit","exit_code":status,"ok":result.is_ok()}),
    );
    drop(_running_guard);
    if op == "live" {
        let _ = app.emit_to("main", "memory-changed", ());
    }
    if op == "memory"
        && !read_memory
        && let Ok(ref snapshot) = result
    {
        let action = req["action"].as_str().unwrap_or("");
        let (ctx_text, enabled) = session_host::LocalMemory::format_from_snapshot(snapshot);
        if action == "clear" {
            // Cascade-clear short-term history, VoiceContext, and Skydive 4-table store.
            app.state::<session_host::SessionHost>()
                .sync_memory(String::new(), Some(enabled), Some(true));
        } else if !enabled {
            // Memory toggled off: send memory.set("", enabled=false) to revoke all layers in resident Brain.
            app.state::<session_host::SessionHost>()
                .sync_memory(String::new(), Some(false), None);
        } else {
            app.state::<session_host::SessionHost>()
                .sync_memory(ctx_text, Some(true), None);
        }
    }
    if matches!(op, "whoami" | "login")
        && let Ok(ref val) = result
    {
        app.state::<session_host::SessionHost>()
            .update_raixis_profile(Some(session_host::RaixisProfile::from_bridge_value(val)));
        if op == "login" {
            app.state::<session_host::SessionHost>().disconnect();
            app.state::<brain_manager::BrainManager>().stop_resident();
        }
    }
    if op == "logout" && result.is_ok() {
        app.state::<session_host::SessionHost>().update_raixis_profile(None);
        app.state::<session_host::SessionHost>().disconnect();
        app.state::<brain_manager::BrainManager>().stop_resident();
    }
    if key_op && job && result.is_ok() {
        app.state::<session_host::SessionHost>().disconnect();
        app.state::<brain_manager::BrainManager>().stop_resident();
    }
    if op == "update_apply" && result.is_ok() {
        app.state::<session_host::SessionHost>().disconnect();
        let _ = app.state::<brain_manager::BrainManager>().restart_for_hotfix();
    }
    result
}

#[tauri::command]
fn journal_enabled() -> bool {
    journal::ROOT.is_some()
}

// Only a build-time opt-in enables the default. Saved user preferences take precedence.
#[tauri::command]
fn confirmation_default() -> bool {
    option_env!("STARDIVE_REQUIRE_CONFIRMATIONS") == Some("1")
}

#[tauri::command]
fn voice_played(app: AppHandle, window: WebviewWindow, stream: String) {
    if window.label() == "island" && stream.len() == 36 {
        notify(&app, json!({"stream":stream,"played":true}));
    }
}

#[tauri::command]
async fn live_pcm(app: AppHandle, window: WebviewWindow, stream: String, pcm: String) -> Result<(), String> {
    if window.label() != "island" || stream.len() != 36 {
        return Err("实时音频格式不符".into());
    }
    let raw = decode_base64_pcm(&pcm).ok_or("实时音频格式不符")?;
    if !app
        .state::<session_host::SessionHost>()
        .push_live_pcm20ms(&stream, &raw)
        && app.state::<BridgeLiveStream>().matches(&stream)
    {
        app.state::<BridgeAudioForwarder>().push_pcm20ms(&app, &stream, &raw);
    }
    Ok(())
}

fn decode_base64_pcm(input: &str) -> Option<Vec<u8>> {
    // A single 960-byte frame encodes without padding.
    if input.len() != freefall_windows::audio::LIVE_PACKET_BYTES / 3 * 4 || input.contains('=') {
        return None;
    }
    let val = |b: u8| -> Option<u32> {
        match b {
            b'A'..=b'Z' => Some((b - b'A') as u32),
            b'a'..=b'z' => Some((b - b'a' + 26) as u32),
            b'0'..=b'9' => Some((b - b'0' + 52) as u32),
            b'+' => Some(62),
            b'/' => Some(63),
            _ => None,
        }
    };
    let bytes = input.as_bytes();
    if !bytes.len().is_multiple_of(4) {
        return None;
    }
    let mut out = Vec::with_capacity(bytes.len() / 4 * 3);
    for quad in bytes.chunks_exact(4) {
        let a = val(quad[0])?;
        let b = val(quad[1])?;
        out.push(((a << 2) | (b >> 4)) as u8);
        if quad[2] != b'=' {
            let c = val(quad[2])?;
            out.push((((b & 0x0F) << 4) | (c >> 2)) as u8);
            if quad[3] != b'=' {
                let d = val(quad[3])?;
                out.push((((c & 0x03) << 6) | d) as u8);
            }
        }
    }
    Some(out)
}

#[tauri::command]
async fn live_audio(app: AppHandle, window: WebviewWindow, stream: String, active: bool) -> Result<(), String> {
    if window.label() != "island" || stream.len() != 36 {
        return Err("拒绝请求".into());
    }
    tauri::async_runtime::spawn_blocking(move || {
        let host = app.state::<session_host::SessionHost>();
        if host.has_live_stream(&stream) {
            host.set_live_audio(stream, active)
        } else if app.state::<BridgeLiveStream>().matches(&stream) {
            if !active {
                app.state::<BridgeAudioForwarder>().clear();
            }
            notify(&app, json!({"stream": stream, "live_audio": active}));
            Ok(())
        } else {
            host.set_live_audio(stream, active)
        }
    })
    .await
    .map_err(|_| "实时语音控制失败".to_string())?
}

#[tauri::command]
async fn live_text(app: AppHandle, window: WebviewWindow, stream: String, text: String) -> Result<(), String> {
    let trimmed = text.trim();
    if window.label() != "island"
        || !window.is_visible().unwrap_or(false)
        || stream.len() != 36
        || trimmed.is_empty()
        || trimmed.chars().count() > 200
    {
        return Err("拒绝请求".into());
    }
    let payload = trimmed.to_string();
    tauri::async_runtime::spawn_blocking(move || {
        let host = app.state::<session_host::SessionHost>();
        if host.has_live_stream(&stream) {
            host.send_live_text(stream, payload)
        } else if app.state::<BridgeLiveStream>().matches(&stream) {
            notify(&app, json!({"stream": stream, "text": payload}));
            Ok(())
        } else {
            host.send_live_text(stream, payload)
        }
    })
    .await
    .map_err(|_| "实时文本传输失败".to_string())?
}

#[tauri::command]
async fn native_mic_devices(app: AppHandle, window: WebviewWindow) -> Result<Vec<Value>, String> {
    if !matches!(window.label(), "main" | "island") {
        return Err("拒绝请求".into());
    }
    tauri::async_runtime::spawn_blocking(move || {
        let devices = app.state::<native_audio::NativeAudioService>().list_devices()?;
        Ok(devices
            .into_iter()
            .map(|d| json!({"id": d.id, "name": d.name, "isDefault": d.is_default}))
            .collect())
    })
    .await
    .map_err(|_| "无法枚举原生麦克风".to_string())?
}

#[tauri::command]
async fn native_mic_start(
    app: AppHandle,
    window: WebviewWindow,
    stream: String,
    device_id: Option<String>,
    device_label: Option<String>,
    echo_cancel: Option<bool>,
) -> Result<Value, String> {
    if window.label() != "island" || stream.len() != 36 {
        return Err("拒绝请求".into());
    }
    tauri::async_runtime::spawn_blocking(move || {
        let gate_state = app.state::<NativeMicGate>();
        gate_state.open.store(false, Ordering::Release);
        if let Ok(mut s) = gate_state.stream.lock() {
            *s = Some(stream.clone());
        }
        let gate_open = gate_state.open.clone();
        let app_pkt = app.clone();
        let app_status = app.clone();
        let last_emit = Arc::new(AtomicU64::new(0));
        let started_at = std::time::Instant::now();
        let cfg = native_audio::CaptureConfig {
            stream_id: stream.clone(),
            device_id,
            device_label,
            echo_cancel: echo_cancel.unwrap_or(true),
            process_loopback: None,
        };
        let on_pcm: native_audio::RawPcmCallback = Arc::new(move |sid, pcm, rms| {
            if !gate_open.load(Ordering::Acquire) {
                return;
            }
            if !app_pkt
                .state::<session_host::SessionHost>()
                .push_live_pcm20ms(sid, &pcm)
                && app_pkt.state::<BridgeLiveStream>().matches(sid)
            {
                app_pkt
                    .state::<BridgeAudioForwarder>()
                    .push_pcm20ms(&app_pkt, sid, &pcm);
            }
            let elapsed_ms = started_at.elapsed().as_millis() as u64;
            let prev = last_emit.load(Ordering::Relaxed);
            if elapsed_ms.saturating_sub(prev) >= 85 {
                last_emit.store(elapsed_ms, Ordering::Relaxed);
                let _ = app_pkt.emit_to(
                    "island",
                    "native-mic",
                    json!({"stream": sid, "kind": "level", "rms": rms}),
                );
            }
        });
        let on_status: native_audio::StatusCallback = Arc::new(move |sid, kind, detail| {
            let _ = app_status.emit_to(
                "island",
                "native-mic",
                json!({"stream": sid, "kind": kind, "detail": detail}),
            );
        });
        match app
            .state::<native_audio::NativeAudioService>()
            .start_raw_20ms(cfg, on_pcm, Some(on_status))
        {
            Ok(info) => Ok(json!({
                "ok": true,
                "mode": info.mode,
                "deviceId": info.device_id,
                "device": info.device_name,
                "sampleRate": info.sample_rate,
                "lowLatency": info.low_latency,
                "loopback": info.loopback_mode,
            })),
            Err(err) => Ok(json!({
                "ok": false,
                "error": err,
            })),
        }
    })
    .await
    .map_err(|_| "原生麦克风启动失败".to_string())?
}

#[tauri::command]
fn native_mic_gate(app: AppHandle, window: WebviewWindow, stream: String, open: bool) {
    if window.label() != "island" || stream.len() != 36 {
        return;
    }
    let gate = app.state::<NativeMicGate>();
    if gate.stream.lock().ok().and_then(|s| s.clone()).as_deref() == Some(stream.as_str()) {
        gate.open.store(open, Ordering::Release);
        if !open {
            app.state::<BridgeAudioForwarder>().clear();
        }
    }
}

#[tauri::command]
async fn native_mic_stop(app: AppHandle, window: WebviewWindow, stream: Option<String>) {
    if !matches!(window.label(), "island" | "main") {
        return;
    }
    let _ = tauri::async_runtime::spawn_blocking(move || {
        let gate = app.state::<NativeMicGate>();
        let matches_active = match (stream.as_deref(), gate.stream.lock().ok().and_then(|s| s.clone())) {
            (Some(req), Some(cur)) => req == cur,
            (None, _) => true,
            _ => false,
        };
        if matches_active {
            gate.open.store(false, Ordering::Release);
            if let Ok(mut s) = gate.stream.lock() {
                *s = None;
            }
            app.state::<BridgeAudioForwarder>().clear();
        }
        app.state::<native_audio::NativeAudioService>().stop(stream.as_deref());
    })
    .await;
}

#[tauri::command]
fn launch_at_login(window: WebviewWindow, action: String, enabled: Option<bool>) -> Result<bool, String> {
    if window.label() != "main" {
        return Err("拒绝请求".into());
    }
    const RUN_KEY: &str = r"HKCU\Software\Microsoft\Windows\CurrentVersion\Run";
    const RUN_NAME: &str = "StarDiveIslandTest007";
    let exe = std::env::current_exe().map_err(|_| "无法定位客户端")?;
    let expected = format!("\"{}\"", exe.display());
    let reg_exe = system32_exe("reg.exe");
    if action == "set" {
        let on = enabled.unwrap_or(false);
        let status = if on {
            Command::new(&reg_exe)
                .args(["add", RUN_KEY, "/v", RUN_NAME, "/t", "REG_SZ", "/d", &expected, "/f"])
                .creation_flags(0x08000000)
                .status()
                .map_err(|err| {
                    log_bridge_error("launch_at_login_set", None, err.raw_os_error(), None);
                    "无法更新登录启动设置".to_string()
                })?
        } else {
            let _ = Command::new(&reg_exe)
                .args(["delete", RUN_KEY, "/v", RUN_NAME, "/f"])
                .creation_flags(0x08000000)
                .status();
            return Ok(false);
        };
        if !status.success() {
            log_bridge_error("launch_at_login_set", None, None, status.code());
            return Err("无法写入登录启动设置".into());
        }
        return Ok(true);
    }
    let out = Command::new(&reg_exe)
        .args(["query", RUN_KEY, "/v", RUN_NAME])
        .creation_flags(0x08000000)
        .output()
        .map_err(|err| {
            log_bridge_error("launch_at_login_query", None, err.raw_os_error(), None);
            "无法读取登录启动设置".to_string()
        })?;
    if !out.status.success() {
        return Ok(false);
    }
    let stdout = String::from_utf8_lossy(&out.stdout);
    Ok(stdout
        .to_ascii_lowercase()
        .contains(&exe.display().to_string().to_ascii_lowercase()))
}

#[tauri::command]
fn open_external(window: WebviewWindow, url: String) -> Result<(), String> {
    if window.label() != "main" {
        return Err("拒绝请求".into());
    }
    let allowed = matches!(
        url.as_str(),
        "https://github.com/starixs/StarDive"
            | "https://github.com/starixs/StarDive/blob/main/NOTICE.md"
            | "https://github.com/starixs/StarDive/issues/new?template=bug_report.yml"
            | "https://www.starixs.com/downloads/stardive"
            | "https://www.starixs.com/news/stardive"
    );
    if !allowed {
        return Err("拒绝打开未授权链接".into());
    }
    let mut cmd = Command::new(system32_exe("rundll32.exe"));
    cmd.args(["url.dll,FileProtocolHandler", &url]);
    spawn_breakaway(&mut cmd, CREATE_NO_WINDOW).map_err(|err| {
        log_bridge_error("open_external_spawn", None, err.raw_os_error(), None);
        "无法打开浏览器".to_string()
    })?;
    Ok(())
}

#[tauri::command]
async fn install_update(app: AppHandle, window: WebviewWindow, version: String) -> Result<(), String> {
    if window.label() != "main" {
        return Err("拒绝请求".into());
    }
    let parts: Vec<&str> = version.split('.').collect();
    if parts.len() != 3
        || parts
            .iter()
            .any(|p| p.is_empty() || p.len() > 6 || !p.bytes().all(|b| b.is_ascii_digit()))
    {
        return Err("无效的版本号".into());
    }
    {
        let runtime = app.state::<Running>();
        let lock = runtime.0.lock().map_err(|_| "任务状态异常")?;
        if lock.is_some() || app.state::<session_host::SessionHost>().is_busy() {
            return Err("请先停止当前任务或通话后再安装更新".into());
        }
    }
    let ver = version.clone();
    let installer = tauri::async_runtime::spawn_blocking(move || -> Result<PathBuf, String> {
        let dir = PathBuf::from(std::env::var_os("LOCALAPPDATA").ok_or("无法确定本机用户目录")?)
            .join("StarDiveIslandTest007")
            .join("Service")
            .join(".stardive")
            .join("updates")
            .join(&ver);
        let exe = dir.join("StarDive-windows-x64.exe");
        let receipt_path = dir.join("verified.json");
        if !exe.is_file() || !receipt_path.is_file() {
            return Err("未找到已验证的安装包，请重新下载".into());
        }
        let receipt: Value = serde_json::from_str(&std::fs::read_to_string(&receipt_path).map_err(|_| "更新校验记录已损坏")?)
            .map_err(|_| "更新校验记录已损坏")?;
        let expected_sha = receipt["sha256"].as_str().ok_or("缺少校验摘要")?;
        if receipt["version"].as_str() != Some(ver.as_str()) {
            return Err("安装包版本与记录不一致".into());
        }
        let script = "$ErrorActionPreference='Stop';\
            $h=(Get-FileHash -Algorithm SHA256 -LiteralPath $env:STARDIVE_INSTALLER).Hash.ToLowerInvariant();\
            if($h -cne $env:STARDIVE_SHA256){exit 1};\
            $s=Get-AuthenticodeSignature -LiteralPath $env:STARDIVE_INSTALLER;\
            if($s.Status -ne 'Valid' -or !$s.TimeStamperCertificate -or \
               $s.SignerCertificate.GetNameInfo('SimpleName',$false) -cne 'Beijing Starixs Technology Co., Ltd'){exit 2};\
            if((Get-Item -LiteralPath $env:STARDIVE_INSTALLER).VersionInfo.FileVersion -ne ($env:STARDIVE_VERSION + '.0')){exit 3};\
            exit 0";
        let ps = PathBuf::from(std::env::var_os("SystemRoot").unwrap_or_else(|| "C:\\Windows".into()))
            .join("System32\\WindowsPowerShell\\v1.0\\powershell.exe");
        let status = Command::new(ps)
            .args(["-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script])
            .env("STARDIVE_INSTALLER", &exe)
            .env("STARDIVE_SHA256", expected_sha)
            .env("STARDIVE_VERSION", &ver)
            .creation_flags(0x08000000)
            .status()
            .map_err(|err| {
                log_bridge_error("update_verify_spawn", None, err.raw_os_error(), None);
                "无法验证安装包签名".to_string()
            })?;
        if !status.success() {
            log_bridge_error("update_verify_failed", None, None, status.code());
            return Err("安装包签名或完整性复验失败，已取消安装".into());
        }
        Ok(exe)
    })
    .await
    .map_err(|_| "验证安装包时发生异常")??;
    let mut installer_cmd = Command::new(&installer);
    installer_cmd.current_dir(installer.parent().ok_or("无法定位更新目录")?);
    spawn_breakaway(&mut installer_cmd, 0).map_err(|err| {
        log_bridge_error("update_installer_spawn", None, err.raw_os_error(), None);
        "无法启动安装向导".to_string()
    })?;
    if !SHUTTING_DOWN.swap(true, Ordering::AcqRel) {
        shutdown_app_services(&app);
    }
    app.exit(0);
    Ok(())
}

#[tauri::command]
async fn request(app: AppHandle, window: WebviewWindow, req: Value) -> Result<Value, String> {
    if !matches!(window.label(), "main" | "island")
        || (req["op"].as_str().is_some_and(key_operation) && window.label() != "main")
        || (req["op"] == "live" && (window.label() != "island" || !window.is_visible().unwrap_or(false)))
        || (req["op"] == "task"
            && (window.label() != "island"
                || !window.is_visible().unwrap_or(false)
                || req["text"]
                    .as_str()
                    .is_none_or(|s| s.trim().is_empty() || s.chars().count() > 2000)))
        || (matches!(
            req["op"].as_str(),
            Some(
                "memory"
                    | "login"
                    | "recharge"
                    | "logout"
                    | "voice_profile"
                    | "notes"
                    | "speaker"
                    | "asr_model"
                    | "version_info"
                    | "update_check"
                    | "update_apply"
                    | "update_download"
                    | "history"
                    | "diagnostic_report"
                    | "feedback_qr"
            )
        ) && window.label() != "main")
    {
        return Err("拒绝请求".into());
    }
    tauri::async_runtime::spawn_blocking(move || execute(app, req))
        .await
        .map_err(|_| "本机服务中断")?
}

fn main() {
    let overlay_indicator = native_overlay::allocate_overlay_indicator();
    native_overlay::register_active_overlay_indicator(overlay_indicator);
    let overlay_service = native_overlay::NativeOverlayService::spawn(true, Some(overlay_indicator));
    let child_job = ChildJob::create().map(Arc::new);
    let mut brain_manager = brain_manager::BrainManager::for_desktop(official_build());
    if let Some(job) = child_job.clone() {
        brain_manager = brain_manager.with_child_assign(Arc::new(move |child| {
            if let Err(hr) = job.assign(child) {
                log_bridge_note("WARNING", "brain_job_assign_failed", None, Some(hr), None);
            }
        }));
    }
    let app = tauri::Builder::default()
        .manage(Running::default())
        .manage(IslandActivity::default())
        .manage(ActiveChild::default())
        .manage(ChildJobState(child_job))
        .manage(BridgeLiveStream::default())
        .manage(BridgeAudioForwarder::default())
        .manage(brain_manager)
        .manage(OverlayVisibility::default())
        .manage(overlay_service.clone())
        .manage(session_host::SessionHost::new(official_build(), overlay_service))
        .manage(NativeMicGate::default())
        .manage(native_audio::NativeAudioService::new())
        .manage(island::HitArea::default())
        .manage(island::FocusTracker::default())
        .plugin(tauri_plugin_single_instance::init(|app, _, _| show(app, "main")))
        .plugin(
            tauri_plugin_global_shortcut::Builder::new()
                .with_handler(|app, _, event| {
                    if event.state() == ShortcutState::Pressed {
                        let _ = panel_inner(app.clone(), "input");
                    }
                })
                .build(),
        )
        .invoke_handler(tauri::generate_handler![
            request,
            journal::journal_ui,
            journal_enabled,
            panel,
            confirm_reply,
            ui_action,
            answer_insert,
            island_resize,
            pinned_layout,
            set_overlay_visible,
            set_voice_shortcut,
            set_voice_shortcut_suspended,
            island::island_shape,
            island::island_focus,
            confirmation_default,
            official_build,
            island_activity,
            launch_at_login,
            open_external,
            install_update,
            live_pcm,
            live_audio,
            live_text,
            native_mic_devices,
            native_mic_start,
            native_mic_gate,
            native_mic_stop,
            voice_played
        ])
        .setup(|app| {
            let handle = app.handle().clone();
            let island = app.get_webview_window("island").unwrap();
            if let Some(m) = island.primary_monitor()? {
                island.set_position(PhysicalPosition::new(
                    m.position().x + (m.size().width as i32 - island.outer_size()?.width as i32) / 2,
                    m.position().y + 12,
                ))?;
            }
            use tauri::menu::{Menu, MenuItem};
            let items = ["打开指令框", "任务记录", "检查更新", "设置", "停止", "退出"]
                .into_iter()
                .zip(["input", "history", "check-update", "settings", "stop", "quit"])
                .map(|(label, id)| MenuItem::with_id(app, id, label, true, None::<&str>))
                .collect::<tauri::Result<Vec<_>>>()?;
            let menu = Menu::with_items(app, &[&items[0], &items[1], &items[2], &items[3], &items[4], &items[5]])?;
            tauri::tray::TrayIconBuilder::new()
                .tooltip("StarDive")
                .menu(&menu)
                .icon(app.default_window_icon().unwrap().clone())
                .on_menu_event(|app, e| {
                    let _ = panel_inner(app.clone(), e.id().as_ref());
                })
                .build(app)?;
            if handle.global_shortcut().register("Ctrl+Shift+Space").is_err()
                && let Some(main_win) = handle.get_webview_window("main")
            {
                let _ = main_win.set_title("StarDive · 指令快捷键已占用");
            }
            let voice_handle = handle.clone();
            voice_shortcut::start(move || {
                if let Some(island) = voice_handle.get_webview_window("island") {
                    let _ = island.unminimize();
                    let _ = island.show();
                }
                let _ = voice_handle.emit_to("island", "voice-toggle", ());
            });
            sync_overlay_visibility(&handle);
            island::start(island.clone())?;
            island.show()?;
            show(&handle, "main");
            Ok(())
        })
        .on_window_event(|window, event| {
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                api.prevent_close();
                if window.label() == "island" {
                    stop(window.app_handle());
                    // Closing the floating control stops the job. Keep the control reachable.
                    let _ = window.unminimize();
                    let _ = window.show();
                    return;
                } else if window.label() == "main" {
                    let _ = window.emit("cancel-recording", ());
                }
                let _ = window.hide();
                if window.label() == "main" {
                    window
                        .app_handle()
                        .state::<island::FocusTracker>()
                        .restore_external_focus(None);
                }
            }
        })
        .build(tauri::generate_context!())
        .expect("StarDive WebView2");
    app.run(|app_handle, event| {
        if matches!(event, tauri::RunEvent::Exit | tauri::RunEvent::ExitRequested { .. })
            && !SHUTTING_DOWN.swap(true, Ordering::AcqRel)
        {
            shutdown_app_services(app_handle);
        }
    });
}

#[cfg(test)]
mod overlay_tests {
    use super::*;

    #[test]
    fn visibility_request_before_overlay_setup() {
        let app = tauri::Builder::default()
            .any_thread()
            .manage(OverlayVisibility::default())
            .build(tauri::generate_context!())
            .unwrap();
        let handle = app.handle();
        let visible = || handle.state::<OverlayVisibility>().0.load(Ordering::Acquire);
        assert!(!visible());
        apply_overlay_visibility(handle, false);
        apply_overlay_visibility(handle, true);
        assert!(!sync_overlay_visibility(handle));
        clear_overlay(handle);

        let overlay = native_overlay::NativeOverlayService::spawn(true, None);
        assert_ne!(overlay.indicator().get(), 0);
        assert_eq!(native_overlay::active_overlay_indicator(), Some(overlay.indicator()));
        app.manage(overlay);
        assert!(sync_overlay_visibility(handle));
        assert!(visible());
        apply_overlay_visibility(handle, false);
        assert!(!visible());
    }

    #[test]
    fn settings_window_is_not_content_protected_in_tauri_config() {
        let conf: Value = serde_json::from_str(include_str!("../tauri.conf.json")).unwrap();
        let windows = conf["app"]["windows"].as_array().unwrap();
        let protected = |label: &str| {
            windows
                .iter()
                .find(|w| w["label"].as_str() == Some(label))
                .and_then(|w| w["contentProtected"].as_bool())
        };
        assert_eq!(protected("main"), Some(false));
        assert_eq!(protected("island"), Some(true));
        assert_eq!(protected("ink"), None);
    }
}

#[cfg(test)]
mod shell_tests {
    use super::*;

    #[test]
    fn webview_pcm_accepts_only_one_complete_live_frame() {
        let packet = "A".repeat(1280);
        assert_eq!(
            decode_base64_pcm(&packet).unwrap(),
            vec![0; freefall_windows::audio::LIVE_PACKET_BYTES]
        );
        assert!(decode_base64_pcm(&"A".repeat(2732)).is_none());
        assert!(decode_base64_pcm(&packet[..1276]).is_none());
        assert!(decode_base64_pcm(&format!("{}=", &packet[..1279])).is_none());
        assert!(decode_base64_pcm(&format!("!{}", &packet[1..])).is_none());
    }

    #[test]
    fn spawn_breakaway_adds_flag_and_retries_only_on_access_denied() {
        let mut seen = Vec::new();
        let ok = spawn_breakaway_with(CREATE_NO_WINDOW, |flags| {
            seen.push(flags);
            Ok("launched")
        });
        assert_eq!(ok.unwrap(), "launched");
        assert_eq!(seen, vec![CREATE_NO_WINDOW | CREATE_BREAKAWAY_FROM_JOB]);

        let mut seen = Vec::new();
        let fallback = spawn_breakaway_with(CREATE_NO_WINDOW, |flags| {
            seen.push(flags);
            if flags & CREATE_BREAKAWAY_FROM_JOB != 0 {
                Err(std::io::Error::from_raw_os_error(ERROR_ACCESS_DENIED))
            } else {
                Ok("fallback")
            }
        });
        assert_eq!(fallback.unwrap(), "fallback");
        assert_eq!(
            seen,
            vec![CREATE_NO_WINDOW | CREATE_BREAKAWAY_FROM_JOB, CREATE_NO_WINDOW]
        );

        let mut seen = Vec::new();
        let other_err = spawn_breakaway_with(0, |flags| -> std::io::Result<()> {
            seen.push(flags);
            Err(std::io::Error::from_raw_os_error(2))
        });
        assert_eq!(other_err.unwrap_err().raw_os_error(), Some(2));
        assert_eq!(seen, vec![CREATE_BREAKAWAY_FROM_JOB]);
    }

    #[test]
    fn local_live_routes_to_bridge_and_repacketizes_20ms_frames_to_2732_b64() {
        assert!(live_uses_bridge(&json!({"op": "live", "speech": "local-live"})));
        assert!(live_uses_bridge(&json!({"op": "live", "speech": " local-live "})));
        assert!(!live_uses_bridge(&json!({"op": "live", "speech": "raixis-live"})));
        assert!(!live_uses_bridge(&json!({"op": "live"})));

        let mut q = BridgeAudioQueue::default();
        let frame20ms = vec![0x42u8; freefall_windows::audio::LIVE_PACKET_BYTES];
        // 2 * 960 = 1920 < 2048 -> 0 emitted; 3rd 960 = 2880 -> 1 emitted (2048 B -> 2732 b64 chars), 832 B left.
        assert_eq!(q.push_pcm("s1", &frame20ms), 0);
        assert_eq!(q.push_pcm("s1", &frame20ms), 0);
        assert_eq!(q.push_pcm("s1", &frame20ms), 1);
        let (_, stream_id, line) = q.frames.pop_front().unwrap();
        assert_eq!(stream_id, "s1");
        let parsed: Value = serde_json::from_str(&line).unwrap();
        assert_eq!(parsed["stream"], "s1");
        let b64 = parsed["pcm"].as_str().unwrap();
        assert_eq!(b64.len(), freefall_windows::audio::PACKET_BASE64_LEN);
        assert!(b64.ends_with('='));
    }

    #[test]
    fn bridge_audio_forwarder_delivers_webview_frames_when_native_mic_gate_is_closed() {
        let gate = NativeMicGate::default();
        assert!(!gate.open.load(Ordering::Acquire));

        let bridge_live = BridgeLiveStream::default();
        bridge_live.set("stream-webview-1".into());
        let queue = Arc::new((Mutex::new(BridgeAudioQueue::default()), Condvar::new()));
        let delivered: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));

        let q_worker = Arc::clone(&queue);
        let live_worker = bridge_live.clone();
        let sink = Arc::clone(&delivered);
        let handle = std::thread::spawn(move || {
            run_bridge_audio_worker(q_worker, live_worker, move |line| {
                sink.lock().unwrap().push(line.to_string());
            });
        });

        let frame20ms = vec![0x2Au8; freefall_windows::audio::LIVE_PACKET_BYTES];
        {
            let (lock, cv) = &*queue;
            let mut q = lock.lock().unwrap();
            // Matching active WebView stream (3 x 960 B -> 1 x 2048 B packet) must be forwarded
            // even though `NativeMicGate.open == false`.
            q.push_pcm("stream-webview-1", &frame20ms);
            q.push_pcm("stream-webview-1", &frame20ms);
            q.push_pcm("stream-webview-1", &frame20ms);
            // Non-matching stream must be dropped by `BridgeLiveStream::matches`.
            q.push_pcm("stream-other", &frame20ms);
            q.push_pcm("stream-other", &frame20ms);
            q.push_pcm("stream-other", &frame20ms);
            cv.notify_all();
        }

        let deadline = std::time::Instant::now() + Duration::from_secs(2);
        while delivered.lock().unwrap().is_empty() && std::time::Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(10));
        }

        {
            let (lock, cv) = &*queue;
            let mut q = lock.lock().unwrap();
            q.closed = true;
            let _ = q.clear_and_take_dropped();
            cv.notify_all();
        }
        handle.join().unwrap();

        let lines = delivered.lock().unwrap();
        assert_eq!(lines.len(), 1);
        let parsed: Value = serde_json::from_str(&lines[0]).unwrap();
        assert_eq!(parsed["stream"], "stream-webview-1");
        assert_eq!(
            parsed["pcm"].as_str().unwrap().len(),
            freefall_windows::audio::PACKET_BASE64_LEN
        );
    }
}
