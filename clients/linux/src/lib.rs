//! StarDive client for Linux.
//!
//! The session, protocol, safety and privacy rules come from
//! `freefall-client-core`. This crate adds the Linux backends:
//!
//! - X11 ([`x11`]): full screen from the root window (the default); Private
//!   mode pastes only the bound process's own window pixmaps (Composite,
//!   `_NET_WM_PID` plus the /proc start time) onto a black frame, and fails
//!   closed: a window shows only after the Damage extension reports the app
//!   drew into it. Drive-mode input with XTest. Esc twice from XInput2 raw events.
//! - Wayland ([`portal_dbus`]): the ScreenCast portal (monitor source for full
//!   screen, window source for Private mode) with frames from PipeWire
//!   (`pipewire` feature); drive-mode input through the RemoteDesktop portal;
//!   the GlobalShortcuts portal binds the stop shortcut by default. GNOME
//!   46 Background sessions can opt into the local Shell extension.
//! - Accessibility on both ([`atspi`], [`ax`], [`atspi_dbus`]): AT-SPI over
//!   D-Bus, only the target's own connections (pid plus start time), checked
//!   again for every bus name met while walking. Background mode acts through
//!   Action, EditableText and Component.GrabFocus, never the pointer. Password
//!   text is never read. Full-screen sessions do not touch AT-SPI at all.
//!
//! `platform: "linux"` in session.create comes from the client name (core
//! `platform_of`). User input reaches the session through the core runner's
//! `RunHooks.user_events`; acting modes are refused without a working stop
//! monitor.
//!
//! Everything OS-specific is behind `cfg(target_os = "linux")`; the rules
//! (pixels, ownership, paint tracking, the AT-SPI walk, key maps, event
//! mapping, portal parsing) are pure and tested on any OS.

pub mod atspi;
pub mod ax;
pub mod display;
pub mod input;
pub mod keysyms;
pub mod monitor;
pub mod pixels;
pub mod portal;
pub mod proc;
pub mod target;
pub mod windows;

#[cfg(target_os = "linux")]
pub mod atspi_dbus;
#[cfg(target_os = "linux")]
pub mod gnome_stop;
#[cfg(target_os = "linux")]
pub mod portal_dbus;
#[cfg(all(target_os = "linux", feature = "pipewire"))]
pub mod pw;
#[cfg(target_os = "linux")]
pub mod x11;

use freefall_client_core::backend::Backends;
use freefall_client_core::consent::Gate;
use freefall_client_core::fakes;
use freefall_client_core::privacy::TargetBinding;
use freefall_client_core::protocol::Mode;
use freefall_client_core::runner::{self, Args, FAKE_TARGET, RunHooks};
use freefall_client_core::session::UserMonitor;

use crate::monitor::ChannelMonitor;

pub const CLIENT_NAME: &str = concat!(
    "stardive-linux/",
    env!("CARGO_PKG_VERSION_MAJOR"),
    ".",
    env!("CARGO_PKG_VERSION_MINOR")
);

/// Shown before the first frame: what is shared, with whom, and how to stop.
pub fn disclosure(a: &Args) -> String {
    sharing_notice(
        a,
        "Press Esc twice to stop everything (on Wayland: the stop shortcut you confirm).",
    )
}

fn sharing_notice(a: &Args, stop: &str) -> String {
    let what = match &a.private {
        Some(name) => format!("only the windows of {name} (Private mode)"),
        None => "your full screen (display 1)".into(),
    };
    format!(
        "StarDive is sharing {what} with the brain at {} until this run ends. {stop}",
        a.brain
    )
}

/// The real backends for one run, with the app instance `--private` resolved
/// to and the user-input monitor (None when none could start).
pub struct Real {
    pub backends: Backends,
    pub target: Option<TargetBinding>,
    pub monitor: Option<ChannelMonitor>,
    /// Why no monitor started; folded into the "needs a way to stop" refusal
    /// so a portal error (for example "An app id is required") is visible.
    pub monitor_error: Option<String>,
}

/// Acting modes need a way for the user to stop the agent.
pub fn require_monitor(mode: Mode, monitor: Option<ChannelMonitor>) -> Result<ChannelMonitor, String> {
    match monitor {
        Some(m) => Ok(m),
        None => Err(format!(
            "{} mode needs a way to stop the agent (Esc twice on X11, a bound stop shortcut on Wayland), and none is available",
            mode.as_str()
        )),
    }
}

/// The refusal with why the stop monitor did not start (public #906): the
/// portal's own words, such as "An app id is required", instead of only
/// "none is available".
pub fn with_cause(why: String, cause: Option<String>) -> String {
    match cause {
        Some(c) => format!("{why}: {c}"),
        None => why,
    }
}

/// The Linux client's own flag, after the shared ones in `--help`.
pub const MAX_WIDTH_USAGE: &str = "       [--max-width N]  scale screenshots down to at most N px wide (default 1920; \
     1280 helps a slow model on this computer, public #1225)";

/// Smallest and largest `--max-width`.
pub const MAX_WIDTH_RANGE: std::ops::RangeInclusive<u32> = 320..=7680;

/// Take `--max-width N` out of the arguments (the shared parser does not know
/// it): the rest, and the width when given.
pub fn take_max_width(args: Vec<String>) -> Result<(Vec<String>, Option<u32>), String> {
    let mut rest = Vec::with_capacity(args.len());
    let mut width = None;
    let mut it = args.into_iter();
    while let Some(arg) = it.next() {
        if arg != "--max-width" {
            rest.push(arg);
            continue;
        }
        let value = it.next().ok_or("--max-width needs a value")?;
        let w: u32 = value
            .parse()
            .ok()
            .filter(|w| MAX_WIDTH_RANGE.contains(w))
            .ok_or_else(|| {
                format!(
                    "--max-width must be a number from {} to {}",
                    MAX_WIDTH_RANGE.start(),
                    MAX_WIDTH_RANGE.end()
                )
            })?;
        width = Some(w);
    }
    Ok((rest, width))
}

/// Run against the brain with the real Linux backends.
pub fn run_real(a: &Args, output: impl FnMut(String)) -> Result<(), String> {
    let real = real_backends(a.mode, a.private.as_deref())?;
    let monitor = require_monitor(a.mode, real.monitor).map_err(|why| with_cause(why, real.monitor_error))?;
    let notice = if monitor.uses_gnome_shortcut() {
        sharing_notice(a, "Press Ctrl+Super+Escape to stop everything.")
    } else {
        disclosure(a)
    };
    let hooks = RunHooks {
        // Unused without --private (full screen binds nothing).
        target: real.target.unwrap_or(FAKE_TARGET),
        user_events: user_monitor(monitor),
        // What is shared, printed once the user said yes.
        consent: Some(Gate::terminal(a.yes).sharing(notice)),
        owner_token: None,
    };
    runner::run_with_output(CLIENT_NAME, a, real.backends, hooks, output)
}

/// The core's `UserMonitor`: the session polls it between brain messages and
/// before every command.
pub fn user_monitor(mut monitor: ChannelMonitor) -> UserMonitor {
    Box::new(move || monitor.drain())
}

/// The binary: `--fake` runs the fake backends on any OS; otherwise the real
/// Linux backends (Linux only).
pub fn main() -> i32 {
    let args = match runner::args_from_env() {
        Ok(args) => args,
        Err(e) => {
            eprintln!("{e}");
            return 2;
        }
    };
    if runner::local_help(&args, "stardive-linux", "Linux", Some(MAX_WIDTH_USAGE)) {
        return 0;
    }
    let (args, max_width) = match take_max_width(args) {
        Ok(split) => split,
        Err(e) => {
            eprintln!("{e}");
            return 2;
        }
    };
    let a = match runner::parse_cli(&args, "stardive-linux", "Linux", Some(MAX_WIDTH_USAGE)) {
        Ok(Some(a)) => a,
        Ok(None) => return 0,
        Err(e) => {
            eprintln!("{e}");
            if e.starts_with("usage:") || e.contains("\nusage:") {
                eprintln!("{MAX_WIDTH_USAGE}");
            }
            return 2;
        }
    };
    if let Some(width) = max_width {
        pixels::set_frame_width(width);
    }
    let print = |line: String| println!("{line}");
    // A run without --text or --stay only checks the connection: it builds no
    // screen backend at all (on Wayland that would open the screen-share dialog
    // and a PipeWire stream), so the fake ones stand in and no frame is sent.
    // --stay needs the real ones: a driver reads this client's captures.
    let result = if a.fake || a.connection_check() {
        let backends = fakes::backends(a.private.as_ref().map(|_| FAKE_TARGET)).0;
        runner::run_with_output(CLIENT_NAME, &a, backends, RunHooks::fake(), print)
    } else {
        run_real(&a, print)
    };
    runner::exit_code(result)
}

/// Wayland compositors do not expose window-at-point or focused-process identity
/// to clients, so `--private` + `--mode drive` cannot enforce target window
/// boundaries there and must fail closed at entry. X11 enforces focus and hit-test
/// ownership per command in `XTestInput::post`.
pub fn check_private_drive_policy(
    server: display::DisplayServer,
    mode: Mode,
    private: Option<&str>,
) -> Result<(), String> {
    if server == display::DisplayServer::Wayland && mode == Mode::Drive && private.is_some() {
        return Err(
            "Wayland cannot enforce --private window boundaries in drive mode (use --mode background with --private, or drop --private for full-screen drive)"
                .into(),
        );
    }
    Ok(())
}

/// The Linux backends for this session.
pub fn real_backends(mode: Mode, private: Option<&str>) -> Result<Real, String> {
    #[cfg(target_os = "linux")]
    {
        linux::build(mode, private)
    }
    #[cfg(not(target_os = "linux"))]
    {
        let _ = (mode, private);
        Err("the real Linux backends run on Linux only; use --fake here".into())
    }
}

#[cfg(target_os = "linux")]
mod linux {
    use super::*;
    use freefall_client_core::backend::{Accessibility, AxAction, Input};
    use freefall_client_core::privacy::{AxNode, ProcessProbe};
    use freefall_client_core::protocol::AxElement;

    use crate::display::{self, DisplayServer};
    use crate::gnome_stop;
    use crate::proc::ProcProbe;
    use crate::target::{self, Candidate};

    /// How long `--private NAME` waits for the app to register on the AT-SPI
    /// bus after `DbusSource::connect` turned accessibility on, and how often
    /// it looks (see [`target::resolve_waiting`]).
    const REGISTER_WAIT: std::time::Duration = std::time::Duration::from_secs(5);
    const REGISTER_POLL: std::time::Duration = std::time::Duration::from_millis(250);

    pub fn build(mode: Mode, private: Option<&str>) -> Result<Real, String> {
        let atspi_candidates = |src: &mut atspi_dbus::DbusSource, probe: &ProcProbe| -> Vec<Candidate> {
            target::registered_apps(src, private)
                .into_iter()
                .filter_map(|(pid, name)| {
                    let start_time = probe.start_time(pid)?;
                    let mut names = crate::proc::names(pid);
                    names.push(name);
                    Some(Candidate {
                        binding: TargetBinding { pid, start_time },
                        names,
                    })
                })
                .collect()
        };
        let server = display::detect(&|k| std::env::var(k).ok());
        if server == DisplayServer::Wayland {
            require_pipewire()?;
        }
        check_private_drive_policy(server, mode, private)?;
        let probe = ProcProbe;
        // AT-SPI only in Private mode: full screen reads no app's tree, so it
        // neither connects to the accessibility bus nor turns it on.
        let mut atspi = match private {
            Some(_) => Some(
                atspi_dbus::DbusSource::connect()
                    .map_err(|err| format!("Private mode needs the AT-SPI bus (at-spi2-core): {err}"))?,
            ),
            None => None,
        };
        match server {
            DisplayServer::None => Err("no graphical session (DISPLAY or WAYLAND_DISPLAY is not set)".into()),
            DisplayServer::X11 => {
                let x = x11::X11::connect()?;
                let target = match (private, atspi.as_mut()) {
                    (Some(name), Some(a)) => Some(target::resolve_waiting(name, REGISTER_WAIT, REGISTER_POLL, || {
                        let mut candidates = x.candidates(&probe);
                        candidates.extend(atspi_candidates(a, &probe));
                        candidates
                    })?),
                    _ => None,
                };
                let capture = x11::X11Capture::new(x, target)?;
                let input: Box<dyn Input> = if mode == Mode::Drive {
                    Box::new(x11::XTestInput::new(x11::X11::connect()?)?)
                } else {
                    Box::new(input::ElementsOnly)
                };
                let (monitor, tx) = ChannelMonitor::new();
                let (monitor, monitor_error) = match x11::start_monitor(tx) {
                    Ok(()) => (Some(monitor), None),
                    Err(err) => (None, Some(err)),
                };
                Ok(Real {
                    backends: Backends {
                        capture: Box::new(capture),
                        ax: ax_backend(atspi),
                        input,
                        probe: Box::new(ProcProbe),
                        overlay: None,
                    },
                    target,
                    monitor,
                    monitor_error,
                })
            }
            DisplayServer::Wayland => {
                let target = match (private, atspi.as_mut()) {
                    (Some(name), Some(a)) => Some(target::resolve_waiting(name, REGISTER_WAIT, REGISTER_POLL, || {
                        atspi_candidates(a, &probe)
                    })?),
                    _ => None,
                };
                let mut session = portal_dbus::Portal::connect()?.start(target.is_some(), mode == Mode::Drive)?;
                let frames = frame_source(session.fd.take().ok_or("no PipeWire remote")?, &session.stream)?;
                let session = std::rc::Rc::new(session);
                let capture = portal_dbus::PortalCapture::new(session.clone(), frames, target);
                let input: Box<dyn Input> = if mode == Mode::Drive {
                    Box::new(portal_dbus::RemoteInput::new(session))
                } else {
                    Box::new(input::ElementsOnly)
                };
                // Only use the extension when explicitly selected. Portal
                // cancellation or failure never switches the stop mechanism.
                let (monitor, monitor_error) =
                    if gnome_stop::requested(mode, std::env::var("STARDIVE_GNOME_STOP").ok().as_deref()) {
                        let monitor = gnome_stop::start()?;
                        eprintln!("GNOME emergency stop: Ctrl+Super+Escape");
                        (Some(monitor), None)
                    } else {
                        let (mut monitor, tx) = ChannelMonitor::new();
                        match portal_dbus::start_shortcut_monitor(tx) {
                            Ok(binding) => {
                                monitor.portal_shortcut = Some(binding);
                                (Some(monitor), None)
                            }
                            Err(err) => (None, Some(err)),
                        }
                    };
                Ok(Real {
                    backends: Backends {
                        capture: Box::new(capture),
                        ax: ax_backend(atspi),
                        input,
                        probe: Box::new(ProcProbe),
                        overlay: None,
                    },
                    target,
                    monitor,
                    monitor_error,
                })
            }
        }
    }

    fn ax_backend(atspi: Option<atspi_dbus::DbusSource>) -> Box<dyn Accessibility> {
        match atspi {
            Some(src) => Box::new(ax::AtspiAx::new(src, Box::new(ProcProbe))),
            None => Box::new(NoAccessibility),
        }
    }

    /// Full screen: no target, so no app's tree is ever read.
    struct NoAccessibility;

    impl Accessibility for NoAccessibility {
        fn tree(&mut self, _t: TargetBinding, _r: [f64; 4], _f: [u32; 2]) -> Result<Vec<AxNode>, String> {
            Ok(Vec::new())
        }
        fn act(&mut self, _t: TargetBinding, _e: &AxElement, _a: &AxAction) -> Result<&'static str, String> {
            Err("no_target_app".into())
        }
    }

    #[cfg(not(feature = "pipewire"))]
    pub(super) const NO_PIPEWIRE: &str =
        "this build has no PipeWire support (Wayland capture); rebuild with --features pipewire";

    #[cfg(feature = "pipewire")]
    pub(super) fn require_pipewire() -> Result<(), String> {
        Ok(())
    }

    #[cfg(not(feature = "pipewire"))]
    pub(super) fn require_pipewire() -> Result<(), String> {
        Err(NO_PIPEWIRE.into())
    }

    #[cfg(feature = "pipewire")]
    fn frame_source(
        fd: zbus::zvariant::OwnedFd,
        stream: &crate::portal::Stream,
    ) -> Result<Box<dyn portal_dbus::FrameSource>, String> {
        Ok(Box::new(pw::PipeWireFrames::start(fd, stream)?))
    }

    #[cfg(not(feature = "pipewire"))]
    fn frame_source(
        _fd: zbus::zvariant::OwnedFd,
        _stream: &crate::portal::Stream,
    ) -> Result<Box<dyn portal_dbus::FrameSource>, String> {
        Err(NO_PIPEWIRE.into())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use freefall_client_core::protocol::platform_of;

    fn s(v: &[&str]) -> Vec<String> {
        v.iter().map(|x| x.to_string()).collect()
    }

    #[test]
    fn a_width_before_help_stays_local() {
        let (args, width) = take_max_width(s(&["--max-width", "1024", "--help"])).unwrap();
        assert_eq!(width, Some(1024));
        assert_eq!(
            runner::parse_cli(&args, "stardive-linux", "Linux", Some(MAX_WIDTH_USAGE)),
            Ok(None)
        );
    }

    #[test]
    fn max_width_is_taken_out_before_the_shared_parser() {
        // public #1225: a slow local model answers with smaller screenshots.
        let (rest, width) = take_max_width(s(&["--mode", "drive", "--max-width", "1280", "--text", "hi"])).unwrap();
        assert_eq!(rest, s(&["--mode", "drive", "--text", "hi"]));
        assert_eq!(width, Some(1280));
        assert!(runner::parse_args(&rest).is_ok(), "the shared parser never sees it");
        let (rest, width) = take_max_width(s(&["--fake"])).unwrap();
        assert_eq!((rest, width), (s(&["--fake"]), None));
        // The last one wins, as for the shared flags.
        assert_eq!(
            take_max_width(s(&["--max-width", "800", "--max-width", "960"]))
                .unwrap()
                .1,
            Some(960)
        );
        for bad in [
            &["--max-width"][..],
            &["--max-width", "0"],
            &["--max-width", "100"],
            &["--max-width", "wide"],
        ] {
            assert!(take_max_width(s(bad)).is_err(), "{bad:?}");
        }
        assert!(MAX_WIDTH_USAGE.contains("--max-width"));
    }

    #[test]
    fn the_frame_width_defaults_to_1920_and_follows_the_flag() {
        assert_eq!(pixels::MAX_FRAME_WIDTH, 1920);
        let before = pixels::frame_width();
        pixels::set_frame_width(1280);
        let canvas = pixels::Canvas::black(1920, 1080);
        let fitted = canvas.fit_width(pixels::frame_width());
        assert_eq!((fitted.width, fitted.height), (960, 540), "a whole factor: 1920 / 2");
        pixels::set_frame_width(before);
    }

    #[test]
    fn client_name_reports_the_package_release() {
        let release = CLIENT_NAME.strip_prefix("stardive-linux/").unwrap();
        assert!(release.split('.').eq(env!("CARGO_PKG_VERSION").split('.').take(2)));
    }

    #[test]
    fn disclosure_platform_and_the_stop_monitor_rule() {
        let full = runner::parse_args(&["--fake".to_string()]).unwrap();
        assert!(disclosure(&full).contains("full screen") && disclosure(&full).contains("Esc twice"));
        let private = runner::parse_args(&["--private".to_string(), "gedit".to_string()]).unwrap();
        assert!(disclosure(&private).contains("only the windows of gedit"));
        assert_eq!(platform_of(CLIENT_NAME), Some("linux"));
        assert!(
            require_monitor(Mode::Drive, None)
                .unwrap_err()
                .contains("stop the agent")
        );
        assert!(
            require_monitor(Mode::Background, None)
                .unwrap_err()
                .contains("stop the agent")
        );
        assert!(require_monitor(Mode::Background, Some(ChannelMonitor::new().0)).is_ok());
        // public #906: the portal's reason reaches the refusal.
        let why = require_monitor(Mode::Background, None).unwrap_err();
        let full = with_cause(why.clone(), Some("An app id is required".into()));
        assert!(
            full.starts_with(&why) && full.ends_with(": An app id is required"),
            "{full}"
        );
        assert_eq!(with_cause(why.clone(), None), why);
        let (m, tx) = ChannelMonitor::new();
        let mut poll = user_monitor(m);
        tx.send(monitor::Signal::Stop).unwrap();
        let events = poll();
        assert_eq!(events.len(), 2, "a stop reaches the session as Esc twice");
        assert!(poll().is_empty());
        #[cfg(not(target_os = "linux"))]
        assert!(real_backends(Mode::Drive, None).err().unwrap().contains("Linux only"));
    }

    #[cfg(all(target_os = "linux", feature = "pipewire"))]
    #[test]
    fn a_pipewire_build_does_not_refuse_wayland() {
        assert!(linux::require_pipewire().is_ok());
    }

    #[test]
    fn a_session_with_a_stop_monitor_keeps_running() {
        use freefall_client_core::safety::Decision;
        use freefall_client_core::transport::{Transport, mem_pair};
        use freefall_client_core::{Client, ClientConfig};
        use std::time::Duration;

        for mode in [Mode::Drive, Mode::Background] {
            let (client_end, mut brain) = mem_pair();
            let created = r#"{"type":"session.created","id":"e","session":"s_1","ts":1.0,"data":{"session":"s_1","brain":"freefall/0.2"}}"#;
            brain.send_text(created.into()).unwrap();
            let mut cfg = ClientConfig::new(CLIENT_NAME);
            cfg.mode = mode;
            let mut c = Client::new(cfg, client_end, fakes::backends(None).0);
            let (m, _tx) = ChannelMonitor::new();
            c.set_user_monitor(user_monitor(require_monitor(mode, Some(m)).unwrap()));
            c.start(Duration::from_secs(1)).unwrap();
            for frame in 1..=3 {
                assert_eq!(
                    c.poll_user().unwrap(),
                    Decision::Ignore,
                    "{} poll {frame}",
                    mode.as_str()
                );
                assert!(c.capture_once().unwrap(), "{} frame {frame} sent", mode.as_str());
            }
            assert!(!c.stopped());
        }
    }

    #[test]
    fn wayland_refuses_private_drive_while_allowing_background_fullscreen_and_x11() {
        use crate::display::DisplayServer;

        assert!(check_private_drive_policy(DisplayServer::Wayland, Mode::Drive, Some("gedit")).is_err());
        assert!(check_private_drive_policy(DisplayServer::Wayland, Mode::Background, Some("gedit")).is_ok());
        assert!(check_private_drive_policy(DisplayServer::Wayland, Mode::Drive, None).is_ok());
        assert!(check_private_drive_policy(DisplayServer::X11, Mode::Drive, Some("gedit")).is_ok());
        assert!(check_private_drive_policy(DisplayServer::X11, Mode::Background, Some("gedit")).is_ok());
    }
}
