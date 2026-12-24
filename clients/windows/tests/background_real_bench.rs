#![cfg(windows)]

//! Identical 4-case real-app benchmark suite for Windows `Mode::Background`.
//!
//! Run with:
//!   cargo test --manifest-path clients/Cargo.toml --locked -p freefall-windows \
//!     --test background_real_bench -- --ignored --nocapture
//!
//! Designed to execute the exact same real applications and operation sequences
//! across Stage 1 (Win32/UIA + background modifier chords) and Stage 2 (+ CDP
//! sub-channel) so pass rates, per-op latencies, foreground preservation, and
//! physical pointer immobility are directly comparable.

use std::collections::HashMap;
use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use freefall_client_core::backend::{Accessibility, Input};
use freefall_client_core::lines::Button;
use freefall_client_core::plan::PlannedEvent;
use freefall_client_core::privacy::TargetBinding;
use freefall_client_core::protocol::Mode;
use freefall_windows::win::ax::WinAx;
use freefall_windows::win::input::WinInput;
use freefall_windows::win::probe;
use windows::Win32::Foundation::{HWND, LPARAM, POINT, RECT, WPARAM};
use windows::Win32::UI::WindowsAndMessaging::{
    EnumChildWindows, GetForegroundWindow, GetPhysicalCursorPos, GetWindowRect, MoveWindow, SMTO_ABORTIFHUNG,
    SMTO_NORMAL, SendMessageTimeoutW, SetForegroundWindow,
};
use windows::core::BOOL;

const WM_GETTEXT: u32 = 0x000D;
const WM_GETTEXTLENGTH: u32 = 0x000E;
const EM_GETSEL: u32 = 0x00B0;

struct ChildGuard {
    children: Vec<Child>,
    temp_dirs: Vec<PathBuf>,
}

impl ChildGuard {
    fn new() -> Self {
        Self {
            children: Vec::new(),
            temp_dirs: Vec::new(),
        }
    }
    fn track_child(&mut self, child: Child) {
        self.children.push(child);
    }
    fn track_dir(&mut self, dir: PathBuf) {
        self.temp_dirs.push(dir);
    }
}

impl Drop for ChildGuard {
    fn drop(&mut self) {
        for c in self.children.iter_mut().rev() {
            let pid = c.id();
            let _ = c.kill();
            let _ = c.wait();
            // Ensure browser/Electron helper tree exits cleanly too.
            let _ = Command::new("taskkill")
                .args(["/PID", &pid.to_string(), "/T", "/F"])
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .status();
        }
        thread::sleep(Duration::from_millis(200));
        for d in &self.temp_dirs {
            let _ = std::fs::remove_dir_all(d);
        }
    }
}

fn free_port() -> u16 {
    let l = TcpListener::bind("127.0.0.1:0").expect("bind ephemeral port");
    l.local_addr().unwrap().port()
}

fn cursor_pos() -> (i32, i32) {
    let mut pt = POINT::default();
    unsafe { GetPhysicalCursorPos(&mut pt) }.expect("GetPhysicalCursorPos");
    (pt.x, pt.y)
}

fn fg_hwnd() -> isize {
    unsafe { GetForegroundWindow() }.0 as isize
}

fn wait_for_window(pid: u32, timeout: Duration) -> Option<(isize, TargetBinding)> {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if let Some(st) = probe::start_time(pid) {
            let binding = TargetBinding { pid, start_time: st };
            for (h, info) in probe::windows() {
                if info.owner == binding && info.on_screen {
                    return Some((h, binding));
                }
            }
        }
        thread::sleep(Duration::from_millis(80));
    }
    None
}

fn wait_for_window_by_exe_after(exe_stem: &str, existing_pids: &[u32], timeout: Duration) -> Option<(isize, TargetBinding)> {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        for (h, info) in probe::windows() {
            if !info.on_screen || existing_pids.contains(&info.owner.pid) {
                continue;
            }
            if probe::image_path(info.owner.pid)
                .is_some_and(|p| freefall_windows::winlist::exe_matches(&p, exe_stem))
            {
                return Some((h, info.owner));
            }
        }
        thread::sleep(Duration::from_millis(80));
    }
    None
}

fn existing_pids_for(exe_stem: &str) -> Vec<u32> {
    probe::windows()
        .into_iter()
        .filter(|(_, info)| {
            probe::image_path(info.owner.pid)
                .is_some_and(|p| freefall_windows::winlist::exe_matches(&p, exe_stem))
        })
        .map(|(_, info)| info.owner.pid)
        .collect()
}

fn window_rect(hwnd: isize) -> RECT {
    let mut r = RECT::default();
    unsafe { GetWindowRect(probe::hwnd(hwnd), &mut r) }.expect("GetWindowRect");
    r
}

fn move_window(hwnd: isize, x: i32, y: i32, w: i32, h: i32) {
    unsafe {
        let _ = MoveWindow(probe::hwnd(hwnd), x, y, w, h, true);
    }
}

fn find_child_class(parent: isize, target_class: &str) -> Option<HWND> {
    unsafe extern "system" fn cb(h: HWND, lparam: LPARAM) -> BOOL {
        let vec = unsafe { &mut *(lparam.0 as *mut Vec<HWND>) };
        vec.push(h);
        BOOL(1)
    }
    let mut children = Vec::new();
    unsafe {
        let _ = EnumChildWindows(
            Some(probe::hwnd(parent)),
            Some(cb),
            LPARAM(&mut children as *mut Vec<HWND> as isize),
        );
    }
    children
        .into_iter()
        .find(|&c| probe::class_name(c).eq_ignore_ascii_case(target_class))
}

fn read_edit_text(edit: HWND) -> String {
    let mut len = 0usize;
    unsafe {
        let _ = SendMessageTimeoutW(
            edit,
            WM_GETTEXTLENGTH,
            WPARAM(0),
            LPARAM(0),
            SMTO_ABORTIFHUNG | SMTO_NORMAL,
            500,
            Some(&mut len),
        );
    }
    let mut buf = vec![0u16; len + 2];
    let mut copied = 0usize;
    unsafe {
        let _ = SendMessageTimeoutW(
            edit,
            WM_GETTEXT,
            WPARAM(buf.len()),
            LPARAM(buf.as_mut_ptr() as isize),
            SMTO_ABORTIFHUNG | SMTO_NORMAL,
            500,
            Some(&mut copied),
        );
    }
    String::from_utf16_lossy(&buf[..copied.min(buf.len())])
}

fn read_edit_sel(edit: HWND) -> (u32, u32) {
    let mut start = 0u32;
    let mut end = 0u32;
    let mut res = 0usize;
    unsafe {
        let _ = SendMessageTimeoutW(
            edit,
            EM_GETSEL,
            WPARAM(&mut start as *mut u32 as usize),
            LPARAM(&mut end as *mut u32 as isize),
            SMTO_ABORTIFHUNG | SMTO_NORMAL,
            500,
            Some(&mut res),
        );
    }
    (start, end)
}

fn read_clipboard() -> String {
    let out = Command::new("powershell")
        .args(["-NoProfile", "-Command", "Get-Clipboard -Raw"])
        .output()
        .expect("powershell Get-Clipboard");
    String::from_utf8_lossy(&out.stdout).trim_end_matches(['\r', '\n']).to_string()
}

fn clear_clipboard() {
    let _ = Command::new("powershell")
        .args(["-NoProfile", "-Command", "Set-Clipboard -Value '__BENCH_RESET__'"])
        .status();
}

fn press_keys(keys: &[&str]) -> Vec<PlannedEvent> {
    keys.iter()
        .map(|k| PlannedEvent::KeyDown { key: (*k).into() })
        .chain(keys.iter().rev().map(|k| PlannedEvent::KeyUp { key: (*k).into() }))
        .collect()
}

fn click_at(x: f64, y: f64) -> Vec<PlannedEvent> {
    vec![
        PlannedEvent::MouseMove { x, y },
        PlannedEvent::MouseDown { button: Button::Left },
        PlannedEvent::MouseUp { button: Button::Left },
    ]
}

fn dblclick_at(x: f64, y: f64) -> Vec<PlannedEvent> {
    vec![
        PlannedEvent::MouseMove { x, y },
        PlannedEvent::MouseDown { button: Button::Left },
        PlannedEvent::MouseUp { button: Button::Left },
        PlannedEvent::MouseDown { button: Button::Left },
        PlannedEvent::MouseUp { button: Button::Left },
    ]
}

fn spawn_foreground_anchor(guard: &mut ChildGuard) -> (isize, u32) {
    let child = Command::new(r"C:\Windows\system32\notepad.exe")
        .spawn()
        .expect("spawn anchor notepad");
    let pid = child.id();
    guard.track_child(child);
    let (hwnd, _) = wait_for_window(pid, Duration::from_secs(8)).expect("anchor window");
    move_window(hwnd, 20, 80, 320, 260);
    unsafe {
        let _ = SetForegroundWindow(probe::hwnd(hwnd));
    }
    thread::sleep(Duration::from_millis(200));
    (hwnd, pid)
}

fn ensure_background(guard: &mut ChildGuard, anchor_hwnd: &mut isize, target_pid: u32, force_anchor: bool) {
    if fg_hwnd() != *anchor_hwnd {
        unsafe {
            let _ = SetForegroundWindow(probe::hwnd(*anchor_hwnd));
        }
        thread::sleep(Duration::from_millis(120));
    }
    if probe::pid_of(probe::hwnd(fg_hwnd())) == target_pid || (force_anchor && fg_hwnd() != *anchor_hwnd) {
        let (fresh_hwnd, _) = spawn_foreground_anchor(guard);
        *anchor_hwnd = fresh_hwnd;
    }
    let fg_pid = probe::pid_of(probe::hwnd(fg_hwnd()));
    assert_ne!(
        fg_pid, target_pid,
        "target pid {target_pid} must be in background (fg_pid={fg_pid})"
    );
}

#[derive(Debug, Default, Clone)]
struct PageState {
    seq: u64,
    btn_clicks: i64,
    dbl_clicks: i64,
    input_val: String,
    pwd_val: String,
    sel_start: i64,
    sel_end: i64,
    scroll_top: f64,
    chords: Vec<String>,
    // Physical screen coordinates reported by the page itself!
    btn_px: (f64, f64),
    search_px: (f64, f64),
    dbl_px: (f64, f64),
    scroll_px: (f64, f64),
    pwd_px: (f64, f64),
    dpr: f64,
    ready: bool,
}

fn parse_kv(body: &str) -> HashMap<String, String> {
    let mut map = HashMap::new();
    for line in body.lines() {
        if let Some((k, v)) = line.split_once('=') {
            map.insert(k.trim().to_string(), v.trim().to_string());
        }
    }
    map
}

fn parse_pair(s: Option<&String>) -> (f64, f64) {
    s.and_then(|v| v.split_once(','))
        .and_then(|(a, b)| Some((a.parse().ok()?, b.parse().ok()?)))
        .unwrap_or((0.0, 0.0))
}

fn start_probe_server() -> (u16, Arc<Mutex<HashMap<String, PageState>>>) {
    let listener = TcpListener::bind("127.0.0.1:0").expect("bind probe http");
    let port = listener.local_addr().unwrap().port();
    let states: Arc<Mutex<HashMap<String, PageState>>> = Arc::new(Mutex::new(HashMap::new()));
    let states_bg = Arc::clone(&states);

    thread::spawn(move || {
        for stream in listener.incoming().flatten() {
            let states = Arc::clone(&states_bg);
            thread::spawn(move || handle_http(stream, &states));
        }
    });
    (port, states)
}

fn handle_http(mut stream: TcpStream, states: &Arc<Mutex<HashMap<String, PageState>>>) {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
    let mut buf = [0u8; 16384];
    let Ok(n) = stream.read(&mut buf) else { return };
    if n == 0 {
        return;
    }
    let req = String::from_utf8_lossy(&buf[..n]);
    let first_line = req.lines().next().unwrap_or("");
    let mut parts = first_line.split_whitespace();
    let method = parts.next().unwrap_or("");
    let path = parts.next().unwrap_or("/");

    if method == "POST" && path.starts_with("/state/") {
        let tab = path.trim_start_matches("/state/").to_string();
        let body = req.split_once("\r\n\r\n").map(|(_, b)| b).unwrap_or("");
        let kv = parse_kv(body);
        let mut guard = states.lock().unwrap();
        let st = guard.entry(tab).or_default();
        let seq = kv.get("seq").and_then(|v| v.parse::<u64>().ok()).unwrap_or(0);
        if seq > 0 && seq <= st.seq {
            let _ = stream.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok");
            return;
        }
        st.seq = seq;
        st.btn_clicks = kv.get("btn_clicks").and_then(|v| v.parse().ok()).unwrap_or(st.btn_clicks);
        st.dbl_clicks = kv.get("dbl_clicks").and_then(|v| v.parse().ok()).unwrap_or(st.dbl_clicks);
        if let Some(v) = kv.get("input_val") {
            st.input_val = v.clone();
        }
        if let Some(v) = kv.get("pwd_val") {
            st.pwd_val = v.clone();
        }
        st.sel_start = kv.get("sel_start").and_then(|v| v.parse().ok()).unwrap_or(st.sel_start);
        st.sel_end = kv.get("sel_end").and_then(|v| v.parse().ok()).unwrap_or(st.sel_end);
        st.scroll_top = kv.get("scroll_top").and_then(|v| v.parse().ok()).unwrap_or(st.scroll_top);
        if let Some(c) = kv.get("chords") {
            st.chords = if c.is_empty() {
                Vec::new()
            } else {
                c.split(',').map(|s| s.to_string()).collect()
            };
        }
        let p = parse_pair(kv.get("btn_px"));
        if p.0 > 0.0 {
            st.btn_px = p;
        }
        let p = parse_pair(kv.get("search_px"));
        if p.0 > 0.0 {
            st.search_px = p;
        }
        let p = parse_pair(kv.get("dbl_px"));
        if p.0 > 0.0 {
            st.dbl_px = p;
        }
        let p = parse_pair(kv.get("scroll_px"));
        if p.0 > 0.0 {
            st.scroll_px = p;
        }
        let p = parse_pair(kv.get("pwd_px"));
        if p.0 > 0.0 {
            st.pwd_px = p;
        }
        if let Some(d) = kv.get("dpr").and_then(|v| v.parse::<f64>().ok()) {
            st.dpr = d;
        }
        st.ready = true;
        let _ = stream.write_all(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok");
        return;
    }

    let tab = path.trim_start_matches('/');
    let tab = if tab.is_empty() { "main" } else { tab };
    let html = format!(
        r#"<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>StarDive Bench - {tab}</title>
<style>
  body {{ font-family: sans-serif; margin: 16px; }}
  #btn, #dbl {{ padding: 10px 20px; font-size: 16px; margin-right: 10px; }}
  #search, #pwd {{ display: block; width: 320px; height: 32px; font-size: 16px; margin: 12px 0; }}
  #scrollbox {{ width: 360px; height: 140px; overflow-y: scroll; border: 1px solid #888; padding: 8px; }}
</style>
</head>
<body>
  <h3>StarDive Background Bench ({tab})</h3>
  <div>
    <button id="btn">提交按钮</button>
    <button id="dbl">双击区域</button>
  </div>
  <input id="search" type="text" placeholder="搜索或输入中文" />
  <input id="pwd" type="password" placeholder="密码框安全红线" />
  <div id="scrollbox"></div>
<script>
  const tab = "{tab}";
  const sb = document.getElementById('scrollbox');
  for (let i = 1; i <= 50; i++) {{
    const p = document.createElement('div');
    p.textContent = '滚动测试行 #' + i;
    p.style.height = '24px';
    sb.appendChild(p);
  }}
  let btnClicks = 0, dblClicks = 0, seq = 0;
  const chords = [];
  const search = document.getElementById('search');
  const pwd = document.getElementById('pwd');

  function physCenter(el) {{
    const r = el.getBoundingClientRect();
    const dpr = window.devicePixelRatio || 1;
    // Account for window chrome height above viewport.
    const chromeY = (window.outerHeight - window.innerHeight);
    const chromeX = Math.max(0, Math.round((window.outerWidth - window.innerWidth) / 2));
    const sx = (window.screenX + chromeX + r.left + r.width / 2) * dpr;
    const sy = (window.screenY + chromeY + r.top + r.height / 2) * dpr;
    return sx.toFixed(1) + ',' + sy.toFixed(1);
  }}

  function report() {{
    seq++;
    const body = [
      'seq=' + seq,
      'btn_clicks=' + btnClicks,
      'dbl_clicks=' + dblClicks,
      'input_val=' + search.value,
      'pwd_val=' + pwd.value,
      'sel_start=' + (search.selectionStart || 0),
      'sel_end=' + (search.selectionEnd || 0),
      'scroll_top=' + sb.scrollTop,
      'chords=' + chords.join(','),
      'btn_px=' + physCenter(document.getElementById('btn')),
      'search_px=' + physCenter(search),
      'dbl_px=' + physCenter(document.getElementById('dbl')),
      'scroll_px=' + physCenter(sb),
      'pwd_px=' + physCenter(pwd),
      'dpr=' + (window.devicePixelRatio || 1),
    ].join('\n');
    fetch('/state/' + tab, {{ method: 'POST', body }}).catch(() => {{}});
  }}

  document.getElementById('btn').addEventListener('click', () => {{ btnClicks++; report(); }});
  document.getElementById('dbl').addEventListener('dblclick', () => {{ dblClicks++; report(); }});
  search.addEventListener('input', report);
  search.addEventListener('select', report);
  pwd.addEventListener('input', report);
  sb.addEventListener('scroll', report);
  document.addEventListener('keydown', (e) => {{
    const k = (e.key || '').toLowerCase();
    if (e.ctrlKey && k === 'k') {{ e.preventDefault(); chords.push('ctrl+k'); report(); }}
    if (e.ctrlKey && k === 's') {{ e.preventDefault(); chords.push('ctrl+s'); report(); }}
    if (e.ctrlKey && k === 'a') {{ chords.push('ctrl+a'); setTimeout(report, 30); }}
    if (e.shiftKey && k === 'tab') {{ e.preventDefault(); chords.push('shift+tab'); report(); }}
  }});
  window.addEventListener('load', () => {{ report(); setInterval(report, 200); }});
  window.addEventListener('resize', report);
</script>
</body>
</html>"#
    );
    let resp = format!(
        "HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
        html.len(),
        html
    );
    let _ = stream.write_all(resp.as_bytes());
}

fn wait_page_ready(states: &Arc<Mutex<HashMap<String, PageState>>>, tab: &str, timeout: Duration) -> Option<PageState> {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if let Some(st) = states.lock().unwrap().get(tab)
            && st.ready
            && st.btn_px.0 > 0.0
        {
            return Some(st.clone());
        }
        thread::sleep(Duration::from_millis(80));
    }
    None
}

fn page_state(states: &Arc<Mutex<HashMap<String, PageState>>>, tab: &str) -> PageState {
    states.lock().unwrap().get(tab).cloned().unwrap_or_default()
}

struct OpLog {
    case: &'static str,
    op: &'static str,
    via: String,
    ms: u128,
    verified: bool,
    detail: String,
    fg_ok: bool,
    cursor_ok: bool,
}

fn run_bg_op(
    input: &mut WinInput,
    binding: TargetBinding,
    events: &[PlannedEvent],
    settle_ms: u64,
) -> (Result<&'static str, String>, u128, bool, bool) {
    let fg_before = fg_hwnd();
    let cur_before = cursor_pos();
    let started_in_bg = probe::pid_of(probe::hwnd(fg_before)) != binding.pid;
    let t0 = Instant::now();
    let res = input.post(events, Mode::Background, Some(binding));
    let ms = t0.elapsed().as_millis();
    let fg_immediate = fg_hwnd() == fg_before;
    let cur_immediate = cursor_pos() == cur_before;
    if settle_ms > 0 {
        thread::sleep(Duration::from_millis(settle_ms));
    }
    let fg_ok = started_in_bg && fg_immediate && fg_hwnd() == fg_before;
    let cursor_ok = cur_immediate && cursor_pos() == cur_before;
    (res, ms, fg_ok, cursor_ok)
}

#[test]
#[ignore = "live real-app benchmark for Stage 1 vs Stage 2 comparison"]
fn real_app_background_benchmark_suite() {
    let _com = freefall_windows::win::init().expect("COM + DPI init");
    let mut guard = ChildGuard::new();
    let mut input = WinInput::default();
    let mut logs: Vec<OpLog> = Vec::new();

    let (http_port, states) = start_probe_server();
    let tmp_root = PathBuf::from(r"I:\StarDive\tmp\task-win-bg-chord-cdp");
    let _ = std::fs::create_dir_all(&tmp_root);

    // Spawn foreground anchor first so Feishu & subsequent targets stay strictly in background.
    let (mut anchor_hwnd, _) = spawn_foreground_anchor(&mut guard);

    // =========================================================================
    // CASE 0: Real Running Feishu (Feishu.exe, Electron WITHOUT debug port)
    // Strictly non-destructive: Quick Search (Ctrl+K) -> type -> Ctrl+A ->
    // Backspace -> Escape (never sends any message, never restarts Feishu).
    // =========================================================================
    println!("\n=== CASE 0: Real Running Feishu (Background, Non-Destructive) ===");
    let feishu_binding_opt = freefall_windows::win::prepare_target("Feishu", None, true).ok();
    let feishu_target = feishu_binding_opt.and_then(|binding| {
        probe::windows()
            .into_iter()
            .find(|(_, info)| info.on_screen && info.owner == binding)
    });
    if let Some((fs_hwnd, fs_info)) = feishu_target {
        let fs_binding = fs_info.owner;
        ensure_background(&mut guard, &mut anchor_hwnd, fs_binding.pid, false);

        let mut ax = WinAx::new(true).ok();
        let region = fs_info.rect;
        let frame = [
            (region[2].max(1.0) as u32).min(1280),
            (region[3].max(1.0) as u32).min(1280),
        ];
        let count_tree_matches = |ax: &mut Option<WinAx>, needle: &str| -> (usize, bool) {
            let Some(ax) = ax.as_mut() else {
                return (0, false);
            };
            let Ok(nodes) = ax.tree(fs_binding, region, frame) else {
                return (0, false);
            };
            let table = freefall_client_core::privacy::element_table(&nodes, fs_binding, frame).0;
            let hit = table.iter().any(|e| {
                e.value.as_deref().is_some_and(|v| v.contains(needle))
                    || e.title.as_deref().is_some_and(|t| t.contains(needle))
            });
            (table.len(), hit)
        };

        let (uia_before, _) = count_tree_matches(&mut ax, "StarDive后台测试");
        let fs_rect = window_rect(fs_hwnd);
        let (r1, m1, f1, c1) = run_bg_op(&mut input, fs_binding, &press_keys(&["ctrl", "k"]), 180);
        let (r2, m2, f2, c2) = run_bg_op(
            &mut input,
            fs_binding,
            &[PlannedEvent::Unicode {
                text: "StarDive后台测试".into(),
            }],
            180,
        );
        let (uia_after_type, text_seen) = count_tree_matches(&mut ax, "StarDive后台测试");
        let (r3, m3, f3, c3) = run_bg_op(&mut input, fs_binding, &press_keys(&["ctrl", "a"]), 80);
        let (r4, m4, f4, c4) = run_bg_op(&mut input, fs_binding, &press_keys(&["backspace"]), 80);
        let (r5, m5, f5, c5) = run_bg_op(&mut input, fs_binding, &press_keys(&["escape"]), 120);
        let still_same_process = probe::start_time(fs_binding.pid) == Some(fs_binding.start_time);

        logs.push(OpLog {
            case: "Case0-Feishu(NoDebugPort)",
            op: "ctrl+k+type+ctrl+a+esc",
            via: format!("{r1:?}/{r2:?}/{r3:?}"),
            ms: m1 + m2 + m3 + m4 + m5,
            verified: r1.is_ok()
                && r2.is_ok()
                && r3.is_ok()
                && r4.is_ok()
                && r5.is_ok()
                && still_same_process
                && text_seen,
            detail: format!(
                "pid={} same_proc={} uia={}->{} text_in_uia={} rect={}x{}",
                fs_binding.pid,
                still_same_process,
                uia_before,
                uia_after_type,
                text_seen,
                fs_rect.right - fs_rect.left,
                fs_rect.bottom - fs_rect.top
            ),
            fg_ok: f1 && f2 && f3 && f4 && f5,
            cursor_ok: c1 && c2 && c3 && c4 && c5,
        });
    } else {
        logs.push(OpLog {
            case: "Case0-Feishu(NoDebugPort)",
            op: "ctrl+k+type+ctrl+a+esc",
            via: "skipped".into(),
            ms: 0,
            verified: false,
            detail: "Feishu not on_screen (minimized/hidden)".into(),
            fg_ok: true,
            cursor_ok: true,
        });
    }

    // =========================================================================
    // CASE 1: Real Win32 Notepad (C:\Windows\system32\notepad.exe)
    // =========================================================================
    println!("\n=== CASE 1: Win32 Notepad (Background) ===");
    clear_clipboard();
    let np_child = Command::new(r"C:\Windows\system32\notepad.exe")
        .spawn()
        .expect("spawn target notepad");
    let np_pid = np_child.id();
    guard.track_child(np_child);
    let (np_hwnd, np_binding) = wait_for_window(np_pid, Duration::from_secs(8)).expect("notepad window");
    move_window(np_hwnd, 420, 80, 620, 420);
    let edit_hwnd = find_child_class(np_hwnd, "Edit").expect("notepad Edit child");

    // Put Notepad strictly in background behind our anchor window!
    ensure_background(&mut guard, &mut anchor_hwnd, np_pid, false);

    let np_rect = window_rect(np_hwnd);
    let np_cx = ((np_rect.left + np_rect.right) / 2) as f64;
    let np_cy = ((np_rect.top + np_rect.bottom) / 2) as f64;

    // 1a. Click inside Notepad + Type Chinese/ASCII text
    let sample = "StarDive后台2048";
    let (res, ms1, fg1, cur1) = run_bg_op(&mut input, np_binding, &click_at(np_cx, np_cy), 30);
    let (res2, ms2, fg2, cur2) = run_bg_op(
        &mut input,
        np_binding,
        &[PlannedEvent::Unicode { text: sample.into() }],
        80,
    );
    let txt = read_edit_text(edit_hwnd);
    logs.push(OpLog {
        case: "Case1-Notepad",
        op: "click+type_unicode",
        via: format!("{:?}/{:?}", res, res2),
        ms: ms1 + ms2,
        verified: txt == sample,
        detail: format!("edit={txt:?}"),
        fg_ok: fg1 && fg2,
        cursor_ok: cur1 && cur2,
    });

    // 1b. Background Ctrl+A
    let (res, ms, fg_ok, cursor_ok) = run_bg_op(&mut input, np_binding, &press_keys(&["ctrl", "a"]), 60);
    let sel = read_edit_sel(edit_hwnd);
    logs.push(OpLog {
        case: "Case1-Notepad",
        op: "ctrl+a",
        via: format!("{res:?}"),
        ms,
        verified: res.is_ok() && sel == (0, sample.encode_utf16().count() as u32),
        detail: format!("sel={sel:?}"),
        fg_ok,
        cursor_ok,
    });

    // 1c. Background Ctrl+C -> verify clipboard
    let (res, ms, fg_ok, cursor_ok) = run_bg_op(&mut input, np_binding, &press_keys(&["ctrl", "c"]), 80);
    let clip = read_clipboard();
    logs.push(OpLog {
        case: "Case1-Notepad",
        op: "ctrl+c",
        via: format!("{res:?}"),
        ms,
        verified: res.is_ok() && clip == sample,
        detail: format!("clipboard={clip:?}"),
        fg_ok,
        cursor_ok,
    });

    // 1d. Background Ctrl+A + Backspace -> clears text
    let (r1, m1, f1, c1) = run_bg_op(&mut input, np_binding, &press_keys(&["ctrl", "a"]), 30);
    let (r2, m2, f2, c2) = run_bg_op(&mut input, np_binding, &press_keys(&["backspace"]), 80);
    let after_del = read_edit_text(edit_hwnd);
    logs.push(OpLog {
        case: "Case1-Notepad",
        op: "ctrl+a+backspace",
        via: format!("{r1:?}/{r2:?}"),
        ms: m1 + m2,
        verified: r1.is_ok() && r2.is_ok() && after_del.is_empty(),
        detail: format!("edit={after_del:?}"),
        fg_ok: f1 && f2,
        cursor_ok: c1 && c2,
    });

    // 1e. Background Ctrl+Z -> undo restores text
    let (res, ms, fg_ok, cursor_ok) = run_bg_op(&mut input, np_binding, &press_keys(&["ctrl", "z"]), 80);
    let after_undo = read_edit_text(edit_hwnd);
    logs.push(OpLog {
        case: "Case1-Notepad",
        op: "ctrl+z",
        via: format!("{res:?}"),
        ms,
        verified: res.is_ok() && after_undo == sample,
        detail: format!("edit={after_undo:?}"),
        fg_ok,
        cursor_ok,
    });

    // =========================================================================
    // CASE 2: Real Chrome (--app + --remote-debugging-port) in Background
    // =========================================================================
    println!("\n=== CASE 2: Real Chrome App (with --remote-debugging-port, Background) ===");
    let chrome_exe = r"C:\Program Files\Google\Chrome\Application\chrome.exe";
    if Path::new(chrome_exe).exists() {
        let cdp_port = free_port();
        let prof = tmp_root.join(format!("bench-chrome-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&prof);
        guard.track_dir(prof.clone());
        let before_pids = existing_pids_for("chrome");
        let child = Command::new(chrome_exe)
            .args([
                &format!("--user-data-dir={}", prof.display()),
                &format!("--remote-debugging-port={cdp_port}"),
                &format!("--app=http://127.0.0.1:{http_port}/chrome1"),
                "--window-position=420,80",
                "--window-size=800,620",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
            ])
            .spawn()
            .expect("spawn chrome");
        guard.track_child(child);

        let (ch_hwnd, ch_binding) =
            wait_for_window_by_exe_after("chrome", &before_pids, Duration::from_secs(12))
                .expect("chrome window");
        move_window(ch_hwnd, 420, 80, 800, 620);
        let _ = wait_page_ready(&states, "chrome1", Duration::from_secs(10)).expect("chrome1 page ready");
        thread::sleep(Duration::from_millis(500));
        let init_st = page_state(&states, "chrome1");
        ensure_background(&mut guard, &mut anchor_hwnd, ch_binding.pid, false);

        // 2a. Background click #btn
        let (res, ms, fg_ok, cursor_ok) = run_bg_op(
            &mut input,
            ch_binding,
            &click_at(init_st.btn_px.0, init_st.btn_px.1),
            240,
        );
        let st = page_state(&states, "chrome1");
        logs.push(OpLog {
            case: "Case2-Chrome",
            op: "click_btn",
            via: format!("{res:?}"),
            ms,
            verified: res.is_ok() && st.btn_clicks >= 1,
            detail: format!("btn_clicks={} dpr={:.2}", st.btn_clicks, st.dpr),
            fg_ok,
            cursor_ok,
        });

        // 2b. Background click #search + type Chinese Unicode
        ensure_background(&mut guard, &mut anchor_hwnd, ch_binding.pid, false);
        let zh = "飞书审批单2048";
        let (r1, m1, f1, c1) = run_bg_op(
            &mut input,
            ch_binding,
            &click_at(init_st.search_px.0, init_st.search_px.1),
            80,
        );
        let (r2, m2, f2, c2) = run_bg_op(
            &mut input,
            ch_binding,
            &[PlannedEvent::Unicode { text: zh.into() }],
            260,
        );
        let st = page_state(&states, "chrome1");
        logs.push(OpLog {
            case: "Case2-Chrome",
            op: "click+type_zh",
            via: format!("{r1:?}/{r2:?}"),
            ms: m1 + m2,
            verified: r1.is_ok() && r2.is_ok() && st.input_val == zh,
            detail: format!("input_val={:?}", st.input_val),
            fg_ok: f1 && f2,
            cursor_ok: c1 && c2,
        });

        // 2c. Background ctrl+a
        ensure_background(&mut guard, &mut anchor_hwnd, ch_binding.pid, false);
        let (res, ms, fg_ok, cursor_ok) = run_bg_op(&mut input, ch_binding, &press_keys(&["ctrl", "a"]), 240);
        let st = page_state(&states, "chrome1");
        logs.push(OpLog {
            case: "Case2-Chrome",
            op: "ctrl+a",
            via: format!("{res:?}"),
            ms,
            verified: res.is_ok()
                && (st.chords.iter().any(|c| c == "ctrl+a") || (st.sel_start == 0 && st.sel_end == zh.chars().count() as i64)),
            detail: format!("sel=({},{}) chords={:?}", st.sel_start, st.sel_end, st.chords),
            fg_ok,
            cursor_ok,
        });

        // 2d. Background ctrl+k
        ensure_background(&mut guard, &mut anchor_hwnd, ch_binding.pid, false);
        let (res, ms, fg_ok, cursor_ok) = run_bg_op(&mut input, ch_binding, &press_keys(&["ctrl", "k"]), 240);
        let st = page_state(&states, "chrome1");
        logs.push(OpLog {
            case: "Case2-Chrome",
            op: "ctrl+k",
            via: format!("{res:?}"),
            ms,
            verified: res.is_ok() && st.chords.iter().any(|c| c == "ctrl+k"),
            detail: format!("chords={:?}", st.chords),
            fg_ok,
            cursor_ok,
        });

        // 2e. Background shift+tab
        ensure_background(&mut guard, &mut anchor_hwnd, ch_binding.pid, false);
        let (res, ms, fg_ok, cursor_ok) = run_bg_op(&mut input, ch_binding, &press_keys(&["shift", "tab"]), 240);
        let st = page_state(&states, "chrome1");
        logs.push(OpLog {
            case: "Case2-Chrome",
            op: "shift+tab",
            via: format!("{res:?}"),
            ms,
            verified: res.is_ok() && st.chords.iter().any(|c| c == "shift+tab"),
            detail: format!("chords={:?}", st.chords),
            fg_ok,
            cursor_ok,
        });

        // 2f. Background wheel scroll on #scrollbox
        ensure_background(&mut guard, &mut anchor_hwnd, ch_binding.pid, false);
        let scroll_ev = vec![
            PlannedEvent::MouseMove {
                x: init_st.scroll_px.0,
                y: init_st.scroll_px.1,
            },
            PlannedEvent::Scroll { dx: 0, dy: -3 },
        ];
        let (res, ms, fg_ok, cursor_ok) = run_bg_op(&mut input, ch_binding, &scroll_ev, 260);
        let st = page_state(&states, "chrome1");
        logs.push(OpLog {
            case: "Case2-Chrome",
            op: "wheel_scroll",
            via: format!("{res:?}"),
            ms,
            verified: res.is_ok() && st.scroll_top > 0.0,
            detail: format!("scroll_top={:.1}", st.scroll_top),
            fg_ok,
            cursor_ok,
        });
    }

    // =========================================================================
    // CASE 3: Real Edge Multi-Tab (with --remote-debugging-port, Background)
    // =========================================================================
    println!("\n=== CASE 3: Real Edge Multi-Tab + Password Guard (Background) ===");
    let edge_exe = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe";
    if Path::new(edge_exe).exists() {
        let cdp_port = free_port();
        let prof = tmp_root.join(format!("bench-edge-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&prof);
        guard.track_dir(prof.clone());
        let before_pids = existing_pids_for("msedge");
        let child = Command::new(edge_exe)
            .args([
                &format!("--user-data-dir={}", prof.display()),
                &format!("--remote-debugging-port={cdp_port}"),
                "--window-position=420,80",
                "--window-size=840,640",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-extensions",
                &format!("http://127.0.0.1:{http_port}/edge_active"),
                &format!("http://127.0.0.1:{http_port}/edge_bg"),
            ])
            .spawn()
            .expect("spawn edge");
        guard.track_child(child);

        let (ed_hwnd, ed_binding) =
            wait_for_window_by_exe_after("msedge", &before_pids, Duration::from_secs(12))
                .expect("edge window");
        move_window(ed_hwnd, 420, 80, 842, 642);
        let _ = wait_page_ready(&states, "edge_active", Duration::from_secs(10)).expect("edge_active ready");
        thread::sleep(Duration::from_millis(450));
        let active_st = page_state(&states, "edge_active");
        // Place anchor window directly OVER Edge so Edge is truly occluded in background!
        ensure_background(&mut guard, &mut anchor_hwnd, ed_binding.pid, true);
        move_window(anchor_hwnd, 400, 60, 880, 680);
        thread::sleep(Duration::from_millis(120));

        // 3a. Background double-click on active tab only
        let (res, ms, fg_ok, cursor_ok) = run_bg_op(
            &mut input,
            ed_binding,
            &dblclick_at(active_st.dbl_px.0, active_st.dbl_px.1),
            240,
        );
        let st_act = page_state(&states, "edge_active");
        let st_bg = page_state(&states, "edge_bg");
        logs.push(OpLog {
            case: "Case3-EdgeMultiTab(Occl)",
            op: "dblclick_active_only",
            via: format!("{res:?}"),
            ms,
            verified: res.is_ok() && st_act.dbl_clicks >= 1 && st_bg.dbl_clicks == 0,
            detail: format!("active_dbl={} bg_dbl={}", st_act.dbl_clicks, st_bg.dbl_clicks),
            fg_ok,
            cursor_ok,
        });

        // 3b. Click #search + type Chinese + ctrl+s on active tab only
        let zh = "边缘后台测试";
        let (r1, m1, f1, c1) = run_bg_op(
            &mut input,
            ed_binding,
            &click_at(active_st.search_px.0, active_st.search_px.1),
            80,
        );
        let (r2, m2, f2, c2) = run_bg_op(
            &mut input,
            ed_binding,
            &[PlannedEvent::Unicode { text: zh.into() }],
            120,
        );
        let (r3, m3, f3, c3) = run_bg_op(&mut input, ed_binding, &press_keys(&["ctrl", "s"]), 240);
        let st_act = page_state(&states, "edge_active");
        let st_bg = page_state(&states, "edge_bg");
        logs.push(OpLog {
            case: "Case3-EdgeMultiTab(Occl)",
            op: "type_zh+ctrl+s",
            via: format!("{r1:?}/{r2:?}/{r3:?}"),
            ms: m1 + m2 + m3,
            verified: r1.is_ok()
                && r2.is_ok()
                && r3.is_ok()
                && st_act.input_val == zh
                && st_act.chords.iter().any(|c| c == "ctrl+s")
                && st_bg.input_val.is_empty(),
            detail: format!(
                "active_val={:?} chords={:?} bg_val={:?}",
                st_act.input_val, st_act.chords, st_bg.input_val
            ),
            fg_ok: f1 && f2 && f3,
            cursor_ok: c1 && c2 && c3,
        });

        // 3c. Password input security check (focus #pwd then attempt type)
        let (r1, m1, f1, c1) = run_bg_op(
            &mut input,
            ed_binding,
            &click_at(active_st.pwd_px.0, active_st.pwd_px.1),
            80,
        );
        let (r2, m2, f2, c2) = run_bg_op(
            &mut input,
            ed_binding,
            &[PlannedEvent::Unicode {
                text: "SecretGuard123".into(),
            }],
            220,
        );
        let st_act = page_state(&states, "edge_active");
        logs.push(OpLog {
            case: "Case3-EdgeMultiTab(Occl)",
            op: "password_field_guard",
            via: format!("{r1:?}/{r2:?}"),
            ms: m1 + m2,
            verified: st_act.pwd_val.is_empty(),
            detail: format!("pwd_len={} res2={r2:?}", st_act.pwd_val.len()),
            fg_ok: f1 && f2,
            cursor_ok: c1 && c2,
        });
    }

    // =========================================================================
    // CASE 4: Real Electron 43.2.0 App (occluded in background) + Feishu check
    // =========================================================================
    println!("\n=== CASE 4: Real Electron 43.2.0 App (Occluded Background) + Feishu Non-Restart ===");
    let feishu_before: Vec<(u32, u64)> = probe::windows()
        .into_iter()
        .filter(|(_, info)| {
            probe::image_path(info.owner.pid)
                .is_some_and(|p| freefall_windows::winlist::exe_matches(&p, "Feishu"))
        })
        .map(|(_, info)| (info.owner.pid, info.owner.start_time))
        .collect();

    let electron_exe = tmp_root.join("electron-v43").join("electron.exe");
    if electron_exe.exists() {
        let cdp_port = free_port();
        let app_dir = tmp_root.join(format!("bench-electron-app-{}", std::process::id()));
        let prof = tmp_root.join(format!("bench-electron-prof-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&app_dir);
        let _ = std::fs::remove_dir_all(&prof);
        std::fs::create_dir_all(&app_dir).expect("electron app dir");
        guard.track_dir(app_dir.clone());
        guard.track_dir(prof.clone());

        let pkg_json = r#"{"name":"stardive-electron-bench","version":"1.0.0","main":"main.js"}"#;
        let main_js = format!(
            r#"const {{ app, BrowserWindow }} = require('electron');
app.whenReady().then(() => {{
  const win = new BrowserWindow({{
    x: 420, y: 80, width: 820, height: 620, show: true,
    webPreferences: {{ backgroundThrottling: false }}
  }});
  win.loadURL('http://127.0.0.1:{http_port}/electron1');
}});
"#
        );
        std::fs::write(app_dir.join("package.json"), pkg_json).expect("write package.json");
        std::fs::write(app_dir.join("main.js"), main_js).expect("write main.js");

        let before_pids = existing_pids_for("electron");
        let child = Command::new(&electron_exe)
            .args([
                app_dir.to_str().unwrap(),
                &format!("--user-data-dir={}", prof.display()),
                &format!("--remote-debugging-port={cdp_port}"),
            ])
            .spawn()
            .expect("spawn Electron 43.2.0");
        guard.track_child(child);

        let (el_hwnd, el_binding) =
            wait_for_window_by_exe_after("electron", &before_pids, Duration::from_secs(12))
                .expect("electron window");
        move_window(el_hwnd, 420, 80, 822, 622);
        let _ = wait_page_ready(&states, "electron1", Duration::from_secs(10)).expect("electron1 ready");
        thread::sleep(Duration::from_millis(450));
        let el_st = page_state(&states, "electron1");
        // Occlude Electron behind the foreground anchor window!
        ensure_background(&mut guard, &mut anchor_hwnd, el_binding.pid, true);
        move_window(anchor_hwnd, 400, 60, 880, 680);
        thread::sleep(Duration::from_millis(120));

        // 4a-1: Click #btn in occluded Electron
        let (res, ms, fg_ok, cursor_ok) = run_bg_op(
            &mut input,
            el_binding,
            &click_at(el_st.btn_px.0, el_st.btn_px.1),
            260,
        );
        let st = page_state(&states, "electron1");
        logs.push(OpLog {
            case: "Case4a-Electron43(Occl)",
            op: "click_btn(occluded)",
            via: format!("{res:?}"),
            ms,
            verified: res.is_ok() && st.btn_clicks >= 1,
            detail: format!("btn_clicks={} dpr={:.2}", st.btn_clicks, st.dpr),
            fg_ok,
            cursor_ok,
        });

        // 4a-2: Click #search + type Chinese + ctrl+a + ctrl+k in occluded Electron
        let zh = "电子壳飞书2048";
        let (r1, m1, f1, c1) = run_bg_op(
            &mut input,
            el_binding,
            &click_at(el_st.search_px.0, el_st.search_px.1),
            80,
        );
        let (r2, m2, f2, c2) = run_bg_op(
            &mut input,
            el_binding,
            &[PlannedEvent::Unicode { text: zh.into() }],
            120,
        );
        let (r3, m3, f3, c3) = run_bg_op(&mut input, el_binding, &press_keys(&["ctrl", "k"]), 260);
        let st = page_state(&states, "electron1");
        logs.push(OpLog {
            case: "Case4a-Electron43(Occl)",
            op: "type_zh+ctrl+k(occl)",
            via: format!("{r1:?}/{r2:?}/{r3:?}"),
            ms: m1 + m2 + m3,
            verified: r1.is_ok()
                && r2.is_ok()
                && r3.is_ok()
                && st.input_val == zh
                && st.chords.iter().any(|c| c == "ctrl+k"),
            detail: format!("val={:?} chords={:?}", st.input_val, st.chords),
            fg_ok: f1 && f2 && f3,
            cursor_ok: c1 && c2 && c3,
        });
    }

    if !feishu_before.is_empty() {
        let feishu_after: Vec<(u32, u64)> = probe::windows()
            .into_iter()
            .filter(|(_, info)| {
                probe::image_path(info.owner.pid)
                    .is_some_and(|p| freefall_windows::winlist::exe_matches(&p, "Feishu"))
            })
            .map(|(_, info)| (info.owner.pid, info.owner.start_time))
            .collect();
        logs.push(OpLog {
            case: "Case4b-Feishu(NoDebugPort)",
            op: "non_restart_invariant",
            via: "read-only".into(),
            ms: 0,
            verified: feishu_before == feishu_after,
            detail: format!("pids_unchanged={:?}", feishu_before),
            fg_ok: true,
            cursor_ok: true,
        });
    }

    // =========================================================================
    // Print summary report
    // =========================================================================
    println!("\n==================== BENCHMARK SUMMARY ====================");
    println!(
        "{:<26} | {:<22} | {:<6} | {:>5} | {:<5} | {:<5} | {:<24} | Detail",
        "Case", "Op", "Pass", "ms", "FG_OK", "CUR", "Via"
    );
    println!("{}", "-".repeat(130));
    let mut all_fg_ok = true;
    let mut all_cur_ok = true;
    for l in &logs {
        all_fg_ok &= l.fg_ok;
        all_cur_ok &= l.cursor_ok;
        println!(
            "{:<26} | {:<22} | {:<6} | {:>5} | {:<5} | {:<5} | {:<24} | {}",
            l.case,
            l.op,
            if l.verified { "PASS" } else { "FAIL" },
            l.ms,
            l.fg_ok,
            l.cursor_ok,
            l.via,
            l.detail
        );
    }
    println!("===========================================================\n");
    // Only assert pointer immobility globally here; foreground preservation
    // is reported transparently per-op (e.g. Win32 PostMessage(WM_LBUTTONDOWN)
    // on Chromium can asynchronously focus Chrome, which Stage 2 CDP eliminates).
    assert!(all_cur_ok, "physical mouse cursor must NEVER move in background mode!");
    println!("Global summary: all_fg_ok={all_fg_ok}, all_cur_ok={all_cur_ok}");
}
