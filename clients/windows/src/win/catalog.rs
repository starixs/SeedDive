//! Live Windows application catalog discovery with short in-process caching:
//! 1. `shell:AppsFolder` (localized display name + AUMID + verified `.exe` path)
//! 2. `.exe` version metadata (`FileDescription` / `ProductName`) via `GetFileVersionInfoW`
//! 3. System default browser via Registry `HKCU\...\UrlAssociations\http\UserChoice`

use std::collections::HashMap;
use std::ffi::c_void;
use std::sync::{Mutex, OnceLock};
use std::time::Duration;

use windows::Win32::Foundation::PROPERTYKEY;
use windows::Win32::Storage::FileSystem::{GetFileVersionInfoSizeW, GetFileVersionInfoW, VerQueryValueW};
use windows::Win32::System::Com::CoTaskMemFree;
use windows::Win32::System::Registry::{HKEY_CLASSES_ROOT, HKEY_CURRENT_USER, RRF_RT_REG_SZ, RegGetValueW};
use windows::Win32::UI::Shell::{
    BHID_EnumItems, IEnumShellItems, IShellItem, IShellItem2, SHCreateItemFromParsingName, SIGDN_NORMALDISPLAY,
};
use windows::core::{GUID, HSTRING, Interface, PCWSTR, PWSTR, w};

use crate::catalog::{self, CatalogEntry, DefaultBrowser, TimedSingleFlightCache, VersionNames};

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

const CACHE_TTL: Duration = Duration::from_secs(60);

fn apps_folder_cache() -> &'static TimedSingleFlightCache<Vec<CatalogEntry>> {
    static CACHE: OnceLock<TimedSingleFlightCache<Vec<CatalogEntry>>> = OnceLock::new();
    CACHE.get_or_init(|| TimedSingleFlightCache::new(CACHE_TTL))
}

fn default_browser_cache() -> &'static TimedSingleFlightCache<Option<DefaultBrowser>> {
    static CACHE: OnceLock<TimedSingleFlightCache<Option<DefaultBrowser>>> = OnceLock::new();
    CACHE.get_or_init(|| TimedSingleFlightCache::new(CACHE_TTL))
}

// Keep benign Start Menu shortcut telemetry allow-list identical to launch.rs.
pub(super) fn benign_shortcut_args(args: &str) -> bool {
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
    // SAFETY: IShellItem strings are NUL-terminated and caller-owned.
    let text = unsafe { ptr.to_string() }.ok();
    unsafe { CoTaskMemFree(Some(ptr.0.cast())) };
    text
}

/// Scan `shell:AppsFolder` once and return all verified desktop & packaged entries.
pub(super) fn scan_apps_folder() -> Vec<CatalogEntry> {
    let mut entries = Vec::new();
    // SAFETY: COM is initialized by win::init; reads only the system AppsFolder.
    unsafe {
        let Ok(root) = SHCreateItemFromParsingName::<_, _, IShellItem>(w!("shell:AppsFolder"), None) else {
            return entries;
        };
        let Ok(items) = root.BindToHandler::<_, IEnumShellItems>(None, &BHID_EnumItems) else {
            return entries;
        };
        loop {
            let mut slot = [None];
            if items.Next(&mut slot, None).is_err() {
                break;
            }
            let Some(item) = slot[0].take() else { break };
            let Some(label) = shell_text(item.GetDisplayName(SIGDN_NORMALDISPLAY)) else {
                continue;
            };
            let label = label.trim().to_string();
            if label.is_empty() {
                continue;
            }
            let Ok(info) = item.cast::<IShellItem2>() else {
                continue;
            };
            let id = shell_text(info.GetString(&APP_ID)).unwrap_or_default();
            if id.contains('!') && id.chars().all(|c| c.is_ascii_alphanumeric() || ".!_-".contains(c)) {
                let target = shell_text(info.GetString(&TARGET)).filter(|p| catalog::is_local_exe(p));
                let stem = target.as_deref().and_then(catalog::exe_stem);
                entries.push(CatalogEntry {
                    display_name: label,
                    exe_path: target,
                    exe_stem: stem,
                    aumid: Some(id),
                });
            } else if let Some(path) = shell_text(info.GetString(&TARGET))
                && catalog::is_local_exe(&path)
                && shell_text(info.GetString(&ARGUMENTS)).is_none_or(|a| benign_shortcut_args(&a))
            {
                let stem = catalog::exe_stem(&path);
                entries.push(CatalogEntry {
                    display_name: label,
                    exe_path: Some(path),
                    exe_stem: stem,
                    aumid: None,
                });
            }
        }
    }
    entries
}

/// Cached `shell:AppsFolder` catalog (60s TTL, single-flight coalesced).
pub fn apps_folder_cached() -> Vec<CatalogEntry> {
    apps_folder_cache().get_or_load_if(scan_apps_folder, |entries| !entries.is_empty())
}

/// Warm both the default browser registry lookup and the `shell:AppsFolder`
/// catalog on a dedicated background thread so the first `open` command hits
/// warm in-memory state instead of paying cold Shell enumeration latency.
/// Safe to call repeatedly: skips spawning when both caches are already fresh
/// or loading, and coalesces with any overlapping foreground lookup.
#[cfg(feature = "client-core")]
pub fn prewarm_async() {
    if apps_folder_cache().is_fresh_or_loading() && default_browser_cache().is_fresh_or_loading() {
        return;
    }
    let _ = std::thread::Builder::new().name("catalog-prewarm".into()).spawn(|| {
        let Ok(_com) = super::initialize_com() else {
            return;
        };
        freefall_client_core::timing::mark("catalog_prewarm_start");
        let _ = default_browser_cached();
        let _ = apps_folder_cached();
        freefall_client_core::timing::mark("catalog_prewarm_done");
    });
}

fn reg_string(root: windows::Win32::System::Registry::HKEY, subkey: &str, value: Option<&str>) -> Option<String> {
    let sub = HSTRING::from(subkey);
    let val = value.map(HSTRING::from);
    let mut bytes = 0u32;
    // SAFETY: read-only registry query to measure required buffer length.
    let status = unsafe {
        RegGetValueW(
            root,
            &sub,
            val.as_ref().map_or(PCWSTR::null(), |v| PCWSTR(v.as_ptr())),
            RRF_RT_REG_SZ,
            None,
            None,
            Some(&mut bytes),
        )
    };
    if status.is_err() || bytes < 2 {
        return None;
    }
    let mut buf = vec![0u16; (bytes as usize).div_ceil(2)];
    let mut actual = (buf.len() * 2) as u32;
    // SAFETY: writable UTF-16 buffer sized to `actual` bytes.
    let status = unsafe {
        RegGetValueW(
            root,
            &sub,
            val.as_ref().map_or(PCWSTR::null(), |v| PCWSTR(v.as_ptr())),
            RRF_RT_REG_SZ,
            None,
            Some(buf.as_mut_ptr().cast::<c_void>()),
            Some(&mut actual),
        )
    };
    if status.is_err() {
        return None;
    }
    let end = buf.iter().position(|&c| c == 0).unwrap_or(buf.len());
    let text = String::from_utf16_lossy(&buf[..end]).trim().to_string();
    (!text.is_empty()).then_some(text)
}

/// Read the system default HTTP browser from Windows Registry (`http\UserChoice`),
/// cached 60s with single-flight coalescing.
pub(crate) fn default_browser_cached() -> Option<DefaultBrowser> {
    default_browser_cache().get_or_load(read_default_browser)
}

fn read_default_browser() -> Option<DefaultBrowser> {
    let prog_id = reg_string(
        HKEY_CURRENT_USER,
        r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\http\UserChoice",
        Some("ProgId"),
    )?;
    let cmd = reg_string(HKEY_CLASSES_ROOT, &format!(r"{prog_id}\shell\open\command"), None)?;
    let exe_path = catalog::parse_command_exe(&cmd)?;
    let exe_stem = catalog::exe_stem(&exe_path)?;
    Some(DefaultBrowser {
        prog_id,
        exe_path,
        exe_stem,
    })
}

fn query_ver_string(buf: &[u8], subblock: &str) -> Option<String> {
    let block = HSTRING::from(subblock);
    let mut ptr: *mut c_void = std::ptr::null_mut();
    let mut len = 0u32;
    // SAFETY: `buf` holds the version resource populated by GetFileVersionInfoW;
    // `ptr` points into `buf` and stays valid for the lifetime of `buf`.
    let ok = unsafe { VerQueryValueW(buf.as_ptr().cast(), &block, &mut ptr, &mut len) }.as_bool();
    if !ok || ptr.is_null() || len == 0 {
        return None;
    }
    let slice = unsafe { std::slice::from_raw_parts(ptr.cast::<u16>(), len as usize) };
    let end = slice.iter().position(|&c| c == 0).unwrap_or(slice.len());
    let text = String::from_utf16_lossy(&slice[..end]).trim().to_string();
    (!text.is_empty()).then_some(text)
}

fn read_version_names(image_path: &str) -> VersionNames {
    let path = HSTRING::from(image_path);
    let mut handle = 0u32;
    // SAFETY: read-only query of PE version resource size.
    let size = unsafe { GetFileVersionInfoSizeW(&path, Some(&mut handle)) };
    if size == 0 || size > 4 * 1024 * 1024 {
        return VersionNames::default();
    }
    let mut buf = vec![0u8; size as usize];
    // SAFETY: `buf` is `size` bytes long.
    if unsafe { GetFileVersionInfoW(&path, Some(0), size, buf.as_mut_ptr().cast()) }.is_err() {
        return VersionNames::default();
    }
    let mut langs: Vec<String> = Vec::new();
    let mut ptr: *mut c_void = std::ptr::null_mut();
    let mut len = 0u32;
    // SAFETY: read translation table (pairs of u16 language/codepage IDs).
    if unsafe { VerQueryValueW(buf.as_ptr().cast(), w!(r"\VarFileInfo\Translation"), &mut ptr, &mut len) }.as_bool()
        && !ptr.is_null()
        && len >= 4
    {
        let words = unsafe { std::slice::from_raw_parts(ptr.cast::<u16>(), (len as usize) / 2) };
        for pair in words.chunks_exact(2) {
            langs.push(format!("{:04x}{:04x}", pair[0], pair[1]));
        }
    }
    for fallback in ["080404b0", "040904b0", "040904e4"] {
        if !langs.iter().any(|l| l.eq_ignore_ascii_case(fallback)) {
            langs.push(fallback.to_string());
        }
    }
    let pick = |field: &str| {
        langs
            .iter()
            .find_map(|lang| query_ver_string(&buf, &format!(r"\StringFileInfo\{lang}\{field}")))
    };
    VersionNames {
        file_description: pick("FileDescription"),
        product_name: pick("ProductName"),
    }
}

/// Cached `.exe` `FileDescription` / `ProductName` lookup per image path.
pub fn version_names_cached(image_path: &str) -> VersionNames {
    static CACHE: OnceLock<Mutex<HashMap<String, VersionNames>>> = OnceLock::new();
    let key = image_path.to_ascii_lowercase();
    let lock = CACHE.get_or_init(|| Mutex::new(HashMap::new()));
    if let Ok(guard) = lock.lock()
        && let Some(cached) = guard.get(&key)
    {
        return cached.clone();
    }
    let names = read_version_names(image_path);
    if let Ok(mut guard) = lock.lock() {
        guard.insert(key, names.clone());
    }
    names
}

#[cfg(all(test, feature = "client-core"))]
mod tests {
    use super::*;

    #[test]
    fn reads_real_windows_default_browser_and_explorer_version_metadata() {
        let browser = default_browser_cached();
        assert!(browser.is_some(), "expected Windows http\\UserChoice default browser");
        let b = browser.unwrap();
        assert!(
            catalog::is_local_exe(&b.exe_path),
            "unexpected browser path: {}",
            b.exe_path
        );

        let root = std::env::var("SystemRoot").unwrap_or_else(|_| r"C:\Windows".into());
        let explorer = format!(r"{root}\explorer.exe");
        let ver = version_names_cached(&explorer);
        assert!(
            ver.file_description.is_some(),
            "explorer.exe should expose FileDescription"
        );
    }

    #[test]
    fn apps_folder_cache_accelerates_repeat_scans() {
        use std::time::Instant;

        let _com = super::super::init().unwrap();
        let t0 = Instant::now();
        let first = apps_folder_cached();
        let cold = t0.elapsed();
        assert!(!first.is_empty(), "shell:AppsFolder should not be empty");
        let t1 = Instant::now();
        let second = apps_folder_cached();
        let warm = t1.elapsed();
        assert_eq!(first.len(), second.len());
        assert!(
            warm < Duration::from_millis(20),
            "warm cached lookup should be instant (cold={cold:?}, warm={warm:?})"
        );
    }

    #[test]
    fn async_prewarm_populates_catalog_for_instant_first_lookup() {
        use std::time::Instant;

        prewarm_async();
        // Calling a second time while loading or warm is a safe no-op.
        prewarm_async();
        let deadline = Instant::now() + Duration::from_secs(5);
        while !apps_folder_cache().is_fresh_or_loading() && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(5));
        }
        // First foreground lookup coalesces onto the background prewarm and returns entries.
        let entries = apps_folder_cached();
        assert!(!entries.is_empty(), "prewarmed shell:AppsFolder should not be empty");
        // Subsequent lookup is strictly warm in memory.
        let t0 = Instant::now();
        let warm = apps_folder_cached();
        let elapsed = t0.elapsed();
        assert_eq!(entries.len(), warm.len());
        assert!(
            elapsed < Duration::from_millis(20),
            "post-prewarm lookup should be hot (elapsed={elapsed:?})"
        );
    }
}
