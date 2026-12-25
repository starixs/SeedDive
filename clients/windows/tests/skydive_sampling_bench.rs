#![cfg(windows)]

//! Live Windows WGC benchmark for 30 FPS local sampling + 4 FPS encoding cap +
//! trailing final-frame recapture + post-action VIP latency.
//!
//! Run with:
//!   cargo test --manifest-path clients/Cargo.toml --locked -p freefall-windows \
//!     --test skydive_sampling_bench -- --ignored --nocapture

use std::sync::Arc;
use std::sync::atomic::{AtomicU32, Ordering};
use std::thread;
use std::time::{Duration, Instant};

use freefall_client_core::backend::{Capture, SampleResult};
use freefall_client_core::pacing::{Decision, FramePacer, LOCAL_SAMPLE_INTERVAL};
use freefall_client_core::privacy::{CaptureScope, TargetBinding, plan_capture};
use freefall_windows::win::capture::WinCapture;
use freefall_windows::win::probe;
use windows::Win32::Foundation::{COLORREF, HWND, LPARAM, LRESULT, RECT, WPARAM};
use windows::Win32::Graphics::Gdi::{
    BeginPaint, CreateSolidBrush, DeleteObject, EndPaint, FillRect, InvalidateRect, PAINTSTRUCT,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::UI::WindowsAndMessaging::{
    CreateWindowExW, DefWindowProcW, DispatchMessageW, GetMessageW, PostMessageW, PostQuitMessage, RegisterClassW,
    SW_SHOWNOACTIVATE, ShowWindow, TranslateMessage, WINDOW_EX_STYLE, WM_DESTROY, WM_PAINT, WNDCLASSW, WS_POPUP,
    WS_VISIBLE,
};
use windows::core::w;

static CURRENT_COLOR: AtomicU32 = AtomicU32::new(0x0020_2020);

extern "system" fn bench_wndproc(hwnd: HWND, msg: u32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    match msg {
        WM_PAINT => unsafe {
            let mut ps = PAINTSTRUCT::default();
            let hdc = BeginPaint(hwnd, &mut ps);
            let color = CURRENT_COLOR.load(Ordering::Relaxed);
            let brush = CreateSolidBrush(COLORREF(color));
            let rc: RECT = ps.rcPaint;
            let _ = FillRect(hdc, &rc, brush);
            let _ = DeleteObject(brush.into());
            let _ = EndPaint(hwnd, &ps);
            LRESULT(0)
        },
        WM_DESTROY => unsafe {
            PostQuitMessage(0);
            LRESULT(0)
        },
        _ => unsafe { DefWindowProcW(hwnd, msg, wparam, lparam) },
    }
}

struct BenchWindow {
    hwnd_raw: isize,
    handle: Option<thread::JoinHandle<()>>,
}

impl BenchWindow {
    fn spawn() -> Self {
        let (tx, rx) = std::sync::mpsc::channel();
        let handle = thread::spawn(move || unsafe {
            let inst = GetModuleHandleW(None).unwrap();
            let class = w!("StarDiveSamplingBenchWnd");
            let wc = WNDCLASSW {
                lpfnWndProc: Some(bench_wndproc),
                hInstance: inst.into(),
                lpszClassName: class,
                ..Default::default()
            };
            let _ = RegisterClassW(&wc);
            let hwnd = CreateWindowExW(
                WINDOW_EX_STYLE(0),
                class,
                w!("StarDive 30fps Sampling Bench"),
                WS_POPUP | WS_VISIBLE,
                160,
                120,
                640,
                400,
                None,
                None,
                Some(inst.into()),
                None,
            )
            .unwrap();
            let _ = ShowWindow(hwnd, SW_SHOWNOACTIVATE);
            tx.send(hwnd.0 as isize).unwrap();
            let mut msg = windows::Win32::UI::WindowsAndMessaging::MSG::default();
            while GetMessageW(&mut msg, None, 0, 0).0 > 0 {
                let _ = TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
        });
        let hwnd_raw = rx.recv().unwrap();
        thread::sleep(Duration::from_millis(120));
        Self {
            hwnd_raw,
            handle: Some(handle),
        }
    }

    fn repaint(&self, bgr_colorref: u32) {
        CURRENT_COLOR.store(bgr_colorref, Ordering::Relaxed);
        unsafe {
            let _ = InvalidateRect(Some(probe::hwnd(self.hwnd_raw)), None, false);
        }
    }
}

impl Drop for BenchWindow {
    fn drop(&mut self) {
        unsafe {
            let _ = PostMessageW(Some(probe::hwnd(self.hwnd_raw)), WM_DESTROY, WPARAM(0), LPARAM(0));
        }
        if let Some(h) = self.handle.take() {
            let _ = h.join();
        }
    }
}

#[test]
#[ignore = "live Windows WGC 30fps sampling & 4fps pacing verification"]
fn live_wgc_30fps_sampling_and_4fps_video_cap() {
    let _com = freefall_windows::win::init().expect("COM + DPI init");
    let win = BenchWindow::spawn();
    let pid = std::process::id();
    let binding = TargetBinding {
        pid,
        start_time: probe::start_time(pid).expect("own start_time"),
    };
    let scope = CaptureScope::Private {
        display: 1,
        binding,
        name: "skydive_sampling_bench".into(),
    };
    let mut cap = WinCapture::new(Some(binding)).expect("WinCapture::new");
    cap.refresh();
    let bounds = cap.display_bounds(1).expect("display 1 bounds");
    let plan = plan_capture(&scope, bounds, &cap.windows()).expect("plan_capture");

    // Initial grab establishes baseline.
    let mut pacer = FramePacer::default();
    let _ = cap.grab(1, &plan).expect("initial grab");
    cap.commit_sent_frame();
    let t_start = Instant::now();
    pacer.note_sent(t_start, Some(t_start));

    // =========================================================================
    // Scenario 1: Static Idle Window (2.2s) -> ONLY 1 Hz heartbeats, 0 changed samples!
    // =========================================================================
    let mut idle_samples = 0usize;
    let mut idle_encodes = 0usize;
    let mut idle_changed = 0usize;
    let s1_start = Instant::now();
    while s1_start.elapsed() < Duration::from_millis(2200) {
        thread::sleep(LOCAL_SAMPLE_INTERVAL);
        let now = Instant::now();
        match cap.sample_change(1, &plan).expect("idle sample") {
            SampleResult::Idle { captured_at } => {
                idle_samples += 1;
                if pacer.on_idle(now, captured_at) == Decision::SendNow {
                    let _ = cap.grab(1, &plan).expect("heartbeat grab");
                    cap.commit_sent_frame();
                    pacer.note_sent(now, Some(now));
                    idle_encodes += 1;
                }
            }
            SampleResult::Sampled {
                changed, captured_at, ..
            } => {
                idle_samples += 1;
                if changed {
                    idle_changed += 1;
                }
                if pacer.on_sample(changed, now, captured_at.or(Some(now)), false) == Decision::SendNow {
                    let _ = cap.grab(1, &plan).expect("sample grab");
                    cap.commit_sent_frame();
                    pacer.note_sent(now, Some(now));
                    idle_encodes += 1;
                }
            }
            SampleResult::Unsupported => panic!("WinCapture must support sample_change"),
        }
    }
    println!(
        "[Scenario 1 - Idle 2.2s] polls={idle_samples}, changed={idle_changed}, jpeg_encodes={idle_encodes} (expect <= 3)"
    );
    assert!(
        idle_encodes <= 3,
        "idle 2.2s must only emit ~2 heartbeats, got {idle_encodes}"
    );

    // =========================================================================
    // Scenario 2: Continuous 30 FPS Video Playback (1.2s = ~36 repaints) + Stop!
    // Expect: <= 6 JPEG encodes during video (capped at 4 FPS!), PLUS trailing
    // final frame after video stops!
    // =========================================================================
    let stop_flag = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let stop_bg = Arc::clone(&stop_flag);
    let hwnd_raw = win.hwnd_raw;
    let repaints = Arc::new(AtomicU32::new(0));
    let repaints_bg = Arc::clone(&repaints);
    let animator = thread::spawn(move || {
        let mut tick = 0u32;
        while !stop_bg.load(Ordering::Relaxed) {
            tick += 1;
            let r = ((tick * 37) % 240) + 10;
            let g = ((tick * 73) % 240) + 10;
            let b = ((tick * 19) % 240) + 10;
            CURRENT_COLOR.store((b << 16) | (g << 8) | r, Ordering::Relaxed);
            unsafe {
                let _ = InvalidateRect(Some(probe::hwnd(hwnd_raw)), None, false);
            }
            repaints_bg.fetch_add(1, Ordering::Relaxed);
            thread::sleep(Duration::from_millis(33));
        }
    });

    let mut video_changed_samples = 0usize;
    let mut video_encodes = 0usize;
    let s2_start = Instant::now();
    while s2_start.elapsed() < Duration::from_millis(1200) {
        thread::sleep(LOCAL_SAMPLE_INTERVAL);
        let now = Instant::now();
        match cap.sample_change(1, &plan).expect("video sample") {
            SampleResult::Sampled {
                changed, captured_at, ..
            } => {
                if changed {
                    video_changed_samples += 1;
                }
                if pacer.on_sample(changed, now, captured_at.or(Some(now)), false) == Decision::SendNow {
                    let _ = cap.grab(1, &plan).expect("video grab");
                    cap.commit_sent_frame();
                    pacer.note_sent(now, Some(now));
                    video_encodes += 1;
                }
            }
            SampleResult::Idle { captured_at } => {
                if pacer.on_idle(now, captured_at) == Decision::SendNow {
                    let _ = cap.grab(1, &plan).expect("video idle grab");
                    cap.commit_sent_frame();
                    pacer.note_sent(now, Some(now));
                    video_encodes += 1;
                }
            }
            SampleResult::Unsupported => unreachable!(),
        }
    }
    stop_flag.store(true, Ordering::Relaxed);
    animator.join().unwrap();
    let total_repaints = repaints.load(Ordering::Relaxed);

    // Wait up to 350ms after video stops for trailing recapture of final resting frame.
    let mut trailing_fired = false;
    let trail_start = Instant::now();
    while trail_start.elapsed() < Duration::from_millis(350) {
        thread::sleep(LOCAL_SAMPLE_INTERVAL);
        let now = Instant::now();
        let decision = match cap.sample_change(1, &plan).expect("trailing sample") {
            SampleResult::Sampled {
                changed, captured_at, ..
            } => pacer.on_sample(changed, now, captured_at.or(Some(now)), false),
            SampleResult::Idle { captured_at } => pacer.on_idle(now, captured_at),
            SampleResult::Unsupported => unreachable!(),
        };
        if decision == Decision::SendNow {
            let _ = cap.grab(1, &plan).expect("trailing grab");
            cap.commit_sent_frame();
            pacer.note_sent(now, Some(now));
            trailing_fired = true;
            break;
        }
    }
    println!(
        "[Scenario 2 - 30fps Video 1.2s] repaints={total_repaints}, changed_samples={video_changed_samples}, jpeg_encodes={video_encodes} (4fps cap <= 6), trailing_recapture={trailing_fired}"
    );
    assert!(
        video_encodes <= 6,
        "1.2s of 30fps video must cap at <= 6 JPEG encodes (4 FPS), got {video_encodes}"
    );
    assert!(
        video_changed_samples > video_encodes,
        "local 30fps sampling must observe many more changes ({video_changed_samples}) than encoded JPEGs ({video_encodes})"
    );

    // =========================================================================
    // Scenario 3: Sudden Post-Action UI Change INSIDE 250ms Cooldown (VIP Bypass)
    // =========================================================================
    let _ = cap.grab(1, &plan).expect("pre-action grab");
    cap.commit_sent_frame();
    let cooldown_start = Instant::now();
    pacer.note_sent(cooldown_start, Some(cooldown_start));

    // Only 20ms into the 250ms cooldown, action fires and repaints window bright cyan!
    thread::sleep(Duration::from_millis(20));
    let posted_at = Instant::now();
    let _ = pacer.note_boundary(Some(posted_at), true);
    win.repaint(0x00FF_FF00);

    let mut vip_latency_ms = None;
    let wait_start = Instant::now();
    while wait_start.elapsed() < Duration::from_millis(220) {
        thread::sleep(Duration::from_millis(10));
        let now = Instant::now();
        if let SampleResult::Sampled {
            changed, captured_at, ..
        } = cap.sample_change(1, &plan).expect("vip sample")
        {
            if pacer.on_sample(changed, now, captured_at.or(Some(now)), false) == Decision::SendNow {
                let _ = cap.grab(1, &plan).expect("vip grab");
                cap.commit_sent_frame();
                pacer.note_sent(now, Some(now));
                vip_latency_ms = Some(posted_at.elapsed().as_millis());
                break;
            }
        }
    }
    println!("[Scenario 3 - Post-Action VIP Bypass inside 250ms cooldown] vip_latency_ms={vip_latency_ms:?}");
    let ms = vip_latency_ms.expect("VIP post-action capture must fire inside 250ms cooldown");
    assert!(
        ms < 150,
        "VIP post-action capture should bypass 250ms cooldown and fire quickly, got {ms}ms"
    );
}
