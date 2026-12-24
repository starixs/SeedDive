//! Windows-only Chrome DevTools Protocol (CDP) local loopback sub-channel
//! for `Mode::Background`.
//!
//! Security & fallback guarantees:
//! - Strictly read-only process discovery: NEVER kills or restarts any user
//!   browser or Electron process to enable a debug port.
//! - Loopback `127.0.0.1` ONLY, with live `GetExtendedTcpTable` ownership
//!   verification tying the listening port to the exact bound `TargetBinding`
//!   instance (PID + creation `start_time` + same-image process family).
//! - Refuses high-risk processes (terminals, password managers, frame host)
//!   and password input fields (`<input type="password">`) fail-closed.
//! - Smoothly returns `CdpOutcome::Fallback` whenever no debug port exists,
//!   target is non-Chromium, TCP ownership fails, or CDP disconnects.

use std::collections::{HashMap, HashSet};
use std::ffi::c_void;
use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::time::Duration;

use freefall_client_core::plan::PlannedEvent;
use freefall_client_core::privacy::TargetBinding;
use serde::Deserialize;
use serde_json::json;
use tungstenite::{Message, WebSocket};
use windows::Win32::Foundation::{CloseHandle, HANDLE};
use windows::Win32::NetworkManagement::IpHelper::{
    GetExtendedTcpTable, MIB_TCPROW_OWNER_PID, MIB_TCPTABLE_OWNER_PID, TCP_TABLE_OWNER_PID_LISTENER,
};
use windows::Win32::Networking::WinSock::AF_INET;
use windows::Win32::System::Diagnostics::ToolHelp::{
    CreateToolhelp32Snapshot, PROCESSENTRY32W, Process32FirstW, Process32NextW, TH32CS_SNAPPROCESS,
};
use windows::Win32::System::Threading::{OpenProcess, PROCESS_QUERY_LIMITED_INFORMATION, PROCESS_SYNCHRONIZE};

use super::probe;
use crate::cdp::{self, CdpCommand, CdpTarget, ViewportMetrics};
use crate::winlist;

const PROCESS_COMMAND_LINE_INFORMATION: u32 = 60;
const STATUS_BUFFER_OVERFLOW: i32 = 0x8000_0005u32 as i32;
const STATUS_BUFFER_TOO_SMALL: i32 = 0xC000_0023u32 as i32;
const STATUS_INFO_LENGTH_MISMATCH: i32 = 0xC000_0004u32 as i32;

const CDP_CONNECT_TIMEOUT: Duration = Duration::from_millis(250);
const CDP_IO_TIMEOUT: Duration = Duration::from_millis(600);
const CDP_PROBE_TIMEOUT: Duration = Duration::from_millis(180);

#[repr(C)]
struct UnicodeString {
    length: u16,
    maximum_length: u16,
    buffer: *mut u16,
}

#[link(name = "ntdll")]
unsafe extern "system" {
    fn NtQueryInformationProcess(
        process_handle: HANDLE,
        process_information_class: u32,
        process_information: *mut c_void,
        process_information_length: u32,
        return_length: *mut u32,
    ) -> i32;
}

/// Outcome of attempting a background action through the local CDP sub-channel.
pub enum CdpOutcome {
    /// Action dispatched through verified loopback CDP (`observed.via = "cdp"`).
    Dispatched,
    /// Security / command policy refusal: MUST fail closed without fallback.
    Refused(String),
    /// Target has no verified local debug port or CDP is unavailable:
    /// caller should smoothly fall back to UIA / Win32 background path.
    Fallback,
}

struct CachedConn {
    binding: TargetBinding,
    port: u16,
    ws_url: String,
    page_title: String,
    ws: WebSocket<TcpStream>,
    next_id: u64,
}

fn cdp_debug(msg: impl std::fmt::Display) {
    if std::env::var_os("STARDIVE_CDP_DEBUG").is_some() {
        eprintln!("[cdp-debug] {msg}");
    }
}

/// Persistent per-session CDP loopback client owned by `WinInput`.
/// Re-verifies bound process identity (`start_time`) before every dispatch.
#[derive(Default)]
pub struct CdpClient {
    cached: Option<CachedConn>,
    /// Short-lived memo for bound processes confirmed to have no local debug
    /// port, avoiding repeated ToolHelp snapshots on non-CDP apps.
    no_port: Option<TargetBinding>,
}

impl CdpClient {
    pub fn try_dispatch(&mut self, events: &[PlannedEvent], target: TargetBinding) -> CdpOutcome {
        if events.is_empty() {
            return CdpOutcome::Fallback;
        }
        // Verify the bound process is still the exact same live instance.
        if probe::start_time(target.pid) != Some(target.start_time) {
            self.cached = None;
            self.no_port = None;
            return CdpOutcome::Refused("off_target_window".into());
        }
        if self.no_port == Some(target) {
            return CdpOutcome::Fallback;
        }
        let Some(image_path) = probe::image_path(target.pid) else {
            self.cached = None;
            return CdpOutcome::Fallback;
        };
        if cdp::is_cdp_denied_process(&image_path) {
            self.cached = None;
            return CdpOutcome::Refused("background_shortcut_refused: high-risk application is blocked".into());
        }

        // Fast path: reuse verified cached loopback WebSocket for the same bound
        // target, re-validating live page visibility, viewport, and password guard.
        if self.cached.as_ref().is_some_and(|c| c.binding == target) {
            match self.dispatch_on_cached(events, target) {
                CachedResult::Dispatched => return CdpOutcome::Dispatched,
                CachedResult::Refused(e) => return CdpOutcome::Refused(e),
                CachedResult::OutsideViewport => return CdpOutcome::Fallback,
                CachedResult::Reconnect => {
                    self.cached = None;
                }
            }
        } else {
            self.cached = None;
        }

        // Cold discovery: read-only cmdline/env check + TCP listener PID proof.
        let family = collect_same_image_family(target.pid, &image_path);
        let Some(port) = discover_verified_port(target, &family) else {
            self.no_port = Some(target);
            return CdpOutcome::Fallback;
        };
        let Ok(targets) = fetch_json_list(port) else {
            return CdpOutcome::Fallback;
        };
        let candidates = cdp::filter_page_targets(&targets, port);
        if candidates.is_empty() {
            return CdpOutcome::Fallback;
        }

        let title = top_window_title(target);
        let chosen = match resolve_active_target(&candidates, port, title.as_deref()) {
            Ok(t) => t,
            Err(e) => {
                cdp_debug(format!("resolve_active_target err: {e} title={title:?}"));
                return CdpOutcome::Fallback;
            }
        };
        let ws = match connect_loopback_ws(&chosen.ws_url, port) {
            Ok(ws) => ws,
            Err(e) => {
                cdp_debug(format!("connect ws err: {e}"));
                return CdpOutcome::Fallback;
            }
        };
        self.cached = Some(CachedConn {
            binding: target,
            port,
            ws_url: chosen.ws_url.clone(),
            page_title: chosen.title.clone(),
            ws,
            next_id: 1,
        });

        match self.dispatch_on_cached(events, target) {
            CachedResult::Dispatched => CdpOutcome::Dispatched,
            CachedResult::Refused(e) => CdpOutcome::Refused(e),
            CachedResult::OutsideViewport => {
                cdp_debug("dispatch_on_cached: OutsideViewport");
                self.cached = None;
                CdpOutcome::Fallback
            }
            CachedResult::Reconnect => {
                cdp_debug("dispatch_on_cached: Reconnect");
                self.cached = None;
                CdpOutcome::Fallback
            }
        }
    }

    fn dispatch_on_cached(&mut self, events: &[PlannedEvent], target: TargetBinding) -> CachedResult {
        if probe::start_time(target.pid) != Some(target.start_time) {
            return CachedResult::Refused("off_target_window".into());
        }
        let Some(conn) = self.cached.as_mut() else {
            return CachedResult::Reconnect;
        };
        if cdp::validate_loopback_ws_url(&conn.ws_url, conn.port).is_err() {
            return CachedResult::Reconnect;
        }
        let Ok(probe_state) = probe_page_state(conn) else {
            return CachedResult::Reconnect;
        };
        // Detect tab switches even when the browser window is occluded behind
        // another window (where Chromium may mark visibilityState="hidden"):
        // compare the bound top-level Win32 window title against the page title.
        let live_title = if !probe_state.title.trim().is_empty() {
            probe_state.title.trim()
        } else {
            conn.page_title.trim()
        };
        if !live_title.is_empty()
            && let Some(win_title) = top_window_title(target)
            && !win_title.contains(live_title)
        {
            return CachedResult::Reconnect;
        }
        let vp = ViewportMetrics {
            dpr: probe_state.dpr,
            screen_x: probe_state.screen_x,
            screen_y: probe_state.screen_y,
            outer_width: probe_state.outer_width,
            outer_height: probe_state.outer_height,
            inner_width: probe_state.inner_width,
            inner_height: probe_state.inner_height,
        };

        // Password field security guard:
        // 1) Refuse keyboard/text input while a password input is active.
        if cdp::has_keyboard_or_text(events) && probe_state.active_is_password {
            return CachedResult::Refused("secure_target: password input is refused in background mode".into());
        }
        // 2) Refuse mouse click directly targeting a password input.
        if let Some((gx, gy)) = cdp::first_click_point(events)
            && let Ok((cx, cy)) = cdp::screen_to_cdp_css(gx, gy, vp)
            && point_hits_password_field(conn, cx, cy).unwrap_or(false)
        {
            return CachedResult::Refused("secure_target: password field is refused in background mode".into());
        }

        let cmds = match cdp::plan_cdp_commands(events, vp) {
            Ok(cmds) => cmds,
            Err(e) if e.starts_with("cdp: point") => return CachedResult::OutsideViewport,
            Err(e) if e.starts_with("bad_command:") => return CachedResult::Refused(e),
            Err(_) => return CachedResult::Reconnect,
        };

        for cmd in cmds {
            // Re-verify process liveness before each command in the batch.
            if probe::start_time(target.pid) != Some(target.start_time) {
                return CachedResult::Refused("off_target_window".into());
            }
            match cmd {
                CdpCommand::Sleep { ms } => std::thread::sleep(Duration::from_millis(ms)),
                CdpCommand::Call { method, params } => {
                    let typ = params
                        .get("type")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .to_string();
                    let cc = params.get("clickCount").and_then(|v| v.as_u64()).unwrap_or(0);
                    if let Err(e) = cdp_rpc(conn, method, params) {
                        cdp_debug(format!("rpc {method} type={typ} clickCount={cc} err: {e}"));
                        return CachedResult::Reconnect;
                    }
                }
            }
        }
        CachedResult::Dispatched
    }
}

enum CachedResult {
    Dispatched,
    Refused(String),
    OutsideViewport,
    Reconnect,
}

#[derive(Debug, Deserialize)]
struct LivePageProbe {
    dpr: f64,
    #[serde(rename = "sx")]
    screen_x: f64,
    #[serde(rename = "sy")]
    screen_y: f64,
    #[serde(rename = "ow")]
    outer_width: f64,
    #[serde(rename = "oh")]
    outer_height: f64,
    #[serde(rename = "iw")]
    inner_width: f64,
    #[serde(rename = "ih")]
    inner_height: f64,
    #[serde(rename = "vis")]
    visibility: String,
    #[serde(default)]
    title: String,
    #[serde(rename = "pwd")]
    active_is_password: bool,
}

fn probe_page_state(conn: &mut CachedConn) -> Result<LivePageProbe, String> {
    let expr = r#"JSON.stringify({
        dpr: window.devicePixelRatio || 1,
        sx: window.screenX || 0,
        sy: window.screenY || 0,
        ow: window.outerWidth || 0,
        oh: window.outerHeight || 0,
        iw: window.innerWidth || 0,
        ih: window.innerHeight || 0,
        vis: document.visibilityState || 'hidden',
        title: document.title || '',
        pwd: !!(document.activeElement && document.activeElement.tagName === 'INPUT' && (document.activeElement.type || '').toLowerCase() === 'password')
    })"#;
    let res = cdp_rpc(
        conn,
        "Runtime.evaluate",
        json!({ "expression": expr, "returnByValue": true }),
    )?;
    let raw = res
        .pointer("/result/value")
        .and_then(|v| v.as_str())
        .ok_or("cdp: missing probe value")?;
    serde_json::from_str::<LivePageProbe>(raw).map_err(|e| format!("cdp: probe json: {e}"))
}

fn point_hits_password_field(conn: &mut CachedConn, css_x: f64, css_y: f64) -> Result<bool, String> {
    let expr = format!(
        r#"(() => {{
            const el = document.elementFromPoint({css_x:.2}, {css_y:.2});
            if (!el) return false;
            if (el.tagName === 'INPUT' && (el.type || '').toLowerCase() === 'password') return true;
            return false;
        }})()"#
    );
    let res = cdp_rpc(
        conn,
        "Runtime.evaluate",
        json!({ "expression": expr, "returnByValue": true }),
    )?;
    Ok(res
        .pointer("/result/value")
        .and_then(|v| v.as_bool())
        .unwrap_or(false))
}

fn resolve_active_target<'a>(
    candidates: &[&'a CdpTarget],
    port: u16,
    window_title: Option<&str>,
) -> Result<&'a CdpTarget, String> {
    // Fast path: single candidate or unique window-title match (avoids opening
    // probe sockets to every background tab and works even when occluded).
    if let Ok(chosen) = cdp::select_page_target(candidates, None, window_title) {
        return Ok(chosen);
    }
    // Fallback for identical titles: probe each candidate page's live
    // visibilityState so only the currently visible active tab is targeted.
    let mut visible_ids = Vec::new();
    for target in candidates {
        if let Ok(ws) = connect_loopback_ws_with_timeout(&target.ws_url, port, CDP_PROBE_TIMEOUT) {
            let mut tmp = CachedConn {
                binding: TargetBinding { pid: 0, start_time: 0 },
                port,
                ws_url: target.ws_url.clone(),
                page_title: target.title.clone(),
                ws,
                next_id: 1,
            };
            if let Ok(st) = probe_page_state(&mut tmp)
                && st.visibility == "visible"
            {
                visible_ids.push(target.id.clone());
            }
            let _ = tmp.ws.close(None);
        }
    }
    cdp::select_page_target(candidates, Some(&visible_ids), window_title)
}

fn cdp_rpc(conn: &mut CachedConn, method: &str, params: serde_json::Value) -> Result<serde_json::Value, String> {
    let id = conn.next_id;
    conn.next_id += 1;
    let payload = json!({
        "id": id,
        "method": method,
        "params": params,
    });
    conn.ws
        .send(Message::Text(payload.to_string().into()))
        .map_err(|e| format!("cdp: ws send: {e}"))?;
    for _ in 0..64 {
        let msg = conn.ws.read().map_err(|e| format!("cdp: ws read: {e}"))?;
        match msg {
            Message::Text(txt) => {
                let Ok(v) = serde_json::from_str::<serde_json::Value>(txt.as_str()) else {
                    continue;
                };
                if v.get("id").and_then(|x| x.as_u64()) != Some(id) {
                    continue;
                }
                if let Some(err) = v.get("error") {
                    return Err(format!("cdp: method {method} error: {err}"));
                }
                return Ok(v.get("result").cloned().unwrap_or(serde_json::Value::Null));
            }
            Message::Ping(p) => {
                let _ = conn.ws.send(Message::Pong(p));
            }
            Message::Close(_) => return Err("cdp: websocket closed".into()),
            _ => {}
        }
    }
    Err(format!("cdp: timed out waiting for reply to {method}"))
}

fn connect_loopback_ws(ws_url: &str, expected_port: u16) -> Result<WebSocket<TcpStream>, String> {
    connect_loopback_ws_with_timeout(ws_url, expected_port, CDP_IO_TIMEOUT)
}

fn connect_loopback_ws_with_timeout(
    ws_url: &str,
    expected_port: u16,
    io_timeout: Duration,
) -> Result<WebSocket<TcpStream>, String> {
    cdp::validate_loopback_ws_url(ws_url, expected_port)?;
    let addr = SocketAddr::from(([127, 0, 0, 1], expected_port));
    let stream = TcpStream::connect_timeout(&addr, CDP_CONNECT_TIMEOUT)
        .map_err(|e| format!("cdp: connect 127.0.0.1:{expected_port}: {e}"))?;
    let _ = stream.set_nodelay(true);
    let _ = stream.set_read_timeout(Some(io_timeout));
    let _ = stream.set_write_timeout(Some(io_timeout));
    let (ws, _) =
        tungstenite::client::client(ws_url, stream).map_err(|e| format!("cdp: ws handshake: {e}"))?;
    Ok(ws)
}

fn fetch_json_list(port: u16) -> Result<Vec<CdpTarget>, String> {
    let addr = SocketAddr::from(([127, 0, 0, 1], port));
    let mut stream = TcpStream::connect_timeout(&addr, CDP_CONNECT_TIMEOUT)
        .map_err(|e| format!("cdp: connect json/list: {e}"))?;
    let _ = stream.set_nodelay(true);
    let _ = stream.set_read_timeout(Some(CDP_IO_TIMEOUT));
    let _ = stream.set_write_timeout(Some(CDP_IO_TIMEOUT));
    let req = format!(
        "GET /json/list HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n"
    );
    stream
        .write_all(req.as_bytes())
        .map_err(|e| format!("cdp: write json/list: {e}"))?;

    // Chromium's DevTools HTTP server often keeps HTTP/1.1 sockets open even
    // when `Connection: close` is sent. Read headers until `\r\n\r\n` and then
    // read exact `Content-Length` bytes so we return in < 1 ms without waiting
    // for a socket timeout.
    let mut raw = Vec::with_capacity(4096);
    let mut chunk = [0u8; 4096];
    let header_end = loop {
        let n = stream
            .read(&mut chunk)
            .map_err(|e| format!("cdp: read json/list headers: {e}"))?;
        if n == 0 {
            return Err("cdp: unexpected EOF reading json/list".into());
        }
        raw.extend_from_slice(&chunk[..n]);
        if let Some(pos) = raw.windows(4).position(|w| w == b"\r\n\r\n") {
            break pos + 4;
        }
        if raw.len() > 64 * 1024 {
            return Err("cdp: oversized json/list headers".into());
        }
    };
    let headers = String::from_utf8_lossy(&raw[..header_end]);
    let content_len = headers.lines().find_map(|line| {
        let (k, v) = line.split_once(':')?;
        k.trim()
            .eq_ignore_ascii_case("content-length")
            .then(|| v.trim().parse::<usize>().ok())
            .flatten()
    });
    if let Some(len) = content_len {
        if len > 4 * 1024 * 1024 {
            return Err("cdp: oversized json/list body".into());
        }
        let target_total = header_end + len;
        while raw.len() < target_total {
            let n = stream
                .read(&mut chunk)
                .map_err(|e| format!("cdp: read json/list body: {e}"))?;
            if n == 0 {
                break;
            }
            raw.extend_from_slice(&chunk[..n]);
        }
        let body = &raw[header_end..raw.len().min(target_total)];
        return serde_json::from_slice::<Vec<CdpTarget>>(body)
            .map_err(|e| format!("cdp: parse json/list: {e}"));
    }
    let _ = stream.read_to_end(&mut raw);
    serde_json::from_slice::<Vec<CdpTarget>>(&raw[header_end..])
        .map_err(|e| format!("cdp: parse json/list: {e}"))
}

fn top_window_title(target: TargetBinding) -> Option<String> {
    let windows = probe::windows();
    winlist::paint_order(&windows, target)
        .into_iter()
        .rev()
        .map(|(hwnd, _)| probe::title(hwnd))
        .find(|t| !t.trim().is_empty())
}

/// Discover a debug port strictly owned by the bound target process family.
fn discover_verified_port(target: TargetBinding, family_pids: &HashSet<u32>) -> Option<u16> {
    let mut candidate_ports: Vec<u16> = Vec::new();

    // 1) Controlled explicit mapping `STARDIVE_CDP_PORTS` (still TCP-verified below).
    if let Ok(spec) = std::env::var("STARDIVE_CDP_PORTS")
        && let Some(p) = cdp::parse_explicit_port_mapping(&spec, target.pid, target.start_time)
    {
        candidate_ports.push(p);
    }

    // 2) Read-only command-line `--remote-debugging-port` on bound PID or its
    //    verified same-image parent/family process.
    if let Some(cmd) = process_command_line(target.pid)
        && let Some(p) = cdp::parse_debug_port_from_cmdline(&cmd)
        && !candidate_ports.contains(&p)
    {
        candidate_ports.push(p);
    }
    for &pid in family_pids {
        if pid == target.pid {
            continue;
        }
        if let Some(cmd) = process_command_line(pid)
            && let Some(p) = cdp::parse_debug_port_from_cmdline(&cmd)
            && !candidate_ports.contains(&p)
        {
            candidate_ports.push(p);
        }
    }

    if candidate_ports.is_empty() {
        return None;
    }

    // 3) Hard security verification: the candidate port MUST be actively
    //    listening on 127.0.0.1 and owned by a live PID in this exact instance family.
    let listeners = loopback_tcp_listeners();
    for port in candidate_ports {
        if let Some(&owner_pid) = listeners.get(&port)
            && family_pids.contains(&owner_pid)
            && probe::start_time(target.pid) == Some(target.start_time)
            && probe::start_time(owner_pid).is_some()
        {
            return Some(port);
        }
    }
    None
}

/// Collect live PIDs belonging to the same browser/Electron instance tree as
/// `target_pid` (sharing the exact same executable image path), without ever
/// bleeding into a separate browser instance of the same executable.
fn collect_same_image_family(target_pid: u32, image_path: &str) -> HashSet<u32> {
    let mut family = HashSet::new();
    family.insert(target_pid);

    let mut parent_of: HashMap<u32, u32> = HashMap::new();
    let mut children_of: HashMap<u32, Vec<u32>> = HashMap::new();

    // SAFETY: ToolHelp snapshot is a read-only system process list.
    let Ok(snap) = (unsafe { CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0) }) else {
        return family;
    };
    let mut entry = PROCESSENTRY32W {
        dwSize: size_of::<PROCESSENTRY32W>() as u32,
        ..Default::default()
    };
    // SAFETY: valid PROCESSENTRY32W buffer and snapshot handle.
    if unsafe { Process32FirstW(snap, &mut entry) }.is_ok() {
        loop {
            parent_of.insert(entry.th32ProcessID, entry.th32ParentProcessID);
            children_of
                .entry(entry.th32ParentProcessID)
                .or_default()
                .push(entry.th32ProcessID);
            if unsafe { Process32NextW(snap, &mut entry) }.is_err() {
                break;
            }
        }
    }
    // SAFETY: close snapshot handle once.
    unsafe {
        let _ = CloseHandle(snap);
    }

    let same_image = |pid: u32| -> bool {
        probe::image_path(pid).is_some_and(|p| p.eq_ignore_ascii_case(image_path))
    };

    // Walk up to the root process of THIS instance (same executable image).
    let mut root = target_pid;
    let mut seen_up = HashSet::new();
    seen_up.insert(root);
    while let Some(&parent) = parent_of.get(&root) {
        if parent == 0 || !seen_up.insert(parent) || !same_image(parent) {
            break;
        }
        root = parent;
    }

    // BFS downwards from `root` strictly within the same executable image.
    let mut stack = vec![root];
    while let Some(pid) = stack.pop() {
        if (family.insert(pid) || pid == root)
            && let Some(kids) = children_of.get(&pid)
        {
            for &k in kids {
                if !family.contains(&k) && same_image(k) {
                    stack.push(k);
                }
            }
        }
    }
    family.insert(root);
    family
}

/// Read-only query of a process's command line via `NtQueryInformationProcess`.
fn process_command_line(pid: u32) -> Option<String> {
    if pid == 0 {
        return None;
    }
    // SAFETY: limited read-only query handle, closed unconditionally below.
    let handle = unsafe { OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_SYNCHRONIZE, false, pid) }.ok()?;
    struct CloseGuard(HANDLE);
    impl Drop for CloseGuard {
        fn drop(&mut self) {
            unsafe {
                let _ = CloseHandle(self.0);
            }
        }
    }
    let _guard = CloseGuard(handle);

    let mut size: u32 = 4096;
    for _ in 0..3 {
        let mut buf = vec![0u8; size as usize];
        let mut needed: u32 = 0;
        // SAFETY: `buf` is caller-owned writable memory of `size` bytes.
        let status = unsafe {
            NtQueryInformationProcess(
                handle,
                PROCESS_COMMAND_LINE_INFORMATION,
                buf.as_mut_ptr() as *mut c_void,
                size,
                &mut needed,
            )
        };
        if status >= 0 {
            if (buf.len()) < size_of::<UnicodeString>() {
                return None;
            }
            // SAFETY: NtQueryInformationProcess populated a UNICODE_STRING header
            // at the start of `buf`, whose Buffer points inside `buf`.
            let us = unsafe { &*(buf.as_ptr() as *const UnicodeString) };
            if us.buffer.is_null() || us.length == 0 {
                return None;
            }
            let units = (us.length as usize) / 2;
            let base = buf.as_ptr() as usize;
            let end = base + buf.len();
            let ptr = us.buffer as usize;
            if ptr < base || ptr + units * 2 > end {
                return None;
            }
            // SAFETY: bounds verified strictly within `buf`.
            let slice = unsafe { std::slice::from_raw_parts(us.buffer, units) };
            return Some(String::from_utf16_lossy(slice));
        }
        if matches!(
            status,
            STATUS_BUFFER_TOO_SMALL | STATUS_BUFFER_OVERFLOW | STATUS_INFO_LENGTH_MISMATCH
        ) && needed > size
            && needed <= 1024 * 1024
        {
            size = needed + 64;
            continue;
        }
        return None;
    }
    None
}

/// Map `port -> owning_pid` for all active IPv4 `127.0.0.1` TCP listeners.
fn loopback_tcp_listeners() -> HashMap<u16, u32> {
    let mut out = HashMap::new();
    let mut size: u32 = 0;
    // SAFETY: first call with null buffer queries required table byte size.
    let _ = unsafe {
        GetExtendedTcpTable(
            None,
            &mut size,
            false,
            AF_INET.0 as u32,
            TCP_TABLE_OWNER_PID_LISTENER,
            0,
        )
    };
    if size == 0 || size > 16 * 1024 * 1024 {
        return out;
    }
    let mut buf = vec![0u8; size as usize];
    // SAFETY: caller-owned buffer of `size` bytes.
    let err = unsafe {
        GetExtendedTcpTable(
            Some(buf.as_mut_ptr() as *mut c_void),
            &mut size,
            false,
            AF_INET.0 as u32,
            TCP_TABLE_OWNER_PID_LISTENER,
            0,
        )
    };
    if err != 0 || buf.len() < size_of::<MIB_TCPTABLE_OWNER_PID>() {
        return out;
    }
    // SAFETY: MIB_TCPTABLE_OWNER_PID header followed by `dwNumEntries` rows.
    let table = unsafe { &*(buf.as_ptr() as *const MIB_TCPTABLE_OWNER_PID) };
    let count = table.dwNumEntries as usize;
    let rows_offset = std::mem::offset_of!(MIB_TCPTABLE_OWNER_PID, table);
    let max_rows = (buf.len().saturating_sub(rows_offset)) / size_of::<MIB_TCPROW_OWNER_PID>();
    let n = count.min(max_rows);
    let rows_ptr = unsafe { buf.as_ptr().add(rows_offset) as *const MIB_TCPROW_OWNER_PID };
    // SAFETY: `n` is clamped strictly to buffer capacity.
    let rows = unsafe { std::slice::from_raw_parts(rows_ptr, n) };
    let loopback_addr = u32::from_ne_bytes([127, 0, 0, 1]);
    for row in rows {
        if row.dwLocalAddr == loopback_addr {
            let port = u16::from_be((row.dwLocalPort & 0xFFFF) as u16);
            if port > 0 {
                out.insert(port, row.dwOwningPid);
            }
        }
    }
    out
}
