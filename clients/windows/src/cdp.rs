//! Pure, OS-neutral Chrome DevTools Protocol (CDP) planning, coordinate
//! conversion, target selection, and security policy for Windows Background
//! mode. No Win32 or socket calls live here so everything is unit-tested on
//! any OS.

use freefall_client_core::lines::Button;
use freefall_client_core::plan::PlannedEvent;
use serde::Deserialize;
use serde_json::{Value, json};

use crate::background::{self, Modifiers};
use crate::keys::{self, Vk};
use crate::winlist;

/// High-risk executables that must NEVER be controlled via CDP (terminals,
/// consoles, UWP frame host, and password managers).
const CDP_DENIED_EXES: &[&str] = &[
    "WindowsTerminal",
    "ApplicationFrameHost",
    "cmd",
    "powershell",
    "pwsh",
    "conhost",
    "wt",
    "mintty",
    "alacritty",
    "wezterm",
    "wezterm-gui",
    "hyper",
    "tabby",
    "1password",
    "bitwarden",
    "keepass",
    "keepassxc",
    "dashlane",
    "lastpass",
    "enpass",
    "nordpass",
    "roboform",
    "protonpass",
];

/// True when `image_path` names a high-risk process that is always refused
/// for CDP background control (terminals, password managers, frame host).
pub fn is_cdp_denied_process(image_path: &str) -> bool {
    winlist::refusal(image_path).is_some()
        || CDP_DENIED_EXES
            .iter()
            .any(|denied| winlist::exe_matches(image_path, denied))
}

/// Parse `--remote-debugging-port=<port>` or `--remote-debugging-port <port>`
/// from a target process's command line (read-only discovery; never starts or
/// restarts a process). Returns `None` if absent, `0`, or invalid.
pub fn parse_debug_port_from_cmdline(cmdline: &str) -> Option<u16> {
    let tokens = split_cmdline(cmdline);
    let mut iter = tokens.iter();
    while let Some(tok) = iter.next() {
        let lower = tok.to_ascii_lowercase();
        if let Some(rest) = lower.strip_prefix("--remote-debugging-port=") {
            if let Ok(port) = rest.parse::<u16>()
                && port > 0
            {
                return Some(port);
            }
        } else if lower == "--remote-debugging-port"
            && let Some(next) = iter.next()
            && let Ok(port) = next.parse::<u16>()
            && port > 0
        {
            return Some(port);
        }
    }
    None
}

/// Optional controlled explicit port mapping from `STARDIVE_CDP_PORTS`,
/// formatted as `<pid>:<start_time>=<port>` comma-separated entries.
/// The caller MUST still verify `127.0.0.1:<port>` TCP listener ownership
/// against the bound target PID before connecting.
pub fn parse_explicit_port_mapping(spec: &str, pid: u32, start_time: u64) -> Option<u16> {
    let expected = format!("{pid}:{start_time}");
    for item in spec.split(',') {
        let Some((lhs, rhs)) = item.trim().split_once('=') else {
            continue;
        };
        if lhs.trim() == expected
            && let Ok(port) = rhs.trim().parse::<u16>()
            && port > 0
        {
            return Some(port);
        }
    }
    None
}

fn split_cmdline(cmdline: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut cur = String::new();
    let mut in_quotes = false;
    for ch in cmdline.chars() {
        match ch {
            '"' => in_quotes = !in_quotes,
            c if c.is_whitespace() && !in_quotes => {
                if !cur.is_empty() {
                    out.push(std::mem::take(&mut cur));
                }
            }
            c => cur.push(c),
        }
    }
    if !cur.is_empty() {
        out.push(cur);
    }
    out
}

/// Strictly validate that a CDP WebSocket URL targets local loopback
/// `ws://127.0.0.1:<expected_port>/devtools/page/...` only.
pub fn validate_loopback_ws_url(url: &str, expected_port: u16) -> Result<(), String> {
    let prefix = format!("ws://127.0.0.1:{expected_port}/devtools/page/");
    if !url.starts_with(&prefix) {
        return Err("cdp: refused non-loopback or mismatched WebSocket URL".into());
    }
    let id = &url[prefix.len()..];
    if id.is_empty() || id.chars().any(|c| !c.is_ascii_alphanumeric() && c != '-' && c != '_') {
        return Err("cdp: invalid page target id in WebSocket URL".into());
    }
    Ok(())
}

/// One target entry from `http://127.0.0.1:<port>/json/list`.
#[derive(Debug, Clone, Deserialize, PartialEq, Eq)]
pub struct CdpTarget {
    pub id: String,
    #[serde(default)]
    pub title: String,
    #[serde(rename = "type", default)]
    pub target_type: String,
    #[serde(default)]
    pub url: String,
    #[serde(rename = "webSocketDebuggerUrl", default)]
    pub ws_url: String,
}

/// Keep only actionable loopback `page` targets, excluding DevTools,
/// browser extensions, and browser-chrome overlay WebUI surfaces (such as
/// Edge sidebar/omnibox popups).
pub fn filter_page_targets(targets: &[CdpTarget], port: u16) -> Vec<&CdpTarget> {
    targets
        .iter()
        .filter(|t| {
            if t.target_type != "page" {
                return false;
            }
            let u = t.url.to_ascii_lowercase();
            if u.starts_with("devtools://")
                || u.starts_with("chrome-extension://")
                || u.starts_with("edge-extension://")
                || u.starts_with("extension://")
                || u.starts_with("chrome-untrusted://")
                || u.starts_with("edge-untrusted://")
                || u.starts_with("edge://sidebar")
                || u.starts_with("edge://omnibox")
                || u.starts_with("edge://tab-search")
                || u.starts_with("edge://top-chrome")
                || u.starts_with("chrome://tab-search")
                || u.starts_with("chrome://omnibox")
                || u.starts_with("chrome://top-chrome")
            {
                return false;
            }
            validate_loopback_ws_url(&t.ws_url, port).is_ok()
        })
        .collect()
}

/// Choose the sole active visible page target under multi-tab browsers.
///
/// Priority:
/// 1. Single candidate page (typical for `--app` and Electron windows).
/// 2. Unique `window_title` match against the bound Win32 window title
///    (works reliably even when the browser window is 100% occluded behind
///    another window, where Chromium may mark `visibilityState="hidden"`).
/// 3. Unique `visible_ids` (`document.visibilityState === 'visible'`),
///    optionally narrowed by `window_title`.
///
/// Fails closed on ambiguity so a background tab is never mutated by mistake.
pub fn select_page_target<'a>(
    candidates: &[&'a CdpTarget],
    visible_ids: Option<&[String]>,
    window_title: Option<&str>,
) -> Result<&'a CdpTarget, String> {
    if candidates.is_empty() {
        return Err("cdp: no debuggable page targets".into());
    }
    if candidates.len() == 1 {
        return Ok(candidates[0]);
    }
    if let Some(title) = window_title.map(str::trim).filter(|t| !t.is_empty()) {
        let matched: Vec<&'a CdpTarget> = candidates
            .iter()
            .copied()
            .filter(|t| {
                let pt = t.title.trim();
                !pt.is_empty() && (title == pt || title.starts_with(pt) || title.contains(pt))
            })
            .collect();
        if matched.len() == 1 {
            return Ok(matched[0]);
        }
        if !matched.is_empty()
            && let Some(ids) = visible_ids
        {
            let vis_matched: Vec<&'a CdpTarget> = matched
                .iter()
                .copied()
                .filter(|t| ids.iter().any(|id| id == &t.id))
                .collect();
            if vis_matched.len() == 1 {
                return Ok(vis_matched[0]);
            }
        }
    }
    if let Some(ids) = visible_ids
        && !ids.is_empty()
    {
        let vis_pool: Vec<&'a CdpTarget> = candidates
            .iter()
            .copied()
            .filter(|t| ids.iter().any(|id| id == &t.id))
            .collect();
        if vis_pool.len() == 1 {
            return Ok(vis_pool[0]);
        }
    }
    Err(format!(
        "cdp: ambiguous active page target ({} candidates)",
        candidates.len()
    ))
}

/// Live viewport & DPR metrics reported by the target Chromium/Electron page.
#[derive(Debug, Clone, Copy, Deserialize, PartialEq)]
pub struct ViewportMetrics {
    pub dpr: f64,
    pub screen_x: f64,
    pub screen_y: f64,
    pub outer_width: f64,
    pub outer_height: f64,
    pub inner_width: f64,
    pub inner_height: f64,
}

/// Convert a WGC global physical screen pixel `(gx, gy)` to CDP CSS logical
/// viewport coordinates `(css_x, css_y)`, dividing by live page DPR and
/// subtracting the window frame + browser chrome (titlebar / tab bar / toolbar).
/// Returns an error if the point falls outside the web viewport.
pub fn screen_to_cdp_css(gx: f64, gy: f64, vp: ViewportMetrics) -> Result<(f64, f64), String> {
    if !vp.dpr.is_finite() || vp.dpr <= 0.0 || !vp.inner_width.is_finite() || !vp.inner_height.is_finite() {
        return Err("cdp: invalid viewport metrics".into());
    }
    if vp.inner_width <= 0.0 || vp.inner_height <= 0.0 {
        return Err("cdp: empty page viewport".into());
    }
    let chrome_x = ((vp.outer_width - vp.inner_width) / 2.0).max(0.0);
    let chrome_y = (vp.outer_height - vp.inner_height).max(0.0);
    let css_x = (gx / vp.dpr) - (vp.screen_x + chrome_x);
    let css_y = (gy / vp.dpr) - (vp.screen_y + chrome_y);
    if css_x < 0.0 || css_y < 0.0 || css_x > vp.inner_width || css_y > vp.inner_height {
        return Err(format!(
            "cdp: point ({css_x:.1}, {css_y:.1}) outside viewport {}x{}",
            vp.inner_width, vp.inner_height
        ));
    }
    Ok((css_x, css_y))
}

/// One planned CDP action ready to serialize as JSON-RPC or sleep locally.
#[derive(Debug, Clone, PartialEq)]
pub enum CdpCommand {
    Call { method: &'static str, params: Value },
    Sleep { ms: u64 },
}

/// CDP `modifiers` bitmask: Alt=1, Control=2, Meta=4, Shift=8.
pub fn cdp_modifiers_mask(mods: Modifiers) -> u32 {
    let mut m = 0u32;
    if mods.alt {
        m |= 1;
    }
    if mods.ctrl {
        m |= 2;
    }
    if mods.shift {
        m |= 8;
    }
    m
}

fn cdp_button_name(b: Button) -> (&'static str, u32) {
    match b {
        Button::Left => ("left", 1),
        Button::Right => ("right", 2),
        Button::Middle => ("middle", 4),
    }
}

/// DOM `KeyboardEvent.key`, `code`, and Windows VK code for a key name.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CdpKeyInfo {
    pub key: String,
    pub code: String,
    pub vk: u16,
    pub text: Option<String>,
}

pub fn cdp_key_info(name: &str, mods: Modifiers) -> Result<CdpKeyInfo, String> {
    let lower = name.to_ascii_lowercase();
    let named: Option<(&str, &str, u16)> = match lower.as_str() {
        "control" | "ctrl" => Some(("Control", "ControlLeft", background::VK_CONTROL)),
        "rightcontrol" => Some(("Control", "ControlRight", background::VK_CONTROL)),
        "shift" => Some(("Shift", "ShiftLeft", background::VK_SHIFT)),
        "rightshift" => Some(("Shift", "ShiftRight", background::VK_SHIFT)),
        "option" | "alt" => Some(("Alt", "AltLeft", background::VK_MENU)),
        "rightoption" => Some(("Alt", "AltRight", background::VK_MENU)),
        "return" | "enter" => Some(("Enter", "Enter", 0x0D)),
        "tab" => Some(("Tab", "Tab", 0x09)),
        "escape" | "esc" => Some(("Escape", "Escape", 0x1B)),
        "backspace" | "delete" => Some(("Backspace", "Backspace", 0x08)),
        "forwarddelete" => Some(("Delete", "Delete", 0x2E)),
        "space" => Some((" ", "Space", 0x20)),
        "left" => Some(("ArrowLeft", "ArrowLeft", 0x25)),
        "up" => Some(("ArrowUp", "ArrowUp", 0x26)),
        "right" => Some(("ArrowRight", "ArrowRight", 0x27)),
        "down" => Some(("ArrowDown", "ArrowDown", 0x28)),
        "home" => Some(("Home", "Home", 0x24)),
        "end" => Some(("End", "End", 0x23)),
        "pageup" => Some(("PageUp", "PageUp", 0x21)),
        "pagedown" => Some(("PageDown", "PageDown", 0x22)),
        "capslock" => Some(("CapsLock", "CapsLock", 0x14)),
        _ => None,
    };
    if let Some((k, c, vk)) = named {
        let text = if lower == "return" || lower == "enter" {
            Some("\r".into())
        } else if lower == "space" && !mods.ctrl && !mods.alt {
            Some(" ".into())
        } else {
            None
        };
        return Ok(CdpKeyInfo {
            key: k.into(),
            code: c.into(),
            vk,
            text,
        });
    }
    if let Some(n) = lower.strip_prefix('f').and_then(|s| s.parse::<u16>().ok())
        && (1..=12).contains(&n)
    {
        return Ok(CdpKeyInfo {
            key: format!("F{n}"),
            code: format!("F{n}"),
            vk: 0x70 + n - 1,
            text: None,
        });
    }
    let mut chars = lower.chars();
    match (chars.next(), chars.next()) {
        (Some(ch), None) if ch.is_ascii_alphabetic() => {
            let upper = ch.to_ascii_uppercase();
            let key_str = if mods.shift { upper.to_string() } else { ch.to_string() };
            let text = (!mods.ctrl && !mods.alt).then(|| key_str.clone());
            Ok(CdpKeyInfo {
                key: key_str,
                code: format!("Key{upper}"),
                vk: upper as u16,
                text,
            })
        }
        (Some(ch), None) if ch.is_ascii_digit() => {
            let text = (!mods.ctrl && !mods.alt && !mods.shift).then(|| ch.to_string());
            Ok(CdpKeyInfo {
                key: ch.to_string(),
                code: format!("Digit{ch}"),
                vk: ch as u16,
                text,
            })
        }
        (Some(ch), None) => {
            let (code, vk) = match ch {
                '-' => ("Minus", 0xBD),
                '=' => ("Equal", 0xBB),
                '[' => ("BracketLeft", 0xDB),
                ']' => ("BracketRight", 0xDD),
                '\\' => ("Backslash", 0xDC),
                ';' => ("Semicolon", 0xBA),
                '\'' => ("Quote", 0xDE),
                ',' => ("Comma", 0xBC),
                '.' => ("Period", 0xBE),
                '/' => ("Slash", 0xBF),
                '`' => ("Backquote", 0xC0),
                _ => return Err(format!("cdp: unsupported key {name:?}")),
            };
            let text = (!mods.ctrl && !mods.alt).then(|| ch.to_string());
            Ok(CdpKeyInfo {
                key: ch.to_string(),
                code: code.into(),
                vk,
                text,
            })
        }
        _ => match keys::virtual_key(name)? {
            Vk::Code(vk) => Ok(CdpKeyInfo {
                key: name.into(),
                code: String::new(),
                vk,
                text: None,
            }),
            Vk::NeedsLayout(c) => Err(format!("cdp: unsupported key {c:?}")),
        },
    }
}

/// Blink editing commands attached to standard Ctrl shortcuts so they also
/// trigger native editor actions (selectAll/copy/paste/cut/undo/redo) in
/// background Chromium/Electron pages.
fn editing_commands(mods: Modifiers, vk: u16) -> Option<&'static [&'static str]> {
    if !mods.ctrl || mods.alt {
        return None;
    }
    match (mods.shift, vk) {
        (false, 0x41) => Some(&["selectAll"]),
        (false, 0x43) => Some(&["copy"]),
        (false, 0x56) => Some(&["paste"]),
        (false, 0x58) => Some(&["cut"]),
        (false, 0x5A) => Some(&["undo"]),
        (true, 0x5A) | (false, 0x59) => Some(&["redo"]),
        _ => None,
    }
}

/// True if `events` contains any keyboard or text input (triggers active
/// password-field check before dispatch).
pub fn has_keyboard_or_text(events: &[PlannedEvent]) -> bool {
    events
        .iter()
        .any(|e| matches!(e, PlannedEvent::KeyDown { .. } | PlannedEvent::Unicode { .. }))
}

/// Extract the first mouse press point (global physical pixels) if any, so the
/// backend can check `document.elementFromPoint` against `<input type="password">`.
pub fn first_click_point(events: &[PlannedEvent]) -> Option<(f64, f64)> {
    let mut at = None;
    for e in events {
        match e {
            PlannedEvent::MouseMove { x, y } => at = Some((*x, *y)),
            PlannedEvent::MouseDown { .. } => return at,
            _ => {}
        }
    }
    None
}

/// Plan `PlannedEvent`s into CDP `Input.*` commands.
/// Enforces the same system-modifier and high-risk-chord refusals as
/// [`crate::background`].
pub fn plan_cdp_commands(events: &[PlannedEvent], vp: ViewportMetrics) -> Result<Vec<CdpCommand>, String> {
    let mut out = Vec::new();
    let mut at: Option<(f64, f64)> = None;
    let mut buttons_mask = 0u32;
    let mut mods = Modifiers::default();
    let mut last_down: Option<(Button, (f64, f64), u32)> = None;

    for (idx, e) in events.iter().enumerate() {
        match e {
            PlannedEvent::MouseMove { x, y } => {
                let (cx, cy) = screen_to_cdp_css(*x, *y, vp)?;
                at = Some((cx, cy));
                // Avoid a redundant `mouseMoved` RPC right before `mousePressed`
                // or `mouseWheel` (both carry `(x, y)` directly, and sending
                // hover `mouseMoved` on a freshly occluded Edge/Chromium tab
                // can stall on a deferred compositor frame). Keep `mouseMoved`
                // for explicit drags (`buttons_mask != 0`) and standalone moves.
                let followed_by_press_or_scroll = buttons_mask == 0
                    && matches!(
                        events.get(idx + 1),
                        Some(PlannedEvent::MouseDown { .. } | PlannedEvent::Scroll { .. })
                    );
                if !followed_by_press_or_scroll {
                    out.push(CdpCommand::Call {
                        method: "Input.dispatchMouseEvent",
                        params: json!({
                            "type": "mouseMoved",
                            "x": cx,
                            "y": cy,
                            "buttons": buttons_mask,
                            "modifiers": cdp_modifiers_mask(mods),
                        }),
                    });
                }
            }
            PlannedEvent::MouseDown { button } => {
                let (cx, cy) = at.ok_or("bad_command: no point for the click")?;
                let (btn_name, bit) = cdp_button_name(*button);
                buttons_mask |= bit;
                let click_count = match last_down {
                    Some((prev_btn, (px, py), count))
                        if prev_btn == *button && (px - cx).abs() <= 2.0 && (py - cy).abs() <= 2.0 =>
                    {
                        count + 1
                    }
                    _ => 1,
                };
                last_down = Some((*button, (cx, cy), click_count));
                out.push(CdpCommand::Call {
                    method: "Input.dispatchMouseEvent",
                    params: json!({
                        "type": "mousePressed",
                        "x": cx,
                        "y": cy,
                        "button": btn_name,
                        "buttons": buttons_mask,
                        "clickCount": click_count,
                        "modifiers": cdp_modifiers_mask(mods),
                    }),
                });
            }
            PlannedEvent::MouseUp { button } => {
                let (cx, cy) = at.ok_or("bad_command: no point for the click")?;
                let (btn_name, bit) = cdp_button_name(*button);
                buttons_mask &= !bit;
                let click_count = last_down
                    .filter(|(b, _, _)| b == button)
                    .map(|(_, _, c)| c)
                    .unwrap_or(1);
                out.push(CdpCommand::Call {
                    method: "Input.dispatchMouseEvent",
                    params: json!({
                        "type": "mouseReleased",
                        "x": cx,
                        "y": cy,
                        "button": btn_name,
                        "buttons": buttons_mask,
                        "clickCount": click_count,
                        "modifiers": cdp_modifiers_mask(mods),
                    }),
                });
            }
            PlannedEvent::Scroll { dx, dy } => {
                let (cx, cy) = at.ok_or("bad_command: no point for the scroll")?;
                let (Some(_), Some(_)) = (keys::wheel_units(*dy), keys::wheel_units(*dx)) else {
                    return Err("scroll distance exceeds the Windows wheel range".into());
                };
                // PlannedEvent::Scroll is positive up/left in 40 px lines;
                // CDP mouseWheel deltaX/deltaY are positive right/down in CSS px.
                let delta_x = (-dx).saturating_mul(40) as f64;
                let delta_y = (-dy).saturating_mul(40) as f64;
                out.push(CdpCommand::Call {
                    method: "Input.dispatchMouseEvent",
                    params: json!({
                        "type": "mouseWheel",
                        "x": cx,
                        "y": cy,
                        "deltaX": delta_x,
                        "deltaY": delta_y,
                        "modifiers": cdp_modifiers_mask(mods),
                    }),
                });
            }
            PlannedEvent::Unicode { text } => {
                if !mods.is_empty() {
                    return Err("bad_command: modifier+text combinations need drive mode on Windows".into());
                }
                let normalized = text.replace("\r\n", "\n");
                let mut chunk = String::new();
                let flush = |chunk: &mut String, out: &mut Vec<CdpCommand>| {
                    if !chunk.is_empty() {
                        out.push(CdpCommand::Call {
                            method: "Input.insertText",
                            params: json!({ "text": std::mem::take(chunk) }),
                        });
                    }
                };
                for ch in normalized.chars() {
                    match ch {
                        '\n' | '\r' => {
                            flush(&mut chunk, &mut out);
                            push_simple_key(&mut out, "Enter", "Enter", 0x0D, Some("\r"));
                        }
                        '\t' => {
                            flush(&mut chunk, &mut out);
                            push_simple_key(&mut out, "Tab", "Tab", 0x09, None);
                        }
                        c => chunk.push(c),
                    }
                }
                flush(&mut chunk, &mut out);
            }
            PlannedEvent::KeyDown { key } | PlannedEvent::KeyUp { key } => {
                let is_down = matches!(e, PlannedEvent::KeyDown { .. });
                let lower = key.to_ascii_lowercase();
                if matches!(lower.as_str(), "cmd" | "win" | "rightcmd" | "fn") {
                    return Err(
                        "bad_command: system modifier shortcuts (win/cmd/fn) need drive mode on Windows".into(),
                    );
                }
                let is_mod = match lower.as_str() {
                    "control" | "ctrl" => {
                        mods.ctrl = is_down;
                        if !is_down {
                            mods.right_ctrl = false;
                        }
                        true
                    }
                    "rightcontrol" => {
                        mods.ctrl = is_down;
                        mods.right_ctrl = is_down;
                        true
                    }
                    "shift" => {
                        mods.shift = is_down;
                        if !is_down {
                            mods.right_shift = false;
                        }
                        true
                    }
                    "rightshift" => {
                        mods.shift = is_down;
                        mods.right_shift = is_down;
                        true
                    }
                    "option" | "alt" => {
                        mods.alt = is_down;
                        if !is_down {
                            mods.right_alt = false;
                        }
                        true
                    }
                    "rightoption" => {
                        mods.alt = is_down;
                        mods.right_alt = is_down;
                        true
                    }
                    _ => false,
                };
                let info = cdp_key_info(key, mods)?;
                if !is_mod && let Some(blocked) = mods.blocked_chord(info.vk) {
                    return Err(format!(
                        "bad_command: system shortcut {blocked} is blocked in background mode on Windows"
                    ));
                }
                let mask = cdp_modifiers_mask(mods);
                if is_down {
                    let event_type = if info.text.is_some() { "keyDown" } else { "rawKeyDown" };
                    let mut params = json!({
                        "type": event_type,
                        "modifiers": mask,
                        "windowsVirtualKeyCode": info.vk,
                        "nativeVirtualKeyCode": info.vk,
                        "key": info.key,
                        "code": info.code,
                    });
                    if let Some(t) = &info.text {
                        params["text"] = json!(t);
                        params["unmodifiedText"] = json!(t);
                    }
                    if !is_mod && let Some(cmds) = editing_commands(mods, info.vk) {
                        params["commands"] = json!(cmds);
                    }
                    out.push(CdpCommand::Call {
                        method: "Input.dispatchKeyEvent",
                        params,
                    });
                } else {
                    out.push(CdpCommand::Call {
                        method: "Input.dispatchKeyEvent",
                        params: json!({
                            "type": "keyUp",
                            "modifiers": mask,
                            "windowsVirtualKeyCode": info.vk,
                            "nativeVirtualKeyCode": info.vk,
                            "key": info.key,
                            "code": info.code,
                        }),
                    });
                }
            }
            PlannedEvent::Sleep { ms } => out.push(CdpCommand::Sleep { ms: *ms }),
        }
    }

    if !mods.is_empty() {
        return Err("bad_command: held modifiers without release need drive mode on Windows".into());
    }
    Ok(out)
}

fn push_simple_key(out: &mut Vec<CdpCommand>, key: &str, code: &str, vk: u16, text: Option<&str>) {
    let mut down = json!({
        "type": if text.is_some() { "keyDown" } else { "rawKeyDown" },
        "modifiers": 0,
        "windowsVirtualKeyCode": vk,
        "nativeVirtualKeyCode": vk,
        "key": key,
        "code": code,
    });
    if let Some(t) = text {
        down["text"] = json!(t);
        down["unmodifiedText"] = json!(t);
    }
    out.push(CdpCommand::Call {
        method: "Input.dispatchKeyEvent",
        params: down,
    });
    out.push(CdpCommand::Call {
        method: "Input.dispatchKeyEvent",
        params: json!({
            "type": "keyUp",
            "modifiers": 0,
            "windowsVirtualKeyCode": vk,
            "nativeVirtualKeyCode": vk,
            "key": key,
            "code": code,
        }),
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_vp(dpr: f64) -> ViewportMetrics {
        ViewportMetrics {
            dpr,
            screen_x: 320.0,
            screen_y: 64.0,
            outer_width: 800.0,
            outer_height: 600.0,
            inner_width: 784.0,
            inner_height: 520.0,
        }
    }

    #[test]
    fn parses_debug_port_and_explicit_mapping_safely() {
        assert_eq!(
            parse_debug_port_from_cmdline(r#""C:\Chrome\chrome.exe" --remote-debugging-port=9222 --app=https://a"#),
            Some(9222)
        );
        assert_eq!(
            parse_debug_port_from_cmdline(r#""H:\Feishu\Feishu.exe" --remote-debugging-port 58123"#),
            Some(58123)
        );
        assert_eq!(
            parse_debug_port_from_cmdline(r#""H:\Feishu\Feishu.exe" --start_time=123"#),
            None
        );
        assert_eq!(parse_debug_port_from_cmdline("--remote-debugging-port=0"), None);
        assert_eq!(parse_debug_port_from_cmdline("--remote-debugging-port=99999"), None);

        assert_eq!(
            parse_explicit_port_mapping("1234:555=9222, 8888:999=9333", 8888, 999),
            Some(9333)
        );
        assert_eq!(parse_explicit_port_mapping("1234:555=9222", 1234, 556), None);
    }

    #[test]
    fn high_risk_processes_are_always_denied_for_cdp() {
        for denied in [
            r"C:\Windows\System32\WindowsTerminal.exe",
            r"C:\Windows\System32\ApplicationFrameHost.exe",
            r"C:\Windows\System32\cmd.exe",
            r"C:\Program Files\PowerShell\7\pwsh.exe",
            r"C:\Program Files\1Password\app\8\1Password.exe",
            r"C:\Program Files\Bitwarden\Bitwarden.exe",
            r"C:\Program Files\KeePassXC\KeePassXC.exe",
        ] {
            assert!(is_cdp_denied_process(denied), "must deny {denied}");
        }
        for allowed in [
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"H:\Feishu\app\Feishu.exe",
            r"I:\StarDive\tmp\electron.exe",
        ] {
            assert!(!is_cdp_denied_process(allowed), "must allow {allowed}");
        }
    }

    #[test]
    fn validates_loopback_ws_url_and_selects_active_visible_tab() {
        assert!(validate_loopback_ws_url("ws://127.0.0.1:9222/devtools/page/ABC123", 9222).is_ok());
        assert!(validate_loopback_ws_url("ws://127.0.0.1:9223/devtools/page/ABC123", 9222).is_err());
        assert!(validate_loopback_ws_url("ws://192.168.1.5:9222/devtools/page/ABC123", 9222).is_err());
        assert!(validate_loopback_ws_url("ws://127.0.0.1:9222/devtools/browser/ABC123", 9222).is_err());

        let targets = vec![
            CdpTarget {
                id: "EXT1".into(),
                title: "Ext".into(),
                target_type: "page".into(),
                url: "chrome-extension://abc/bg.html".into(),
                ws_url: "ws://127.0.0.1:9222/devtools/page/EXT1".into(),
            },
            CdpTarget {
                id: "DT1".into(),
                title: "DevTools".into(),
                target_type: "page".into(),
                url: "devtools://devtools/bundled/inspector.html".into(),
                ws_url: "ws://127.0.0.1:9222/devtools/page/DT1".into(),
            },
            CdpTarget {
                id: "TAB_BG".into(),
                title: "Background Tab".into(),
                target_type: "page".into(),
                url: "http://127.0.0.1:8000/bg".into(),
                ws_url: "ws://127.0.0.1:9222/devtools/page/TAB_BG".into(),
            },
            CdpTarget {
                id: "TAB_ACT".into(),
                title: "Active Tab".into(),
                target_type: "page".into(),
                url: "http://127.0.0.1:8000/active".into(),
                ws_url: "ws://127.0.0.1:9222/devtools/page/TAB_ACT".into(),
            },
        ];
        let filtered = filter_page_targets(&targets, 9222);
        assert_eq!(filtered.len(), 2);
        // Without visibility or title disambiguation: fail closed on ambiguity!
        assert!(select_page_target(&filtered, None, None).is_err());
        // With unique visible page: picks active tab.
        assert_eq!(
            select_page_target(&filtered, Some(&["TAB_ACT".into()]), None)
                .unwrap()
                .id,
            "TAB_ACT"
        );
        // With window title match: picks active tab.
        assert_eq!(
            select_page_target(&filtered, None, Some("Active Tab - Microsoft Edge"))
                .unwrap()
                .id,
            "TAB_ACT"
        );
    }

    #[test]
    fn converts_physical_screen_pixels_to_cdp_css_across_dpr() {
        for dpr in [1.0, 1.25, 1.5, 2.0] {
            let vp = sample_vp(dpr);
            // chrome_x = (800 - 784)/2 = 8, chrome_y = 600 - 520 = 80
            // Physical pixel of CSS (100, 50) is ((320 + 8 + 100)*dpr, (64 + 80 + 50)*dpr).
            let gx = (320.0 + 8.0 + 100.0) * dpr;
            let gy = (64.0 + 80.0 + 50.0) * dpr;
            let (cx, cy) = screen_to_cdp_css(gx, gy, vp).unwrap();
            assert!((cx - 100.0).abs() < 1e-6, "dpr={dpr} cx={cx}");
            assert!((cy - 50.0).abs() < 1e-6, "dpr={dpr} cy={cy}");
            // Point in browser titlebar/tabbar (above viewport) is rejected.
            let chrome_gy = (64.0 + 20.0) * dpr;
            assert!(screen_to_cdp_css(gx, chrome_gy, vp).is_err());
        }
    }

    #[test]
    fn plans_mouse_unicode_chords_and_blocks_system_shortcuts() {
        let vp = sample_vp(1.25);
        let gx = (320.0 + 8.0 + 40.0) * 1.25;
        let gy = (64.0 + 80.0 + 30.0) * 1.25;

        // Double click -> second mousePressed has clickCount = 2 (no redundant
        // leading mouseMoved before press).
        let cmds = plan_cdp_commands(
            &[
                PlannedEvent::MouseMove { x: gx, y: gy },
                PlannedEvent::MouseDown { button: Button::Left },
                PlannedEvent::MouseUp { button: Button::Left },
                PlannedEvent::MouseDown { button: Button::Left },
                PlannedEvent::MouseUp { button: Button::Left },
            ],
            vp,
        )
        .unwrap();
        assert_eq!(cmds.len(), 4);
        let CdpCommand::Call { params, .. } = &cmds[2] else {
            panic!("expected call");
        };
        assert_eq!(params["type"], "mousePressed");
        assert_eq!(params["clickCount"], 2);

        // Drag emits mousePressed -> mouseMoved (buttons=1) -> mouseReleased.
        let drag = plan_cdp_commands(
            &[
                PlannedEvent::MouseMove { x: gx, y: gy },
                PlannedEvent::MouseDown { button: Button::Left },
                PlannedEvent::MouseMove {
                    x: gx + 25.0,
                    y: gy + 10.0,
                },
                PlannedEvent::MouseUp { button: Button::Left },
            ],
            vp,
        )
        .unwrap();
        assert_eq!(drag.len(), 3);
        let CdpCommand::Call { params, .. } = &drag[1] else {
            panic!("expected drag move");
        };
        assert_eq!(params["type"], "mouseMoved");
        assert_eq!(params["buttons"], 1);

        // Unicode Chinese + newline -> insertText + Enter key events.
        let cmds = plan_cdp_commands(
            &[PlannedEvent::Unicode {
                text: "飞书\n2048".into(),
            }],
            vp,
        )
        .unwrap();
        assert_eq!(cmds.len(), 4);
        assert!(
            matches!(&cmds[0], CdpCommand::Call { method: "Input.insertText", params } if params["text"] == "飞书")
        );
        assert!(
            matches!(&cmds[3], CdpCommand::Call { method: "Input.insertText", params } if params["text"] == "2048")
        );

        // Ctrl+A -> modifiers=2 + commands=["selectAll"]
        let cmds = plan_cdp_commands(
            &[
                PlannedEvent::KeyDown { key: "ctrl".into() },
                PlannedEvent::KeyDown { key: "a".into() },
                PlannedEvent::KeyUp { key: "a".into() },
                PlannedEvent::KeyUp { key: "ctrl".into() },
            ],
            vp,
        )
        .unwrap();
        let CdpCommand::Call { params, .. } = &cmds[1] else {
            panic!("expected keyDown");
        };
        assert_eq!(params["modifiers"], 2);
        assert_eq!(params["windowsVirtualKeyCode"], 0x41);
        assert_eq!(params["commands"], json!(["selectAll"]));

        // Blocked system shortcuts refused.
        for bad in [
            vec![
                PlannedEvent::KeyDown { key: "alt".into() },
                PlannedEvent::KeyDown { key: "f4".into() },
                PlannedEvent::KeyUp { key: "f4".into() },
                PlannedEvent::KeyUp { key: "alt".into() },
            ],
            vec![
                PlannedEvent::KeyDown { key: "win".into() },
                PlannedEvent::KeyDown { key: "r".into() },
                PlannedEvent::KeyUp { key: "r".into() },
                PlannedEvent::KeyUp { key: "win".into() },
            ],
        ] {
            assert!(plan_cdp_commands(&bad, vp).is_err());
        }
    }
}
