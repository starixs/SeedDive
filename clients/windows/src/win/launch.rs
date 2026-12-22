//! Drive-only application activation. Resolve a display name against AppsFolder.
//! Never execute a model-supplied path, command line, URL or shortcut.
use super::{input, monitor, probe};
use std::path::Path;
use std::time::{Duration, Instant};
use windows::Win32::Foundation::{HWND, PROPERTYKEY};
use windows::Win32::System::Com::{CLSCTX_LOCAL_SERVER, CoCreateInstance, CoTaskMemFree};
use windows::Win32::UI::Shell::{
    AO_NONE, ApplicationActivationManager, BHID_EnumItems, IApplicationActivationManager, IEnumShellItems, IShellItem,
    IShellItem2, SHCreateItemFromParsingName, SIGDN_NORMALDISPLAY,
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
                if !local_exe(&path) || shell_text(info.GetString(&ARGUMENTS)).is_some_and(|s| !s.is_empty()) {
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

fn foreground_matches(h: HWND, app: &App, activated: Option<u32>) -> bool {
    if h.0.is_null() || !input::in_scope(h) {
        return false;
    }
    let pid = probe::owner_of(h).0;
    match app {
        App::Desktop(path) => probe::image_path(pid).is_some_and(|v| v.eq_ignore_ascii_case(path)),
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

pub(super) fn activate(name: &str) -> Result<(), String> {
    if std::env::var_os("STARDIVE_DISPLAY").is_none() || std::env::var("STARDIVE_DESKTOP_UI").as_deref() != Ok("1") {
        return Err("off_target_window".into());
    }
    let epoch = monitor::motion_epoch().ok_or("input: stopped")?;
    let app = find(name)?;
    check(epoch)?;
    let mut activated = None;
    let mut before = Vec::new();
    match &app {
        App::Desktop(path) => {
            let mut hits = probe::raw_windows().into_iter().filter(|w| {
                w.visible
                    && !w.tool
                    && !w.cloaked
                    && probe::image_path(w.pid).is_some_and(|v| v.eq_ignore_ascii_case(path))
            });
            if let Some(w) = hits.next() {
                let h = probe::hwnd(w.hwnd);
                if hits.next().is_some() {
                    return Err("ambiguous_app".into());
                }
                if !foreground_matches(h, &app, None) {
                    return Err("off_target_window".into());
                }
                check(epoch)?;
                // SAFETY: use the existing matching HWND only. The result is verified below.
                unsafe {
                    if IsIconic(h).as_bool() {
                        let _ = ShowWindowAsync(h, SW_RESTORE);
                    }
                    let _ = SetForegroundWindow(h);
                }
            } else {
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
            }
        }
        App::Packaged(id) => {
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
    let mut requested = false;
    let mut ambiguous = false;
    loop {
        check(epoch)?;
        // SAFETY: read-only query. No launch retry on timeout or focus refusal.
        let front = unsafe { GetForegroundWindow() };
        if foreground_matches(front, &app, activated) && unsafe { GetForegroundWindow() } == front {
            freefall_client_core::timing::mark("open_verified");
            return check(epoch);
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
                freefall_client_core::timing::mark("open_focus_requested");
                // SAFETY: the same PID or package identity, scope and motion epoch were rechecked.
                unsafe {
                    if IsIconic(h).as_bool() {
                        let _ = ShowWindowAsync(h, SW_RESTORE);
                    }
                    if !SetForegroundWindow(h).as_bool() {
                        freefall_client_core::timing::mark("open_focus_denied");
                    }
                }
            }
        }
        if Instant::now() >= until {
            if ambiguous {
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
