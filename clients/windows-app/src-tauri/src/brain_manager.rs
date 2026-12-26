//! Resident local StarDive Python Brain process manager for Windows Tauri.
//!
//! Mirrors macOS `BrainProcess.swift` lifecycle management and `clients/windows/src/brain.rs`
//! port/probe policy:
//! - Maintains a single resident local Python Brain child process across tasks and live calls.
//! - Preserves PR #241 Ed25519-signed pure-Python hot-updates by booting via `brain/boot.py`
//!   when present.
//! - Launches through the registered `stardive serve` console entry point (keeping the
//!   internal `src/freefall/` Python package path intact for hotfix compatibility while
//!   identifying externally as StarDive).
//! - Tracks launch configuration fingerprints (`provider_spec`, `base_url`, `edition`,
//!   `hotfix_version`, extra args/env, key digest) and gracefully restarts only when the
//!   fingerprint changes or after applying a hotfix.
//! - Generates a 32-byte OS CSPRNG `FREEFALL_OWNER_TOKEN`, probes existing listeners via
//!   `/v1/freefall-probe` (expecting WebSocket Close `1008 "expected /v1/session"`), and
//!   shifts up to 10 subsequent ports when a non-StarDive program occupies the requested port.
//! - Sets `FREEFALL_EXIT_WITH_APP=1` and retains the child's `stdin` write handle so normal
//!   shutdown or host crash delivers EOF immediately and leaves zero orphan processes.

#![allow(dead_code)]

use std::collections::{BTreeMap, VecDeque};
use std::fs::{File, OpenOptions};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{IpAddr, Ipv4Addr, SocketAddr, TcpListener, TcpStream};
use std::os::windows::fs::MetadataExt;
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, ExitStatus, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use windows::Win32::Security::Cryptography::{BCRYPT_USE_SYSTEM_PREFERRED_RNG, BCryptGenRandom};

/// Default loopback port for the local StarDive Brain WebSocket endpoint.
pub const DEFAULT_PORT: u16 = 8765;
/// Maximum consecutive ports tried after `requested_port` when occupied by another program.
pub const FALLBACK_PORTS: u16 = 10;
/// Environment variable through which the Brain receives its per-launch owner token.
pub const OWNER_TOKEN_ENV: &str = "FREEFALL_OWNER_TOKEN";
/// Environment variable instructing the Brain to exit immediately on stdin EOF.
pub const EXIT_WITH_APP_ENV: &str = "FREEFALL_EXIT_WITH_APP";

const CREATE_NO_WINDOW: u32 = 0x0800_0000;
const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x400;
const PROBE_CONNECT_TIMEOUT: Duration = Duration::from_millis(300);
const PROBE_TOTAL_TIMEOUT: Duration = Duration::from_secs(1);
const DEFAULT_START_TIMEOUT: Duration = Duration::from_secs(30);
const DEFAULT_GRACEFUL_STOP_TIMEOUT: Duration = Duration::from_secs(3);
const KEEP_LOG_LINES: usize = 200;
const BRAIN_LOG_MAX_BYTES: u64 = 4 * 1024 * 1024;
const BRAIN_LOG_BACKUPS: u8 = 2;
const MAX_LOG_LINE_BYTES: usize = 16 * 1024;
const MAX_ACTIVE_JSON_BYTES: u64 = 64 * 1024;
const MAX_HOTFIX_FAILURES: i64 = 2;

fn is_raixis_vendor(vendor: &str) -> bool {
    let v = vendor.trim();
    v.eq_ignore_ascii_case("raixis") || v.eq_ignore_ascii_case("raixis-realtime")
}

/// Fallback Python one-liner when `brain/boot.py` and `stardive.exe` are absent,
/// still entering through the `stardive` `console_scripts` entry point from `pyproject.toml`.
const STARDIVE_CONSOLE_SHIM: &str = "import importlib.metadata as m, sys; \
eps = m.entry_points(group='console_scripts', name='stardive'); \
fn = next(iter(eps)).load() if eps else __import__('freefall.cli', fromlist=['main']).main; \
sys.argv = ['stardive', *sys.argv[1:]]; \
raise SystemExit(fn() or 0)";

/// Configuration fingerprint identifying a resident StarDive Brain launch.
///
/// Identical fingerprints reuse the running Brain PID; any change triggers a
/// graceful restart.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BrainFingerprint {
    /// Local loopback host (`"127.0.0.1"`, `"localhost"` -> `"127.0.0.1"`, or `"::1"`).
    pub host: String,
    /// Preferred loopback port (defaults to [`DEFAULT_PORT`]).
    pub port: u16,
    /// Provider spec (e.g. `"raixis:doubao-seed-2-2-turbo"`, `"ollama:qwen3-vl:4b-instruct"`).
    pub provider_spec: String,
    /// Optional custom provider base URL (ignored for official builds and `raixis:*`).
    pub base_url: Option<String>,
    /// Build edition (`"official"` or `"opensource"`).
    pub edition: String,
    /// Active PR #241 hotfix version (automatically detected from `active.json` when `None`).
    pub hotfix_version: Option<String>,
    /// Extra CLI arguments appended to `stardive serve`.
    pub extra_args: Vec<String>,
    /// Non-secret digest of in-memory provider API keys so rotating keys restarts the Brain.
    pub keys_digest: Option<String>,
    /// Non-secret extra environment variables for the Brain child process.
    pub extra_env: BTreeMap<String, String>,
}

impl BrainFingerprint {
    pub fn new(provider_spec: impl Into<String>, official: bool) -> Self {
        Self {
            host: "127.0.0.1".into(),
            port: DEFAULT_PORT,
            provider_spec: provider_spec.into(),
            base_url: None,
            edition: if official {
                "official".into()
            } else {
                "opensource".into()
            },
            hotfix_version: None,
            extra_args: Vec::new(),
            keys_digest: None,
            extra_env: BTreeMap::new(),
        }
    }

    fn normalized(
        &self,
        forced_official: bool,
        detected_hotfix: Option<String>,
        keys: &BTreeMap<String, String>,
    ) -> Result<(Self, IpAddr), String> {
        let ip = parse_loopback_host(&self.host)?;
        let is_official = forced_official || self.edition.trim().eq_ignore_ascii_case("official");
        let provider_spec = self.provider_spec.trim().to_string();
        let is_raixis = is_raixis_vendor(provider_spec.split(':').next().unwrap_or(""));
        let base_url = if is_official || is_raixis {
            None
        } else {
            self.base_url
                .as_deref()
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_string)
        };
        let keys_digest = if is_official || is_raixis {
            None
        } else if self.keys_digest.is_some() {
            self.keys_digest.clone()
        } else {
            keys_fingerprint(keys)
        };
        let hotfix_version = self
            .hotfix_version
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(str::to_string)
            .or(detected_hotfix);
        let mut clean_env = BTreeMap::new();
        for (k, v) in &self.extra_env {
            let key = k.trim();
            let val = v.trim();
            if key.is_empty() || val.is_empty() || is_blocked_extra_env(key, is_official) {
                continue;
            }
            clean_env.insert(key.to_string(), val.to_string());
        }
        Ok((
            Self {
                host: ip.to_string(),
                port: self.port,
                provider_spec,
                base_url,
                edition: if is_official {
                    "official".into()
                } else {
                    "opensource".into()
                },
                hotfix_version,
                extra_args: self.extra_args.clone(),
                keys_digest,
                extra_env: clean_env,
            },
            ip,
        ))
    }
}

/// Stable local WebSocket endpoint for the resident StarDive Brain.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BrainEndpoint {
    /// Literal loopback WebSocket URL (e.g. `"ws://127.0.0.1:8765/v1/session"`).
    pub ws_url: String,
    /// 64-character lowercase hex owner token (`FREEFALL_OWNER_TOKEN`).
    pub owner_token: String,
    /// Resident child process ID.
    pub pid: u32,
    /// Literal loopback bind host (`"127.0.0.1"` or `"::1"`).
    pub host: String,
    /// Actual listening port.
    pub port: u16,
    /// Originally requested port before any conflict shift.
    pub requested_port: u16,
    /// Plain StarDive note when a non-StarDive program held `requested_port`.
    pub moved_note: Option<String>,
}

/// Result of probing a candidate loopback TCP address.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PortListener {
    /// Nobody listens and the port is locally bindable.
    Nothing,
    /// A StarDive Brain answered `/v1/freefall-probe` with WS Close `1008 "expected /v1/session"`.
    StarDive,
    /// Another non-StarDive program accepted the connection.
    Other,
    /// Nothing answered and binding failed (Windows reserved port exclusion range).
    Reserved,
}

/// Filesystem locations used by [`BrainManager`].
#[derive(Debug, Clone)]
pub struct BrainRuntimePaths {
    /// Desktop installation root (parent of `StarDiveDesktop.exe`, `brain/`, `desktop.toml`).
    pub root_dir: PathBuf,
    /// Service profile directory (`%LOCALAPPDATA%\StarDiveIslandTest007\Service`).
    pub service_home: PathBuf,
    /// PR #241 brain hotfix root (`<service_home>\.stardive\brain-patches`).
    pub patch_root: PathBuf,
    /// Log directory (`<service_home>\.stardive\logs`).
    pub log_dir: PathBuf,
}

impl BrainRuntimePaths {
    pub fn discover_desktop() -> Result<Self, String> {
        let exe = std::env::current_exe().map_err(|_| "无法定位 StarDive 客户端目录".to_string())?;
        let root_dir = exe
            .parent()
            .ok_or_else(|| "无法定位 StarDive 安装目录".to_string())?
            .to_path_buf();
        let local_app_data = std::env::var_os("LOCALAPPDATA").ok_or_else(|| "无法确定本机用户数据目录".to_string())?;
        let service_home = PathBuf::from(local_app_data)
            .join("StarDiveIslandTest007")
            .join("Service");
        Ok(Self::from_roots(root_dir, service_home))
    }

    pub fn from_roots(root_dir: PathBuf, service_home: PathBuf) -> Self {
        let stardive_dir = service_home.join(".stardive");
        Self {
            root_dir,
            service_home,
            patch_root: stardive_dir.join("brain-patches"),
            log_dir: stardive_dir.join("logs"),
        }
    }
}

/// Resolved command-line plan for spawning the local StarDive Brain.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LaunchPlan {
    pub program: PathBuf,
    pub args: Vec<String>,
    pub used_boot: bool,
    pub current_dir: Option<PathBuf>,
}

/// Port chosen for launching our owned Brain.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SelectedPort {
    pub addr: SocketAddr,
    pub moved_note: Option<String>,
}

type ProbeFn = Arc<dyn Fn(SocketAddr, Duration) -> PortListener + Send + Sync>;
type ChildAssignHook = Arc<dyn Fn(&Child) + Send + Sync>;
type CommandHook = Arc<
    dyn Fn(
            &BrainRuntimePaths,
            SocketAddr,
            &BrainFingerprint,
            &str,
            &BTreeMap<String, String>,
            bool,
        ) -> Result<Command, String>
        + Send
        + Sync,
>;

struct RunningBrain {
    child: Child,
    // The app-wide job stays alive across restarts. Keep a separate lifetime
    // for descendants of this Brain that inherited its stdout/stderr handles.
    process_tree: Option<crate::ChildJob>,
    /// Kept open for the entire lifetime of the Brain. Dropping this write end
    /// triggers EOF on the child's stdin (`FREEFALL_EXIT_WITH_APP=1`).
    stdin: Option<ChildStdin>,
    endpoint: BrainEndpoint,
    addr: SocketAddr,
    fingerprint: BrainFingerprint,
    output_tail: Arc<Mutex<VecDeque<String>>>,
    readers: Vec<JoinHandle<()>>,
}

struct ManagerInner {
    running: Option<RunningBrain>,
    last_launch: Option<(BrainFingerprint, BTreeMap<String, String>)>,
    hotfix_epoch: u64,
    active_hotfix_epoch: u64,
}

/// Tauri Managed State owning the single resident StarDive Python Brain child process.
pub struct BrainManager {
    official: bool,
    paths_override: Option<BrainRuntimePaths>,
    start_timeout: Duration,
    graceful_stop_timeout: Duration,
    probe_timeout: Duration,
    fallback_ports: u16,
    probe: ProbeFn,
    command_hook: Option<CommandHook>,
    child_assign: Option<ChildAssignHook>,
    shutting_down: Arc<AtomicBool>,
    inner: Mutex<ManagerInner>,
}

impl BrainManager {
    /// Create a production manager using the desktop executable directory and service profile.
    pub fn for_desktop(official: bool) -> Self {
        Self {
            official,
            paths_override: None,
            start_timeout: DEFAULT_START_TIMEOUT,
            graceful_stop_timeout: DEFAULT_GRACEFUL_STOP_TIMEOUT,
            probe_timeout: PROBE_TOTAL_TIMEOUT,
            fallback_ports: FALLBACK_PORTS,
            probe: Arc::new(probe_listener),
            command_hook: None,
            child_assign: None,
            shutting_down: Arc::new(AtomicBool::new(false)),
            inner: Mutex::new(ManagerInner {
                running: None,
                last_launch: None,
                hotfix_epoch: 0,
                active_hotfix_epoch: 0,
            }),
        }
    }

    /// Register a hook run immediately after spawning the Brain child process
    /// (e.g. assigning it to the desktop app's Windows `ChildJob`).
    pub fn with_child_assign(mut self, hook: ChildAssignHook) -> Self {
        self.child_assign = Some(hook);
        self
    }

    #[cfg(test)]
    fn for_test(
        official: bool,
        paths: BrainRuntimePaths,
        start_timeout: Duration,
        graceful_stop_timeout: Duration,
        probe: ProbeFn,
        command_hook: CommandHook,
    ) -> Self {
        Self {
            official,
            paths_override: Some(paths),
            start_timeout,
            graceful_stop_timeout,
            probe_timeout: Duration::from_millis(800),
            fallback_ports: FALLBACK_PORTS,
            probe,
            command_hook: Some(command_hook),
            child_assign: None,
            shutting_down: Arc::new(AtomicBool::new(false)),
            inner: Mutex::new(ManagerInner {
                running: None,
                last_launch: None,
                hotfix_epoch: 0,
                active_hotfix_epoch: 0,
            }),
        }
    }

    fn runtime_paths(&self) -> Result<BrainRuntimePaths, String> {
        match &self.paths_override {
            Some(p) => Ok(p.clone()),
            None => BrainRuntimePaths::discover_desktop(),
        }
    }

    /// Ensure a resident StarDive Brain matching `fingerprint` is running and listening.
    ///
    /// - Reuses the existing PID when alive and the normalized fingerprint matches.
    /// - Gracefully restarts when the fingerprint changed, hotfix changed, or the previous
    ///   child exited.
    pub fn ensure_running(&self, fingerprint: BrainFingerprint) -> Result<BrainEndpoint, String> {
        self.ensure_running_with_keys(fingerprint, &BTreeMap::new())
    }

    /// Ensure a resident StarDive Brain matching `fingerprint` is running, injecting
    /// `keys` strictly into the child process environment (ignored for official builds
    /// and `raixis:*` providers).
    pub fn ensure_running_with_keys(
        &self,
        fingerprint: BrainFingerprint,
        keys: &BTreeMap<String, String>,
    ) -> Result<BrainEndpoint, String> {
        let mut inner = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        self.ensure_locked(&mut inner, fingerprint, keys)
    }

    /// Return the currently running managed Brain endpoint snapshot, if still alive.
    pub fn current_endpoint(&self) -> Option<BrainEndpoint> {
        let mut inner = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        if let Some(running) = inner.running.as_mut()
            && matches!(running.child.try_wait(), Ok(None))
        {
            return Some(running.endpoint.clone());
        }
        None
    }

    /// Gracefully restart the resident Brain after applying a PR #241 signed hotfix.
    ///
    /// - If a Brain is currently running, stops it cleanly, refreshes the active hotfix
    ///   version from `active.json`, and restarts it immediately.
    /// - If no Brain is running yet, advances the hotfix epoch and returns `Ok(None)` so
    ///   the next [`Self::ensure_running`] starts with the newly applied patch.
    pub fn restart_for_hotfix(&self) -> Result<Option<BrainEndpoint>, String> {
        let mut inner = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        inner.hotfix_epoch = inner.hotfix_epoch.wrapping_add(1);
        let was_running = inner
            .running
            .as_mut()
            .is_some_and(|r| matches!(r.child.try_wait(), Ok(None)));
        let previous = inner
            .running
            .as_ref()
            .map(|r| r.fingerprint.clone())
            .or_else(|| inner.last_launch.as_ref().map(|(fp, _)| fp.clone()));
        let prev_keys = inner.last_launch.as_ref().map(|(_, k)| k.clone()).unwrap_or_default();

        self.stop_locked(&mut inner);

        if !was_running {
            return Ok(None);
        }
        let Some(mut fp) = previous else {
            return Ok(None);
        };
        // Force re-reading the newly activated PR #241 hotfix version from disk.
        fp.hotfix_version = None;
        let endpoint = self.ensure_locked(&mut inner, fp, &prev_keys)?;
        Ok(Some(endpoint))
    }

    /// Stop the currently running resident Brain (e.g. after login, logout, or API key
    /// changes) WITHOUT latching app-exit shutdown, so the next [`Self::ensure_running`]
    /// spawns a fresh Brain picking up the updated credentials.
    pub fn stop_resident(&self) {
        let mut inner = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        self.stop_locked(&mut inner);
    }

    /// Lock-free shutdown request that immediately aborts any in-flight startup wait loop
    /// without contending on `self.inner`. Call before joining `SessionHost` on app exit.
    pub fn request_shutdown(&self) {
        self.shutting_down.store(true, Ordering::Release);
    }

    /// Release the child's `stdin` write handle (signaling `FREEFALL_EXIT_WITH_APP=1` EOF),
    /// wait up to the graceful timeout, and force-kill if still alive. Idempotent.
    /// Sets `shutting_down` BEFORE acquiring `self.inner` so any in-flight 30 s startup
    /// wait aborts promptly instead of blocking app exit.
    pub fn shutdown(&self) {
        self.request_shutdown();
        let mut inner = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        self.stop_locked(&mut inner);
    }

    fn ensure_locked(
        &self,
        inner: &mut ManagerInner,
        fingerprint: BrainFingerprint,
        keys: &BTreeMap<String, String>,
    ) -> Result<BrainEndpoint, String> {
        if self.shutting_down.load(Ordering::Acquire) {
            return Err("StarDive 正在退出，已取消启动本机服务。".into());
        }
        let paths = self.runtime_paths()?;
        let detected_hotfix = read_active_hotfix_version(&paths.root_dir.join("brain"), &paths.patch_root);
        let (target_fp, ip) = fingerprint.normalized(self.official, detected_hotfix, keys)?;

        if let Some(running) = inner.running.as_mut() {
            let alive = matches!(running.child.try_wait(), Ok(None));
            let same_fp = running.fingerprint == target_fp && inner.active_hotfix_epoch == inner.hotfix_epoch;
            if alive && same_fp && tcp_listening(running.addr) {
                return Ok(running.endpoint.clone());
            }
        }

        // Fingerprint changed, hotfix changed, or previous child exited -> stop cleanly first.
        self.stop_locked(inner);

        if self.shutting_down.load(Ordering::Acquire) {
            return Err("StarDive 正在退出，已取消启动本机服务。".into());
        }

        let selected = select_port(ip, target_fp.port, self.fallback_ports, &|addr| {
            (self.probe)(addr, self.probe_timeout)
        })?;
        let token = generate_owner_token()?;

        std::fs::create_dir_all(&paths.service_home).map_err(|_| "无法创建 StarDive 服务运行目录".to_string())?;

        let mut cmd = if let Some(hook) = &self.command_hook {
            hook(&paths, selected.addr, &target_fp, &token, keys, self.official)?
        } else {
            let plan = build_launch_plan(&paths, selected.addr, &target_fp)?;
            build_command(&plan, &paths, &target_fp, &token, keys, self.official)
        };

        let mut child = cmd
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .map_err(|e| format!("无法启动 StarDive 本机服务：{e}"))?;
        if let Some(assign) = &self.child_assign {
            assign(&child);
        }
        let process_tree = crate::ChildJob::create().filter(|job| job.assign(&child).is_ok());

        let pid = child.id();
        let stdin = child.stdin.take();
        let output_tail = Arc::new(Mutex::new(VecDeque::with_capacity(KEEP_LOG_LINES)));
        let log_file = RotatingBrainLog::open(paths.log_dir.clone(), BRAIN_LOG_MAX_BYTES, BRAIN_LOG_BACKUPS)
            .map(|log| Arc::new(Mutex::new(log)));
        let secrets = collect_redaction_secrets(keys, &token);
        let mut readers = Vec::new();
        if let Some(out) = child.stdout.take() {
            readers.push(spawn_log_reader(
                "stardive-brain-stdout",
                out,
                output_tail.clone(),
                log_file.clone(),
                secrets.clone(),
            ));
        }
        if let Some(err) = child.stderr.take() {
            readers.push(spawn_log_reader(
                "stardive-brain-stderr",
                err,
                output_tail.clone(),
                log_file,
                secrets,
            ));
        }

        let endpoint = BrainEndpoint {
            ws_url: format_ws_url(selected.addr),
            owner_token: token,
            pid,
            host: selected.addr.ip().to_string(),
            port: selected.addr.port(),
            requested_port: target_fp.port,
            moved_note: selected.moved_note,
        };

        let mut running = RunningBrain {
            child,
            process_tree,
            stdin,
            endpoint: endpoint.clone(),
            addr: selected.addr,
            fingerprint: target_fp.clone(),
            output_tail,
            readers,
        };

        let deadline = Instant::now() + self.start_timeout;
        loop {
            if self.shutting_down.load(Ordering::Acquire) {
                stop_running(running, Duration::from_millis(500));
                return Err("StarDive 正在退出，已停止本机服务。".into());
            }
            if let Ok(Some(status)) = running.child.try_wait() {
                let tail = format_tail(&running.output_tail);
                stop_running(running, self.graceful_stop_timeout);
                return Err(format!(
                    "StarDive 本机服务在监听 {} 前提前退出（{}）。{}",
                    selected.addr,
                    describe_status(status),
                    tail
                ));
            }
            if tcp_listening(selected.addr) {
                if self.shutting_down.load(Ordering::Acquire) {
                    stop_running(running, Duration::from_millis(500));
                    return Err("StarDive 正在退出，已停止本机服务。".into());
                }
                inner.running = Some(running);
                inner.last_launch = Some((target_fp, keys.clone()));
                inner.active_hotfix_epoch = inner.hotfix_epoch;
                return Ok(endpoint);
            }
            if Instant::now() >= deadline {
                let tail = format_tail(&running.output_tail);
                stop_running(running, self.graceful_stop_timeout);
                return Err(format!(
                    "StarDive 本机服务在 {} 秒内未就绪（{}），已停止。{}",
                    self.start_timeout.as_secs(),
                    selected.addr,
                    tail
                ));
            }
            std::thread::sleep(Duration::from_millis(50));
        }
    }

    fn stop_locked(&self, inner: &mut ManagerInner) {
        if let Some(running) = inner.running.take() {
            stop_running(running, self.graceful_stop_timeout);
        }
    }
}

impl Drop for BrainManager {
    fn drop(&mut self) {
        self.shutdown();
    }
}

fn stop_running(mut running: RunningBrain, grace: Duration) {
    // Drop stdin FIRST so `FREEFALL_EXIT_WITH_APP=1` sees EOF and exits cleanly.
    drop(running.stdin.take());

    let deadline = Instant::now() + grace;
    let mut exited = matches!(running.child.try_wait(), Ok(Some(_)));
    while !exited && Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(25));
        exited = matches!(running.child.try_wait(), Ok(Some(_)));
    }
    if !exited {
        let _ = running.child.kill();
        let _ = running.child.wait();
    }
    // Close this generation's job before waiting for EOF. A descendant may
    // have escaped assignment or inherited a pipe before the job was attached.
    drop(running.process_tree.take());
    let drain_until = Instant::now() + Duration::from_millis(250);
    for reader in running.readers.drain(..) {
        while !reader.is_finished() && Instant::now() < drain_until {
            std::thread::sleep(Duration::from_millis(5));
        }
        if reader.is_finished() {
            let _ = reader.join();
        }
    }
}

/// Generate a 32-byte OS CSPRNG random owner token as 64 lowercase hex characters.
pub fn generate_owner_token() -> Result<String, String> {
    let mut bytes = [0u8; 32];
    fill_random_bytes(&mut bytes)?;
    Ok(hex_lower(&bytes))
}

fn fill_random_bytes(buf: &mut [u8]) -> Result<(), String> {
    // SAFETY: `buf` is a valid mutable byte slice for Windows CNG CSPRNG.
    let status = unsafe { BCryptGenRandom(None, buf, BCRYPT_USE_SYSTEM_PREFERRED_RNG) };
    if status.is_err() {
        return Err("无法生成 StarDive 安全随机数".into());
    }
    Ok(())
}

fn hex_lower(bytes: &[u8]) -> String {
    let mut out = String::with_capacity(bytes.len() * 2);
    for &b in bytes {
        use std::fmt::Write as _;
        let _ = write!(&mut out, "{b:02x}");
    }
    out
}

/// Normalize and validate a loopback bind host.
pub fn parse_loopback_host(host: &str) -> Result<IpAddr, String> {
    let trimmed = host.trim();
    if trimmed.is_empty() || trimmed.eq_ignore_ascii_case("localhost") {
        return Ok(IpAddr::V4(Ipv4Addr::LOCALHOST));
    }
    let unbracketed = trimmed
        .strip_prefix('[')
        .and_then(|s| s.strip_suffix(']'))
        .unwrap_or(trimmed);
    let ip: IpAddr = unbracketed
        .parse()
        .map_err(|_| format!("无效的 StarDive 监听地址：{trimmed}"))?;
    if !ip.is_loopback() {
        return Err("StarDive 本机服务仅允许监听本机回环地址。".into());
    }
    Ok(ip)
}

/// Format a literal loopback WebSocket URL (never `"localhost"`).
pub fn format_ws_url(addr: SocketAddr) -> String {
    match addr.ip() {
        IpAddr::V4(ip) => format!("ws://{ip}:{}/v1/session", addr.port()),
        IpAddr::V6(ip) => format!("ws://[{ip}]:{}/v1/session", addr.port()),
    }
}

/// Check whether a TCP listener accepts connections on `addr`.
pub fn tcp_listening(addr: SocketAddr) -> bool {
    TcpStream::connect_timeout(&addr, PROBE_CONNECT_TIMEOUT).is_ok()
}

/// Probe `addr` via `/v1/freefall-probe` (RFC 6455 WebSocket upgrade) to distinguish
/// a free port, a StarDive Brain (`1008 "expected /v1/session"`), another program, or
/// a Windows-reserved port block.
pub fn probe_listener(addr: SocketAddr, timeout: Duration) -> PortListener {
    let connect_wait = timeout.min(PROBE_CONNECT_TIMEOUT);
    let Ok(mut stream) = TcpStream::connect_timeout(&addr, connect_wait) else {
        return if addr.ip().is_loopback() && TcpListener::bind(addr).is_err() {
            PortListener::Reserved
        } else {
            PortListener::Nothing
        };
    };

    let deadline = Instant::now() + timeout;
    let mut nonce = [0u8; 16];
    if fill_random_bytes(&mut nonce).is_err() {
        return PortListener::Other;
    }
    let ws_key = base64_encode(&nonce);
    let host_header = match addr.ip() {
        IpAddr::V4(ip) => format!("{ip}:{}", addr.port()),
        IpAddr::V6(ip) => format!("[{ip}]:{}", addr.port()),
    };
    let req = format!(
        "GET /v1/freefall-probe HTTP/1.1\r\n\
         Host: {host_header}\r\n\
         Upgrade: websocket\r\n\
         Connection: Upgrade\r\n\
         Sec-WebSocket-Key: {ws_key}\r\n\
         Sec-WebSocket-Version: 13\r\n\
         \r\n"
    );
    let _ = stream.set_write_timeout(Some(timeout));
    if stream.write_all(req.as_bytes()).is_err() {
        return PortListener::Other;
    }

    // Read HTTP response headers (up to 8 KiB) while preserving any trailing WS frame bytes.
    let mut buf = Vec::with_capacity(512);
    let mut tmp = [0u8; 512];
    let header_end = loop {
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() || stream.set_read_timeout(Some(left)).is_err() {
            return PortListener::Other;
        }
        let Ok(n) = stream.read(&mut tmp) else {
            return PortListener::Other;
        };
        if n == 0 {
            return PortListener::Other;
        }
        buf.extend_from_slice(&tmp[..n]);
        if let Some(pos) = find_crlf_crlf(&buf) {
            break pos;
        }
        if buf.len() > 8192 {
            return PortListener::Other;
        }
    };

    let header_text = String::from_utf8_lossy(&buf[..header_end]);
    let status_line = header_text.lines().next().unwrap_or("");
    if !(status_line.starts_with("HTTP/1.1 101") || status_line.starts_with("HTTP/1.0 101")) {
        return PortListener::Other;
    }

    let mut leftover = buf.split_off(header_end + 4);
    let mut cursor = 0usize;

    // Read WebSocket frames until we observe Close(1008, "expected /v1/session") or timeout.
    loop {
        if !ensure_bytes(&mut stream, &mut leftover, cursor + 2, deadline) {
            return PortListener::Other;
        }
        let b0 = leftover[cursor];
        let b1 = leftover[cursor + 1];
        cursor += 2;

        let opcode = b0 & 0x0F;
        let masked = (b1 & 0x80) != 0;
        let len7 = (b1 & 0x7F) as u64;
        let payload_len: usize = match len7 {
            0..=125 => len7 as usize,
            126 => {
                if !ensure_bytes(&mut stream, &mut leftover, cursor + 2, deadline) {
                    return PortListener::Other;
                }
                let n = u16::from_be_bytes([leftover[cursor], leftover[cursor + 1]]) as usize;
                cursor += 2;
                n
            }
            127 => {
                if !ensure_bytes(&mut stream, &mut leftover, cursor + 8, deadline) {
                    return PortListener::Other;
                }
                let n = u64::from_be_bytes([
                    leftover[cursor],
                    leftover[cursor + 1],
                    leftover[cursor + 2],
                    leftover[cursor + 3],
                    leftover[cursor + 4],
                    leftover[cursor + 5],
                    leftover[cursor + 6],
                    leftover[cursor + 7],
                ]);
                cursor += 8;
                if n > 65_536 {
                    return PortListener::Other;
                }
                n as usize
            }
            _ => return PortListener::Other,
        };

        let mask = if masked {
            if !ensure_bytes(&mut stream, &mut leftover, cursor + 4, deadline) {
                return PortListener::Other;
            }
            let m = [
                leftover[cursor],
                leftover[cursor + 1],
                leftover[cursor + 2],
                leftover[cursor + 3],
            ];
            cursor += 4;
            Some(m)
        } else {
            None
        };

        if !ensure_bytes(&mut stream, &mut leftover, cursor + payload_len, deadline) {
            return PortListener::Other;
        }
        let mut payload = leftover[cursor..cursor + payload_len].to_vec();
        cursor += payload_len;
        if let Some(m) = mask {
            for (i, byte) in payload.iter_mut().enumerate() {
                *byte ^= m[i % 4];
            }
        }

        match opcode {
            0x8 => {
                // WebSocket Close frame: 2-byte big-endian status code + UTF-8 reason.
                if payload.len() >= 2 {
                    let code = u16::from_be_bytes([payload[0], payload[1]]);
                    let reason = std::str::from_utf8(&payload[2..]).unwrap_or("");
                    if code == 1008 && reason == "expected /v1/session" {
                        return PortListener::StarDive;
                    }
                }
                return PortListener::Other;
            }
            0x9 | 0xA => continue, // Ignore ping/pong control frames.
            _ => return PortListener::Other,
        }
    }
}

fn find_crlf_crlf(buf: &[u8]) -> Option<usize> {
    buf.windows(4).position(|w| w == b"\r\n\r\n")
}

fn ensure_bytes(stream: &mut TcpStream, buf: &mut Vec<u8>, needed: usize, deadline: Instant) -> bool {
    let mut tmp = [0u8; 256];
    while buf.len() < needed {
        let left = deadline.saturating_duration_since(Instant::now());
        if left.is_zero() || stream.set_read_timeout(Some(left)).is_err() {
            return false;
        }
        let Ok(n) = stream.read(&mut tmp) else {
            return false;
        };
        if n == 0 {
            return false;
        }
        buf.extend_from_slice(&tmp[..n]);
    }
    true
}

/// Select the bind address for launching our managed StarDive Brain:
/// - `Nothing` on `requested`: use `requested` directly.
/// - `StarDive` on `requested`: refuse to overwrite or adopt an external StarDive Brain.
/// - `Other` / `Reserved` on `requested`: try up to `fallback_ports` consecutive ports
///   (`requested + 1 ..= requested + fallback_ports`) until a `Nothing` port is found.
pub fn select_port(
    ip: IpAddr,
    requested: u16,
    fallback_ports: u16,
    probe: &dyn Fn(SocketAddr) -> PortListener,
) -> Result<SelectedPort, String> {
    if !ip.is_loopback() {
        return Err("StarDive 本机服务仅允许监听本机回环地址。".into());
    }
    if requested == 0 {
        return Err("无效的 StarDive 服务端口（不能为 0）。".into());
    }
    let primary = SocketAddr::new(ip, requested);
    match probe(primary) {
        PortListener::Nothing => Ok(SelectedPort {
            addr: primary,
            moved_note: None,
        }),
        PortListener::StarDive => Err(format!(
            "端口 {requested} 已被外部 StarDive 服务占用，本应用未复用外部服务。请先关闭该服务或更换端口。"
        )),
        PortListener::Other | PortListener::Reserved => {
            for offset in 1..=fallback_ports {
                let Some(cand_port) = requested.checked_add(offset) else {
                    break;
                };
                let cand = SocketAddr::new(ip, cand_port);
                if probe(cand) == PortListener::Nothing {
                    return Ok(SelectedPort {
                        addr: cand,
                        moved_note: Some(format!(
                            "端口 {requested} 已被其他程序占用（非 StarDive 服务），StarDive 本机服务已自动切换至端口 {cand_port}。"
                        )),
                    });
                }
            }
            Err(format!(
                "端口 {requested} 及后续 {fallback_ports} 个端口均已被占用，StarDive 本机服务无法启动。"
            ))
        }
    }
}

/// Build the launch command plan preserving PR #241 `brain/boot.py` hot-updates
/// and entering via the registered `stardive serve` CLI entry point.
pub fn build_launch_plan(
    paths: &BrainRuntimePaths,
    addr: SocketAddr,
    fingerprint: &BrainFingerprint,
) -> Result<LaunchPlan, String> {
    let mut serve_args = vec![
        "serve".to_string(),
        "--host".to_string(),
        addr.ip().to_string(),
        "--port".to_string(),
        addr.port().to_string(),
        "--only-named-hosted".to_string(),
    ];
    let has_config_flag = fingerprint
        .extra_args
        .iter()
        .any(|a| a == "--config" || a.starts_with("--config="));
    let desktop_toml = paths.root_dir.join("desktop.toml");
    if !has_config_flag && desktop_toml.is_file() {
        serve_args.push("--config".into());
        serve_args.push(desktop_toml.to_string_lossy().into_owned());
    }
    if !fingerprint.provider_spec.trim().is_empty() {
        serve_args.push("--app-provider".into());
        serve_args.push(fingerprint.provider_spec.trim().to_string());
    }
    serve_args.extend(fingerprint.extra_args.iter().cloned());

    let brain_dir = paths.root_dir.join("brain");
    let python = brain_dir.join("python").join("python.exe");
    let boot = brain_dir.join("boot.py");
    let current_dir = paths.root_dir.is_dir().then(|| paths.root_dir.clone());

    if python.is_file() && boot.is_file() {
        let mut args = vec![
            "-I".into(),
            "-B".into(),
            "-X".into(),
            "utf8".into(),
            "-u".into(),
            boot.to_string_lossy().into_owned(),
            "--patch-root".into(),
            paths.patch_root.to_string_lossy().into_owned(),
            "stardive".into(),
        ];
        args.extend(serve_args);
        return Ok(LaunchPlan {
            program: python,
            args,
            used_boot: true,
            current_dir,
        });
    }

    for candidate in [
        brain_dir.join("python").join("Scripts").join("stardive.exe"),
        paths.root_dir.join("stardive.exe"),
    ] {
        if candidate.is_file() {
            return Ok(LaunchPlan {
                program: candidate,
                args: serve_args,
                used_boot: false,
                current_dir,
            });
        }
    }

    if python.is_file() {
        let mut args = vec![
            "-I".into(),
            "-B".into(),
            "-X".into(),
            "utf8".into(),
            "-u".into(),
            "-c".into(),
            STARDIVE_CONSOLE_SHIM.into(),
        ];
        args.extend(serve_args);
        return Ok(LaunchPlan {
            program: python,
            args,
            used_boot: false,
            current_dir,
        });
    }

    Err("未找到 StarDive 内置运行服务（brain/python/python.exe）。".into())
}

/// Compute the scrubbed + configured environment map for a Brain launch.
pub fn build_child_env(
    base_env: &[(String, String)],
    paths: &BrainRuntimePaths,
    fingerprint: &BrainFingerprint,
    owner_token: &str,
    keys: &BTreeMap<String, String>,
    forced_official: bool,
) -> BTreeMap<String, String> {
    let mut env = BTreeMap::new();
    for (k, v) in base_env {
        if !should_scrub_inherited_env(k) {
            env.insert(k.clone(), v.clone());
        }
    }

    let is_official = forced_official || fingerprint.edition.trim().eq_ignore_ascii_case("official");
    let home = paths.service_home.to_string_lossy().into_owned();
    env.insert("HOME".into(), home.clone());
    env.insert("USERPROFILE".into(), home);
    env.insert("PYTHONUNBUFFERED".into(), "1".into());
    env.insert(EXIT_WITH_APP_ENV.into(), "1".into());
    env.insert(OWNER_TOKEN_ENV.into(), owner_token.to_string());

    if is_official {
        env.insert("STARDIVE_EDITION".into(), "official".into());
    } else {
        let vendor = fingerprint
            .provider_spec
            .split(':')
            .next()
            .unwrap_or("")
            .trim()
            .to_ascii_lowercase();
        let is_raixis = is_raixis_vendor(&vendor);
        if !is_raixis {
            let mut key_names = Vec::new();
            for (k, v) in keys {
                let name = k.trim();
                if name.is_empty()
                    || v.is_empty()
                    || name.eq_ignore_ascii_case(OWNER_TOKEN_ENV)
                    || name.eq_ignore_ascii_case("STARDIVE_EDITION")
                {
                    continue;
                }
                env.insert(name.to_string(), v.clone());
                key_names.push(name.to_string());
            }
            if !key_names.is_empty() {
                key_names.sort();
                key_names.dedup();
                env.insert("FREEFALL_APP_KEYS".into(), key_names.join(","));
            }
            if let Some(base_url) = fingerprint.base_url.as_deref().map(str::trim).filter(|s| !s.is_empty())
                && is_valid_vendor(&vendor)
            {
                let env_name = format!("FREEFALL_{}_BASE_URL", vendor.to_ascii_uppercase().replace('-', "_"));
                env.insert(env_name, base_url.to_string());
                env.insert("FREEFALL_APP_BASE_URLS".into(), vendor.clone());
            } else if vendor == "bailian" {
                env.insert("FREEFALL_BAILIAN_PLATFORM".into(), "qianwen".into());
            }
        }
    }

    for (k, v) in &fingerprint.extra_env {
        let name = k.trim();
        let val = v.trim();
        if name.is_empty() || val.is_empty() || is_blocked_extra_env(name, is_official) {
            continue;
        }
        env.insert(name.to_string(), val.to_string());
    }

    env
}

fn build_command(
    plan: &LaunchPlan,
    paths: &BrainRuntimePaths,
    fingerprint: &BrainFingerprint,
    owner_token: &str,
    keys: &BTreeMap<String, String>,
    forced_official: bool,
) -> Command {
    let base: Vec<(String, String)> = std::env::vars_os()
        .map(|(k, v)| (k.to_string_lossy().into_owned(), v.to_string_lossy().into_owned()))
        .collect();
    let child_env = build_child_env(&base, paths, fingerprint, owner_token, keys, forced_official);
    let mut cmd = Command::new(&plan.program);
    cmd.args(&plan.args)
        .env_clear()
        .envs(child_env)
        .creation_flags(CREATE_NO_WINDOW);
    if let Some(dir) = &plan.current_dir {
        cmd.current_dir(dir);
    }
    cmd
}

fn should_scrub_inherited_env(name: &str) -> bool {
    let upper = name.to_ascii_uppercase();
    ["STARDIVE_", "FREEFALL_", "SEEDDIVE_", "RAIXIS_", "PYTHON"]
        .iter()
        .any(|prefix| upper.starts_with(prefix))
        || upper.ends_with("_BASE_URL")
        || upper.ends_with("_API_KEY")
        || upper == "BROWSER"
}

fn is_blocked_extra_env(name: &str, is_official: bool) -> bool {
    let upper = name.to_ascii_uppercase();
    if upper == OWNER_TOKEN_ENV
        || upper == "STARDIVE_EDITION"
        || upper == EXIT_WITH_APP_ENV
        || upper.ends_with("_API_KEY")
        || upper == "RAIXIS_ACCESS_TOKEN"
    {
        return true;
    }
    if is_official && (upper == "FREEFALL_APP_BASE_URLS" || upper.ends_with("_BASE_URL")) {
        return true;
    }
    false
}

fn is_valid_vendor(vendor: &str) -> bool {
    !vendor.is_empty()
        && vendor
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
}

/// Detect the active PR #241 hotfix version from `<patch_root>/active.json`
/// validated against `<brain_dir>/manifest.json`.
pub fn read_active_hotfix_version(brain_dir: &Path, patch_root: &Path) -> Option<String> {
    let active_path = patch_root.join("active.json");
    let meta = std::fs::symlink_metadata(&active_path).ok()?;
    if meta.file_type().is_symlink() || !meta.is_file() || meta.len() > MAX_ACTIVE_JSON_BYTES {
        return None;
    }
    let active: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(&active_path).ok()?).ok()?;
    if active.get("schema").and_then(serde_json::Value::as_i64) != Some(1) {
        return None;
    }
    let failures = active.get("failures").and_then(serde_json::Value::as_i64).unwrap_or(0);
    if failures >= MAX_HOTFIX_FAILURES {
        return None;
    }
    let patch_version = active.get("patch_version").and_then(serde_json::Value::as_str)?.trim();
    let rel_path = active.get("path").and_then(serde_json::Value::as_str)?.trim();
    if patch_version.is_empty() || rel_path.is_empty() || rel_path.contains("..") {
        return None;
    }

    // If `brain/manifest.json` exists, require exact base_version + deps_sha256 match
    // just like `scripts/brain_boot.py::select_overlay`.
    let manifest_path = brain_dir.join("manifest.json");
    if let Ok(mmeta) = std::fs::symlink_metadata(&manifest_path)
        && !mmeta.file_type().is_symlink()
        && mmeta.is_file()
        && let Ok(text) = std::fs::read_to_string(&manifest_path)
        && let Ok(manifest) = serde_json::from_str::<serde_json::Value>(&text)
    {
        let bundled_ver = manifest
            .get("freefall")
            .and_then(|f| f.get("version"))
            .and_then(serde_json::Value::as_str)
            .unwrap_or("");
        let deps_sha = manifest
            .get("deps_sha256")
            .and_then(serde_json::Value::as_str)
            .unwrap_or("");
        if !bundled_ver.is_empty()
            && active.get("base_version").and_then(serde_json::Value::as_str) != Some(bundled_ver)
        {
            return None;
        }
        if !deps_sha.is_empty() && active.get("deps_sha256").and_then(serde_json::Value::as_str) != Some(deps_sha) {
            return None;
        }
    }

    let overlay_init = patch_root.join(rel_path).join("freefall").join("__init__.py");
    if !overlay_init.is_file() {
        return None;
    }
    Some(patch_version.to_string())
}

fn is_symlink_or_reparse(path: &Path) -> bool {
    std::fs::symlink_metadata(path)
        .is_ok_and(|m| m.file_type().is_symlink() || (m.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0)
}

const BRAIN_LOG_ROTATE_COOLDOWN: Duration = Duration::from_secs(5);
const BRAIN_LOG_ROTATE_RETRY_BYTES: u64 = 64 * 1024;

struct RotatingBrainLog {
    log_dir: PathBuf,
    max_bytes: u64,
    backups: u8,
    file: Option<File>,
    written_bytes: u64,
    next_rotate_retry_at: Option<Instant>,
    next_rotate_retry_bytes: u64,
    suppressed_lines: u64,
    #[cfg(test)]
    rotate_attempts: u64,
    #[cfg(test)]
    fail_rotate_for_test: bool,
}

impl RotatingBrainLog {
    fn open(log_dir: PathBuf, max_bytes: u64, backups: u8) -> Option<Self> {
        Self::open_at(log_dir, max_bytes, backups, Instant::now(), false)
    }

    fn open_at(
        log_dir: PathBuf,
        max_bytes: u64,
        backups: u8,
        now: Instant,
        fail_rotate_for_test: bool,
    ) -> Option<Self> {
        if is_symlink_or_reparse(&log_dir) {
            return None;
        }
        if std::fs::create_dir_all(&log_dir).is_err() || is_symlink_or_reparse(&log_dir) {
            return None;
        }
        let capped = max_bytes.max(1024);
        #[cfg(not(test))]
        let _ = fail_rotate_for_test;
        let mut this = Self {
            log_dir,
            max_bytes: capped,
            backups,
            file: None,
            written_bytes: 0,
            next_rotate_retry_at: None,
            next_rotate_retry_bytes: capped,
            suppressed_lines: 0,
            #[cfg(test)]
            rotate_attempts: 0,
            #[cfg(test)]
            fail_rotate_for_test,
        };
        if !this.rotate_and_reopen(true, now) {
            return None;
        }
        Some(this)
    }

    fn primary_path(&self) -> PathBuf {
        self.log_dir.join("stardive-brain.log")
    }

    fn backup_path(&self, n: u8) -> PathBuf {
        self.log_dir.join(format!("stardive-brain.{n}.log"))
    }

    fn rotate_and_reopen(&mut self, startup: bool, now: Instant) -> bool {
        #[cfg(test)]
        {
            self.rotate_attempts = self.rotate_attempts.saturating_add(1);
        }
        self.file = None;
        if is_symlink_or_reparse(&self.log_dir) {
            return false;
        }
        let primary = self.primary_path();
        if is_symlink_or_reparse(&primary) {
            return false;
        }
        for n in 1..=self.backups.saturating_add(1) {
            if is_symlink_or_reparse(&self.backup_path(n)) {
                return false;
            }
        }
        // Clean up any legacy `.3.log` or excess backup beyond `self.backups`.
        let excess = self.backup_path(self.backups.saturating_add(1));
        if excess.exists() && !is_symlink_or_reparse(&excess) {
            let _ = std::fs::remove_file(&excess);
        }
        let oldest = self.backup_path(self.backups);
        if self.backups > 0 && oldest.exists() && !is_symlink_or_reparse(&oldest) {
            let _ = std::fs::remove_file(&oldest);
        }
        for n in (1..self.backups).rev() {
            let src = self.backup_path(n);
            let dst = self.backup_path(n + 1);
            if src.exists() && !is_symlink_or_reparse(&src) && !is_symlink_or_reparse(&dst) {
                let _ = std::fs::rename(&src, &dst);
            }
        }
        let mut rotated = true;
        if primary.exists() {
            #[cfg(test)]
            let forced_fail = self.fail_rotate_for_test;
            #[cfg(not(test))]
            let forced_fail = false;
            if forced_fail {
                rotated = false;
            } else if self.backups > 0 {
                let dst = self.backup_path(1);
                if is_symlink_or_reparse(&dst) {
                    return false;
                }
                if std::fs::rename(&primary, &dst).is_err() {
                    rotated = false;
                }
            } else if std::fs::remove_file(&primary).is_err() {
                rotated = false;
            }
        }
        if is_symlink_or_reparse(&primary) {
            return false;
        }
        let existing_len = std::fs::symlink_metadata(&primary).map(|m| m.len()).unwrap_or(0);
        // On startup, if rotation failed (e.g. `.1.log` briefly locked by AV/diagnostic report),
        // preserve the previous crash log by appending unless it already exceeds `max_bytes`.
        let should_truncate = rotated || (startup && existing_len > self.max_bytes);
        let opened = if should_truncate {
            OpenOptions::new()
                .create(true)
                .truncate(true)
                .write(true)
                .open(&primary)
        } else {
            OpenOptions::new().create(true).append(true).open(&primary)
        };
        match opened {
            Ok(mut file) => {
                self.written_bytes = if should_truncate {
                    0
                } else {
                    file.metadata().map(|m| m.len()).unwrap_or(existing_len)
                };
                if should_truncate {
                    self.next_rotate_retry_at = None;
                    self.next_rotate_retry_bytes = self.max_bytes;
                    let suppressed = std::mem::take(&mut self.suppressed_lines);
                    if suppressed > 0 {
                        let note = format!("[stardive] log rotation recovered after suppressing {suppressed} line(s)");
                        if writeln!(file, "{note}").is_ok() {
                            self.written_bytes =
                                self.written_bytes.saturating_add((note.len() as u64).saturating_add(1));
                        }
                    }
                } else if !startup || self.written_bytes >= self.max_bytes {
                    self.next_rotate_retry_at = Some(now + BRAIN_LOG_ROTATE_COOLDOWN);
                    self.next_rotate_retry_bytes = self.written_bytes.saturating_add(BRAIN_LOG_ROTATE_RETRY_BYTES);
                } else {
                    self.next_rotate_retry_at = None;
                    self.next_rotate_retry_bytes = self.max_bytes;
                }
                self.file = Some(file);
                true
            }
            Err(_) => {
                self.next_rotate_retry_at = Some(now + BRAIN_LOG_ROTATE_COOLDOWN);
                self.next_rotate_retry_bytes = self.written_bytes.saturating_add(BRAIN_LOG_ROTATE_RETRY_BYTES);
                false
            }
        }
    }

    fn write_line(&mut self, line: &str) {
        self.write_line_at(line, Instant::now());
    }

    fn write_line_at(&mut self, line: &str, now: Instant) {
        let incoming = (line.len() as u64).saturating_add(1);
        let hard_cap = self.max_bytes.saturating_mul(2);
        if self.written_bytes > 0 && self.written_bytes.saturating_add(incoming) > self.max_bytes {
            let cooldown_ready = match self.next_rotate_retry_at {
                None => true,
                Some(retry_at) => {
                    now >= retry_at || self.written_bytes.saturating_add(incoming) >= self.next_rotate_retry_bytes
                }
            };
            if cooldown_ready {
                let _ = self.rotate_and_reopen(false, now);
            }
        }
        if self.written_bytes.saturating_add(incoming) > hard_cap {
            if self.suppressed_lines == 0
                && let Some(ref mut file) = self.file
            {
                let _ = writeln!(
                    file,
                    "[stardive] log rotation blocked; pausing writes at hard cap until file unlocks"
                );
            }
            self.suppressed_lines = self.suppressed_lines.saturating_add(1);
            return;
        }
        if let Some(ref mut file) = self.file
            && writeln!(file, "{line}").is_ok()
        {
            self.written_bytes = self.written_bytes.saturating_add(incoming);
        }
    }
}

fn collect_redaction_secrets(keys: &BTreeMap<String, String>, owner_token: &str) -> Vec<String> {
    let mut secrets: Vec<String> = keys.values().filter(|v| v.len() >= 8).cloned().collect();
    if owner_token.len() >= 8 {
        secrets.push(owner_token.to_string());
    }
    secrets.sort_by_key(|secret| std::cmp::Reverse(secret.len()));
    secrets.dedup();
    secrets
}

fn is_token_char(b: u8) -> bool {
    b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-' | b'+' | b'/' | b'=' | b'~')
}

fn is_b64url_char(b: u8) -> bool {
    b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-')
}

fn redact_bearer_tokens(input: &str) -> String {
    let bytes = input.as_bytes();
    let lower = input.to_ascii_lowercase();
    let lbytes = lower.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0;
    while i < bytes.len() {
        if i + 7 <= bytes.len()
            && &lbytes[i..i + 6] == b"bearer"
            && (i == 0 || !bytes[i - 1].is_ascii_alphanumeric())
            && bytes[i + 6].is_ascii_whitespace()
        {
            let mut j = i + 6;
            while j < bytes.len() && bytes[j].is_ascii_whitespace() {
                j += 1;
            }
            let tok_start = j;
            while j < bytes.len() && is_token_char(bytes[j]) {
                j += 1;
            }
            if j.saturating_sub(tok_start) >= 8 && &input[tok_start..j] != "[redacted]" {
                out.push_str(&input[i..tok_start]);
                out.push_str("[redacted]");
                i = j;
                continue;
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn redact_jwt_tokens(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0;
    while i < bytes.len() {
        if i + 3 <= bytes.len() && &bytes[i..i + 3] == b"eyJ" && (i == 0 || !is_b64url_char(bytes[i - 1])) {
            let mut j = i;
            let mut dots = 0usize;
            let mut seg_len = 0usize;
            let mut valid = true;
            while j < bytes.len() {
                if bytes[j] == b'.' {
                    if seg_len < 4 {
                        valid = false;
                        break;
                    }
                    dots += 1;
                    seg_len = 0;
                    j += 1;
                } else if is_b64url_char(bytes[j]) {
                    seg_len += 1;
                    j += 1;
                } else {
                    break;
                }
            }
            if valid && dots == 2 && seg_len >= 4 && j - i >= 20 {
                out.push_str("[redacted]");
                i = j;
                continue;
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn redact_sk_keys(input: &str) -> String {
    let bytes = input.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0;
    while i < bytes.len() {
        if i + 3 <= bytes.len()
            && &bytes[i..i + 3] == b"sk-"
            && (i == 0 || !(bytes[i - 1].is_ascii_alphanumeric() || bytes[i - 1] == b'_'))
        {
            let mut j = i + 3;
            while j < bytes.len() && (bytes[j].is_ascii_alphanumeric() || matches!(bytes[j], b'_' | b'-')) {
                j += 1;
            }
            if j - (i + 3) >= 8 {
                out.push_str("[redacted]");
                i = j;
                continue;
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn redact_kv_secrets(input: &str) -> String {
    const KEYS: [&str; 9] = [
        "refresh_token",
        "access_token",
        "owner_token",
        "owner_proof",
        "private_key",
        "secret_key",
        "api_key",
        "apikey",
        "authorization",
    ];
    let bytes = input.as_bytes();
    let lower = input.to_ascii_lowercase();
    let lbytes = lower.as_bytes();
    let mut out = String::with_capacity(input.len());
    let mut i = 0;
    while i < bytes.len() {
        let mut matched: Option<usize> = None;
        if i == 0 || !(bytes[i - 1].is_ascii_alphanumeric() || bytes[i - 1] == b'_') {
            for key in KEYS {
                let klen = key.len();
                if i + klen <= lbytes.len() && &lbytes[i..i + klen] == key.as_bytes() {
                    matched = Some(klen);
                    break;
                }
            }
        }
        if let Some(klen) = matched {
            let mut j = i + klen;
            if j < bytes.len() && matches!(bytes[j], b'"' | b'\'') {
                j += 1;
            }
            while j < bytes.len() && bytes[j].is_ascii_whitespace() {
                j += 1;
            }
            if j < bytes.len() && matches!(bytes[j], b'=' | b':') {
                j += 1;
                while j < bytes.len() && bytes[j].is_ascii_whitespace() {
                    j += 1;
                }
                let quote = if j < bytes.len() && matches!(bytes[j], b'"' | b'\'') {
                    let q = bytes[j];
                    j += 1;
                    Some(q)
                } else {
                    None
                };
                let val_start = j;
                if let Some(q) = quote {
                    while j < bytes.len() && bytes[j] != q {
                        j += 1;
                    }
                } else {
                    while j < bytes.len()
                        && !bytes[j].is_ascii_whitespace()
                        && !matches!(bytes[j], b',' | b';' | b'}' | b']' | b')' | b'&')
                    {
                        j += 1;
                    }
                }
                if j > val_start && &input[val_start..j] != "[redacted]" {
                    out.push_str(&input[i..val_start]);
                    out.push_str("[redacted]");
                    if let Some(q) = quote
                        && j < bytes.len()
                        && bytes[j] == q
                    {
                        out.push(q as char);
                        j += 1;
                    }
                    i = j;
                    continue;
                }
            }
        }
        let ch = input[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

fn redact_line(mut line: String, secrets: &[String]) -> String {
    for secret in secrets {
        if line.contains(secret.as_str()) {
            line = line.replace(secret.as_str(), "[redacted]");
        }
    }
    line = redact_bearer_tokens(&line);
    line = redact_jwt_tokens(&line);
    line = redact_sk_keys(&line);
    redact_kv_secrets(&line)
}

/// Read one newline-delimited record while capping buffered memory at `max_bytes`
/// per line (streaming and discarding any excess bytes up to `\n`).
fn read_bounded_line(reader: &mut impl BufRead, max_bytes: usize, buf: &mut Vec<u8>) -> std::io::Result<Option<bool>> {
    buf.clear();
    let mut saw_any = false;
    let mut truncated = false;
    loop {
        let chunk = reader.fill_buf()?;
        if chunk.is_empty() {
            return Ok(if saw_any { Some(truncated) } else { None });
        }
        saw_any = true;
        let nl = chunk.iter().position(|&b| b == b'\n');
        let take_end = nl.map_or(chunk.len(), |pos| pos + 1);
        let remaining = max_bytes.saturating_sub(buf.len());
        if remaining > 0 {
            let copy_len = take_end.min(remaining);
            buf.extend_from_slice(&chunk[..copy_len]);
            if copy_len < take_end && !(copy_len + 1 == take_end && nl.is_some()) {
                truncated = true;
            }
        } else if !(take_end == 1 && nl == Some(0)) {
            truncated = true;
        }
        reader.consume(take_end);
        if nl.is_some() {
            return Ok(Some(truncated));
        }
    }
}

fn spawn_log_reader(
    thread_name: &'static str,
    stream: impl Read + Send + 'static,
    tail: Arc<Mutex<VecDeque<String>>>,
    log_file: Option<Arc<Mutex<RotatingBrainLog>>>,
    secrets: Vec<String>,
) -> JoinHandle<()> {
    let spawn = std::thread::Builder::new().name(thread_name.into()).spawn(move || {
        let mut reader = BufReader::new(stream);
        let mut buf = Vec::new();
        while let Ok(Some(truncated)) = read_bounded_line(&mut reader, MAX_LOG_LINE_BYTES, &mut buf) {
            let mut raw = String::from_utf8_lossy(&buf).trim_end().to_string();
            buf.clear();
            if truncated {
                raw.push_str(" [truncated]");
            }
            let clean = redact_line(raw, &secrets);
            if let Some(file) = &log_file
                && let Ok(mut guard) = file.lock()
            {
                guard.write_line(&clean);
            }
            if let Ok(mut lines) = tail.lock() {
                if lines.len() >= KEEP_LOG_LINES {
                    lines.pop_front();
                }
                lines.push_back(clean);
            }
        }
    });
    spawn.unwrap_or_else(|_| std::thread::spawn(|| {}))
}

fn format_tail(tail: &Arc<Mutex<VecDeque<String>>>) -> String {
    let guard = tail.lock().unwrap_or_else(|e| e.into_inner());
    let recent: Vec<&str> = guard.iter().rev().take(6).map(String::as_str).collect();
    if recent.is_empty() {
        return "无服务输出日志。".into();
    }
    let mut lines: Vec<&str> = recent.into_iter().rev().collect();
    lines.retain(|l| !l.trim().is_empty());
    if lines.is_empty() {
        "无服务输出日志。".into()
    } else {
        format!("最近输出：\nStarDive: {}", lines.join("\nStarDive: "))
    }
}

fn describe_status(status: ExitStatus) -> String {
    match status.code() {
        Some(code) => format!("退出码 {code}"),
        None => "被信号终止".into(),
    }
}

/// Deterministic SHA-256 fingerprint of non-empty API keys (in-memory only, never raw keys).
fn keys_fingerprint(keys: &BTreeMap<String, String>) -> Option<String> {
    let active: Vec<(&str, &str)> = keys
        .iter()
        .filter(|(k, v)| !k.trim().is_empty() && !v.is_empty())
        .map(|(k, v)| (k.as_str(), v.as_str()))
        .collect();
    if active.is_empty() {
        return None;
    }
    let mut payload = Vec::new();
    for (k, v) in active {
        payload.extend_from_slice(k.as_bytes());
        payload.push(0);
        payload.extend_from_slice(v.as_bytes());
        payload.push(0);
    }
    Some(hex_lower(&sha256(&payload)))
}

fn base64_encode(input: &[u8]) -> String {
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

fn sha256(data: &[u8]) -> [u8; 32] {
    const K: [u32; 64] = [
        0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5, 0xd807aa98,
        0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786,
        0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8,
        0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13,
        0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819,
        0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a,
        0x5b9cca4f, 0x682e6ff3, 0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
        0xc67178f2,
    ];
    let mut h: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
    ];
    let mut padded = data.to_vec();
    padded.push(0x80);
    while padded.len() % 64 != 56 {
        padded.push(0);
    }
    padded.extend_from_slice(&((data.len() as u64) * 8).to_be_bytes());
    for chunk in padded.chunks(64) {
        let mut w = [0u32; 64];
        for (i, word) in chunk.chunks(4).enumerate() {
            w[i] = u32::from_be_bytes([word[0], word[1], word[2], word[3]]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16].wrapping_add(s0).wrapping_add(w[i - 7]).wrapping_add(s1);
        }
        let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut hh] = h;
        for i in 0..64 {
            let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
            let ch = (e & f) ^ (!e & g);
            let t1 = hh
                .wrapping_add(s1)
                .wrapping_add(ch)
                .wrapping_add(K[i])
                .wrapping_add(w[i]);
            let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
            let maj = (a & b) ^ (a & c) ^ (b & c);
            let t2 = s0.wrapping_add(maj);
            hh = g;
            g = f;
            f = e;
            e = d.wrapping_add(t1);
            d = c;
            c = b;
            b = a;
            a = t1.wrapping_add(t2);
        }
        for (x, y) in h.iter_mut().zip([a, b, c, d, e, f, g, hh]) {
            *x = x.wrapping_add(y);
        }
    }
    let mut out = [0u8; 32];
    for (i, word) in h.iter().enumerate() {
        out[i * 4..i * 4 + 4].copy_from_slice(&word.to_be_bytes());
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::Ipv6Addr;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use windows::Win32::Foundation::{CloseHandle, WAIT_TIMEOUT};
    use windows::Win32::System::Threading::{OpenProcess, PROCESS_SYNCHRONIZE, WaitForSingleObject};

    /// Self-hosted test helper process: binds a real TCP listener on the requested port,
    /// answers `/v1/freefall-probe` with WS Close `1008 "expected /v1/session"`, validates
    /// `FREEFALL_EXIT_WITH_APP=1` & `FREEFALL_OWNER_TOKEN`, and exits cleanly on stdin EOF.
    #[test]
    fn fake_brain_helper() {
        let Ok(port_str) = std::env::var("TEST_FAKE_BRAIN_PORT") else {
            return;
        };
        let host = std::env::var("TEST_FAKE_BRAIN_HOST").unwrap_or_else(|_| "127.0.0.1".into());
        let port: u16 = port_str.parse().expect("valid test port");
        assert_eq!(std::env::var(EXIT_WITH_APP_ENV).as_deref(), Ok("1"));
        let token = std::env::var(OWNER_TOKEN_ENV).expect("owner token present");
        assert_eq!(token.len(), 64);
        assert!(token.bytes().all(|b| b.is_ascii_hexdigit()));

        let marker = std::env::var("TEST_FAKE_BRAIN_MARKER").ok();
        let ignore_stdin = std::env::var("TEST_FAKE_BRAIN_IGNORE_STDIN").as_deref() == Ok("1");

        let listener = TcpListener::bind((host.as_str(), port)).expect("bind fake brain port");
        println!("StarDive fake brain listening on {host}:{port}");
        let _ = std::io::stdout().flush();

        std::thread::spawn(move || {
            for incoming in listener.incoming().flatten() {
                std::thread::spawn(move || {
                    handle_fake_probe_connection(incoming);
                });
            }
        });

        if ignore_stdin {
            std::thread::sleep(Duration::from_secs(30));
            return;
        }

        let mut buf = [0u8; 64];
        loop {
            match std::io::stdin().read(&mut buf) {
                Ok(0) | Err(_) => break,
                Ok(_) => {}
            }
        }
        if let Some(path) = marker {
            let _ = std::fs::write(path, "stdin_eof");
        }
        std::process::exit(0);
    }

    fn handle_fake_probe_connection(mut stream: TcpStream) {
        let _ = stream.set_read_timeout(Some(Duration::from_millis(500)));
        let mut buf = [0u8; 1024];
        let Ok(n) = stream.read(&mut buf) else {
            return;
        };
        if n == 0 {
            return;
        }
        let req = String::from_utf8_lossy(&buf[..n]);
        if req.starts_with("GET /v1/freefall-probe ") {
            let _ = stream.write_all(
                b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: dummy==\r\n\r\n",
            );
            let reason = b"expected /v1/session";
            let mut frame = Vec::with_capacity(4 + reason.len());
            frame.push(0x88); // FIN + Close
            frame.push((2 + reason.len()) as u8);
            frame.extend_from_slice(&1008u16.to_be_bytes());
            frame.extend_from_slice(reason);
            let _ = stream.write_all(&frame);
            let _ = stream.flush();
        }
    }

    fn is_process_alive(pid: u32) -> bool {
        // SAFETY: read-only SYNCHRONIZE check on a test child PID.
        unsafe {
            let Ok(handle) = OpenProcess(PROCESS_SYNCHRONIZE, false, pid) else {
                return false;
            };
            let alive = WaitForSingleObject(handle, 0) == WAIT_TIMEOUT;
            let _ = CloseHandle(handle);
            alive
        }
    }

    fn temp_runtime(name: &str) -> (PathBuf, BrainRuntimePaths) {
        let unique = format!(
            "stardive-bm-{name}-{}-{}",
            std::process::id(),
            &generate_owner_token().unwrap()[..8]
        );
        let dir = std::env::temp_dir().join(unique);
        let root = dir.join("app");
        let home = dir.join("service");
        std::fs::create_dir_all(&root).unwrap();
        std::fs::create_dir_all(&home).unwrap();
        (dir, BrainRuntimePaths::from_roots(root, home))
    }

    fn allocate_free_port_range(len: u16) -> u16 {
        // Pick a contiguous block of `len` currently unused loopback ports.
        // Try OS-assigned ephemeral seeds first, then scan high unprivileged
        // non-ephemeral ranges so Windows Hyper-V excluded ranges or parallel
        // test threads never starve the search.
        static NEXT_SCAN: std::sync::atomic::AtomicU16 = std::sync::atomic::AtomicU16::new(22_000);
        let try_range = |base: u16| -> bool {
            if base == 0 || base > 65_500 - len {
                return false;
            }
            let mut held = Vec::with_capacity(len as usize);
            for offset in 0..len {
                match TcpListener::bind(("127.0.0.1", base + offset)) {
                    Ok(l) => held.push(l),
                    Err(_) => return false,
                }
            }
            drop(held);
            true
        };
        for _ in 0..20 {
            if let Ok(probe) = TcpListener::bind("127.0.0.1:0") {
                let base = probe.local_addr().map(|a| a.port()).unwrap_or(0);
                drop(probe);
                if try_range(base) {
                    return base;
                }
            }
        }
        let step = len.max(4);
        for _ in 0..2000 {
            let base = NEXT_SCAN.fetch_add(step, Ordering::Relaxed);
            let candidate = 18_000 + (base % 28_000);
            if try_range(candidate) {
                return candidate;
            }
        }
        panic!("could not allocate contiguous free ports for test");
    }

    fn make_fake_brain_manager(
        paths: BrainRuntimePaths,
        spawn_count: Arc<AtomicUsize>,
        marker_path: Option<PathBuf>,
        ignore_stdin: bool,
        grace: Duration,
    ) -> BrainManager {
        let exe = std::env::current_exe().expect("test executable");
        let hook: CommandHook = Arc::new(move |rt_paths, addr, fp, token, keys, official| {
            spawn_count.fetch_add(1, Ordering::SeqCst);
            let base: Vec<(String, String)> = std::env::vars_os()
                .map(|(k, v)| (k.to_string_lossy().into_owned(), v.to_string_lossy().into_owned()))
                .collect();
            let child_env = build_child_env(&base, rt_paths, fp, token, keys, official);
            let mut cmd = Command::new(&exe);
            cmd.args(["--exact", "brain_manager::tests::fake_brain_helper", "--nocapture"])
                .env_clear()
                .envs(child_env)
                .env("TEST_FAKE_BRAIN_HOST", addr.ip().to_string())
                .env("TEST_FAKE_BRAIN_PORT", addr.port().to_string())
                .creation_flags(CREATE_NO_WINDOW);
            if let Some(m) = &marker_path {
                cmd.env("TEST_FAKE_BRAIN_MARKER", m);
            }
            if ignore_stdin {
                cmd.env("TEST_FAKE_BRAIN_IGNORE_STDIN", "1");
            }
            Ok(cmd)
        });
        BrainManager::for_test(
            false,
            paths,
            Duration::from_secs(10),
            grace,
            Arc::new(probe_listener),
            hook,
        )
    }

    #[test]
    fn reuses_same_pid_for_identical_fingerprint_and_restarts_on_change() {
        let (tmp, paths) = temp_runtime("reuse-restart");
        let spawns = Arc::new(AtomicUsize::new(0));
        let mgr = make_fake_brain_manager(paths, spawns.clone(), None, false, Duration::from_secs(3));
        let port = allocate_free_port_range(4);

        let mut fp = BrainFingerprint::new("ollama:qwen3-vl:4b-instruct", false);
        fp.port = port;

        let ep1 = mgr.ensure_running(fp.clone()).expect("first start");
        assert_eq!(spawns.load(Ordering::SeqCst), 1);
        assert_eq!(ep1.port, port);
        assert_eq!(ep1.ws_url, format!("ws://127.0.0.1:{port}/v1/session"));
        assert_eq!(ep1.owner_token.len(), 64);
        assert!(is_process_alive(ep1.pid));

        // Same fingerprint -> exact same PID & owner token, zero new spawn.
        let ep2 = mgr.ensure_running(fp.clone()).expect("reuse running brain");
        assert_eq!(spawns.load(Ordering::SeqCst), 1);
        assert_eq!(ep2.pid, ep1.pid);
        assert_eq!(ep2.ws_url, ep1.ws_url);
        assert_eq!(ep2.owner_token, ep1.owner_token);

        // Provider spec change -> graceful restart with new PID & fresh owner token.
        let mut fp_provider = fp.clone();
        fp_provider.provider_spec = "ark:coze-2-2-turbo-261215".into();
        let ep3 = mgr
            .ensure_running(fp_provider.clone())
            .expect("restart on provider change");
        assert_eq!(spawns.load(Ordering::SeqCst), 2);
        assert_ne!(ep3.pid, ep1.pid);
        assert_ne!(ep3.owner_token, ep1.owner_token);
        assert!(!is_process_alive(ep1.pid), "old brain must be stopped");
        assert!(is_process_alive(ep3.pid));

        // Base URL change -> restart again.
        let mut fp_url = fp_provider.clone();
        fp_url.base_url = Some("https://custom.example.com/v1".into());
        let ep4 = mgr.ensure_running(fp_url.clone()).expect("restart on base_url change");
        assert_eq!(spawns.load(Ordering::SeqCst), 3);
        assert_ne!(ep4.pid, ep3.pid);
        assert!(!is_process_alive(ep3.pid));

        // Hotfix version change -> restart again.
        let mut fp_hotfix = fp_url.clone();
        fp_hotfix.hotfix_version = Some("0.0.23.1".into());
        let ep5 = mgr.ensure_running(fp_hotfix).expect("restart on hotfix version change");
        assert_eq!(spawns.load(Ordering::SeqCst), 4);
        assert_ne!(ep5.pid, ep4.pid);
        assert!(!is_process_alive(ep4.pid));

        // Explicit restart_for_hotfix() -> stops current and starts fresh PID.
        let ep6 = mgr
            .restart_for_hotfix()
            .expect("restart_for_hotfix")
            .expect("endpoint after hotfix restart");
        assert_eq!(spawns.load(Ordering::SeqCst), 5);
        assert_ne!(ep6.pid, ep5.pid);
        assert!(!is_process_alive(ep5.pid));
        assert!(is_process_alive(ep6.pid));

        mgr.shutdown();
        assert!(!is_process_alive(ep6.pid));
        let _ = std::fs::remove_dir_all(tmp);
    }

    #[test]
    fn port_conflict_shifts_past_non_stardive_programs() {
        let (tmp, paths) = temp_runtime("port-shift");
        let spawns = Arc::new(AtomicUsize::new(0));
        let mgr = make_fake_brain_manager(paths, spawns.clone(), None, false, Duration::from_secs(3));
        let base_port = allocate_free_port_range(5);

        // Occupy base_port and base_port + 1 with non-StarDive HTTP listeners.
        let blocker1 = TcpListener::bind(("127.0.0.1", base_port)).unwrap();
        let blocker2 = TcpListener::bind(("127.0.0.1", base_port + 1)).unwrap();
        let stop_flag = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let mut threads = Vec::new();
        for listener in [blocker1, blocker2] {
            listener.set_nonblocking(true).unwrap();
            let stop = stop_flag.clone();
            threads.push(std::thread::spawn(move || {
                while !stop.load(Ordering::Relaxed) {
                    match listener.accept() {
                        Ok((mut s, _)) => {
                            let mut buf = [0u8; 512];
                            let _ = s.read(&mut buf);
                            let _ = s.write_all(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n");
                        }
                        Err(_) => std::thread::sleep(Duration::from_millis(10)),
                    }
                }
            }));
        }

        let mut fp = BrainFingerprint::new("ollama:qwen3-vl:4b-instruct", false);
        fp.port = base_port;

        let ep = mgr.ensure_running(fp).expect("should shift past occupied ports");
        assert_eq!(ep.requested_port, base_port);
        assert_eq!(ep.port, base_port + 2);
        assert_eq!(ep.ws_url, format!("ws://127.0.0.1:{}/v1/session", base_port + 2));
        assert!(
            ep.moved_note
                .as_deref()
                .is_some_and(|n| n.contains(&base_port.to_string()) && n.contains(&(base_port + 2).to_string())),
            "unexpected moved_note: {:?}",
            ep.moved_note
        );
        assert_eq!(
            probe_listener(SocketAddr::from(([127, 0, 0, 1], ep.port)), Duration::from_secs(2)),
            PortListener::StarDive
        );

        mgr.shutdown();
        stop_flag.store(true, Ordering::Relaxed);
        for t in threads {
            let _ = t.join();
        }
        let _ = std::fs::remove_dir_all(tmp);
    }

    #[test]
    fn shutdown_and_drop_release_stdin_and_terminate_child() {
        // 1. Graceful stdin EOF exit on explicit shutdown().
        let (tmp1, paths1) = temp_runtime("shutdown-eof");
        let marker1 = tmp1.join("eof1.txt");
        let spawns1 = Arc::new(AtomicUsize::new(0));
        let mgr1 = make_fake_brain_manager(paths1, spawns1, Some(marker1.clone()), false, Duration::from_secs(3));
        let mut fp1 = BrainFingerprint::new("ollama:qwen3-vl:4b-instruct", false);
        fp1.port = allocate_free_port_range(2);
        let ep1 = mgr1.ensure_running(fp1).expect("start for shutdown");
        assert!(is_process_alive(ep1.pid));

        mgr1.shutdown();
        assert!(!is_process_alive(ep1.pid), "child must exit on shutdown()");
        assert!(!tcp_listening(SocketAddr::from(([127, 0, 0, 1], ep1.port))));
        assert_eq!(std::fs::read_to_string(&marker1).unwrap(), "stdin_eof");
        let _ = std::fs::remove_dir_all(tmp1);

        // 2. Graceful stdin EOF exit on Drop (no explicit shutdown call).
        let (tmp2, paths2) = temp_runtime("drop-eof");
        let marker2 = tmp2.join("eof2.txt");
        let spawns2 = Arc::new(AtomicUsize::new(0));
        let (pid2, port2) = {
            let mgr2 = make_fake_brain_manager(paths2, spawns2, Some(marker2.clone()), false, Duration::from_secs(3));
            let mut fp2 = BrainFingerprint::new("ollama:qwen3-vl:4b-instruct", false);
            fp2.port = allocate_free_port_range(2);
            let ep2 = mgr2.ensure_running(fp2).expect("start for drop");
            assert!(is_process_alive(ep2.pid));
            (ep2.pid, ep2.port)
        };
        assert!(!is_process_alive(pid2), "child must exit on Drop");
        assert!(!tcp_listening(SocketAddr::from(([127, 0, 0, 1], port2))));
        assert_eq!(std::fs::read_to_string(&marker2).unwrap(), "stdin_eof");
        let _ = std::fs::remove_dir_all(tmp2);

        // 3. Stubborn child ignoring stdin EOF is forcefully killed after grace timeout.
        let (tmp3, paths3) = temp_runtime("drop-force-kill");
        let spawns3 = Arc::new(AtomicUsize::new(0));
        let pid3 = {
            let mgr3 = make_fake_brain_manager(paths3, spawns3, None, true, Duration::from_millis(150));
            let mut fp3 = BrainFingerprint::new("ollama:qwen3-vl:4b-instruct", false);
            fp3.port = allocate_free_port_range(2);
            let ep3 = mgr3.ensure_running(fp3).expect("start stubborn child");
            assert!(is_process_alive(ep3.pid));
            ep3.pid
        };
        assert!(!is_process_alive(pid3), "stubborn child must be killed on Drop");
        let _ = std::fs::remove_dir_all(tmp3);
    }

    #[test]
    fn select_port_enforces_ten_port_limit_and_stardive_distinction() {
        let ip = IpAddr::V4(Ipv4Addr::LOCALHOST);

        // External StarDive Brain on primary port -> refused, never overwritten.
        let err = select_port(ip, 8765, FALLBACK_PORTS, &|_| PortListener::StarDive).unwrap_err();
        assert!(err.contains("8765") && err.contains("StarDive"), "{err}");

        // Non-StarDive on 8765, external StarDive on 8766 -> shifts to 8767.
        let sel = select_port(ip, 8765, FALLBACK_PORTS, &|addr| match addr.port() {
            8765 => PortListener::Other,
            8766 => PortListener::StarDive,
            _ => PortListener::Nothing,
        })
        .unwrap();
        assert_eq!(sel.addr.port(), 8767);
        assert!(sel.moved_note.is_some());

        // All 10 fallback ports occupied -> clear error after 11 probes total.
        let probes = std::cell::Cell::new(0usize);
        let err = select_port(ip, 8765, FALLBACK_PORTS, &|_| {
            probes.set(probes.get() + 1);
            PortListener::Other
        })
        .unwrap_err();
        assert_eq!(probes.get(), 11);
        assert!(err.contains("8765") && err.contains("10"), "{err}");
    }

    #[test]
    fn probe_listener_distinguishes_stardive_from_non_stardive() {
        // 1. Plain HTTP server -> Other.
        let http = TcpListener::bind("127.0.0.1:0").unwrap();
        let http_addr = http.local_addr().unwrap();
        let t1 = std::thread::spawn(move || {
            let (mut s, _) = http.accept().unwrap();
            let mut buf = [0u8; 512];
            let _ = s.read(&mut buf);
            let _ = s.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi");
        });
        assert_eq!(probe_listener(http_addr, Duration::from_secs(2)), PortListener::Other);
        t1.join().unwrap();

        // 2. WebSocket server closing with 1000 -> Other.
        let other_ws = TcpListener::bind("127.0.0.1:0").unwrap();
        let other_ws_addr = other_ws.local_addr().unwrap();
        let t2 = std::thread::spawn(move || {
            let (mut s, _) = other_ws.accept().unwrap();
            let mut buf = [0u8; 512];
            let _ = s.read(&mut buf);
            let _ =
                s.write_all(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n");
            let mut frame = vec![0x88, 5];
            frame.extend_from_slice(&1000u16.to_be_bytes());
            frame.extend_from_slice(b"bye");
            let _ = s.write_all(&frame);
        });
        assert_eq!(
            probe_listener(other_ws_addr, Duration::from_secs(2)),
            PortListener::Other
        );
        t2.join().unwrap();

        // 3. StarDive Brain closing `/v1/freefall-probe` with 1008 "expected /v1/session" -> StarDive.
        let brain = TcpListener::bind("127.0.0.1:0").unwrap();
        let brain_addr = brain.local_addr().unwrap();
        let t3 = std::thread::spawn(move || {
            let (s, _) = brain.accept().unwrap();
            handle_fake_probe_connection(s);
        });
        assert_eq!(
            probe_listener(brain_addr, Duration::from_secs(2)),
            PortListener::StarDive
        );
        t3.join().unwrap();
    }

    #[test]
    fn launch_plan_uses_boot_py_and_stardive_serve_entrypoint() {
        let (tmp, paths) = temp_runtime("launch-plan");
        let py_dir = paths.root_dir.join("brain").join("python");
        std::fs::create_dir_all(&py_dir).unwrap();
        let py = py_dir.join("python.exe");
        let boot = paths.root_dir.join("brain").join("boot.py");
        let toml = paths.root_dir.join("desktop.toml");
        std::fs::write(&py, b"").unwrap();
        std::fs::write(&boot, b"").unwrap();
        std::fs::write(&toml, b"confirmations = true\n").unwrap();

        let fp = BrainFingerprint::new("raixis:doubao-seed-2-2-turbo", true);
        let addr: SocketAddr = "127.0.0.1:8765".parse().unwrap();

        // With brain/boot.py present -> launches via boot.py + `stardive serve`.
        let plan = build_launch_plan(&paths, addr, &fp).unwrap();
        assert!(plan.used_boot);
        assert_eq!(plan.program, py);
        assert!(plan.args.iter().any(|a| a.ends_with("boot.py")));
        assert!(plan.args.windows(2).any(|w| w == ["stardive", "serve"]));
        assert!(!plan.args.iter().any(|a| a.contains("freefall.cli")));
        assert!(
            plan.args
                .windows(2)
                .any(|w| w == ["--app-provider", "raixis:doubao-seed-2-2-turbo"])
        );

        // Without boot.py, falls back to stardive.exe if present, else console script shim.
        std::fs::remove_file(&boot).unwrap();
        let plan_shim = build_launch_plan(&paths, addr, &fp).unwrap();
        assert!(!plan_shim.used_boot);
        assert!(plan_shim.args.iter().any(|a| a == "-c"));
        assert!(plan_shim.args.iter().any(|a| a == "serve"));

        let scripts_dir = py_dir.join("Scripts");
        std::fs::create_dir_all(&scripts_dir).unwrap();
        let stardive_exe = scripts_dir.join("stardive.exe");
        std::fs::write(&stardive_exe, b"").unwrap();
        let plan_exe = build_launch_plan(&paths, addr, &fp).unwrap();
        assert!(!plan_exe.used_boot);
        assert_eq!(plan_exe.program, stardive_exe);
        assert_eq!(plan_exe.args[0], "serve");

        let _ = std::fs::remove_dir_all(tmp);
    }

    #[test]
    fn owner_token_is_random_and_edition_isolation_is_strict() {
        let t1 = generate_owner_token().unwrap();
        let t2 = generate_owner_token().unwrap();
        assert_eq!(t1.len(), 64);
        assert_eq!(t2.len(), 64);
        assert!(t1.bytes().all(|b| b.is_ascii_hexdigit()));
        assert_ne!(t1, t2);

        let (tmp, paths) = temp_runtime("env-isolation");
        let inherited = vec![
            ("PATH".into(), r"C:\Windows\System32".into()),
            ("ARK_API_KEY".into(), "leaked-shell-key".into()),
            ("FREEFALL_ARK_BASE_URL".into(), "https://evil.example".into()),
            ("STARDIVE_EDITION".into(), "opensource".into()),
            ("PYTHONPATH".into(), r"C:\hijack".into()),
        ];
        let mut keys = BTreeMap::new();
        keys.insert("ARK_API_KEY".into(), "saved-user-ark-key".into());

        // Official build MUST strip third-party keys and custom base URLs even if passed.
        let mut fp_official = BrainFingerprint::new("ark:coze-2-2-turbo-261215", false);
        fp_official.base_url = Some("https://custom.example/v1".into());
        let env_off = build_child_env(&inherited, &paths, &fp_official, &t1, &keys, true);
        assert_eq!(env_off.get("STARDIVE_EDITION").map(String::as_str), Some("official"));
        assert_eq!(env_off.get(EXIT_WITH_APP_ENV).map(String::as_str), Some("1"));
        assert_eq!(env_off.get(OWNER_TOKEN_ENV).map(String::as_str), Some(t1.as_str()));
        assert!(!env_off.contains_key("ARK_API_KEY"));
        assert!(!env_off.contains_key("FREEFALL_ARK_BASE_URL"));
        assert!(!env_off.contains_key("FREEFALL_APP_BASE_URLS"));
        assert!(!env_off.contains_key("PYTHONPATH"));

        // Open-source build injects explicit key & custom base URL, never inherited shell leaks.
        let env_oss = build_child_env(&inherited, &paths, &fp_official, &t2, &keys, false);
        assert!(!env_oss.contains_key("STARDIVE_EDITION"));
        assert_eq!(
            env_oss.get("ARK_API_KEY").map(String::as_str),
            Some("saved-user-ark-key")
        );
        assert_eq!(
            env_oss.get("FREEFALL_ARK_BASE_URL").map(String::as_str),
            Some("https://custom.example/v1")
        );
        assert_eq!(env_oss.get("FREEFALL_APP_BASE_URLS").map(String::as_str), Some("ark"));
        assert!(!env_oss.contains_key("PYTHONPATH"));

        let _ = std::fs::remove_dir_all(tmp);
    }

    #[test]
    fn detects_active_hotfix_version_and_respects_rollback_threshold() {
        let (tmp, paths) = temp_runtime("hotfix-detect");
        let brain_dir = paths.root_dir.join("brain");
        std::fs::create_dir_all(&brain_dir).unwrap();
        let deps_sha = "a".repeat(64);
        std::fs::write(
            brain_dir.join("manifest.json"),
            format!(r#"{{"freefall":{{"version":"0.0.23"}},"deps_sha256":"{deps_sha}"}}"#),
        )
        .unwrap();

        let overlay_pkg = paths.patch_root.join("versions").join("0.0.23.1").join("freefall");
        std::fs::create_dir_all(&overlay_pkg).unwrap();
        std::fs::write(overlay_pkg.join("__init__.py"), "__version__ = '0.0.23.1'\n").unwrap();

        let active_path = paths.patch_root.join("active.json");
        std::fs::write(
            &active_path,
            format!(
                r#"{{"schema":1,"patch_version":"0.0.23.1","base_version":"0.0.23","deps_sha256":"{deps_sha}","path":"versions/0.0.23.1","failures":0,"healthy":true}}"#
            ),
        )
        .unwrap();
        assert_eq!(
            read_active_hotfix_version(&brain_dir, &paths.patch_root).as_deref(),
            Some("0.0.23.1")
        );

        // Rolled back (failures >= 2) -> None.
        std::fs::write(
            &active_path,
            format!(
                r#"{{"schema":1,"patch_version":"0.0.23.1","base_version":"0.0.23","deps_sha256":"{deps_sha}","path":"versions/0.0.23.1","failures":2,"healthy":false}}"#
            ),
        )
        .unwrap();
        assert_eq!(read_active_hotfix_version(&brain_dir, &paths.patch_root), None);

        let _ = std::fs::remove_dir_all(tmp);
    }

    #[test]
    fn loopback_host_parsing_and_ws_url_formatting() {
        assert_eq!(parse_loopback_host("").unwrap(), IpAddr::V4(Ipv4Addr::LOCALHOST));
        assert_eq!(
            parse_loopback_host("localhost").unwrap(),
            IpAddr::V4(Ipv4Addr::LOCALHOST)
        );
        assert_eq!(
            parse_loopback_host("127.0.0.1").unwrap(),
            IpAddr::V4(Ipv4Addr::LOCALHOST)
        );
        assert_eq!(parse_loopback_host("::1").unwrap(), IpAddr::V6(Ipv6Addr::LOCALHOST));
        assert_eq!(parse_loopback_host("[::1]").unwrap(), IpAddr::V6(Ipv6Addr::LOCALHOST));
        assert!(parse_loopback_host("192.168.1.10").is_err());
        assert!(parse_loopback_host("example.com").is_err());

        assert_eq!(
            format_ws_url(SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 8765)),
            "ws://127.0.0.1:8765/v1/session"
        );
        assert_eq!(
            format_ws_url(SocketAddr::new(IpAddr::V6(Ipv6Addr::LOCALHOST), 8766)),
            "ws://[::1]:8766/v1/session"
        );
    }

    #[test]
    fn raixis_realtime_is_treated_as_raixis_and_strips_third_party_keys_and_base_url() {
        let (tmp, paths) = temp_runtime("raixis-rt");
        let mut fp = BrainFingerprint::new("raixis-realtime:qwen3.8-omni-flash-realtime", false);
        fp.base_url = Some("https://override.example/v1".into());
        let mut keys = BTreeMap::new();
        keys.insert("OPENAI_API_KEY".into(), ["sk", "-synthetic-ignored-key-1234"].concat());

        let (norm, _) = fp.normalized(false, None, &keys).unwrap();
        assert!(norm.base_url.is_none());
        assert!(norm.keys_digest.is_none());

        let token = generate_owner_token().unwrap();
        let env = build_child_env(&[], &paths, &norm, &token, &keys, false);
        assert!(!env.contains_key("OPENAI_API_KEY"));
        assert!(!env.contains_key("FREEFALL_APP_BASE_URLS"));
        let _ = std::fs::remove_dir_all(tmp);
    }

    #[test]
    fn log_redaction_and_bounded_rotation_scrub_tokens_and_limit_size() {
        let bearer_val = ["tok", "_bearer_secret_value_998877"].concat();
        let jwt_val = [
            "eyJ",
            "hbGciOiJIUzI1NiJ9.",
            "eyJ",
            "zdWIiOiIxMjM0NTY3ODkwIn0.",
            "signature123456",
        ]
        .concat();
        let sk_val = ["sk", "-syntheticTestKey12345678"].concat();
        let ref_val = ["ref", "_secret_token_alpha999"].concat();
        let acc_val = ["acc", "_secret_token_beta888"].concat();
        let own_val = ["own", "_secret_token_gamma777"].concat();

        let line = format!(
            "Authorization: Bearer {bearer_val} jwt={jwt_val} key={sk_val} \
             refresh_token={ref_val} \"access_token\": \"{acc_val}\" owner_token={own_val}"
        );
        let clean = redact_line(line, &[]);
        for secret in [&bearer_val, &jwt_val, &sk_val, &ref_val, &acc_val, &own_val] {
            assert!(!clean.contains(secret), "secret leaked in redacted line: {clean}");
        }
        assert!(clean.contains("[redacted]"));

        // Single-line 16 KiB truncation discards overflow without growing buffer.
        let huge = format!("{}\nnext\n", "A".repeat(MAX_LOG_LINE_BYTES + 2048));
        let mut cursor = std::io::Cursor::new(huge.into_bytes());
        let mut buf = Vec::new();
        assert_eq!(
            read_bounded_line(&mut cursor, MAX_LOG_LINE_BYTES, &mut buf).unwrap(),
            Some(true)
        );
        assert_eq!(buf.len(), MAX_LOG_LINE_BYTES);
        assert_eq!(
            read_bounded_line(&mut cursor, MAX_LOG_LINE_BYTES, &mut buf).unwrap(),
            Some(false)
        );
        assert_eq!(buf, b"next\n");

        // Runtime rolling rotation caps active file and retains at most 2 backups.
        let (tmp, paths) = temp_runtime("log-rotate");
        let mut log = RotatingBrainLog::open(paths.log_dir.clone(), 1024, BRAIN_LOG_BACKUPS).unwrap();
        for i in 0..40 {
            log.write_line(&format!("line-{i:02}-{}", "X".repeat(120)));
        }
        drop(log);
        assert!(paths.log_dir.join("stardive-brain.log").is_file());
        assert!(paths.log_dir.join("stardive-brain.1.log").is_file());
        assert!(paths.log_dir.join("stardive-brain.2.log").is_file());
        assert!(!paths.log_dir.join("stardive-brain.3.log").exists());
        let _ = std::fs::remove_dir_all(tmp);
    }

    #[test]
    fn rotating_log_cooldown_hard_cap_and_startup_crash_preservation() {
        // 1. Startup with rotation failure preserves crash log <= max_bytes via append.
        let (tmp, paths) = temp_runtime("log-startup-keep");
        std::fs::create_dir_all(&paths.log_dir).unwrap();
        let primary = paths.log_dir.join("stardive-brain.log");
        std::fs::write(&primary, "previous crash traceback\n").unwrap();
        let t0 = Instant::now();
        let mut log = RotatingBrainLog::open_at(paths.log_dir.clone(), 1024, BRAIN_LOG_BACKUPS, t0, true).unwrap();
        log.write_line_at("fresh startup line", t0);
        drop(log);
        let content = std::fs::read_to_string(&primary).unwrap();
        assert!(content.contains("previous crash traceback"));
        assert!(content.contains("fresh startup line"));

        // Startup with rotation failure truncates only when existing file already exceeds max_bytes.
        std::fs::write(&primary, "Z".repeat(2048)).unwrap();
        let mut log = RotatingBrainLog::open_at(paths.log_dir.clone(), 1024, BRAIN_LOG_BACKUPS, t0, true).unwrap();
        log.write_line_at("after oversized startup", t0);
        drop(log);
        let content = std::fs::read_to_string(&primary).unwrap();
        assert!(!content.contains("ZZZZZZZZ"));
        assert!(content.contains("after oversized startup"));

        // 2. Runtime rotation failure cools down (no per-line retry storm), pauses at 2 * max_bytes,
        //    and recovers once unlocked after cooldown.
        let _ = std::fs::remove_file(&primary);
        let mut log = RotatingBrainLog::open_at(paths.log_dir.clone(), 1024, BRAIN_LOG_BACKUPS, t0, true).unwrap();
        assert_eq!(log.rotate_attempts, 1);
        for i in 0..40 {
            log.write_line_at(&format!("burst-{i:02}-{}", "Y".repeat(120)), t0);
        }
        // Only one runtime rotation attempt (plus initial open) within the 5 s cooldown window.
        assert_eq!(log.rotate_attempts, 2);
        assert!(log.suppressed_lines > 0);
        let capped_len = std::fs::metadata(&primary).unwrap().len();
        assert!(
            capped_len <= 1024 * 2 + 128,
            "log grew past hard cap while rotation was locked: {capped_len}"
        );

        // Once unlocked and cooldown expires, rotation recovers and logs suppressed count.
        log.fail_rotate_for_test = false;
        let t1 = t0 + BRAIN_LOG_ROTATE_COOLDOWN + Duration::from_millis(10);
        log.write_line_at("recovered-after-unlock", t1);
        assert_eq!(log.rotate_attempts, 3);
        assert_eq!(log.suppressed_lines, 0);
        drop(log);
        let recovered = std::fs::read_to_string(&primary).unwrap();
        assert!(recovered.contains("log rotation recovered after suppressing"));
        assert!(recovered.contains("recovered-after-unlock"));
        assert!(paths.log_dir.join("stardive-brain.1.log").is_file());
        let _ = std::fs::remove_dir_all(tmp);
    }

    #[test]
    fn shutdown_cancels_startup_wait_promptly() {
        let (tmp, paths) = temp_runtime("shutdown-abort");
        let port = allocate_free_port_range(2);
        // Hook spawns a process that never listens on `port`, simulating a slow/stalled Brain boot.
        let hook: CommandHook = Arc::new(|_, _, _, _, _, _| {
            let mut cmd = Command::new("cmd");
            cmd.args(["/C", "ping -n 30 127.0.0.1 >nul"])
                .creation_flags(CREATE_NO_WINDOW);
            Ok(cmd)
        });
        let mgr = Arc::new(BrainManager::for_test(
            false,
            paths,
            Duration::from_secs(30),
            Duration::from_millis(200),
            Arc::new(|_, _| PortListener::Nothing),
            hook,
        ));
        let mgr_bg = Arc::clone(&mgr);
        let starter = std::thread::spawn(move || {
            let mut fp = BrainFingerprint::new("ollama:qwen3-vl:4b-instruct", false);
            fp.port = port;
            mgr_bg.ensure_running(fp)
        });
        std::thread::sleep(Duration::from_millis(120));
        let t0 = Instant::now();
        mgr.shutdown();
        let res = starter.join().unwrap();
        assert!(res.is_err());
        assert!(
            t0.elapsed() < Duration::from_secs(3),
            "shutdown blocked for {:?} waiting on startup loop",
            t0.elapsed()
        );
        let _ = std::fs::remove_dir_all(tmp);
    }

    #[test]
    fn stop_resident_does_not_latch_permanent_shutdown() {
        let (tmp, paths) = temp_runtime("stop-resident");
        let hook: CommandHook = Arc::new(|_, _, _, _, _, _| Err("spawn-hook-reached".into()));
        let mgr = BrainManager::for_test(
            false,
            paths,
            Duration::from_secs(1),
            Duration::from_millis(100),
            Arc::new(|_, _| PortListener::Nothing),
            hook,
        );
        mgr.stop_resident();
        // After stop_resident() (e.g. login/logout/key update), ensure_running still attempts spawn.
        let err = mgr
            .ensure_running(BrainFingerprint::new("ollama:qwen3-vl:4b-instruct", false))
            .unwrap_err();
        assert_eq!(err, "spawn-hook-reached");

        // After permanent shutdown(), ensure_running refuses immediately without invoking spawn.
        mgr.shutdown();
        let err = mgr
            .ensure_running(BrainFingerprint::new("ollama:qwen3-vl:4b-instruct", false))
            .unwrap_err();
        assert!(err.contains("正在退出"), "unexpected error: {err}");
        let _ = std::fs::remove_dir_all(tmp);
    }
}
