//! The real Windows backends. Compiled on Windows only; every decision they
//! make lives in the OS-neutral modules next to this one, tested on any OS.

pub mod audio;
pub mod ax;
pub mod ax_guard;
mod bound_text;
pub mod capture;
pub mod catalog;
pub mod d3d_tile_diff;
mod explorer;
pub mod input;
pub mod interrupt;
pub mod jpeg;
mod landing;
mod launch;
pub mod monitor;
pub mod overlay;
mod private_click;
pub mod probe;
mod receiver;

use std::os::windows::process::CommandExt;
use std::path::Path;
use std::time::{Duration, Instant};
use std::{marker::PhantomData, rc::Rc};

use freefall_client_core::backend::Backends;
use freefall_client_core::privacy::TargetBinding;
use windows::Win32::Foundation::{HWND, RECT};
use windows::Win32::Graphics::Dwm::{DWMWA_EXTENDED_FRAME_BOUNDS, DwmGetWindowAttribute};
use windows::Win32::System::Com::{
    CLSCTX_LOCAL_SERVER, COINIT_MULTITHREADED, CoCreateInstance, CoInitializeEx, CoUninitialize,
};
use windows::Win32::UI::HiDpi::{DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2, SetProcessDpiAwarenessContext};
use windows::Win32::UI::Shell::{AO_NONE, ApplicationActivationManager, IApplicationActivationManager};
use windows::Win32::UI::WindowsAndMessaging::{
    GA_ROOTOWNER, GWL_STYLE, GetAncestor, GetWindowLongPtrW, GetWindowRect, IsIconic, IsWindowVisible, SW_RESTORE,
    SW_SHOW, SW_SHOWNOACTIVATE, SetForegroundWindow, ShowWindowAsync, WS_CAPTION, WS_SYSMENU,
};
use windows::core::{HSTRING, PCWSTR};

use crate::catalog as app_catalog;
use crate::winlist;

/// Keeps the current thread's COM apartment initialized until dropped.
///
/// The `Rc` marker prevents this guard from being sent to another thread.
#[must_use = "keep the COM apartment alive while using COM on this thread"]
pub struct ComApartment {
    _thread_bound: PhantomData<Rc<()>>,
}

impl Drop for ComApartment {
    fn drop(&mut self) {
        // SAFETY: this guard is created only after successful initialization
        // and cannot be sent to another thread.
        unsafe { CoUninitialize() };
    }
}

/// Sets process-wide DPI awareness and initializes an MTA COM apartment
/// on the calling thread. Keep the returned guard alive while using COM.
pub fn init() -> Result<ComApartment, String> {
    // SAFETY: process-wide setting, called before any window or COM object.
    unsafe {
        // Fails when already set (by a manifest): fine either way.
        let _ = SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    }
    initialize_com()
}

/// Initialize COM on the calling thread and retain its lifetime in a guard.
fn initialize_com() -> Result<ComApartment, String> {
    // SAFETY: CoInitializeEx initializes the current thread's COM apartment.
    let hr = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) };
    if hr.is_err() {
        return Err(format!("COM: {}", windows::core::Error::from(hr)));
    }
    Ok(ComApartment {
        _thread_bound: PhantomData,
    })
}

/// The app instance for `--private NAME`: the process of the topmost visible
/// window whose executable is NAME.exe (a Store app's through its frame).
/// When none matches, the error lists the windows that were considered.
pub fn find_target(name: &str) -> Result<TargetBinding, String> {
    prepare_target(name, None, true)
}

fn has_positive_bounds(h: HWND) -> bool {
    let mut r = RECT::default();
    // SAFETY: read-only bounds check on a potentially stale HWND.
    unsafe {
        if DwmGetWindowAttribute(
            h,
            DWMWA_EXTENDED_FRAME_BOUNDS,
            &mut r as *mut RECT as *mut std::ffi::c_void,
            size_of::<RECT>() as u32,
        )
        .is_err()
            && GetWindowRect(h, &mut r).is_err()
        {
            return false;
        }
    }
    r.right > r.left && r.bottom > r.top
}

fn restore_window_non_blocking(hwnd: isize, binding: TargetBinding, background: bool) -> bool {
    let h = probe::hwnd(hwnd);
    let cmd = if background { SW_SHOWNOACTIVATE } else { SW_RESTORE };
    // SAFETY: verified target HWND; SW_SHOWNOACTIVATE restores without stealing focus.
    unsafe {
        if interrupt::check().is_err() {
            return false;
        }
        let _ = ShowWindowAsync(h, cmd);
    }
    let deadline = Instant::now() + Duration::from_millis(1200);
    while Instant::now() < deadline {
        if probe::start_time(binding.pid) != Some(binding.start_time) {
            return false;
        }
        // SAFETY: read-only state checks on the restored window.
        let ready = unsafe { IsWindowVisible(h).as_bool() && !IsIconic(h).as_bool() } && has_positive_bounds(h);
        if ready {
            return true;
        }
        std::thread::sleep(Duration::from_millis(15));
    }
    false
}

/// For Drive mode (`background == false`), ensure a visible background target
/// window is promoted to the foreground before the first frame is sent to the
/// planner (< 1 ms fast-path when already in front; bounded 300 ms wait otherwise).
fn ensure_foreground_bounded(hwnd: isize, binding: TargetBinding) {
    if probe::frontmost() == Some(binding) {
        return;
    }
    freefall_client_core::timing::mark("private_prefocus_begin");
    let h = probe::hwnd(hwnd);
    // SAFETY: verified target HWND; requested only for explicit Drive mode.
    unsafe {
        if interrupt::check().is_err() {
            return;
        }
        let _ = SetForegroundWindow(h);
    }
    let deadline = Instant::now() + Duration::from_millis(300);
    while Instant::now() < deadline {
        if probe::frontmost() == Some(binding) {
            freefall_client_core::timing::mark("private_prefocus_done");
            return;
        }
        std::thread::sleep(Duration::from_millis(15));
    }
    freefall_client_core::timing::mark("private_prefocus_unconfirmed");
}

fn is_hidden_main_window(w: &winlist::RawWindow) -> bool {
    if w.visible || w.cloaked || w.tool {
        return false;
    }
    let h = probe::hwnd(w.hwnd);
    let required = (WS_CAPTION | WS_SYSMENU).0;
    // SAFETY: read-only window style & ancestor checks; never touch owned helper popups.
    unsafe { GetAncestor(h, GA_ROOTOWNER) == h && (GetWindowLongPtrW(h, GWL_STYLE) as u32 & required) == required }
}

pub(super) fn spawn_breakaway(
    cmd: &mut std::process::Command,
    base_flags: u32,
) -> std::io::Result<std::process::Child> {
    crate::spawn_breakaway_with(base_flags, |flags| cmd.creation_flags(flags).spawn())
}

fn wake_single_instance_catalog(target: &app_catalog::ResolvedTarget) -> bool {
    match target {
        app_catalog::ResolvedTarget::Packaged(aumid) => {
            if winlist::refusal(aumid).is_some() {
                return false;
            }
            // SAFETY: COM is initialized; activate only a verified catalog AUMID with no arguments.
            unsafe {
                let Ok(manager) = CoCreateInstance::<_, IApplicationActivationManager>(
                    &ApplicationActivationManager,
                    None,
                    CLSCTX_LOCAL_SERVER,
                ) else {
                    return false;
                };
                if interrupt::check().is_err() {
                    return false;
                }
                manager
                    .ActivateApplication(&HSTRING::from(aumid.as_str()), PCWSTR::null(), AO_NONE)
                    .is_ok()
            }
        }
        app_catalog::ResolvedTarget::Desktop(path) => {
            if !app_catalog::is_local_exe(path) || winlist::refusal(path).is_some() || !Path::new(path).is_file() {
                return false;
            }
            let Some(parent) = Path::new(path).parent() else {
                return false;
            };
            let mut cmd = std::process::Command::new(path);
            cmd.current_dir(parent)
                .env_clear()
                .envs(std::env::vars_os().filter(|(k, _)| {
                    matches!(
                        k.to_string_lossy().to_ascii_uppercase().as_str(),
                        "SYSTEMROOT"
                            | "WINDIR"
                            | "USERPROFILE"
                            | "LOCALAPPDATA"
                            | "APPDATA"
                            | "PROGRAMDATA"
                            | "PATH"
                            | "TEMP"
                            | "TMP"
                            | "USERNAME"
                            | "USERDOMAIN"
                            | "PROGRAMFILES"
                            | "PROGRAMFILES(X86)"
                            | "PUBLIC"
                    )
                }))
                .stdin(std::process::Stdio::null())
                .stdout(std::process::Stdio::null())
                .stderr(std::process::Stdio::null());
            if interrupt::check().is_err() {
                return false;
            }
            spawn_breakaway(&mut cmd, 0).is_ok()
        }
    }
}

/// Resolve and prepare the target app for `--private NAME`:
/// 1. Matches by executable stem, `.exe` version metadata (`FileDescription`/`ProductName`),
///    system default browser (`http\UserChoice`), thin bilingual aliases, and cached `shell:AppsFolder`.
/// 2. Automatically restores taskbar-minimized windows (`SW_SHOWNOACTIVATE` in background mode
///    to avoid stealing foreground focus; `SW_RESTORE` in foreground/drive mode).
/// 3. Wakes tray-hidden main windows or single-instance catalog entries (AUMID / verified `.exe`)
///    while strictly preserving Private-mode process binding (`STARDIVE_BOUND_INSTANCE`) and
///    refusal boundaries (`WindowsTerminal`, `ApplicationFrameHost`).
pub fn prepare_target(name: &str, expected: Option<TargetBinding>, background: bool) -> Result<TargetBinding, String> {
    if let Some(refused) = winlist::refusal(name) {
        return Err(refused);
    }
    if let Some(exp) = expected
        && probe::start_time(exp.pid) != Some(exp.start_time)
    {
        return Err("selected application changed".into());
    }

    let browser = catalog::default_browser_cached();
    let apps_cache = std::cell::OnceCell::<Vec<app_catalog::CatalogEntry>>::new();
    let apps_folder = || apps_cache.get_or_init(catalog::apps_folder_cached);

    let raws = probe::raw_windows();
    let start_memo = probe::memo_start_time();

    // Collect running process classifications strictly aligned with Mac ApplicationNames.swift:
    // Identity (exe stem / AUMID / PE FileDescription/ProductName / http\UserChoice) strictly
    // outranks Localized (shell:AppsFolder display name), and a tie (>= 2 distinct apps at the
    // deciding tier) resolves to miss (None) — never guessing by enumeration order.
    let select_candidate = |raws: &[winlist::RawWindow],
                            memo: &dyn Fn(u32) -> Option<u64>,
                            entries: &[app_catalog::CatalogEntry]|
     -> Result<Option<winlist::TargetMatch>, String> {
        let mut classified: Vec<(String, app_catalog::MatchTier)> = Vec::new();
        for w in raws {
            if !w.on_screen() && !w.minimized_candidate() {
                continue;
            }
            let (pid, _) = winlist::owner(w);
            if memo(pid).is_none() {
                continue;
            }
            let Some(path) = probe::image_path(pid) else { continue };
            let ver = catalog::version_names_cached(&path);
            let aumid = probe::package_app_id(pid);
            if let Some(tier) =
                app_catalog::classify_process(name, &path, aumid.as_deref(), &ver, browser.as_ref(), entries)
            {
                let key = app_catalog::canonical_app_key(&path, aumid.as_deref());
                classified.push((key, tier));
            }
        }
        let Some(winner_key) = app_catalog::decide_unique_app(classified) else {
            return Ok(None);
        };
        winlist::find_target_candidate(raws, name, expected, memo, &probe::image_path, &|pid, path| {
            let aumid = probe::package_app_id(pid);
            app_catalog::canonical_app_key(path, aumid.as_deref()) == winner_key
        })
    };

    // Fast pass (no AppsFolder scan when Identity already resolves uniquely).
    let mut candidate = select_candidate(&raws, &start_memo, &[])?;

    // Full pass with cached shell:AppsFolder if fast pass missed (and no Identity tie occurred).
    let identity_tied = {
        let mut id_keys: Vec<String> = Vec::new();
        for w in &raws {
            if !w.on_screen() && !w.minimized_candidate() {
                continue;
            }
            let (pid, _) = winlist::owner(w);
            if start_memo(pid).is_none() {
                continue;
            }
            let Some(path) = probe::image_path(pid) else { continue };
            let ver = catalog::version_names_cached(&path);
            let aumid = probe::package_app_id(pid);
            if app_catalog::classify_process(name, &path, aumid.as_deref(), &ver, browser.as_ref(), &[])
                == Some(app_catalog::MatchTier::Identity)
            {
                let k = app_catalog::canonical_app_key(&path, aumid.as_deref());
                if !id_keys.contains(&k) {
                    id_keys.push(k);
                }
            }
        }
        id_keys.len() > 1
    };
    if candidate.is_none() && !identity_tied {
        let entries = apps_folder();
        candidate = select_candidate(&raws, &start_memo, entries)?;
    }

    if let Some(found) = candidate {
        if let Some(exp) = expected
            && found.binding != exp
        {
            return Err("selected application changed".into());
        }
        if found.iconic {
            freefall_client_core::timing::mark("private_restore_begin");
            if !restore_window_non_blocking(found.hwnd, found.binding, background) {
                return Err(winlist::format_no_target(
                    &probe::raw_windows(),
                    name,
                    &probe::memo_start_time(),
                    &probe::image_path,
                    &probe::title,
                ));
            }
            freefall_client_core::timing::mark("private_restore_done");
        }
        if !background {
            ensure_foreground_bounded(found.hwnd, found.binding);
        }
        return Ok(found.binding);
    }
    if identity_tied {
        return Err(winlist::format_no_target(
            &probe::raw_windows(),
            name,
            &probe::memo_start_time(),
            &probe::image_path,
            &probe::title,
        ));
    }

    // Tray-hidden main window fallback: a running instance with an invisible root window.
    let entries = apps_folder();
    let hidden_classified: Vec<(TargetBinding, isize, String, app_catalog::MatchTier)> = raws
        .iter()
        .filter(|w| is_hidden_main_window(w))
        .filter_map(|w| {
            let (pid, _) = winlist::owner(w);
            let st = start_memo(pid)?;
            let path = probe::image_path(pid)?;
            if winlist::refusal(&path).is_some() {
                return None;
            }
            let ver = catalog::version_names_cached(&path);
            let aumid = probe::package_app_id(pid);
            let tier = app_catalog::classify_process(name, &path, aumid.as_deref(), &ver, browser.as_ref(), entries)?;
            let binding = TargetBinding { pid, start_time: st };
            if expected.is_some_and(|exp| exp != binding) {
                return None;
            }
            let key = app_catalog::canonical_app_key(&path, aumid.as_deref());
            Some((binding, w.hwnd, key, tier))
        })
        .collect();
    if let Some(winner_key) =
        app_catalog::decide_unique_app(hidden_classified.iter().map(|(_, _, k, t)| (k.clone(), *t)))
    {
        let hidden_hits: Vec<(TargetBinding, isize)> = hidden_classified
            .iter()
            .filter(|(_, _, k, _)| k == &winner_key)
            .map(|(b, h, _, _)| (*b, *h))
            .collect();
        if let [(binding, hwnd)] = hidden_hits.as_slice() {
            freefall_client_core::timing::mark("private_tray_show_begin");
            let h = probe::hwnd(*hwnd);
            let cmd = if background { SW_SHOWNOACTIVATE } else { SW_SHOW };
            // SAFETY: unique verified hidden main window of the target instance.
            unsafe {
                interrupt::check()?;
                let _ = ShowWindowAsync(h, cmd);
            }
            let deadline = Instant::now() + Duration::from_millis(1200);
            while Instant::now() < deadline {
                if probe::start_time(binding.pid) != Some(binding.start_time) {
                    break;
                }
                let ready = unsafe { IsWindowVisible(h).as_bool() && !IsIconic(h).as_bool() } && has_positive_bounds(h);
                if ready {
                    freefall_client_core::timing::mark("private_tray_show_done");
                    return Ok(*binding);
                }
                std::thread::sleep(Duration::from_millis(15));
            }
        }
    }

    // Tray-hidden without a hidden root window, or not-yet-started single-instance app:
    // wake/launch via verified catalog AUMID or zero-arg local `.exe`, then bind strictly.
    // ADR 0003: background mode must never call ActivateApplication(AO_NONE) or re-spawn
    // an executable, both of which steal foreground focus.
    if !background && let Some(resolved) = app_catalog::resolve_catalog(name, entries, browser.as_ref()) {
        // When pinned to a specific running process, only wake if that exact process is still alive
        // AND matches the resolved executable/package so we never start an unrelated application.
        let allowed = match expected {
            None => true,
            Some(exp) => probe::image_path(exp.pid).is_some_and(|p| match &resolved {
                app_catalog::ResolvedTarget::Desktop(target_path) => app_catalog::same_app_image(target_path, &p),
                app_catalog::ResolvedTarget::Packaged(aumid) => {
                    probe::package_app_id(exp.pid).is_some_and(|id| id.eq_ignore_ascii_case(aumid))
                }
            }),
        };
        if allowed && wake_single_instance_catalog(&resolved) {
            freefall_client_core::timing::mark("private_catalog_wake_begin");
            let deadline = Instant::now() + Duration::from_millis(3500);
            while Instant::now() < deadline {
                let latest = probe::raw_windows();
                let memo = probe::memo_start_time();
                if let Some(found) = select_candidate(&latest, &memo, entries)? {
                    if expected.is_none_or(|exp| exp == found.binding) {
                        if found.iconic {
                            let _ = restore_window_non_blocking(found.hwnd, found.binding, background);
                        }
                        freefall_client_core::timing::mark("private_catalog_wake_done");
                        return Ok(found.binding);
                    }
                }
                std::thread::sleep(Duration::from_millis(40));
            }
        }
    }

    Err(winlist::format_no_target(
        &probe::raw_windows(),
        name,
        &probe::memo_start_time(),
        &probe::image_path,
        &probe::title,
    ))
}

/// Capture, UI Automation, input and the process probe. `target` is the
/// bound instance in Private mode; None for full screen.
pub fn backends(target: Option<TargetBinding>, background: bool) -> Result<Backends, String> {
    backends_with_overlay(target, background, None)
}

/// Like [`backends`], optionally sharing an existing process-wide
/// [`overlay::NativeOverlayService`] (e.g. Tauri's single DirectComposition overlay).
pub fn backends_with_overlay(
    target: Option<TargetBinding>,
    background: bool,
    shared_overlay: Option<overlay::NativeOverlayService>,
) -> Result<Backends, String> {
    let exclude_capture = std::env::var("STARDIVE_OVERLAY_VISIBLE").as_deref() != Ok("1");
    let win_overlay = match shared_overlay {
        Some(service) => overlay::WinOverlay::from_service(service),
        None => overlay::WinOverlay::new(exclude_capture),
    };
    Ok(Backends {
        capture: Box::new(capture::WinCapture::new(target)?),
        ax: Box::new(ax::WinAx::new(background)?),
        input: Box::new(input::WinInput::default()),
        probe: Box::new(probe::WinProbe),
        overlay: Some(Box::new(win_overlay)),
    })
}

#[cfg(test)]
mod tests {
    use super::initialize_com;
    use windows::Win32::System::Com::{
        APTTYPE, APTTYPE_MTA, APTTYPEQUALIFIER, APTTYPEQUALIFIER_IMPLICIT_MTA, APTTYPEQUALIFIER_NONE,
        CoGetApartmentType,
    };

    fn current_apartment() -> windows::core::Result<(i32, i32)> {
        let mut apartment_type = APTTYPE(0);
        let mut qualifier = APTTYPEQUALIFIER(0);

        // SAFETY: both pointers refer to valid writable output values.
        unsafe {
            CoGetApartmentType(&mut apartment_type, &mut qualifier)?;
        }

        Ok((apartment_type.0, qualifier.0))
    }

    fn assert_uninitialized_or_implicit_mta() {
        match current_apartment() {
            Err(error) => assert_eq!(
                error.code(),
                windows::core::HRESULT(0x800401F0u32 as i32),
                "unexpected error querying COM apartment"
            ),
            Ok(state) => assert_eq!(
                state,
                (APTTYPE_MTA.0, APTTYPEQUALIFIER_IMPLICIT_MTA.0),
                "expected an implicit MTA"
            ),
        }
    }

    #[test]
    fn com_apartment_guards_balance_nested_initialization() {
        let _other = initialize_com().expect("parent COM initialization");

        std::thread::spawn(|| {
            assert_uninitialized_or_implicit_mta();

            let first = initialize_com().expect("first COM initialization");

            assert_eq!(
                current_apartment().expect("COM should be initialized"),
                (APTTYPE_MTA.0, APTTYPEQUALIFIER_NONE.0)
            );

            let second = initialize_com().expect("nested COM initialization");
            drop(second);

            assert_eq!(
                current_apartment().expect("first guard should keep COM initialized"),
                (APTTYPE_MTA.0, APTTYPEQUALIFIER_NONE.0)
            );

            drop(first);
            assert_uninitialized_or_implicit_mta();
        })
        .join()
        .expect("COM lifecycle test thread panicked");
    }
}
