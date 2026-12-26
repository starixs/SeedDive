//! Dynamic local application catalog matching (OS-neutral, pure),
//! aligned with macOS `ApplicationNames.swift`.
//!
//! All entries come strictly from live OS & software self-reported metadata:
//! - `shell:AppsFolder` localized display names, AUMIDs and verified `.exe` targets
//! - Running process `.exe` version metadata (`FileDescription`, `ProductName`)
//! - Registry `http\UserChoice` system default browser
//!
//! Zero hardcoded third-party brand aliases. Matching rules:
//! 1. Exact case-insensitive match only (no substring or fuzzy guessing).
//! 2. Original / process identity (exe filename/stem, AUMID, PE `ProductName` /
//!    `FileDescription`) strictly outranks localized display name (`shell:AppsFolder`).
//! 3. A tie (>= 2 distinct apps at the deciding tier) resolves to `None` (miss),
//!    never guessing by enumeration order and never falling through to a weaker tier.

use std::sync::{Condvar, Mutex};
use std::time::{Duration, Instant};

#[cfg(feature = "client-core")]
use crate::winlist::exe_matches;

#[cfg(not(feature = "client-core"))]
fn exe_matches(image_path: &str, name: &str) -> bool {
    let file = image_path.rsplit(['\\', '/']).next().unwrap_or(image_path);
    let stem = file
        .strip_suffix(".exe")
        .or_else(|| file.strip_suffix(".EXE"))
        .unwrap_or(file);
    let want = name.rsplit(['\\', '/']).next().unwrap_or(name);
    let want = want
        .strip_suffix(".exe")
        .or_else(|| want.strip_suffix(".EXE"))
        .unwrap_or(want);
    !want.is_empty() && stem.eq_ignore_ascii_case(want)
}

struct SingleFlightState<T> {
    cached: Option<(Instant, T)>,
    loading: bool,
}

/// Thread-safe TTL cache with single-flight coalescing so an async background
/// prewarm and an overlapping foreground lookup share a single scan.
pub struct TimedSingleFlightCache<T> {
    ttl: Duration,
    state: Mutex<SingleFlightState<T>>,
    ready: Condvar,
}

impl<T> TimedSingleFlightCache<T> {
    pub fn new(ttl: Duration) -> Self {
        Self {
            ttl,
            state: Mutex::new(SingleFlightState {
                cached: None,
                loading: false,
            }),
            ready: Condvar::new(),
        }
    }

    /// True when the cache currently holds a non-expired value or a load is already in flight.
    pub fn is_fresh_or_loading(&self) -> bool {
        let state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        state.loading || state.cached.as_ref().is_some_and(|(at, _)| at.elapsed() < self.ttl)
    }

    /// Return a cached value if still within TTL; otherwise run `load` once
    /// across concurrent callers and cache the result when `should_cache` is true.
    pub fn get_or_load_if<F, P>(&self, load: F, should_cache: P) -> T
    where
        T: Clone,
        F: FnOnce() -> T,
        P: FnOnce(&T) -> bool,
    {
        {
            let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
            loop {
                if let Some((at, value)) = &state.cached
                    && at.elapsed() < self.ttl
                {
                    return value.clone();
                }
                if state.loading {
                    state = self.ready.wait(state).unwrap_or_else(|e| e.into_inner());
                    continue;
                }
                state.loading = true;
                break;
            }
        }

        struct LoadingGuard<'a, T> {
            cache: &'a TimedSingleFlightCache<T>,
            armed: bool,
        }
        impl<T> Drop for LoadingGuard<'_, T> {
            fn drop(&mut self) {
                if self.armed {
                    let mut state = self.cache.state.lock().unwrap_or_else(|e| e.into_inner());
                    state.loading = false;
                    self.cache.ready.notify_all();
                }
            }
        }

        let mut guard = LoadingGuard {
            cache: self,
            armed: true,
        };
        let fresh = load();
        {
            let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
            if should_cache(&fresh) {
                state.cached = Some((Instant::now(), fresh.clone()));
            }
            state.loading = false;
            guard.armed = false;
            self.ready.notify_all();
        }
        fresh
    }

    pub fn get_or_load<F>(&self, load: F) -> T
    where
        T: Clone,
        F: FnOnce() -> T,
    {
        self.get_or_load_if(load, |_| true)
    }
}

/// One verified application entry discovered dynamically from `shell:AppsFolder`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CatalogEntry {
    pub display_name: String,
    pub exe_path: Option<String>,
    pub exe_stem: Option<String>,
    pub aumid: Option<String>,
}

/// System default HTTP browser read from Windows Registry `http\UserChoice`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DefaultBrowser {
    pub prog_id: String,
    pub exe_path: String,
    pub exe_stem: String,
}

/// Process `.exe` version strings read from `GetFileVersionInfoW`.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct VersionNames {
    pub file_description: Option<String>,
    pub product_name: Option<String>,
}

/// How a query matched an application, matching macOS `ApplicationNames.Match`.
/// `Identity` strictly beats `Localized`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MatchTier {
    /// Executable filename/stem, package AUMID, or PE `ProductName`/`FileDescription`
    /// (or the single system default browser from `http\UserChoice`).
    Identity,
    /// Localized display name from `shell:AppsFolder`.
    Localized,
}

/// Normalize an exact label for case-insensitive comparison (trim only, no fuzzy edits).
pub fn normalize_exact(raw: &str) -> String {
    raw.trim().to_lowercase()
}

/// Normalize an executable name or stem (trim, lowercase, optional `.exe` suffix stripped).
pub fn normalize_exe_name(raw: &str) -> String {
    let s = raw.trim().to_lowercase();
    s.strip_suffix(".exe").unwrap_or(&s).to_string()
}

/// Extract the lowercase executable stem from a Windows path, if any.
pub fn exe_stem(path: &str) -> Option<String> {
    let file = path.rsplit(['\\', '/']).next()?.trim();
    let stem = file
        .strip_suffix(".exe")
        .or_else(|| file.strip_suffix(".EXE"))
        .unwrap_or(file);
    (!stem.is_empty()).then(|| stem.to_ascii_lowercase())
}

/// Validate a local `.exe` path (drive-letter anchored, no traversal or args).
pub fn is_local_exe(path: &str) -> bool {
    let p = path.as_bytes();
    p.len() > 6
        && p[0].is_ascii_alphabetic()
        && p[1..3] == *b":\\"
        && !path[3..].contains([':', '"', '/', '%'])
        && path.to_ascii_lowercase().ends_with(".exe")
        && !path.split('\\').any(|part| part == "..")
}

/// Parse the executable path from a Windows shell `open\command` string such as
/// `"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --single-argument %1`.
pub fn parse_command_exe(command: &str) -> Option<String> {
    let s = command.trim();
    if s.is_empty() {
        return None;
    }
    let path = if let Some(rest) = s.strip_prefix('"') {
        rest.split('"').next()?.trim()
    } else {
        let lower = s.to_ascii_lowercase();
        let idx = lower.find(".exe")?;
        let end = idx + 4;
        if let Some(next) = s.as_bytes().get(end)
            && !next.is_ascii_whitespace()
        {
            return None;
        }
        s[..end].trim()
    };
    is_local_exe(path).then(|| path.to_string())
}

/// System-level default-browser query (resolved exclusively via Registry `http\UserChoice`).
pub fn is_default_browser_query(query: &str) -> bool {
    matches!(
        normalize_exact(query).as_str(),
        "浏览器" | "browser" | "默认浏览器" | "系统默认浏览器" | "default browser"
    )
}

/// Whether `registered` (`shell:AppsFolder` target) and `running` (`QueryFullProcessImageNameW`)
/// refer to the same executable (exact path or launcher -> `app/<same>.exe` pair).
pub fn same_app_image(registered: &str, running: &str) -> bool {
    if registered.eq_ignore_ascii_case(running) {
        return true;
    }
    let reg_norm = registered.replace('/', "\\");
    let run_norm = running.replace('/', "\\");
    let Some((reg_dir, reg_file)) = reg_norm.rsplit_once('\\') else {
        return false;
    };
    let expected_worker = format!("{reg_dir}\\app\\{reg_file}");
    expected_worker.eq_ignore_ascii_case(&run_norm)
}

/// Canonical app key for deduplicating multiple processes/windows of the same installed app.
pub fn canonical_app_key(image_path: &str, package_app_id: Option<&str>) -> String {
    if let Some(aumid) = package_app_id
        && !aumid.trim().is_empty()
    {
        return format!("aumid:{}", aumid.trim().to_ascii_lowercase());
    }
    let norm = image_path.replace('/', "\\").to_ascii_lowercase();
    // Collapse `<dir>\app\<name>.exe` onto `<dir>\<name>.exe` so launcher & worker count as one app.
    if let Some((parent, file)) = norm.rsplit_once('\\')
        && let Some(grandparent) = parent.strip_suffix("\\app")
    {
        return format!("exe:{grandparent}\\{file}");
    }
    format!("exe:{norm}")
}

fn exact_eq(candidate: &str, query_norm: &str) -> bool {
    !query_norm.is_empty() && normalize_exact(candidate) == query_norm
}

/// Classify how a running process matches `query` (exact case-insensitive only):
/// - `Some(MatchTier::Identity)` for executable filename/stem, AUMID, PE `ProductName`/
///   `FileDescription`, or the system default browser (`http\UserChoice`).
/// - `Some(MatchTier::Localized)` for an exact `shell:AppsFolder` localized display name.
/// - `None` when not matched.
pub fn classify_process(
    query: &str,
    image_path: &str,
    package_app_id: Option<&str>,
    version: &VersionNames,
    default_browser: Option<&DefaultBrowser>,
    catalog: &[CatalogEntry],
) -> Option<MatchTier> {
    let q = normalize_exact(query);
    if q.is_empty() {
        return None;
    }
    // 1. Identity tier: process executable name/stem, package AUMID, PE version metadata,
    //    or system-level http\UserChoice default browser.
    if exe_matches(image_path, query) {
        return Some(MatchTier::Identity);
    }
    if package_app_id.is_some_and(|id| exact_eq(id, &q)) {
        return Some(MatchTier::Identity);
    }
    if version.product_name.as_deref().is_some_and(|p| exact_eq(p, &q))
        || version.file_description.as_deref().is_some_and(|d| exact_eq(d, &q))
    {
        return Some(MatchTier::Identity);
    }
    if is_default_browser_query(query)
        && let Some(browser) = default_browser
        && (same_app_image(&browser.exe_path, image_path) || exe_matches(image_path, &browser.exe_stem))
    {
        return Some(MatchTier::Identity);
    }
    // 2. Localized tier: exact match on dynamic `shell:AppsFolder` localized display name.
    for entry in catalog {
        if !exact_eq(&entry.display_name, &q) {
            continue;
        }
        if let Some(aumid) = &entry.aumid
            && package_app_id.is_some_and(|pid_aumid| pid_aumid.eq_ignore_ascii_case(aumid))
        {
            return Some(MatchTier::Localized);
        }
        if let Some(path) = &entry.exe_path
            && same_app_image(path, image_path)
        {
            return Some(MatchTier::Localized);
        }
        if let Some(stem) = &entry.exe_stem
            && exe_matches(image_path, stem)
        {
            return Some(MatchTier::Localized);
        }
    }
    None
}

/// Running process descriptor for strict Mac-aligned target selection.
#[derive(Debug, Clone)]
pub struct RunningCandidate<'a> {
    pub app_key: String,
    pub tier: MatchTier,
    pub payload: &'a str,
}

/// Decide the single winning `app_key` across all matched running processes:
/// - `Identity` strictly beats `Localized` (a localized match never beats an identity match).
/// - If >= 2 distinct `app_key`s match at the deciding tier, returns `None` (tie = miss).
pub fn decide_unique_app<I>(matches: I) -> Option<String>
where
    I: IntoIterator<Item = (String, MatchTier)>,
{
    let mut identity: Vec<String> = Vec::new();
    let mut localized: Vec<String> = Vec::new();
    for (key, tier) in matches {
        let bucket = match tier {
            MatchTier::Identity => &mut identity,
            MatchTier::Localized => &mut localized,
        };
        if !bucket.contains(&key) {
            bucket.push(key);
        }
    }
    let winners = if !identity.is_empty() { &identity } else { &localized };
    if winners.len() == 1 {
        Some(winners[0].clone())
    } else {
        None
    }
}

/// Unique dynamic catalog resolution result.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ResolvedTarget {
    Desktop(String),
    Packaged(String),
}

fn entry_target(entry: &CatalogEntry) -> Option<ResolvedTarget> {
    if let Some(aumid) = &entry.aumid {
        Some(ResolvedTarget::Packaged(aumid.clone()))
    } else {
        entry.exe_path.clone().map(ResolvedTarget::Desktop)
    }
}

fn target_key(target: &ResolvedTarget) -> String {
    match target {
        ResolvedTarget::Packaged(aumid) => format!("aumid:{}", aumid.to_ascii_lowercase()),
        ResolvedTarget::Desktop(path) => canonical_app_key(path, None),
    }
}

/// Outcome of a strict dynamic catalog lookup (`lookup_catalog`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CatalogLookup {
    Found(ResolvedTarget),
    Ambiguous,
    NotFound,
}

fn unique_lookup(targets: Vec<ResolvedTarget>) -> CatalogLookup {
    let mut unique: Vec<(String, ResolvedTarget)> = Vec::new();
    for t in targets {
        let k = target_key(&t);
        if !unique.iter().any(|(prev, _)| prev == &k) {
            unique.push((k, t));
        }
    }
    match unique.len() {
        0 => CatalogLookup::NotFound,
        1 => CatalogLookup::Found(unique.remove(0).1),
        _ => CatalogLookup::Ambiguous,
    }
}

/// Native foreground open accepts only the installed display label, never
/// an executable stem, package id, or default-browser alias.
#[cfg(any(windows, test))]
pub(crate) fn lookup_display_name(query: &str, catalog: &[CatalogEntry]) -> CatalogLookup {
    let q = normalize_exact(query);
    unique_lookup(
        catalog
            .iter()
            .filter(|entry| exact_eq(&entry.display_name, &q))
            .filter_map(entry_target)
            .collect(),
    )
}

/// Resolve a query against the dynamic `shell:AppsFolder` catalog and system
/// default browser (`http\UserChoice`), distinguishing `Ambiguous` from `NotFound`
/// while strictly following Mac `ApplicationNames.swift`:
/// - Exact case-insensitive match only, zero hardcoded third-party aliases.
/// - `Identity` (default browser / AUMID / `.exe` filename or stem) strictly beats
///   `Localized` (`shell:AppsFolder` display name).
/// - A tie (>= 2 distinct apps at the deciding tier) returns `CatalogLookup::Ambiguous`.
pub fn lookup_catalog(
    query: &str,
    catalog: &[CatalogEntry],
    default_browser: Option<&DefaultBrowser>,
) -> CatalogLookup {
    let q = normalize_exact(query);
    if q.is_empty() {
        return CatalogLookup::NotFound;
    }
    // 1. System default browser query -> strictly Registry http\UserChoice.
    if is_default_browser_query(query) {
        let Some(browser) = default_browser else {
            return CatalogLookup::NotFound;
        };
        let matches: Vec<ResolvedTarget> = catalog
            .iter()
            .filter(|e| {
                e.exe_path
                    .as_deref()
                    .is_some_and(|p| same_app_image(p, &browser.exe_path))
                    || e.exe_stem
                        .as_deref()
                        .is_some_and(|s| s.eq_ignore_ascii_case(&browser.exe_stem))
            })
            .filter_map(entry_target)
            .collect();
        if !matches.is_empty() {
            return unique_lookup(matches);
        }
        return if is_local_exe(&browser.exe_path) {
            CatalogLookup::Found(ResolvedTarget::Desktop(browser.exe_path.clone()))
        } else {
            CatalogLookup::NotFound
        };
    }

    // 2. Partition all exact matches into Identity vs Localized tiers.
    let q_stem = normalize_exe_name(query);
    let mut identity_hits = Vec::new();
    let mut localized_hits = Vec::new();
    for entry in catalog {
        let Some(target) = entry_target(entry) else {
            continue;
        };
        let is_identity = entry.aumid.as_deref().is_some_and(|id| exact_eq(id, &q))
            || entry
                .exe_stem
                .as_deref()
                .is_some_and(|s| s.eq_ignore_ascii_case(&q_stem))
            || entry.exe_path.as_deref().is_some_and(|p| {
                p.rsplit(['\\', '/'])
                    .next()
                    .is_some_and(|file| file.eq_ignore_ascii_case(query.trim()))
            });
        if is_identity {
            identity_hits.push(target);
        } else if exact_eq(&entry.display_name, &q) {
            localized_hits.push(target);
        }
    }

    if !identity_hits.is_empty() {
        // Identity tier decides; never fall through to Localized on a tie.
        return unique_lookup(identity_hits);
    }
    unique_lookup(localized_hits)
}

/// Resolve a query against the dynamic `shell:AppsFolder` catalog and system
/// default browser (`http\UserChoice`), strictly following Mac `ApplicationNames.swift`:
/// - Exact case-insensitive match only, zero hardcoded third-party aliases.
/// - `Identity` (default browser / AUMID / `.exe` filename or stem) strictly beats
///   `Localized` (`shell:AppsFolder` display name).
/// - A tie (>= 2 distinct apps at the deciding tier) returns `None` (never guesses).
pub fn resolve_catalog(
    query: &str,
    catalog: &[CatalogEntry],
    default_browser: Option<&DefaultBrowser>,
) -> Option<ResolvedTarget> {
    match lookup_catalog(query, catalog, default_browser) {
        CatalogLookup::Found(target) => Some(target),
        CatalogLookup::Ambiguous | CatalogLookup::NotFound => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_catalog() -> Vec<CatalogEntry> {
        vec![
            CatalogEntry {
                display_name: "样例聊天".into(),
                exe_path: Some(r"C:\Apps\SampleChat\SampleChat.exe".into()),
                exe_stem: Some("samplechat".into()),
                aumid: None,
            },
            CatalogEntry {
                display_name: "样例网盘".into(),
                exe_path: Some(r"C:\Program Files\SampleDrive\SampleDrive.exe".into()),
                exe_stem: Some("sampledrive".into()),
                aumid: None,
            },
            CatalogEntry {
                display_name: "Sample Browser".into(),
                exe_path: Some(r"C:\Program Files\SampleBrowser\sbrowser.exe".into()),
                exe_stem: Some("sbrowser".into()),
                aumid: None,
            },
            CatalogEntry {
                display_name: "Alt Browser".into(),
                exe_path: Some(r"C:\Program Files\AltBrowser\altbrowser.exe".into()),
                exe_stem: Some("altbrowser".into()),
                aumid: None,
            },
            CatalogEntry {
                display_name: "样例记事".into(),
                exe_path: None,
                exe_stem: None,
                aumid: Some("Example.SampleNotes_8wekyb3d8bbwe!App".into()),
            },
        ]
    }

    #[test]
    fn native_open_requires_one_exact_installed_display_name() {
        let mut entries = sample_catalog();
        assert!(matches!(
            lookup_display_name("样例聊天", &entries),
            CatalogLookup::Found(ResolvedTarget::Desktop(_))
        ));
        assert!(matches!(
            lookup_display_name("样例记事", &entries),
            CatalogLookup::Found(ResolvedTarget::Packaged(_))
        ));
        for invalid in [
            "SampleChat",
            "SampleChat.exe",
            "browser",
            "Example.SampleNotes_8wekyb3d8bbwe!App",
            "样例聊天 --flag",
            r"C:\Apps\SampleChat\SampleChat.exe",
            "https://example.org",
        ] {
            assert_eq!(lookup_display_name(invalid, &entries), CatalogLookup::NotFound);
        }
        entries[1].display_name = "样例聊天".into();
        assert_eq!(lookup_display_name("样例聊天", &entries), CatalogLookup::Ambiguous);
    }

    fn sample_browser() -> DefaultBrowser {
        DefaultBrowser {
            prog_id: "SampleBrowserHTM".into(),
            exe_path: r"C:\Program Files\SampleBrowser\sbrowser.exe".into(),
            exe_stem: "sbrowser".into(),
        }
    }

    #[test]
    fn parses_quoted_and_unquoted_registry_browser_commands() {
        assert_eq!(
            parse_command_exe(r#""C:\Program Files\SampleBrowser\sbrowser.exe" --single-argument %1"#),
            Some(r"C:\Program Files\SampleBrowser\sbrowser.exe".into())
        );
        assert_eq!(
            parse_command_exe(r"C:\Program Files\AltBrowser\altbrowser.exe %1"),
            Some(r"C:\Program Files\AltBrowser\altbrowser.exe".into())
        );
        assert_eq!(parse_command_exe(r"\\server\share\evil.exe %1"), None);
        assert_eq!(parse_command_exe(r"cmd.exe /c calc"), None);
    }

    #[test]
    fn no_hardcoded_third_party_brand_aliases() {
        let cat = sample_catalog();
        let browser = sample_browser();
        // Unrelated spoken nicknames are NOT hardcoded; only exact system/app names match.
        assert_eq!(resolve_catalog("谷歌浏览器", &cat, Some(&browser)), None);
        assert_eq!(resolve_catalog("微软浏览器", &cat, Some(&browser)), None);
        // Official self-reported names, process stems, and system default browser DO match.
        assert_eq!(
            resolve_catalog("Alt Browser", &cat, Some(&browser)),
            Some(ResolvedTarget::Desktop(
                r"C:\Program Files\AltBrowser\altbrowser.exe".into()
            ))
        );
        assert_eq!(
            resolve_catalog("altbrowser", &cat, Some(&browser)),
            Some(ResolvedTarget::Desktop(
                r"C:\Program Files\AltBrowser\altbrowser.exe".into()
            ))
        );
        assert_eq!(
            resolve_catalog("Sample Browser", &cat, Some(&browser)),
            Some(ResolvedTarget::Desktop(
                r"C:\Program Files\SampleBrowser\sbrowser.exe".into()
            ))
        );
        assert_eq!(
            resolve_catalog("默认浏览器", &cat, Some(&browser)),
            Some(ResolvedTarget::Desktop(
                r"C:\Program Files\SampleBrowser\sbrowser.exe".into()
            ))
        );
        assert_eq!(
            resolve_catalog("浏览器", &cat, Some(&browser)),
            Some(ResolvedTarget::Desktop(
                r"C:\Program Files\SampleBrowser\sbrowser.exe".into()
            ))
        );
        assert_eq!(
            resolve_catalog("browser", &cat, Some(&browser)),
            Some(ResolvedTarget::Desktop(
                r"C:\Program Files\SampleBrowser\sbrowser.exe".into()
            ))
        );
        assert_eq!(
            resolve_catalog("样例网盘", &cat, Some(&browser)),
            Some(ResolvedTarget::Desktop(
                r"C:\Program Files\SampleDrive\SampleDrive.exe".into()
            ))
        );
        assert_eq!(
            resolve_catalog("样例记事", &cat, Some(&browser)),
            Some(ResolvedTarget::Packaged("Example.SampleNotes_8wekyb3d8bbwe!App".into()))
        );
    }

    #[test]
    fn identity_outranks_localized_and_ties_return_none() {
        let cat = vec![
            CatalogEntry {
                display_name: "Notes".into(),
                exe_path: Some(r"C:\Localized\localized_notes.exe".into()),
                exe_stem: Some("localized_notes".into()),
                aumid: None,
            },
            CatalogEntry {
                display_name: "笔记应用".into(),
                exe_path: Some(r"C:\Original\Notes.exe".into()),
                exe_stem: Some("notes".into()),
                aumid: None,
            },
        ];
        // Process identity (`Notes.exe`) strictly beats localized display name (`Notes`).
        assert_eq!(
            resolve_catalog("Notes", &cat, None),
            Some(ResolvedTarget::Desktop(r"C:\Original\Notes.exe".into()))
        );
        // Two distinct apps sharing the same localized display name -> miss (None), never guess.
        let dup_localized = vec![
            CatalogEntry {
                display_name: "工具".into(),
                exe_path: Some(r"C:\A\a.exe".into()),
                exe_stem: Some("a".into()),
                aumid: None,
            },
            CatalogEntry {
                display_name: "工具".into(),
                exe_path: Some(r"C:\B\b.exe".into()),
                exe_stem: Some("b".into()),
                aumid: None,
            },
        ];
        assert_eq!(resolve_catalog("工具", &dup_localized, None), None);
        // Two distinct apps tying at Identity tier must NOT fall through to Localized tier!
        let tie_identity = vec![
            CatalogEntry {
                display_name: "A".into(),
                exe_path: Some(r"C:\A\tool.exe".into()),
                exe_stem: Some("tool".into()),
                aumid: None,
            },
            CatalogEntry {
                display_name: "B".into(),
                exe_path: Some(r"C:\B\tool.exe".into()),
                exe_stem: Some("tool".into()),
                aumid: None,
            },
            CatalogEntry {
                display_name: "tool".into(),
                exe_path: Some(r"C:\C\other.exe".into()),
                exe_stem: Some("other".into()),
                aumid: None,
            },
        ];
        assert_eq!(resolve_catalog("tool", &tie_identity, None), None);
        // Launcher + worker of the same app count as one app, not a tie.
        assert_eq!(
            decide_unique_app([
                (
                    canonical_app_key(r"C:\Apps\SampleChat\SampleChat.exe", None),
                    MatchTier::Localized
                ),
                (
                    canonical_app_key(r"C:\Apps\SampleChat\app\SampleChat.exe", None),
                    MatchTier::Localized
                ),
            ]),
            Some("exe:c:\\apps\\samplechat\\samplechat.exe".into())
        );
    }

    #[test]
    fn classifies_running_processes_strictly_without_substring_guessing() {
        let cat = sample_catalog();
        let browser = sample_browser();
        assert_eq!(
            classify_process(
                "SampleChat",
                r"C:\Apps\SampleChat\app\SampleChat.exe",
                None,
                &VersionNames::default(),
                Some(&browser),
                &cat,
            ),
            Some(MatchTier::Identity)
        );
        assert_eq!(
            classify_process(
                "样例聊天",
                r"C:\Apps\SampleChat\app\SampleChat.exe",
                None,
                &VersionNames::default(),
                Some(&browser),
                &cat,
            ),
            Some(MatchTier::Localized)
        );
        // Substring must never match.
        assert_eq!(
            classify_process(
                "Sample",
                r"C:\Apps\SampleChat\app\SampleChat.exe",
                None,
                &VersionNames::default(),
                Some(&browser),
                &cat,
            ),
            None
        );
        // PE FileDescription matches at Identity tier without needing AppsFolder.
        assert_eq!(
            classify_process(
                "Windows 资源管理器",
                r"C:\Windows\explorer.exe",
                None,
                &VersionNames {
                    file_description: Some("Windows 资源管理器".into()),
                    product_name: None,
                },
                None,
                &[],
            ),
            Some(MatchTier::Identity)
        );
    }

    #[test]
    fn single_flight_cache_coalesces_concurrent_loads_and_respects_ttl() {
        use std::sync::Arc;
        use std::sync::atomic::{AtomicUsize, Ordering};

        let cache = Arc::new(TimedSingleFlightCache::<Vec<u32>>::new(Duration::from_millis(80)));
        let calls = Arc::new(AtomicUsize::new(0));
        assert!(!cache.is_fresh_or_loading());

        let entered = Arc::new((Mutex::new(false), Condvar::new()));
        let release = Arc::new((Mutex::new(false), Condvar::new()));

        let c1 = Arc::clone(&cache);
        let calls1 = Arc::clone(&calls);
        let entered1 = Arc::clone(&entered);
        let release1 = Arc::clone(&release);
        let bg = std::thread::spawn(move || {
            c1.get_or_load_if(
                || {
                    calls1.fetch_add(1, Ordering::SeqCst);
                    {
                        let mut flag = entered1.0.lock().unwrap();
                        *flag = true;
                        entered1.1.notify_all();
                    }
                    let mut go = release1.0.lock().unwrap();
                    while !*go {
                        go = release1.1.wait(go).unwrap();
                    }
                    vec![1, 2, 3]
                },
                |v| !v.is_empty(),
            )
        });

        // Wait until background prewarm is in flight.
        {
            let mut flag = entered.0.lock().unwrap();
            while !*flag {
                flag = entered.1.wait(flag).unwrap();
            }
        }
        assert!(cache.is_fresh_or_loading());

        // Start a foreground lookup while prewarm is still running.
        let c2 = Arc::clone(&cache);
        let calls2 = Arc::clone(&calls);
        let fg = std::thread::spawn(move || {
            c2.get_or_load_if(
                || {
                    calls2.fetch_add(1, Ordering::SeqCst);
                    vec![9]
                },
                |v| !v.is_empty(),
            )
        });

        std::thread::sleep(Duration::from_millis(15));
        {
            let mut go = release.0.lock().unwrap();
            *go = true;
            release.1.notify_all();
        }

        assert_eq!(bg.join().unwrap(), vec![1, 2, 3]);
        assert_eq!(fg.join().unwrap(), vec![1, 2, 3]);
        assert_eq!(calls.load(Ordering::SeqCst), 1, "overlapping calls must coalesce");
        assert!(cache.is_fresh_or_loading());

        // Wait for TTL expiry and verify refresh runs cleanly.
        std::thread::sleep(Duration::from_millis(95));
        assert!(!cache.is_fresh_or_loading());
        let refreshed = cache.get_or_load_if(
            || {
                calls.fetch_add(1, Ordering::SeqCst);
                vec![4, 5]
            },
            |v| !v.is_empty(),
        );
        assert_eq!(refreshed, vec![4, 5]);
        assert_eq!(calls.load(Ordering::SeqCst), 2);
    }

    #[test]
    fn single_flight_cache_does_not_poison_on_empty_or_panic() {
        use std::sync::Arc;

        let cache = Arc::new(TimedSingleFlightCache::<Vec<u32>>::new(Duration::from_secs(30)));

        // Empty result rejected by predicate must not poison the cache.
        let empty = cache.get_or_load_if(Vec::new, |v| !v.is_empty());
        assert!(empty.is_empty());
        assert!(!cache.is_fresh_or_loading());

        // A panicking loader must clear loading state and never deadlock later callers.
        let c = Arc::clone(&cache);
        let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            let _ = c.get_or_load_if(|| -> Vec<u32> { panic!("boom") }, |v| !v.is_empty());
        }));
        assert!(panicked.is_err());
        assert!(!cache.is_fresh_or_loading());

        let recovered = cache.get_or_load_if(|| vec![42], |v| !v.is_empty());
        assert_eq!(recovered, vec![42]);
        assert!(cache.is_fresh_or_loading());
    }
}
