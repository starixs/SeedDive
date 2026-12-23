//! Drive-only application activation. Resolve a display name against AppsFolder.
//! Never execute a model-supplied path, command line, URL or shortcut.
use super::{input, monitor, probe};
use freefall_client_core::timing::mark;
use std::path::Path;
use std::time::{Duration, Instant};
use windows::Win32::Foundation::{HWND, PROPERTYKEY};
use windows::Win32::System::Com::{CLSCTX_LOCAL_SERVER, CoCreateInstance, CoTaskMemFree};
use windows::Win32::UI::Shell::{
    AO_NONE, ApplicationActivationManager, BHID_EnumItems, IApplicationActivationManager, IEnumShellItems, IShellItem,
    IShellItem2, SHCreateItemFromParsingName, SIGDN_NORMALDISPLAY,
};
use windows::Win32::UI::WindowsAndMessaging::{
    GA_ROOTOWNER, GWL_STYLE, GetAncestor, GetWindowLongPtrW, SW_SHOW, WS_CAPTION, WS_SYSMENU,
};
use windows::Win32::UI::WindowsAndMessaging::{
    GetForegroundWindow, IsIconic, SW_RESTORE, SetForegroundWindow, ShowWindowAsync,
};
use windows::core::{GUID, HSTRING, Interface, PCWSTR, PWSTR, w};

const APP_ID: PROPERTYKEY = PROPERTYKEY {
    fmtid: GUID::from_u128(0x9f4c2855_9f79_4b39_a8d0_e1d42de1d5f3),
    pid: 5,
};
const TARGET: PROPERTYKEY = PROPERTYKEY {
    fmtid: GUID::from_u128(0xb9b4b3fc_2b51_4a42_b5d8_324146afcf25),
    pid: 2,
};
const ARGUMENTS: PROPERTYKEY = PROPERTYKEY {
    fmtid: GUID::from_u128(0x436f2667_14e2_4feb_b30a_146c53b5b674),
    pid: 100,
};

#[derive(Clone, Debug, PartialEq)]
enum App {
    Desktop(String),
    Packaged(String),
}

fn valid_name(s: &str) -> bool {
    !s.trim().is_empty()
        && s.trim() == s
        && s.len() <= 160
        && !s.starts_with(['-', '.'])
        && !s.contains(['\\', '/', ':', '"', '<', '>', '|', '?', '*'])
        && !s.chars().any(char::is_control)
}

fn local_exe(path: &str) -> bool {
    let p = path.as_bytes();
    p.len() > 6
        && p[0].is_ascii_alphabetic()
        && p[1..3] == *b":\\"
        && !path[3..].contains([':', '"', '/', '%'])
        && path.to_ascii_lowercase().ends_with(".exe")
        && !path.split('\\').any(|part| part == "..")
}

// Windows 10/11 Start Menu shortcuts for mainstream browsers and desktop apps
// often include harmless launch-origin telemetry flags while still launching
// cleanly when invoked directly with no arguments. Reject all other flags.
fn benign_shortcut_args(args: &str) -> bool {
    let trimmed = args.trim();
    if trimmed.is_empty() {
        return true;
    }
    trimmed.split_whitespace().all(|token| {
        matches!(
            token.to_ascii_lowercase().as_str(),
            "--source-shortcut-location=start-menu"
                | "--source-shortcut-location=desktop"
                | "--source-shortcut-location=taskbar"
                | "--launch-from=startmenu"
                | "--launch-from=start-menu"
                | "--launch-from=desktop"
                | "--launch-from=taskbar"
                | "/from=startmenu"
                | "/from=desktop"
                | "/from=taskbar"
        )
    })
}

unsafe fn shell_text(value: windows::core::Result<PWSTR>) -> Option<String> {
    let ptr = value.ok()?;
    if ptr.is_null() {
        return None;
    }
    // SAFETY: IShellItem strings are null-terminated and owned by the caller.
    let text = unsafe { ptr.to_string() }.ok();
    unsafe { CoTaskMemFree(Some(ptr.0.cast())) };
    text
}

fn find(name: &str) -> Result<App, String> {
    if !valid_name(name) {
        return Err("unsupported_app".into());
    }
    let mut result = None;
    // SAFETY: the client initialized COM. This enumerates only the system AppsFolder.
    unsafe {
        let root: IShellItem =
            SHCreateItemFromParsingName(w!("shell:AppsFolder"), None).map_err(|_| "unsupported_app")?;
        let items: IEnumShellItems = root
            .BindToHandler(None, &BHID_EnumItems)
            .map_err(|_| "unsupported_app")?;
        loop {
            let mut slot = [None];
            items.Next(&mut slot, None).map_err(|_| "unsupported_app")?;
            let Some(item) = slot[0].take() else { break };
            let Some(label) = shell_text(item.GetDisplayName(SIGDN_NORMALDISPLAY)) else {
                continue;
            };
            if !label.eq_ignore_ascii_case(name) {
                continue;
            }
            let info: IShellItem2 = item.cast().map_err(|_| "unsupported_app")?;
            let id = shell_text(info.GetString(&APP_ID)).unwrap_or_default();
            let app = if id.contains('!') && id.chars().all(|c| c.is_ascii_alphanumeric() || ".!_-".contains(c)) {
                App::Packaged(id)
            } else {
                let path = shell_text(info.GetString(&TARGET)).ok_or("unsupported_app")?;
                if !local_exe(&path)
                    || shell_text(info.GetString(&ARGUMENTS)).is_some_and(|s| !benign_shortcut_args(&s))
                {
                    return Err("unsupported_app".into());
                }
                App::Desktop(path)
            };
            if result.as_ref().is_some_and(|a| a != &app) {
                return Err("ambiguous_app".into());
            }
            result = Some(app);
        }
    }
    result.ok_or_else(|| "open_not_found".into())
}

fn check(epoch: (u64, u64)) -> Result<(), String> {
    if monitor::motion_epoch() == Some(epoch) {
        Ok(())
    } else {
        Err("input: stopped".into())
    }
}

// Some installed launchers forward to a same-named executable in their own app directory.
// Bind only the exact installed path pair, with no reparse-point redirection.
fn desktop_image(registered: &str, running: &str) -> bool {
    if registered.eq_ignore_ascii_case(running) {
        return true;
    }
    let launcher = Path::new(registered);
    let (Some(parent), Some(file)) = (launcher.parent(), launcher.file_name()) else {
        return false;
    };
    let dir = parent.join("app");
    let worker = dir.join(file);
    if !worker.as_os_str().to_string_lossy().eq_ignore_ascii_case(running) {
        return false;
    }
    use std::os::windows::fs::MetadataExt;
    [&dir, &worker, launcher]
        .into_iter()
        .all(|p| p.symlink_metadata().is_ok_and(|m| m.file_attributes() & 0x400 == 0))
}

fn foreground_matches(h: HWND, app: &App, activated: Option<u32>) -> bool {
    if h.0.is_null() || !input::in_scope(h) {
        return false;
    }
    let pid = probe::owner_of(h).0;
    match app {
        App::Desktop(path) => probe::image_path(pid).is_some_and(|v| desktop_image(path, &v)),
        App::Packaged(id) => {
            activated.is_some()
                && (Some(pid) == activated || probe::package_app_id(pid).is_some_and(|s| s.eq_ignore_ascii_case(id)))
        }
    }
}

fn activation_window(matches: &[(isize, u32)], pid: u32, before: &[isize]) -> Option<isize> {
    // A second instance can coexist with an unrelated older document. Only
    // promote a unique activation PID, newly created window, or sole match.
    let mut exact = matches.iter().filter(|(_, owner)| *owner == pid);
    if let Some(&(h, _)) = exact.next() {
        if exact.next().is_none() {
            return Some(h);
        }
    }
    let mut new = matches.iter().filter(|(h, _)| !before.contains(h));
    if let Some(&(h, _)) = new.next() {
        return new.next().is_none().then_some(h);
    }
    if let [(h, _)] = matches { Some(*h) } else { None }
}

// Read-only snapshot after the deadline. Never promote or retry a window here.
fn desktop_timeout(path: &str) {
    let mut state = "open_no_matching_window";
    for w in probe::raw_windows() {
        if w.tool || !probe::image_path(w.pid).is_some_and(|v| desktop_image(path, &v)) {
            continue;
        }
        if !w.visible || w.cloaked {
            if state == "open_no_matching_window" {
                state = "open_hidden";
            }
            continue;
        }
        let h = probe::hwnd(w.hwnd);
        if !input::in_scope(h) {
            state = "open_scope_mismatch";
            continue;
        }
        // SAFETY: read-only checks of a potentially stale window handle.
        state = unsafe {
            if IsIconic(h).as_bool() {
                "open_still_minimized"
            } else if GetForegroundWindow() == h {
                "open_front_at_snapshot"
            } else {
                "open_not_foreground"
            }
        };
        break;
    }
    mark(state);
}

fn named_main(w: &crate::winlist::RawWindow, name: &str, path: &str) -> bool {
    let h = probe::hwnd(w.hwnd);
    if w.tool || w.cloaked || w.bounds[2] <= w.bounds[0] || w.bounds[3] <= w.bounds[1] {
        return false;
    }
    // SAFETY: read-only queries, never promote an owned popup or invisible helper.
    let required = (WS_CAPTION | WS_SYSMENU).0;
    if unsafe { GetAncestor(h, GA_ROOTOWNER) } != h
        || unsafe { GetWindowLongPtrW(h, GWL_STYLE) } as u32 & required != required
    {
        return false;
    }
    let title = probe::title(w.hwnd);
    title.eq_ignore_ascii_case(name)
        || Path::new(path)
            .file_stem()
            .and_then(|s| s.to_str())
            .is_some_and(|s| title.eq_ignore_ascii_case(s))
}

fn desktop_windows(path: &str) -> Vec<crate::winlist::RawWindow> {
    probe::raw_windows()
        .into_iter()
        .filter(|w| !w.tool && !w.cloaked && probe::image_path(w.pid).is_some_and(|v| desktop_image(path, &v)))
        .collect()
}

// Only a unique, visible shell button on the selected monitor may wake an
// installed app. Never scan the desktop or retry an uncertain Invoke.
fn shell_button(name: &str, epoch: (u64, u64)) -> Result<bool, String> {
    use windows::Win32::System::Com::CLSCTX_INPROC_SERVER;
    use windows::Win32::System::Variant::VARIANT;
    use windows::Win32::UI::Accessibility::{
        CUIAutomation, IUIAutomation, IUIAutomationInvokePattern, TreeScope_Descendants, UIA_ButtonControlTypeId,
        UIA_InvokePatternId, UIA_NamePropertyId,
    };
    let Some(root) = std::env::var_os("SystemRoot") else {
        return Ok(false);
    };
    let shell = Path::new(&root).join("explorer.exe");
    let trusted = |pid| probe::image_path(pid).is_some_and(|p| shell.to_string_lossy().eq_ignore_ascii_case(&p));
    // SAFETY: COM is initialized, all reads are restricted to Explorer's own taskbar.
    unsafe {
        let Ok(uia) = CoCreateInstance::<_, IUIAutomation>(&CUIAutomation, None, CLSCTX_INPROC_SERVER) else {
            return Ok(false);
        };
        let Ok(condition) = uia.CreatePropertyCondition(UIA_NamePropertyId, &VARIANT::from(name)) else {
            return Ok(false);
        };
        let mut found = None;
        for w in probe::raw_windows().into_iter().filter(|w| {
            w.visible
                && !w.cloaked
                && matches!(
                    w.class.as_str(),
                    "Shell_TrayWnd"
                        | "Shell_SecondaryTrayWnd"
                        | "NotifyIconOverflowWindow"
                        | "TopLevelWindowForOverflowXamlIsland"
                )
        }) {
            let h = probe::hwnd(w.hwnd);
            if !trusted(w.pid) || !input::in_scope(h) {
                continue;
            }
            let Ok(items) = uia
                .ElementFromHandle(h)
                .and_then(|e| e.FindAll(TreeScope_Descendants, &condition))
            else {
                continue;
            };
            for i in 0..items.Length().unwrap_or_default() {
                let Ok(e) = items.GetElement(i) else { continue };
                if e.CurrentControlType().ok() != Some(UIA_ButtonControlTypeId)
                    || e.CurrentProcessId().ok() != Some(w.pid as i32)
                    || !e.CurrentIsEnabled().is_ok_and(|b| b.as_bool())
                    || !e.CurrentIsOffscreen().is_ok_and(|b| !b.as_bool())
                {
                    continue;
                }
                if found.is_some() {
                    return Err("ambiguous_app".into());
                }
                found = Some((h, w.pid, e));
            }
        }
        let Some((h, pid, e)) = found else { return Ok(false) };
        let Ok(pattern) = e.GetCurrentPatternAs::<IUIAutomationInvokePattern>(UIA_InvokePatternId) else {
            return Ok(false);
        };
        if !input::in_scope(h)
            || probe::pid_of(h) != pid
            || !trusted(pid)
            || !e.CurrentName().is_ok_and(|n| n == name)
            || !e.CurrentIsOffscreen().is_ok_and(|b| !b.as_bool())
        {
            return Err("off_target_window".into());
        }
        check(epoch)?;
        mark("open_shell_invoke");
        pattern.Invoke().map_err(|_| "focus_unverified".to_string())?;
        Ok(true)
    }
}

fn wake_from_shell(name: &str, epoch: (u64, u64)) -> Result<bool, String> {
    let invoked = shell_button(name, epoch)?;
    check(epoch)?;
    if !invoked && std::env::var("STARDIVE_GATEWAY_MIC").as_deref() == Ok("1") {
        mark("open_needs_location");
        return Err("open_needs_location".into());
    }
    Ok(invoked)
}

fn request_focus(h: HWND) {
    mark("open_focus_requested");
    // SAFETY: callers verified the matching HWND and checked the motion epoch.
    unsafe {
        if IsIconic(h).as_bool() {
            mark(if ShowWindowAsync(h, SW_RESTORE).as_bool() {
                "open_restore_queued"
            } else {
                "open_restore_failed"
            });
        }
        mark(if SetForegroundWindow(h).as_bool() {
            "open_focus_accepted"
        } else {
            "open_focus_denied"
        });
    }
}

pub(super) struct Activation {
    hwnd: isize,
    owner: u32,
    start: u64,
    app: App,
    activated: Option<u32>,
}

impl Activation {
    pub(super) fn state(&self) -> &'static str {
        let h = probe::hwnd(self.hwnd);
        if probe::owner_of(h).0 != self.owner || probe::start_time(self.owner) != Some(self.start) {
            return "unknown";
        }
        // SAFETY: read-only queries. Revalidate the scoped app, including hosted UWP windows.
        unsafe {
            if IsIconic(h).as_bool() {
                "minimized"
            } else if !windows::Win32::UI::WindowsAndMessaging::IsWindowVisible(h).as_bool() {
                "hidden"
            } else if !foreground_matches(h, &self.app, self.activated) {
                "unknown"
            } else if GetForegroundWindow() == h {
                "foreground"
            } else {
                "background"
            }
        }
    }
}

pub(super) fn activate(name: &str) -> Result<Option<Activation>, String> {
    if std::env::var_os("STARDIVE_DISPLAY").is_none() || std::env::var("STARDIVE_DESKTOP_UI").as_deref() != Ok("1") {
        return Err("off_target_window".into());
    }
    let epoch = monitor::motion_epoch().ok_or("input: stopped")?;
    mark("open_lookup");
    let app = find(name)?;
    check(epoch)?;
    let mut activated = None;
    let mut before = Vec::new();
    let mut requested = false;
    let mut restored = None;
    match &app {
        App::Desktop(path) => {
            let windows = desktop_windows(path);
            let mut hits = windows.iter().filter(|w| w.visible);
            let mut hidden = windows.iter().filter(|w| !w.visible && named_main(w, name, path));
            if let Some(w) = hits.next() {
                mark("open_existing");
                let h = probe::hwnd(w.hwnd);
                if hits.next().is_some() {
                    mark("open_ambiguous");
                    return Err("ambiguous_app".into());
                }
                if !foreground_matches(h, &app, None) {
                    mark("open_candidate_rejected");
                    return Err("off_target_window".into());
                }
                check(epoch)?;
                requested = true;
                // SAFETY: do not toggle or reactivate an already focused app.
                if unsafe { GetForegroundWindow() } != h || w.iconic {
                    request_focus(h);
                }
            } else if let Some(w) = hidden.next() {
                let h = probe::hwnd(w.hwnd);
                if hidden.next().is_some() {
                    mark("open_ambiguous");
                    return Err("ambiguous_app".into());
                }
                let start = probe::start_time(w.pid).ok_or("off_target_window")?;
                if !input::on_selected_display(h, None)
                    || probe::pid_of(h) != w.pid
                    || !probe::image_path(w.pid).is_some_and(|v| desktop_image(path, &v))
                    || !named_main(w, name, path)
                {
                    mark("open_candidate_rejected");
                    return Err("off_target_window".into());
                }
                check(epoch)?;
                mark("open_hidden_main");
                // SAFETY: unique catalog-matched main window on the selected monitor.
                if !unsafe { ShowWindowAsync(h, if w.iconic { SW_RESTORE } else { SW_SHOW }) }.as_bool() {
                    mark("open_restore_failed");
                    return Err("focus_unverified".into());
                }
                mark("open_restore_queued");
                restored = Some((w.pid, start));
            } else if windows
                .iter()
                .any(|w| !w.visible && input::on_selected_display(probe::hwnd(w.hwnd), None))
                && wake_from_shell(name, epoch)?
            {
                mark("open_shell_checked");
            } else {
                mark("open_no_visible_candidate");
                if !Path::new(path).is_file() {
                    return Err("open_not_found".into());
                }
                check(epoch)?;
                // Start an installed executable directly with no shell or arguments.
                let _child = std::process::Command::new(path)
                    .current_dir(Path::new(path).parent().ok_or("unsupported_app")?)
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
                    .stderr(std::process::Stdio::null())
                    .spawn()
                    .map_err(|_| "open_failed")?;
                mark("open_spawned");
            }
        }
        App::Packaged(id) => {
            mark("open_packaged");
            before = probe::raw_windows().into_iter().map(|w| w.hwnd).collect();
            // SAFETY: activate only the catalog-provided package ID, without arguments.
            unsafe {
                let manager: IApplicationActivationManager =
                    CoCreateInstance(&ApplicationActivationManager, None, CLSCTX_LOCAL_SERVER)
                        .map_err(|_| "unsupported_app")?;
                check(epoch)?;
                activated = Some(
                    manager
                        .ActivateApplication(&HSTRING::from(id.as_str()), PCWSTR::null(), AO_NONE)
                        .map_err(|_| "open_failed")?,
                );
            }
        }
    }
    let until = Instant::now() + Duration::from_secs(if activated.is_some() { 6 } else { 3 });
    let mut next_probe = Instant::now() + Duration::from_millis(300);
    let mut ambiguous = false;
    loop {
        check(epoch)?;
        // SAFETY: read-only query. No launch retry on timeout or focus refusal.
        let front = unsafe { GetForegroundWindow() };
        if foreground_matches(front, &app, activated)
            && restored.is_none_or(|(pid, start)| probe::pid_of(front) == pid && probe::start_time(pid) == Some(start))
            && unsafe { !IsIconic(front).as_bool() && GetForegroundWindow() == front }
        {
            freefall_client_core::timing::mark("open_verified");
            check(epoch)?;
            let owner = probe::owner_of(front).0;
            return Ok(probe::start_time(owner).map(|start| Activation {
                hwnd: front.0 as isize,
                owner,
                start,
                app,
                activated,
            }));
        }
        // A tray restore or launcher can produce a new HWND without taking focus.
        // Re-enumerate, never start a second instance or repeat an activation.
        if let App::Desktop(path) = &app
            && !requested
            && Instant::now() >= next_probe
        {
            next_probe = Instant::now() + Duration::from_millis(250);
            let windows = desktop_windows(path);
            let mut visible = windows.iter().filter(|w| w.visible);
            if let Some(w) = visible.next() {
                ambiguous = visible.next().is_some();
                let h = probe::hwnd(w.hwnd);
                if !ambiguous
                    && foreground_matches(h, &app, None)
                    && restored.is_none_or(|(pid, start)| w.pid == pid && probe::start_time(pid) == Some(start))
                {
                    check(epoch)?;
                    requested = true;
                    mark("open_reacquired");
                    request_focus(h);
                }
            }
        }
        // Store apps can return a transient launch PID and reuse a hosted CoreWindow.
        // Focus only one verified in-scope match, never issue a second activation.
        if let Some(pid) = activated.filter(|_| !requested && Instant::now() >= next_probe) {
            next_probe = Instant::now() + Duration::from_millis(250);
            let candidates: Vec<_> = probe::raw_windows()
                .into_iter()
                .filter(|w| w.visible && !w.tool && !w.cloaked)
                .filter(|w| foreground_matches(probe::hwnd(w.hwnd), &app, activated))
                .map(|w| (w.hwnd, probe::owner_of(probe::hwnd(w.hwnd)).0))
                .collect();
            ambiguous = candidates.len() > 1;
            if let Some(raw) = activation_window(&candidates, pid, &before) {
                ambiguous = false;
                let h = probe::hwnd(raw);
                check(epoch)?;
                if !foreground_matches(h, &app, activated) {
                    return Err("focus_unverified".into());
                }
                requested = true;
                request_focus(h);
            }
        }
        if Instant::now() >= until {
            mark("open_timeout");
            if let App::Desktop(path) = &app
                && std::env::var("STARDIVE_TIMELINE").as_deref() == Ok("1")
            {
                desktop_timeout(path);
            }
            if ambiguous {
                mark("open_ambiguous");
                return Err("ambiguous_app".into());
            }
            return Err("focus_unverified".into());
        }
        std::thread::sleep(Duration::from_millis(20));
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    #[ignore = "restore one already running desktop application on the selected display, no input or capture"]
    fn restore_running_app() {
        let _com = super::super::init().unwrap();
        let _monitor = monitor::Monitor::start().unwrap();
        let name = std::env::var("STARDIVE_TEST_RUNNING_APP").unwrap();
        let app = find(&name).unwrap();
        let App::Desktop(path) = &app else { panic!() };
        let windows = desktop_windows(path);
        let matches: Vec<_> = windows.iter().filter(|w| named_main(w, &name, path)).collect();
        let [main] = matches.as_slice() else {
            panic!("expected one named top-level window")
        };
        let pid = main.pid;
        let binding = probe::start_time(pid).unwrap();
        eprintln!("original visible={} minimized={}", main.visible, main.iconic);
        let start = Instant::now();
        let status = activate(&name).map(|_| ());
        std::thread::sleep(Duration::from_millis(160));
        // SAFETY: read-only verification of the actual foreground process.
        let front = unsafe { GetForegroundWindow() };
        let visible = desktop_windows(path)
            .into_iter()
            .any(|w| w.visible && !w.iconic && w.pid == pid && named_main(&w, &name, path));
        eprintln!(
            "elapsed_ms={} visible={} front_match={} status={status:?}",
            start.elapsed().as_millis(),
            visible,
            probe::pid_of(front) == pid
        );
        status.unwrap();
        assert!(visible && foreground_matches(front, &app, None));
        assert_eq!(probe::pid_of(front), pid);
        assert_eq!(probe::start_time(pid), Some(binding));
    }
    #[test]
    fn launcher_requires_the_exact_installed_pair() {
        let base = std::env::temp_dir().join(format!("StarDiveLaunch{}", std::process::id()));
        std::fs::create_dir(&base).unwrap();
        let app = base.join("app");
        let stub = base.join("example.exe");
        let exe = app.join("example.exe");
        let matches = || super::desktop_image(stub.to_str().unwrap(), exe.to_str().unwrap());
        assert!(!matches());
        std::fs::create_dir(&app).unwrap();
        std::fs::write(&stub, []).unwrap();
        assert!(!matches());
        std::fs::write(&exe, []).unwrap();
        assert!(matches());
        assert!(!super::desktop_image(stub.to_str().unwrap(), r"C:\other\example.exe"));
        std::fs::remove_file(&stub).unwrap();
        std::fs::remove_file(&exe).unwrap();
        std::fs::remove_dir(&app).unwrap();
        std::fs::remove_dir(&base).unwrap();
    }

    #[test]
    fn activation_identity_or_unique_window_only() {
        let hits = [(1, 10), (2, 20)];
        assert_eq!(activation_window(&hits, 20, &[1, 2]), Some(2));
        assert_eq!(activation_window(&hits, 30, &[1]), Some(2));
        assert_eq!(activation_window(&hits, 30, &[1, 2]), None);
        assert_eq!(activation_window(&hits, 30, &[]), None);
        assert_eq!(activation_window(&[(1, 10), (2, 10)], 10, &[1, 2]), None);
    }
    #[test]
    fn reject_paths_urls_switches_and_remote_targets() {
        for n in ["", "file:///abc", "a/b", r"C:\App.exe", "a\nb", "--flag", "a|b"] {
            assert!(!valid_name(n));
        }
        assert!(valid_name("应用 A"));
        assert!(local_exe(r"C:\Program Files\App\App.exe"));
        for p in [
            r"\\host\share\App.exe",
            r"C:\app.exe -arg",
            r"C:\app.lnk",
            r"C:\a.exe:b.exe",
        ] {
            assert!(!local_exe(p));
        }
        assert!(benign_shortcut_args(""));
        assert!(benign_shortcut_args("   "));
        assert!(benign_shortcut_args("--source-shortcut-location=start-menu"));
        assert!(benign_shortcut_args("--SOURCE-SHORTCUT-LOCATION=Start-Menu"));
        assert!(benign_shortcut_args("--launch-from=startmenu"));
        assert!(benign_shortcut_args("/from=startmenu"));
        for bad in [
            "/c calc.exe",
            "/k cmd",
            "--app=https://example.com",
            "--profile-directory=Default",
            "--source-shortcut-location=start-menu --incognito",
            "/x {1234}",
            "-removeonly",
        ] {
            assert!(!benign_shortcut_args(bad), "should reject: {bad}");
        }
    }
    #[test]
    #[ignore = "read-only catalog check on a Windows desktop"]
    fn catalog_only() {
        let _com = super::super::init().unwrap();
        for name in ["飞书", "计算器"] {
            assert!(find(name).is_ok(), "{name}");
        }
        assert!(find("StarDive nonexistent test 56718").is_err());
    }
}
