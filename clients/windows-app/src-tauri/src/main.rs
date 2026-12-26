#![windows_subsystem = "windows"]

#[allow(dead_code)]
#[path = "../../../windows/src/audio.rs"]
mod audio;
#[allow(dead_code)]
#[path = "../../../windows/src/draw.rs"]
mod draw;
mod island;
mod journal;
mod voice_shortcut;
#[allow(dead_code)]
#[path = "../../../windows/src/win/audio.rs"]
mod native_audio;
#[allow(dead_code)]
#[path = "../../../windows/src/win/overlay.rs"]
mod native_overlay;

use serde_json::{Value, json};
use std::{
    io::{BufRead, BufReader, Write},
    os::windows::process::CommandExt,
    path::PathBuf,
    process::{ChildStdin, Command, Stdio},
    sync::atomic::{AtomicBool, AtomicU64, Ordering},
    sync::{Arc, Mutex},
};
use tauri::{AppHandle, Emitter, Manager, PhysicalPosition, PhysicalSize, WebviewWindow};
use tauri_plugin_global_shortcut::{GlobalShortcutExt, ShortcutState};

#[derive(Default)]
struct Running(Mutex<Option<ChildStdin>>);

#[derive(Default)]
struct NativeMicGate {
    open: Arc<AtomicBool>,
    stream: Mutex<Option<String>>,
}

// Python exits after each submitted task. Keep recent outcomes in the native
// process only. Never expose them to the webviews or include them in progress.
#[derive(Default)]
struct Context(Mutex<Option<(Value, Value)>>);

fn context_scope(req: &Value) -> Value {
    json!([
        req["provider"],
        req["model"],
        req["baseUrl"],
        req["scope"],
        req["target"]
    ])
}

static MOTION: AtomicU64 = AtomicU64::new(0);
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

// Samples stay in this process. Never substitute a projection edge for a
// cursor outside the shared region, or expose positions in model requests.
fn local_cursor(app: &AppHandle, region: &Value) -> Option<[i32; 2]> {
    let p = app.cursor_position().ok()?;
    relative_pixel(p.x, p.y, region)
}

fn relative_pixel(x: f64, y: f64, region: &Value) -> Option<[i32; 2]> {
    let at = |i: usize| region.get(i)?.as_f64().map(f64::round);
    let w = at(2)?;
    let h = at(3)?;
    if w < 1. || h < 1. {
        return None;
    }
    let (x, y) = (x.floor() - at(0)?, y.floor() - at(1)?);
    ((0.0..w).contains(&x) && (0.0..h).contains(&y)).then_some([x as i32, y as i32])
}

fn follow(app: AppHandle, region: Value, id: u64, mut last: Option<[i32; 2]>) {
    std::thread::spawn(move || {
        let started = std::time::Instant::now();
        while started.elapsed() < std::time::Duration::from_secs(30) {
            std::thread::sleep(std::time::Duration::from_millis(8));
            if MOTION.load(Ordering::Acquire) != id {
                return;
            }
            let pos = local_cursor(&app, &region);
            if pos != last {
                let _ = app.emit_to("ink", "motion", json!({"serial":id,"pos":pos}));
                last = pos;
            }
        }
        if MOTION.load(Ordering::Acquire) == id {
            notify(&app, json!({"ink":"ink_follow_elapsed","serial":id}));
        }
    });
}

fn set_window_capture_excluded(window: &WebviewWindow, exclude: bool) -> bool {
    use windows::Win32::{
        Foundation::HWND,
        UI::WindowsAndMessaging::{SetWindowDisplayAffinity, WDA_EXCLUDEFROMCAPTURE, WDA_NONE},
    };
    let Ok(raw) = window.hwnd() else {
        return false;
    };
    let affinity = if exclude {
        WDA_EXCLUDEFROMCAPTURE
    } else {
        WDA_NONE
    };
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

/// Apply capture visibility to StarDive's floating island and annotation overlays.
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
    if let Some(ink) = app.get_webview_window("ink") {
        ok &= set_window_capture_excluded(&ink, exclude);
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

fn notify(app: &AppHandle, msg: Value) {
    if let Ok(mut lock) = app.state::<Running>().0.lock() {
        if let Some(pipe) = lock.as_mut() {
            let _ = writeln!(pipe, "{msg}");
        }
    }
}

fn stop(app: &AppHandle) {
    MOTION.fetch_add(1, Ordering::AcqRel);
    app.state::<NativeMicGate>().open.store(false, Ordering::Release);
    app.state::<native_audio::NativeAudioService>().stop(None);
    notify(app, json!({"stop": true}));
    let _ = app.emit("cancel", ());
    clear_overlay(app);
    if let Some(ink) = app.get_webview_window("ink") {
        let _ = ink.hide();
    }
}

#[tauri::command]
fn panel(app: AppHandle, action: &str) -> Result<(), String> {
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
            let _ = app.get_webview_window("main").unwrap().hide();
            app.state::<island::FocusTracker>().restore_external_focus(None);
        }
        "clear" | "dismiss-ink" | "fade" => {
            MOTION.fetch_add(1, Ordering::AcqRel);
            if action != "fade" {
                clear_overlay(&app);
                let _ = app.emit_to("ink", "reset-ink", ());
            }
            if action == "dismiss-ink" {
                notify(&app, json!({"action":"clear"}));
            }
            if let Some(ink) = app.get_webview_window("ink") {
                let _ = ink.hide();
            }
        }
        "quit" => {
            stop(&app);
            app.exit(0);
        }
        _ => return Err("未知命令".into()),
    }
    Ok(())
}

#[tauri::command]
async fn ink_trace(app: AppHandle, window: WebviewWindow, serial: u64, stage: String) {
    if window.label() == "ink" && stage != "ink_bound" && stage.len() <= 32 {
        notify(&app, json!({"ink":stage,"serial":serial}));
    }
}

#[tauri::command]
fn painted(app: AppHandle, window: WebviewWindow, id: String, ok: bool) {
    if window.label() == "ink" {
        notify(&app, json!({"draw":id,"ok":ok}));
    }
}

fn project(app: &AppHandle, event: &Value) -> Option<()> {
    let ink = app.get_webview_window("ink")?;
    let r = event["region"].as_array()?;
    let n = |i: usize| r.get(i)?.as_f64().map(|x| x.round() as i32);
    let (w, h) = (n(2)?, n(3)?);
    if !(1..=32768).contains(&w) || !(1..=32768).contains(&h) {
        return None;
    }
    ink.set_position(PhysicalPosition::new(n(0)?, n(1)?)).ok()?;
    ink.set_size(PhysicalSize::new(w as u32, h as u32)).ok()?;
    ink.show().ok()?;
    app.emit_to("ink", "draw", event).ok()
}

fn open_bridge_stderr(home: &std::path::Path) -> Stdio {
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
    let job = !read_memory
        && !(key_op && op.ends_with("_status"))
        && !(op == "voice_profile" && req["action"] == "status")
        && !matches!(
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
        );
    let runtime = app.state::<Running>();
    let exe = std::env::current_exe().map_err(|_| "无法定位客户端")?;
    let use_boot = !matches!(
        op,
        "version_info" | "update_check" | "update_apply" | "update_download" | "feedback_qr"
    );
    let mut cmd = launch(exe.parent().ok_or("无法定位本机服务")?, use_boot)?;
    let journal_id = if matches!(op, "live" | "task" | "voice") {
        req.get("journalId").and_then(Value::as_str).unwrap_or("").to_owned()
    } else {
        String::new()
    };
    if journal::append(&journal_id, json!({"event":"bridge_start","mode":op})) {
        cmd.env("STARDIVE_JOURNAL", "1");
    }
    if matches!(op, "task" | "live") {
        cmd.env("STARDIVE_ISLAND_INPUT", "1");
    }
    // Only our own click-through indicator can be excluded from the native window proof.
    if op == "live"
        && let Some(ink) = app.get_webview_window("ink").and_then(|w| w.hwnd().ok())
    {
        cmd.env(
            "STARDIVE_INK_WINDOW",
            format!("{}:{}", std::process::id(), ink.0 as isize),
        );
    }
    let mut lock = runtime.0.lock().map_err(|_| "任务状态异常")?;
    if job && lock.is_some() {
        return Err("请先停止当前任务".into());
    }
    let context = app.state::<Context>();
    let task = matches!(op, "task" | "live");
    let scope = context_scope(&req);
    if task || (memory_op && !read_memory) || (key_op && job) || matches!(op, "login" | "logout") {
        let mut cache = context.0.lock().map_err(|_| "记忆状态异常")?;
        if task && let Some((previous_scope, state)) = cache.as_ref() {
            if previous_scope == &scope {
                req["_previous"] = state.clone();
            } else {
                *cache = None;
            }
        } else {
            *cache = None;
        }
    }
    if task && req["mode"] == "drive" {
        if let Some(island_win) = app.get_webview_window("island") {
            island::set_no_activate(&island_win, true);
        }
        if let Some(required_pid) = island::restore_target_pid(&req) {
            app.state::<island::FocusTracker>().restore_external_focus(required_pid);
        }
    }
    let mut child = cmd.spawn().map_err(|_| "找不到内置 Python 服务")?;
    let mut pipe = child.stdin.take().unwrap();
    writeln!(pipe, "{req}").map_err(|_| "无法提交指令")?;
    if job {
        *lock = Some(pipe);
    }
    drop(lock);
    let mut active: Option<(u64, Value, Option<Value>)> = None;
    let mut result = Err("操作已停止或本机服务意外退出".to_string());
    for line in BufReader::new(child.stdout.take().unwrap())
        .lines()
        .map_while(Result::ok)
    {
        let Ok(msg) = serde_json::from_str::<Value>(&line) else {
            continue;
        };
        match msg["event"].as_str() {
            Some("journal") => {
                journal::append(&journal_id, msg["row"].clone());
            }
            Some("private_context") if task => {
                if let Ok(mut cache) = context.0.lock() {
                    *cache = Some((scope.clone(), msg["value"].clone()));
                }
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
            Some("result") => result = Ok(msg["value"].clone()),
            Some("failure") => result = Err(msg["text"].as_str().unwrap_or("操作失败").to_string()),
            Some("draw") => {
                MOTION.fetch_add(1, Ordering::AcqRel);
                active = None;
                let ev = &msg["drawing"];
                let ok = draw::RawDrawEvent::from_desktop(ev).is_ok_and(|raw| {
                    app.try_state::<native_overlay::NativeOverlayService>()
                        .is_some_and(|overlay| overlay.draw(raw))
                });
                notify(&app, json!({"draw":ev["id"],"ok":ok}));
            }
            Some("pointer_end") => {
                if let Some((_, command, _)) = &active
                    && (msg["ok"] == true || !msg["cmd_id"].is_null())
                    && (*command != msg["cmd_id"] || !command.is_string())
                {
                    continue;
                }
                if let Some((id, _, region)) = active.take() {
                    if MOTION
                        .compare_exchange(id, id + 1, Ordering::AcqRel, Ordering::Acquire)
                        .is_ok()
                    {
                        // Direct jumps can finish before the first poll.
                        let pos = region.as_ref().and_then(|r| local_cursor(&app, r));
                        let sent = app.emit_to(
                            "ink",
                            "arrival",
                            json!({
                                "serial":id, "ok":msg["ok"], "verb":msg["verb"], "pos":pos
                            }),
                        );
                        if sent.is_err() {
                            notify(&app, json!({"ink":"ink_delivery_failed","serial":id}));
                        }
                    } else {
                        notify(&app, json!({"ink":"ink_superseded","serial":id}));
                    }
                }
            }
            Some("status" | "answer" | "step") => {
                if req["pointer"] == true && msg["point"].is_object() && msg["verb"] != "inspect" {
                    let mut point = msg["surface"].clone();
                    if point.is_object() {
                        let id = MOTION.fetch_add(1, Ordering::AcqRel) + 1;
                        let live = req["mode"] == "drive"
                            && matches!(
                                msg["verb"].as_str(),
                                Some("click" | "double" | "move" | "drag" | "scroll")
                            );
                        let start = live.then(|| local_cursor(&app, &point["region"])).flatten();
                        point["serial"] = json!(id);
                        point["origin"] = json!(start);
                        point["live"] = json!(live);
                        point["verb"] = msg["verb"].clone();
                        point["mode"] = req["mode"].clone();
                        point["shape"] = json!("point");
                        point["args"] = msg["point"].clone();
                        notify(&app, json!({"ink":"ink_bound","serial":id,"cmd_id":msg["cmd_id"]}));
                        if project(&app, &point).is_some() {
                            active = Some((id, msg["cmd_id"].clone(), live.then(|| point["region"].clone())));
                            if live {
                                follow(app.clone(), point["region"].clone(), id, start);
                            }
                        } else {
                            notify(&app, json!({"ink":"ink_projection_failed","serial":id}));
                        }
                    }
                }
                let _ = app.emit("progress", msg);
            }
            _ => {}
        }
    }
    if let Some((id, _, _)) = active {
        let _ = MOTION.compare_exchange(id, id + 1, Ordering::AcqRel, Ordering::Acquire);
    }
    let status = child.wait().ok().and_then(|s| s.code());
    journal::append(
        &journal_id,
        json!({"event":"bridge_exit","exit_code":status,"ok":result.is_ok()}),
    );
    if job {
        runtime.0.lock().map_err(|_| "任务状态异常")?.take();
    }
    if task {
        let _ = app.emit_to("main", "memory-changed", ());
    }
    result
}

// The standard build uses the Mac default. Only an explicitly opted-in
// local build starts with the switch off. Runtime environment cannot flip it.
#[tauri::command]
fn journal_enabled() -> bool {
    journal::ROOT.is_some()
}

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
    if window.label() != "island"
        || stream.len() != 36
        || pcm.len() != 2732
        || !pcm.bytes().all(|b| b.is_ascii_alphanumeric() || b"+/=".contains(&b))
    {
        return Err("实时音频格式不符".into());
    }
    tauri::async_runtime::spawn_blocking(move || notify(&app, json!({"stream":stream,"pcm":pcm})))
        .await
        .map_err(|_| "实时音频传输失败".to_string())
}

#[tauri::command]
async fn live_audio(app: AppHandle, window: WebviewWindow, stream: String, active: bool) -> Result<(), String> {
    if window.label() != "island" || stream.len() != 36 {
        return Err("拒绝请求".into());
    }
    tauri::async_runtime::spawn_blocking(move || notify(&app, json!({"stream":stream,"live_audio":active})))
        .await
        .map_err(|_| "实时语音控制失败".to_string())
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
    tauri::async_runtime::spawn_blocking(move || notify(&app, json!({"stream":stream,"text":payload})))
        .await
        .map_err(|_| "实时文本传输失败".to_string())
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
        let on_packet: native_audio::PacketCallback = Arc::new(move |sid, b64, rms| {
            if !gate_open.load(Ordering::Acquire) {
                return;
            }
            notify(&app_pkt, json!({"stream": sid, "pcm": b64}));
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
            .start(cfg, on_packet, Some(on_status))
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
    if action == "set" {
        let on = enabled.unwrap_or(false);
        let status = if on {
            Command::new("reg.exe")
                .args(["add", RUN_KEY, "/v", RUN_NAME, "/t", "REG_SZ", "/d", &expected, "/f"])
                .creation_flags(0x08000000)
                .status()
                .map_err(|_| "无法更新登录启动设置")?
        } else {
            let _ = Command::new("reg.exe")
                .args(["delete", RUN_KEY, "/v", RUN_NAME, "/f"])
                .creation_flags(0x08000000)
                .status();
            return Ok(false);
        };
        if !status.success() {
            return Err("无法写入登录启动设置".into());
        }
        return Ok(true);
    }
    let out = Command::new("reg.exe")
        .args(["query", RUN_KEY, "/v", RUN_NAME])
        .creation_flags(0x08000000)
        .output()
        .map_err(|_| "无法读取登录启动设置")?;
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
    Command::new("rundll32.exe")
        .args(["url.dll,FileProtocolHandler", &url])
        .creation_flags(0x08000000)
        .spawn()
        .map_err(|_| "无法打开浏览器")?;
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
        if lock.is_some() {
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
            .map_err(|_| "无法验证安装包签名")?;
        if !status.success() {
            return Err("安装包签名或完整性复验失败，已取消安装".into());
        }
        Ok(exe)
    })
    .await
    .map_err(|_| "验证安装包时发生异常")??;
    Command::new(&installer)
        .current_dir(installer.parent().ok_or("无法定位更新目录")?)
        .spawn()
        .map_err(|_| "无法启动安装向导")?;
    stop(&app);
    app.exit(0);
    Ok(())
}

#[tauri::command]
async fn request(app: AppHandle, window: WebviewWindow, req: Value) -> Result<Value, String> {
    if window.label() == "ink"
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
    tauri::Builder::default()
        .manage(Running::default())
        .manage(NativeMicGate::default())
        .manage(OverlayVisibility::default())
        .manage(native_audio::NativeAudioService::new())
        .manage(island::HitArea::default())
        .manage(island::FocusTracker::default())
        .manage(Context::default())
        .plugin(tauri_plugin_single_instance::init(|app, _, _| show(app, "main")))
        .plugin(
            tauri_plugin_global_shortcut::Builder::new()
                .with_handler(|app, _, event| {
                    if event.state() == ShortcutState::Pressed {
                        let _ = panel(app.clone(), "input");
                    }
                })
                .build(),
        )
        .invoke_handler(tauri::generate_handler![
            request,
            journal::journal_ui,
            journal_enabled,
            panel,
            set_overlay_visible,
            set_voice_shortcut,
            set_voice_shortcut_suspended,
            island::island_shape,
            island::island_focus,
            painted,
            ink_trace,
            confirmation_default,
            official_build,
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
            let ink = app.get_webview_window("ink").unwrap();
            ink.set_ignore_cursor_events(true)?;
            app.manage(native_overlay::NativeOverlayService::spawn(
                true,
                ink.hwnd()?.0 as isize,
            ));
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
                    let _ = panel(app.clone(), e.id().as_ref());
                })
                .build(app)?;
            if handle.global_shortcut().register("Ctrl+Shift+Space").is_err() {
                let _ = handle
                    .get_webview_window("main")
                    .unwrap()
                    .set_title("StarDive · 指令快捷键已占用");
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
        .run(tauri::generate_context!())
        .expect("StarDive WebView2");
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

        app.manage(native_overlay::NativeOverlayService::spawn(true, 0));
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
        assert_eq!(protected("ink"), Some(true));
    }
}

#[cfg(test)]
mod pointer_tests {
    use super::*;

    #[test]
    fn negative_origin_and_edges_do_not_invent_positions() {
        let region = json!([-1920, -150, 1920, 1080]);
        assert_eq!(relative_pixel(-1920., -150., &region), Some([0, 0]));
        assert_eq!(relative_pixel(-1., 929., &region), Some([1919, 1079]));
        assert_eq!(relative_pixel(0., 100., &region), None);
        assert_eq!(relative_pixel(-100., 930., &region), None);
        assert_eq!(relative_pixel(-1921., 0., &region), None);
        assert_eq!(relative_pixel(-1., 0., &Value::Null), None);
    }
}
