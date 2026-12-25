#![cfg(windows)]

//! Live hardware verification for Windows native WASAPI capture (`IAudioClient3`
//! low-latency event-driven shared mode) + system loopback + local AEC.
//!
//! Run with:
//!   cargo test --manifest-path clients/Cargo.toml --locked -p freefall-windows \
//!     --test wasapi_live_test -- --nocapture

use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::thread;
use std::time::Duration;

use freefall_windows::audio::PACKET_BASE64_LEN;
use freefall_windows::win::audio::{CaptureConfig, NativeAudioService, list_capture_devices};

#[test]
fn native_wasapi_mic_and_loopback_stream_24khz_packets() {
    let devices = list_capture_devices().expect("enumerate WASAPI capture devices");
    println!("WASAPI capture devices ({}): {:?}", devices.len(), devices);
    if devices.is_empty() {
        println!("Skipping live WASAPI capture assertion: no active capture endpoint on host");
        return;
    }

    let svc = NativeAudioService::new();
    let count = Arc::new(AtomicUsize::new(0));
    let bad_len = Arc::new(AtomicUsize::new(0));
    let count_cb = count.clone();
    let bad_cb = bad_len.clone();

    let start = svc
        .start(
            CaptureConfig {
                stream_id: "00000000-0000-4000-8000-000000000001".into(),
                device_id: None,
                device_label: None,
                echo_cancel: true,
                process_loopback: None,
            },
            Arc::new(move |_stream, b64, _rms| {
                if b64.len() != PACKET_BASE64_LEN {
                    bad_cb.fetch_add(1, Ordering::Relaxed);
                }
                count_cb.fetch_add(1, Ordering::Relaxed);
            }),
            None,
        )
        .expect("start native WASAPI capture + loopback");

    println!(
        "Started native WASAPI: mode={} device={:?} rate={} low_latency={} loopback={}",
        start.mode, start.device_name, start.sample_rate, start.low_latency, start.loopback_mode
    );

    thread::sleep(Duration::from_millis(450));
    svc.stop(None);

    let got = count.load(Ordering::Relaxed);
    let bad = bad_len.load(Ordering::Relaxed);
    println!("Captured {got} live 24kHz PCM16 packets in ~450ms (bad_len={bad})");
    assert_eq!(bad, 0, "every packet must be exact 2732-char base64");
    assert!(got >= 5, "expected at least 5 live 42.67ms packets in 450ms, got {got}");
}
