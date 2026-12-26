//! Native Windows physical display and application list enumeration for the Tauri shell.
//!
//! Replaces cold-starting Python `bridge.py` for Settings/Island `screens` and `apps`
//! queries while preserving 100% JSON schema compatibility with `clients/windows-app/ui/app.js`
//! and `clients/windows-app/native.py`. Never returns window titles.
//!
//! Reuses `clients/windows/src/catalog.rs` and `clients/windows/src/win/catalog.rs`
//! (60s single-flight cached `shell:AppsFolder` scan + PE `GetFileVersionInfoW` cache)
//! and follows `clients/windows/src/winlist.rs` Store-app (`ApplicationFrameHost` ->
//! `CoreWindow`) ownership semantics.

use std::collections::{HashMap, HashSet};
use std::ffi::c_void;
use std::path::Path;

use serde_json::{Value, json};
use windows::Win32::Foundation::{CloseHandle, FILETIME, HANDLE, HWND, LPARAM, POINT, RECT, RPC_E_CHANGED_MODE};
use windows::Win32::Graphics::Dwm::{DWMWA_CLOAKED, DwmGetWindowAttribute};
use windows::Win32::Graphics::Gdi::{EnumDisplayMonitors, HDC, HMONITOR};
use windows::Win32::Storage::Packaging::Appx::GetApplicationUserModelId;
use windows::Win32::System::Com::{COINIT_MULTITHREADED, CoInitializeEx, CoUninitialize};
use windows::Win32::System::Threading::{
    GetProcessTimes, OpenProcess, PROCESS_NAME_WIN32, PROCESS_QUERY_LIMITED_INFORMATION, QueryFullProcessImageNameW,
};
use windows::Win32::UI::HiDpi::{DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2, SetProcessDpiAwarenessContext};
use windows::Win32::UI::WindowsAndMessaging::{
    EnumChildWindows, EnumWindows, GA_ROOTOWNER, GWL_EXSTYLE, GWL_STYLE, GetAncestor, GetClassNameW, GetCursorPos,
    GetWindowLongPtrW, GetWindowTextLengthW, GetWindowThreadProcessId, IsIconic, IsWindowVisible, WS_CAPTION,
    WS_EX_APPWINDOW, WS_EX_TOOLWINDOW, WS_SYSMENU,
};
use windows::core::{BOOL, PWSTR};

use freefall_windows::catalog::CatalogEntry;
use freefall_windows::win::catalog as native_catalog;

const FRAME_HOST_CLASS: &str = "ApplicationFrameWindow";
const CORE_WINDOW_CLASS: &str = "Windows.UI.Core.CoreWindow";
const EXCLUDED_STEMS: &[&str] = &[
    "stardivedesktop",
    "stardive-windows",
    "applicationframehost",
    "windowsterminal",
];
const EXCLUDED_TRAY_STEMS: &[&str] = &["cmd", "conhost", "powershell", "pwsh", "explorer"];
const GENERIC_VERSION_NAMES: &[&str] = &[
    "microsoft® windows® operating system",
    "microsoft windows operating system",
    "windows operating system",
];

/// Physical display entry matching `native.py::screens()` JSON schema.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ScreenItem {
    pub key: String,
    pub bounds: [i32; 4],
    pub pointer: bool,
    pub label: String,
}

impl ScreenItem {
    pub fn to_json(&self) -> Value {
        json!({
            "key": self.key,
            "bounds": self.bounds,
            "pointer": self.pointer,
            "label": self.label,
        })
    }
}

/// Application instance entry matching `native.py::apps()` JSON schema.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AppItem {
    pub label: String,
    pub key: String,
    pub exec: String,
    pub display_name: String,
    pub file_description: Option<String>,
    pub product_name: Option<String>,
    pub state: String,
}

impl AppItem {
    pub fn to_json(&self) -> Value {
        json!({
            "label": self.label,
            "key": self.key,
            "exec": self.exec,
            "display_name": self.display_name,
            "file_description": self.file_description,
            "product_name": self.product_name,
            "state": self.state,
        })
    }
}

struct ComScope(bool);

impl ComScope {
    fn enter() -> Self {
        // SAFETY: thread-local COM initialization for `shell:AppsFolder` enumeration.
        let hr = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) };
        if hr.is_ok() {
            Self(true)
        } else if hr == RPC_E_CHANGED_MODE {
            // Already initialized on this thread in STA mode; do not balance with CoUninitialize.
            Self(false)
        } else {
            Self(false)
        }
    }
}

impl Drop for ComScope {
    fn drop(&mut self) {
        if self.0 {
            // SAFETY: balances a successful CoInitializeEx on the same thread.
            unsafe { CoUninitialize() };
        }
    }
}

struct ProcessHandle(HANDLE);

impl Drop for ProcessHandle {
    fn drop(&mut self) {
        // SAFETY: closes handle returned by OpenProcess once.
        unsafe {
            let _ = CloseHandle(self.0);
        }
    }
}

fn open_process_query(pid: u32) -> Option<ProcessHandle> {
    if pid == 0 {
        return None;
    }
    // SAFETY: read-only process query handle owned by ProcessHandle.
    unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, false, pid) }
        .ok()
        .map(ProcessHandle)
}

fn ensure_dpi_aware() {
    // SAFETY: idempotent process-wide DPI awareness request (fails harmlessly if already set).
    unsafe {
        let _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    }
}

fn format_screens(mut raw: Vec<(isize, [i32; 4])>, cursor: Option<[i32; 2]>) -> Vec<ScreenItem> {
    raw.sort_by_key(|(_, b)| (b[0] != 0 || b[1] != 0, b[0], b[1], b[2], b[3]));
    raw.into_iter()
        .enumerate()
        .map(|(idx, (handle, bounds))| {
            let [l, t, r, b] = bounds;
            let pointer = cursor.is_some_and(|[px, py]| l <= px && px < r && t <= py && py < b);
            ScreenItem {
                key: format!("{handle},{l},{t},{r},{b}"),
                bounds,
                pointer,
                label: format!("显示器 {} · {} × {}", idx + 1, r - l, b - t),
            }
        })
        .collect()
}

unsafe extern "system" fn collect_monitor(handle: HMONITOR, _dc: HDC, rect: *mut RECT, lparam: LPARAM) -> BOOL {
    if !rect.is_null() {
        // SAFETY: `lparam` points to `Vec<(isize, [i32; 4])>` owned by `screens()`.
        let out = unsafe { &mut *(lparam.0 as *mut Vec<(isize, [i32; 4])>) };
        let r = unsafe { *rect };
        out.push((handle.0 as isize, [r.left, r.top, r.right, r.bottom]));
    }
    BOOL(1)
}

/// Enumerate physical monitors in native Rust without spawning Python.
pub fn screens() -> Result<Vec<ScreenItem>, String> {
    ensure_dpi_aware();
    let mut pt = POINT::default();
    // SAFETY: read-only cursor query into stack POINT.
    let cursor = unsafe { GetCursorPos(&mut pt).is_ok() }.then_some([pt.x, pt.y]);

    let mut raw: Vec<(isize, [i32; 4])> = Vec::new();
    // SAFETY: `raw` outlives EnumDisplayMonitors and callback only pushes into it.
    let ok = unsafe {
        EnumDisplayMonitors(
            None,
            None,
            Some(collect_monitor),
            LPARAM(&mut raw as *mut Vec<(isize, [i32; 4])> as isize),
        )
    };
    if !ok.as_bool() {
        return Err("无法读取显示器".into());
    }
    Ok(format_screens(raw, cursor))
}

/// Return `screens()` formatted as JSON matching `native.py::screens()`.
pub fn screens_json() -> Result<Value, String> {
    Ok(Value::Array(screens()?.into_iter().map(|s| s.to_json()).collect()))
}

#[derive(Debug, Clone)]
struct ProcessIdentity {
    stem: String,
    key: String,
    image_path: String,
}

fn filetime_u64(ft: FILETIME) -> u64 {
    ((ft.dwHighDateTime as u64) << 32) | (ft.dwLowDateTime as u64)
}

fn identity_with_path(pid: u32) -> Option<ProcessIdentity> {
    let proc = open_process_query(pid)?;
    let (mut created, mut exited, mut kernel, mut user) = (
        FILETIME::default(),
        FILETIME::default(),
        FILETIME::default(),
        FILETIME::default(),
    );
    // SAFETY: four valid stack out-pointers.
    unsafe { GetProcessTimes(proc.0, &mut created, &mut exited, &mut kernel, &mut user) }.ok()?;
    let created_ticks = filetime_u64(created);

    let mut buf = vec![0u16; 4096];
    let mut len = buf.len() as u32;
    // SAFETY: writable UTF-16 buffer of `len` units.
    unsafe { QueryFullProcessImageNameW(proc.0, PROCESS_NAME_WIN32, PWSTR(buf.as_mut_ptr()), &mut len) }.ok()?;
    let image_path = String::from_utf16_lossy(&buf[..len as usize]);
    let stem = Path::new(&image_path).file_stem().and_then(|s| s.to_str())?.to_string();
    if stem.is_empty() {
        return None;
    }
    Some(ProcessIdentity {
        stem,
        key: format!("{pid},{created_ticks}"),
        image_path,
    })
}

fn package_app_id(pid: u32) -> Option<String> {
    let proc = open_process_query(pid)?;
    let mut buf = [0u16; 256];
    let mut len = buf.len() as u32;
    // SAFETY: writable buffer sized to `len` UTF-16 code units.
    let status = unsafe { GetApplicationUserModelId(proc.0, &mut len, Some(PWSTR(buf.as_mut_ptr()))) };
    if status.is_err() || len < 2 || (len as usize) > buf.len() {
        return None;
    }
    String::from_utf16(&buf[..(len as usize - 1)]).ok()
}

fn window_pid(h: HWND) -> u32 {
    let mut pid = 0u32;
    // SAFETY: read-only query.
    unsafe {
        GetWindowThreadProcessId(h, Some(&mut pid));
    }
    pid
}

fn window_class(h: HWND) -> String {
    let mut buf = [0u16; 128];
    // SAFETY: valid stack buffer.
    let n = unsafe { GetClassNameW(h, &mut buf) };
    String::from_utf16_lossy(&buf[..n.max(0) as usize])
}

unsafe extern "system" fn collect_hwnd(h: HWND, lparam: LPARAM) -> BOOL {
    // SAFETY: `lparam` points to `Vec<HWND>` alive for the duration of EnumWindows / EnumChildWindows.
    let out = unsafe { &mut *(lparam.0 as *mut Vec<HWND>) };
    out.push(h);
    BOOL(1)
}

fn resolve_store_frame_identity(frame: HWND, host_pid: u32) -> Option<ProcessIdentity> {
    if window_class(frame) != FRAME_HOST_CLASS {
        return None;
    }
    let mut children: Vec<HWND> = Vec::new();
    // SAFETY: callback only pushes child HWNDs into `children`.
    let _ = unsafe {
        EnumChildWindows(
            Some(frame),
            Some(collect_hwnd),
            LPARAM(&mut children as *mut Vec<HWND> as isize),
        )
    };
    let mut owners = HashSet::new();
    for child in children {
        if window_class(child) == CORE_WINDOW_CLASS {
            let child_pid = window_pid(child);
            if child_pid != 0 && child_pid != host_pid {
                owners.insert(child_pid);
            }
        }
    }
    if owners.len() != 1 || window_pid(frame) != host_pid {
        return None;
    }
    let real_pid = *owners.iter().next()?;
    identity_with_path(real_pid)
}

struct CatalogIndex<'a> {
    by_aumid: HashMap<String, &'a CatalogEntry>,
    by_path: HashMap<String, &'a CatalogEntry>,
    by_stem: HashMap<String, &'a CatalogEntry>,
}

impl<'a> CatalogIndex<'a> {
    fn build(entries: &'a [CatalogEntry]) -> Self {
        let mut by_aumid = HashMap::new();
        let mut by_path = HashMap::new();
        let mut by_stem = HashMap::new();
        for entry in entries {
            if let Some(aumid) = &entry.aumid {
                by_aumid.entry(aumid.to_ascii_lowercase()).or_insert(entry);
            }
            if let Some(exe_path) = &entry.exe_path {
                let p = exe_path.replace('/', "\\").to_ascii_lowercase();
                if let Some((dir, file)) = p.rsplit_once('\\') {
                    by_path.entry(format!("{dir}\\app\\{file}")).or_insert(entry);
                }
                by_path.entry(p).or_insert(entry);
            }
            if let Some(stem) = &entry.exe_stem {
                by_stem.entry(stem.to_ascii_lowercase()).or_insert(entry);
            }
        }
        Self {
            by_aumid,
            by_path,
            by_stem,
        }
    }
}

fn pick_display_name(
    stem: &str,
    image_path: &str,
    aumid: Option<&str>,
    file_description: Option<&str>,
    product_name: Option<&str>,
    index: &CatalogIndex<'_>,
) -> String {
    if let Some(id) = aumid
        && let Some(hit) = index.by_aumid.get(&id.to_ascii_lowercase())
    {
        return hit.display_name.clone();
    }
    if !image_path.is_empty() {
        let norm_path = image_path.replace('/', "\\").to_ascii_lowercase();
        if let Some(hit) = index.by_path.get(&norm_path) {
            return hit.display_name.clone();
        }
    }
    if let Some(hit) = index.by_stem.get(&stem.to_ascii_lowercase()) {
        return hit.display_name.clone();
    }
    for candidate in [file_description, product_name].into_iter().flatten() {
        let trimmed = candidate.trim();
        if !trimmed.is_empty() && !GENERIC_VERSION_NAMES.iter().any(|g| trimmed.to_lowercase() == *g) {
            return trimmed.to_string();
        }
    }
    stem.to_string()
}

fn is_tool_only(ex_style: u32) -> bool {
    (ex_style & WS_EX_TOOLWINDOW.0) != 0 && (ex_style & WS_EX_APPWINDOW.0) == 0
}

fn is_excluded_stem(stem: &str) -> bool {
    let low = stem.to_ascii_lowercase();
    EXCLUDED_STEMS.contains(&low.as_str())
}

fn is_excluded_tray_stem(stem: &str) -> bool {
    let low = stem.to_ascii_lowercase();
    EXCLUDED_TRAY_STEMS.contains(&low.as_str())
}

fn state_suffix(state: &str) -> &'static str {
    match state {
        "minimized" => " · 最小化",
        "tray" => " · 托盘",
        _ => "",
    }
}

#[derive(Debug, Clone)]
struct CollectedApp {
    stem: String,
    key: String,
    state: &'static str,
    image_path: String,
}

/// Enumerate visible, minimized taskbar, and tray-hidden single-instance desktop apps
/// in native Rust (reusing `clients/windows/src/win/catalog.rs` 60s cached catalog).
pub fn apps() -> Result<Vec<AppItem>, String> {
    ensure_dpi_aware();
    let _com = ComScope::enter();

    let mut hwnds: Vec<HWND> = Vec::new();
    // SAFETY: `hwnds` outlives EnumWindows and callback only pushes into it.
    let ok = unsafe { EnumWindows(Some(collect_hwnd), LPARAM(&mut hwnds as *mut Vec<HWND> as isize)) };
    if ok.is_err() {
        return Err("无法列出应用".into());
    }

    let mut visible_or_min: HashMap<String, CollectedApp> = HashMap::new();
    let mut hidden_candidates: HashMap<String, CollectedApp> = HashMap::new();
    let mut pid_cache: HashMap<u32, Option<ProcessIdentity>> = HashMap::new();

    let mut resolve_window = |h: HWND| -> Option<ProcessIdentity> {
        let pid = window_pid(h);
        let cached = pid_cache
            .entry(pid)
            .or_insert_with(|| identity_with_path(pid))
            .clone()?;
        if cached.stem.eq_ignore_ascii_case("applicationframehost") {
            resolve_store_frame_identity(h, pid)
        } else {
            Some(cached)
        }
    };

    let caption_sysmenu = (WS_CAPTION | WS_SYSMENU).0;

    for h in hwnds {
        // SAFETY: read-only window queries; stale HWNDs fail harmlessly.
        let visible = unsafe { IsWindowVisible(h).as_bool() };
        if visible {
            let iconic = unsafe { IsIconic(h).as_bool() };
            if !iconic && unsafe { GetWindowTextLengthW(h) } == 0 {
                continue;
            }
            if iconic {
                let ex = unsafe { GetWindowLongPtrW(h, GWL_EXSTYLE) } as u32;
                if is_tool_only(ex) {
                    continue;
                }
            }
            let mut cloaked = 0u32;
            let is_cloaked =
                unsafe { DwmGetWindowAttribute(h, DWMWA_CLOAKED, &mut cloaked as *mut u32 as *mut c_void, 4) }.is_ok()
                    && cloaked != 0;
            if is_cloaked {
                continue;
            }
            let Some(rec) = resolve_window(h) else {
                continue;
            };
            if is_excluded_stem(&rec.stem) {
                continue;
            }
            let state = if iconic { "minimized" } else { "visible" };
            let replace = match visible_or_min.get(&rec.stem) {
                None => true,
                Some(prev) => prev.state == "minimized" && state == "visible",
            };
            if replace {
                visible_or_min.insert(
                    rec.stem.clone(),
                    CollectedApp {
                        stem: rec.stem,
                        key: rec.key,
                        state,
                        image_path: rec.image_path,
                    },
                );
            }
        } else {
            // Fast kernel-style pre-filter before GetWindowTextLengthW to avoid cross-process
            // message overhead on hundreds of hidden system windows.
            let style = unsafe { GetWindowLongPtrW(h, GWL_STYLE) } as u32;
            if (style & caption_sysmenu) != caption_sysmenu {
                continue;
            }
            let ex = unsafe { GetWindowLongPtrW(h, GWL_EXSTYLE) } as u32;
            if is_tool_only(ex) {
                continue;
            }
            if unsafe { GetWindowTextLengthW(h) } == 0 {
                continue;
            }
            if unsafe { GetAncestor(h, GA_ROOTOWNER) } != h {
                continue;
            }
            let Some(rec) = resolve_window(h) else {
                continue;
            };
            if is_excluded_stem(&rec.stem) || is_excluded_tray_stem(&rec.stem) {
                continue;
            }
            hidden_candidates
                .entry(rec.stem.clone())
                .or_insert_with(|| CollectedApp {
                    stem: rec.stem,
                    key: rec.key,
                    state: "tray",
                    image_path: rec.image_path,
                });
        }
    }

    let catalog_entries = native_catalog::apps_folder_cached();
    let index = CatalogIndex::build(&catalog_entries);

    // Promote hidden main windows only when they match an installed catalog app (real tray apps).
    for (name, info) in hidden_candidates {
        if visible_or_min.contains_key(&name) {
            continue;
        }
        let path_low = info.image_path.replace('/', "\\").to_ascii_lowercase();
        if index.by_path.contains_key(&path_low) || index.by_stem.contains_key(&name.to_ascii_lowercase()) {
            visible_or_min.insert(name, info);
        }
    }

    let mut items: Vec<AppItem> = visible_or_min
        .into_values()
        .map(|info| {
            let pid = info
                .key
                .split(',')
                .next()
                .and_then(|s| s.parse::<u32>().ok())
                .unwrap_or(0);
            let aumid = package_app_id(pid);
            let ver = native_catalog::version_names_cached(&info.image_path);
            let display_name = pick_display_name(
                &info.stem,
                &info.image_path,
                aumid.as_deref(),
                ver.file_description.as_deref(),
                ver.product_name.as_deref(),
                &index,
            );
            let label = format!("{display_name}{}", state_suffix(info.state));
            AppItem {
                label,
                key: info.key,
                exec: info.stem,
                display_name,
                file_description: ver.file_description,
                product_name: ver.product_name,
                state: info.state.to_string(),
            }
        })
        .collect();

    items.sort_by(|a, b| {
        a.display_name
            .to_lowercase()
            .cmp(&b.display_name.to_lowercase())
            .then_with(|| a.exec.to_lowercase().cmp(&b.exec.to_lowercase()))
    });

    Ok(items)
}

/// Return `apps()` formatted as JSON matching `native.py::apps()`.
pub fn apps_json() -> Result<Value, String> {
    Ok(Value::Array(apps()?.into_iter().map(|a| a.to_json()).collect()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn screen_formatting_matches_native_py_order_keys_and_labels() {
        let raw = vec![
            (65539isize, [1920, 0, 3840, 1080]),
            (65537isize, [0, 0, 1920, 1080]),
            (65541isize, [-1280, 0, 0, 720]),
        ];
        let items = format_screens(raw, Some([2100, 500]));
        assert_eq!(items.len(), 3);
        // Primary monitor at (0, 0) comes first, then lexicographical by bounds.
        assert_eq!(items[0].key, "65537,0,0,1920,1080");
        assert_eq!(items[0].label, "显示器 1 · 1920 × 1080");
        assert!(!items[0].pointer);

        assert_eq!(items[1].key, "65541,-1280,0,0,720");
        assert_eq!(items[1].label, "显示器 2 · 1280 × 720");
        assert!(!items[1].pointer);

        assert_eq!(items[2].key, "65539,1920,0,3840,1080");
        assert_eq!(items[2].label, "显示器 3 · 1920 × 1080");
        assert!(items[2].pointer);

        let val = items[2].to_json();
        assert_eq!(val["key"], "65539,1920,0,3840,1080");
        assert_eq!(val["bounds"], json!([1920, 0, 3840, 1080]));
        assert_eq!(val["pointer"], true);
        assert_eq!(val["label"], "显示器 3 · 1920 × 1080");
    }

    #[test]
    fn display_name_resolution_matches_catalog_pe_and_fallback_priority() {
        let entries = vec![
            CatalogEntry {
                display_name: "样例聊天".into(),
                exe_path: Some(r"C:\Apps\SampleChat\SampleChat.exe".into()),
                exe_stem: Some("samplechat".into()),
                aumid: None,
            },
            CatalogEntry {
                display_name: "样例记事".into(),
                exe_path: None,
                exe_stem: None,
                aumid: Some("Example.SampleNotes_8wekyb3d8bbwe!App".into()),
            },
        ];
        let idx = CatalogIndex::build(&entries);

        // 1. AUMID beats everything.
        assert_eq!(
            pick_display_name(
                "Notes",
                r"C:\Notes\Notes.exe",
                Some("Example.SampleNotes_8wekyb3d8bbwe!App"),
                Some("PE Desc"),
                Some("PE Prod"),
                &idx,
            ),
            "样例记事"
        );
        // 2. Launcher -> app\worker path matches catalog entry.
        assert_eq!(
            pick_display_name(
                "SampleChat",
                r"C:\Apps\SampleChat\app\SampleChat.exe",
                None,
                None,
                None,
                &idx,
            ),
            "样例聊天"
        );
        // 3. Generic Windows OS version string is skipped in favor of ProductName / stem.
        assert_eq!(
            pick_display_name(
                "notepad",
                r"C:\Windows\notepad.exe",
                None,
                Some("Microsoft® Windows® Operating System"),
                Some("Custom Editor"),
                &idx,
            ),
            "Custom Editor"
        );
        assert_eq!(
            pick_display_name(
                "notepad",
                r"C:\Windows\notepad.exe",
                None,
                Some("Windows Operating System"),
                None,
                &idx,
            ),
            "notepad"
        );
    }

    #[test]
    fn app_json_contains_all_expected_fields_and_state_suffixes() {
        let item = AppItem {
            label: format!("样例聊天{}", state_suffix("minimized")),
            key: "4321,133800000000000000".into(),
            exec: "SampleChat".into(),
            display_name: "样例聊天".into(),
            file_description: Some("Sample Chat".into()),
            product_name: None,
            state: "minimized".into(),
        };
        let v = item.to_json();
        assert_eq!(v["label"], "样例聊天 · 最小化");
        assert_eq!(v["key"], "4321,133800000000000000");
        assert_eq!(v["exec"], "SampleChat");
        assert_eq!(v["display_name"], "样例聊天");
        assert_eq!(v["file_description"], "Sample Chat");
        assert!(v["product_name"].is_null());
        assert_eq!(v["state"], "minimized");
    }

    #[test]
    fn live_native_screens_and_apps_enumerate_without_python() {
        let screen_list = screens().expect("native screens()");
        assert!(!screen_list.is_empty(), "expected at least one display");
        for (i, s) in screen_list.iter().enumerate() {
            assert!(s.label.starts_with(&format!("显示器 {} · ", i + 1)));
            assert_eq!(s.key.split(',').count(), 5);
            assert!(s.bounds[2] > s.bounds[0] && s.bounds[3] > s.bounds[1]);
        }

        let app_list = apps().expect("native apps()");
        for a in &app_list {
            assert!(!a.key.is_empty() && a.key.contains(','));
            assert!(!a.exec.is_empty());
            assert!(!a.display_name.is_empty());
            assert!(matches!(a.state.as_str(), "visible" | "minimized" | "tray"));
            assert!(!is_excluded_stem(&a.exec));
        }
    }
}
