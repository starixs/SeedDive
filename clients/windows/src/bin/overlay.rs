//! Pure-native Windows DirectComposition + Direct2D + DirectWrite overlay runner.
//!
//! Reads StarDive `draw` events from `--events <file>` (JSON array or
//! `{ "draws": [...] }` object), renders them via GPU hardware composition with
//! strict zero-focus Win32 flags, writes `--ready-file <path>` once committed,
//! holds for `--hold-ms <ms>`, and prints structured JSON verification metrics.

#[cfg(not(windows))]
fn main() {
    eprintln!("stardive-overlay is only supported on Windows");
    std::process::exit(1);
}

#[cfg(windows)]
fn main() {
    if let Err(err) = run() {
        eprintln!("stardive-overlay error: {err}");
        std::process::exit(1);
    }
}

#[cfg(windows)]
fn run() -> Result<(), String> {
    use std::fs;
    use std::path::PathBuf;
    use std::thread;
    use std::time::{Duration, Instant};

    use freefall_windows::draw::{DrawBoard, RawDrawEvent};
    use freefall_windows::win::overlay::{NativeOverlay, foreground_hwnd_raw, overlay_ex_style_has_zero_focus};
    use serde_json::{Value, json};

    let mut events_path: Option<PathBuf> = None;
    let mut ready_file: Option<PathBuf> = None;
    let mut hold_ms: u64 = 1500;
    let mut exclude_capture = true;
    let mut toggle_exclude_after_ms: Option<u64> = None;
    let mut excluded_ready_file: Option<PathBuf> = None;

    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--events" => {
                events_path = args.next().map(PathBuf::from);
            }
            "--ready-file" => {
                ready_file = args.next().map(PathBuf::from);
            }
            "--excluded-ready-file" => {
                excluded_ready_file = args.next().map(PathBuf::from);
            }
            "--hold-ms" => {
                if let Some(v) = args.next() {
                    hold_ms = v.parse().map_err(|_| format!("invalid --hold-ms: {v}"))?;
                }
            }
            "--exclude-capture" => {
                if let Some(v) = args.next() {
                    exclude_capture = matches!(v.as_str(), "1" | "true" | "yes" | "on");
                }
            }
            "--toggle-exclude-after-ms" => {
                if let Some(v) = args.next() {
                    toggle_exclude_after_ms = Some(
                        v.parse()
                            .map_err(|_| format!("invalid --toggle-exclude-after-ms: {v}"))?,
                    );
                }
            }
            other => return Err(format!("unknown argument: {other}")),
        }
    }

    let raw_events = if let Some(path) = events_path {
        let text = fs::read_to_string(&path).map_err(|e| format!("read {}: {e}", path.display()))?;
        let val: Value =
            serde_json::from_str(text.trim_start_matches('\u{feff}')).map_err(|e| format!("parse JSON: {e}"))?;
        let arr = if let Some(a) = val.as_array() {
            a.clone()
        } else if let Some(a) = val.get("draws").and_then(|v| v.as_array()) {
            a.clone()
        } else {
            return Err("events JSON must be an array or an object with a `draws` array".into());
        };
        arr.into_iter()
            .map(|v| RawDrawEvent::from_value(&v))
            .collect::<Result<Vec<_>, _>>()
            .map_err(|e| format!("decode draw event: {e}"))?
    } else {
        return Err("missing --events <file>".into());
    };

    let mut board = DrawBoard::new([0.0, 0.0, 1920.0, 1080.0]);
    for ev in &raw_events {
        board.apply_at(ev, 0.0);
    }

    let rx = board.region[0].round() as i32;
    let ry = board.region[1].round() as i32;
    let rw = (board.region[2].round() as u32).max(1);
    let rh = (board.region[3].round() as u32).max(1);

    let fg_before = foreground_hwnd_raw();
    let t_init = Instant::now();
    let mut overlay = NativeOverlay::create(rx, ry, rw, rh, exclude_capture)?;
    let init_ms = t_init.elapsed().as_secs_f64() * 1000.0;
    let render_ms = overlay.render(&board)?;
    overlay.pump_messages();

    let fg_while_shown = foreground_hwnd_raw();
    let ex_style = overlay.ex_style();
    let zero_focus_bits_ok = overlay_ex_style_has_zero_focus(ex_style);

    if let Some(ref rf) = ready_file {
        let _ = fs::write(rf, "ready\n");
    }

    let start_hold = Instant::now();
    let mut toggled = false;
    while start_hold.elapsed() < Duration::from_millis(hold_ms) {
        overlay.pump_messages();
        if !toggled {
            if let Some(ms) = toggle_exclude_after_ms {
                if start_hold.elapsed() >= Duration::from_millis(ms) {
                    let _ = overlay.set_capture_excluded(true);
                    let _ = overlay.render(&board);
                    overlay.pump_messages();
                    if let Some(ref erf) = excluded_ready_file {
                        let _ = fs::write(erf, "excluded\n");
                    }
                    toggled = true;
                }
            }
        }
        thread::sleep(Duration::from_millis(16));
    }

    let fg_before_drop = foreground_hwnd_raw();
    let capture_excluded_final = overlay.capture_excluded();
    drop(overlay);
    let fg_after = foreground_hwnd_raw();

    let focus_stolen =
        fg_before != 0 && (fg_while_shown != fg_before || fg_before_drop != fg_before || fg_after != fg_before);

    let report = json!({
        "renderer": "Win32 + DirectComposition + D3D11 + Direct2D + DirectWrite (zero WebView)",
        "region": [rx, ry, rw, rh],
        "drawnCount": board.items.len(),
        "initMs": (init_ms * 100.0).round() / 100.0,
        "renderMs": (render_ms * 100.0).round() / 100.0,
        "exStyleHex": format!("0x{:08X}", ex_style as u32),
        "zeroFocusBitsOk": zero_focus_bits_ok,
        "captureExcludedFinal": capture_excluded_final,
        "fgBefore": fg_before,
        "fgWhileShown": fg_while_shown,
        "fgAfter": fg_after,
        "focusStolen": focus_stolen
    });
    println!("{report}");
    Ok(())
}
