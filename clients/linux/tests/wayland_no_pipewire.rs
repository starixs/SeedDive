#![cfg(all(target_os = "linux", not(feature = "pipewire")))]

use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

const NO_PIPEWIRE: &str = "this build has no PipeWire support (Wayland capture); rebuild with --features pipewire";

struct TempDir(std::path::PathBuf);

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

#[test]
fn a_build_without_pipewire_refuses_wayland_before_the_portal() {
    let dir = TempDir(std::env::temp_dir().join(format!("stardive-no-pipewire-{}", std::process::id())));
    std::fs::create_dir_all(&dir.0).unwrap();
    let mut child = Command::new(env!("CARGO_BIN_EXE_stardive-linux"))
        .arg("--text")
        .arg("hi")
        .env_remove("DISPLAY")
        .env_remove("DBUS_SESSION_BUS_ADDRESS")
        .env("XDG_SESSION_TYPE", "wayland")
        .env("WAYLAND_DISPLAY", "wayland-stardive-none")
        .env("XDG_RUNTIME_DIR", &dir.0)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let deadline = Instant::now() + Duration::from_secs(10);
    let status = loop {
        if let Some(status) = child.try_wait().unwrap() {
            break status;
        }
        if Instant::now() >= deadline {
            let _ = child.kill();
            let out = child.wait_with_output().unwrap();
            panic!(
                "the client did not exit within 10s; stdout: {}; stderr: {}",
                String::from_utf8_lossy(&out.stdout),
                String::from_utf8_lossy(&out.stderr)
            );
        }
        std::thread::sleep(Duration::from_millis(50));
    };
    let out = child.wait_with_output().unwrap();
    assert_eq!(status.code(), Some(1));
    let stdout = String::from_utf8_lossy(&out.stdout);
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert_eq!(stderr.trim(), format!("error: {NO_PIPEWIRE}"), "{stderr}");
    let all = format!("{stdout}{stderr}").to_ascii_lowercase();
    for bad in ["portal", "d-bus", "dbus"] {
        assert!(!all.contains(bad), "{bad} error before the PipeWire check: {all}");
    }
}
