//! StarDive client for Windows.
//!
//! The session, protocol, safety and privacy rules come from
//! `freefall-client-core`. This crate adds the Windows backends:
//!
//! - capture: Windows.Graphics.Capture. Full screen (the default): one
//!   monitor item. Private mode (opt-in): one item per top-level window of
//!   the bound process (pid plus creation time), composited on black; no
//!   window, no frame ([`frame`], [`winlist`], `win::capture`).
//! - accessibility: UI Automation, one cache request on the target's own
//!   windows; password fields are never read ([`uia`], `win::ax`).
//! - input: UIA patterns (Invoke, Toggle, Select, Value, SetFocus) for
//!   element lines and posted window messages for raw lines in background
//!   mode, never moving the pointer ([`background`]); SendInput tagged with
//!   EVENT_TAG only in drive mode, refused while a modifier is held ([`keys`]).
//! - user monitor: low-level keyboard and mouse hooks; Esc twice stops
//!   everything, user input takes over ([`hooks`], `win::monitor`).
//!
//! Everything that decides something is OS-neutral and tested on any OS.
//! The `win` module only calls the Windows APIs and is compiled on Windows
//! (checked from a Mac with `make check-windows`).

pub mod audio;
pub mod background;
pub mod brain;
#[cfg(any(windows, test))]
mod capture_tiles;
pub mod catalog;
pub mod draw;
pub mod frame;
pub mod hooks;
pub mod keys;
pub mod uia;
pub mod winlist;

#[cfg(windows)]
pub mod win;

use freefall_client_core::consent::Gate;
use freefall_client_core::fakes;
#[cfg(windows)]
use freefall_client_core::privacy::TargetBinding;
use freefall_client_core::runner::{self, Args, FAKE_TARGET, RunHooks};

pub const CLIENT_NAME: &str = concat!(
    "stardive-windows/",
    env!("CARGO_PKG_VERSION_MAJOR"),
    ".",
    env!("CARGO_PKG_VERSION_MINOR")
);

/// Win32 process creation flag allowing third-party user apps to escape
/// StarDive's `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` ChildJob.
pub const CREATE_BREAKAWAY_FROM_JOB: u32 = 0x0100_0000;
/// Win32 `ERROR_ACCESS_DENIED` returned when a nested outer Job disallows breakaway.
pub const ERROR_ACCESS_DENIED: i32 = 5;

/// Attempt to spawn with `base_flags | CREATE_BREAKAWAY_FROM_JOB`, falling back
/// to `base_flags` only when the OS rejects breakaway with `ERROR_ACCESS_DENIED`.
pub fn spawn_breakaway_with<T, F>(base_flags: u32, mut attempt: F) -> std::io::Result<T>
where
    F: FnMut(u32) -> std::io::Result<T>,
{
    match attempt(base_flags | CREATE_BREAKAWAY_FROM_JOB) {
        Err(err) if err.raw_os_error() == Some(ERROR_ACCESS_DENIED) => attempt(base_flags),
        other => other,
    }
}

/// Shown before the first frame: what is shared, with whom, and how to stop.
pub fn disclosure(a: &Args) -> String {
    let what = match &a.private {
        Some(name) => format!("only the windows of {name} (Private mode)"),
        None => "your full screen (selected display)".into(),
    };
    format!(
        "StarDive is sharing {what} with the brain at {} until this run ends. \
         Windows draws a yellow border around what is shared. Press Esc twice to stop everything. \
         Esc twice may not reach StarDive while a window running as administrator has focus; \
         click another window first, or close this terminal to stop.",
        a.brain
    )
}

/// The binary: `--fake` runs the fake backends on any OS; otherwise the real
/// Windows backends (Windows only).
pub fn main() -> i32 {
    let mut args = match runner::args_from_env() {
        Ok(args) => args,
        Err(e) => {
            eprintln!("{e}");
            return 2;
        }
    };
    let island = args.first().is_some_and(|arg| arg == "--island-task");
    let request_background = args.first().is_some_and(|arg| arg == "--desktop-background");
    if args
        .first()
        .is_some_and(|arg| arg == "--desktop-drive" || arg == "--desktop-compose")
    {
        eprintln!("未授权命令行前台操作，请从小岛输入指令。");
        return 2;
    }
    if island || request_background {
        args.remove(0);
    }
    if runner::local_help(&args, "stardive-windows", "Windows", None) {
        return 0;
    }
    let mut a = match runner::parse_cli(&args, "stardive-windows", "Windows", None) {
        Ok(Some(a)) => a,
        Ok(None) => return 0,
        Err(e) => {
            eprintln!("{e}");
            return 2;
        }
    };
    let structured = desktop_launch(&a)
        && !a.fake
        && (a.text.is_some() || island)
        && std::env::var("STARDIVE_RESULT").as_deref() == Ok("1");
    if island {
        let pin = if a.private.is_some() {
            "STARDIVE_BOUND_INSTANCE"
        } else {
            "STARDIVE_DISPLAY"
        };
        let bound = std::env::var(pin).is_ok_and(|v| !v.trim().is_empty());
        let stream = std::io::stdin();
        if !island_task(&mut a, structured, bound, stream.lock()) {
            eprintln!("小岛任务无效或已停止。");
            return 2;
        }
    } else if request_background {
        if !desktop_candidate(&a, desktop_launch(&a)) || a.private.is_some() {
            eprintln!("未授权本次全屏后台操作。");
            return 2;
        }
        a.mode = freefall_client_core::protocol::Mode::Background;
    }
    let print = |line: String| {
        if !structured {
            println!("{line}");
        }
    };
    let result = if a.fake {
        // --fake never starts a brain: it is the Start menu entry's check
        // for one that already answers.
        let backends = fakes::backends(a.private.as_ref().map(|_| FAKE_TARGET)).0;
        runner::run_with_output(CLIENT_NAME, &a, backends, RunHooks::fake(), print).map_err(explain)
    } else {
        run_real(&a, print)
    };
    if structured && let Err(e) = &result {
        let reason = if e.starts_with("monitor:") {
            "monitor"
        } else if e == "selected application changed" || e.contains("no visible window") {
            "target"
        } else if e.starts_with("capture:") || e.contains("(initial capture,") || e == "desktop capture refused" {
            "capture"
        } else {
            "connection"
        };
        println!("SD error {reason}");
    }
    runner::exit_code(result)
}

fn desktop_candidate(a: &Args, owned: bool) -> bool {
    a.text.is_some() && desktop_ready(a, owned)
}

fn desktop_ready(a: &Args, owned: bool) -> bool {
    owned && !a.fake && a.yes && a.stay == 0 && a.private.as_ref().is_none_or(|app| !app.trim().is_empty())
}

/// Read a single submission from the launcher's private pipe. Leave it open
/// for emergency stop. No task text or mode upgrade via command-line flags.
fn island_task(a: &mut Args, owned: bool, bound: bool, input: impl std::io::BufRead) -> bool {
    use freefall_client_core::protocol::Mode;
    use std::io::BufRead;
    if !desktop_ready(a, owned) || a.text.is_some() || !bound || a.seconds != 150 {
        return false;
    }
    let mut line = String::new();
    if input.take(8192).read_line(&mut line).is_err() {
        return false;
    }
    let Some((mode, text)) = line.strip_suffix('\n').and_then(|s| s.split_once('\t')) else {
        return false;
    };
    let Some(mode) = Mode::parse(mode) else { return false };
    if text.trim().is_empty() || text.chars().count() > 2000 || text.chars().any(char::is_control) {
        return false;
    }
    a.mode = mode;
    a.text = Some(text.trim().to_owned());
    true
}

fn desktop_launch(a: &Args) -> bool {
    std::env::var("STARDIVE_DESKTOP_UI").as_deref() == Ok("1")
        && freefall_client_core::owner::from_env(&a.brain).is_some()
}

/// Only full-screen desktop Drive sessions can invoke `win::launch::activate`,
/// so prewarm `shell:AppsFolder` and the default browser only in that scope.
#[cfg(any(windows, test))]
fn should_prewarm_catalog(a: &Args, desktop: bool, has_display: bool) -> bool {
    a.private.is_none() && a.mode == freefall_client_core::protocol::Mode::Drive && desktop && has_display
}

/// A real run, with the bundled brain started first when none listens
/// (public #1213), before anything is shared.
fn run_real(a: &Args, print: impl FnMut(String)) -> Result<(), String> {
    if desktop_launch(a) {
        // A vanished service must never fall back to a different provider.
        return run_owned(a, freefall_client_core::owner::from_env(&a.brain), print);
    }
    let exe = std::env::current_exe().unwrap_or_default();
    let ensured = brain::ensure(&a.brain, &exe, brain::START_WAIT)?;
    let mut started = ensured.started;
    if let Some(b) = &started {
        for note in b.notes() {
            eprintln!("brain: {note}");
        }
    }
    // The brain may listen on the next free port (another program held the asked one).
    let a = &Args {
        brain: ensured.url,
        ..a.clone()
    };
    let result = run_owned(a, ensured.owner_token, print);
    match &mut started {
        Some(b) => result.map_err(|e| match b.exited() {
            Some(why) => format!("{e}\n{why}"),
            None => e,
        }),
        None => result.map_err(explain),
    }
}

fn run_owned(a: &Args, owner_token: Option<String>, print: impl FnMut(String)) -> Result<(), String> {
    // A run without --text or --stay only checks the connection: no capture
    // backend, no input hooks; the fake ones stand in and no frame is sent.
    // It still proves the token of the brain this run started. --stay needs
    // the real ones: a driver reads this client's captures.
    if a.connection_check() {
        let backends = fakes::backends(None).0;
        let hooks = RunHooks {
            owner_token,
            ..RunHooks::fake()
        };
        runner::run_with_output(CLIENT_NAME, a, backends, hooks, print)
    } else {
        real(a, owner_token, print)
    }
}

/// "cannot reach the brain" alone does not say what to do: add how to start
/// one. Only for a brain this run did not start.
pub fn explain(error: String) -> String {
    if error.starts_with("cannot reach the brain:") {
        format!("{error}\n{}", brain::START_HINT)
    } else {
        error
    }
}

#[cfg(windows)]
fn parse_bound_instance() -> Option<TargetBinding> {
    let raw = std::env::var("STARDIVE_BOUND_INSTANCE").ok()?;
    let (pid, start_time) = raw.split_once(',')?;
    Some(TargetBinding {
        pid: pid.parse().ok()?,
        start_time: start_time.parse().ok()?,
    })
}

#[cfg(windows)]
fn real(a: &Args, owner_token: Option<String>, output: impl FnMut(String)) -> Result<(), String> {
    let _com_apartment = win::init()?;
    let expected = if desktop_launch(a) && std::env::var_os("STARDIVE_BOUND_INSTANCE").is_some() {
        Some(parse_bound_instance().ok_or_else(|| "selected application changed".to_string())?)
    } else {
        None
    };
    let background = a.mode == freefall_client_core::protocol::Mode::Background;
    let target = a
        .private
        .as_deref()
        .map(|name| win::prepare_target(name, expected, background))
        .transpose()?;
    // A second instance with the same executable name may have appeared
    // while the user was reviewing the sharing prompt.
    if let Some(binding) = target
        && let Some(expected) = expected
        && expected != binding
    {
        return Err("selected application changed".into());
    }
    let backends = win::backends(target, background)?;
    let run = win::interrupt::InputRun::default();
    let (release, wait) = std::sync::mpsc::channel();
    let stop = {
        let token = run.token.clone();
        let release = release.clone();
        move || {
            if token.stop() {
                let _ = release.send(());
            }
        }
    };
    let monitor = win::monitor::Monitor::start_for_run(background, stop.clone())?;
    if should_prewarm_catalog(a, desktop_launch(a), std::env::var_os("STARDIVE_DISPLAY").is_some()) {
        win::catalog::prewarm_async();
    }
    let (tx, rx) = std::sync::mpsc::channel::<()>();
    if desktop_launch(a) {
        // Closing the launcher's pipe follows the same release path as Esc twice.
        std::thread::spawn(move || {
            let mut line = String::new();
            let _ = std::io::stdin().read_line(&mut line);
            stop();
            win::monitor::pipe_closed();
            let _ = tx.send(());
        });
    }
    let structured = desktop_launch(a) && std::env::var("STARDIVE_RESULT").as_deref() == Ok("1");
    let hooks = RunHooks {
        // Unused without --private (full screen binds nothing).
        target: target.unwrap_or(FAKE_TARGET),
        // The session owns the monitor; the hooks come off when it ends.
        user_events: Box::new(move || {
            let (mut events, lost) = monitor.drain_with_status();
            if structured && lost {
                println!("SD stop monitor");
            }
            if rx.try_recv().is_ok() {
                if structured {
                    println!("SD stop pipe");
                }
                events.extend(hooks::hooks_lost(0.0));
            }
            events
        }),
        // What is shared, printed once the user said yes.
        consent: Some(Gate::terminal(a.yes).sharing(disclosure(a))),
        owner_token,
    };
    std::thread::scope(|scope| {
        let releasing = run.clone();
        scope.spawn(move || {
            let _ = wait.recv();
            if !releasing.release() {
                eprintln!("input release unverified");
            }
        });
        // Wake the scoped helper even if the runner unwinds while a pipe
        // reader still owns a sender.
        struct Finish(std::sync::mpsc::Sender<()>);
        impl Drop for Finish {
            fn drop(&mut self) {
                let _ = self.0.send(());
            }
        }
        let _finish = Finish(release);
        run.scoped(|| runner::run_with_output(CLIENT_NAME, a, backends, hooks, output))
    })
}

#[cfg(not(windows))]
fn real(a: &Args, owner_token: Option<String>, _: impl FnMut(String)) -> Result<(), String> {
    let _ = RunHooks {
        target: FAKE_TARGET,
        user_events: Box::new(Vec::new),
        consent: Some(Gate::terminal(a.yes)),
        owner_token,
    };
    Err("the real Windows backends run on Windows only; use --fake here".into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    #[cfg(windows)]
    #[ignore = "requires an interactive Windows desktop"]
    fn initialize_screen_backend_without_requesting_a_frame() {
        let _apartment = win::init().unwrap();
        let b = win::backends(None, true).unwrap();
        assert!(b.input.screen_background());
        assert!(!b.capture.displays().is_empty());
    }

    #[test]
    fn island_only_accepts_one_bound_submission_from_an_owned_pipe() {
        let args = ["--yes", "--private", "Sample", "--seconds", "150"].map(str::to_string);
        let a = runner::parse_args(&args).unwrap();
        let input = "drive\t查看样例\n".as_bytes();
        assert!(!island_task(&mut a.clone(), false, true, input));
        assert!(!island_task(&mut a.clone(), true, false, input));
        for mut invalid in [
            Args {
                text: Some("prefilled".into()),
                ..a.clone()
            },
            Args { stay: 1, ..a.clone() },
            Args {
                fake: true,
                ..a.clone()
            },
            Args {
                yes: false,
                ..a.clone()
            },
            Args {
                seconds: 300,
                ..a.clone()
            },
        ] {
            assert!(!island_task(&mut invalid, true, true, input));
        }
        for bad in [
            "",
            "drive\t\n",
            "drive\tincomplete",
            "other\tcommand\n",
            "drive\tx\0y\n",
        ] {
            assert!(!island_task(&mut a.clone(), true, true, bad.as_bytes()));
        }
        for app in [None, a.private.clone()] {
            for mode in ["drive", "background"] {
                let mut task = Args {
                    private: app.clone(),
                    ..a.clone()
                };
                let line = format!("{mode}\t查看样例\n");
                assert!(island_task(&mut task, true, true, line.as_bytes()));
                assert_eq!(task.mode.as_str(), mode);
                assert_eq!(task.text.as_deref(), Some("查看样例"));
            }
        }
        for rejected in ["dry-run\t查看样例\n", "guide\t查看样例\n"] {
            assert!(!island_task(&mut a.clone(), true, true, rejected.as_bytes()));
        }
    }

    #[test]
    fn desktop_actions_require_an_owned_task_for_either_scope() {
        let args = ["--yes", "--private", "notepad", "--text", "edit"].map(str::to_string);
        let a = runner::parse_args(&args).unwrap();
        assert!(desktop_candidate(&a, true));
        assert!(!desktop_candidate(&a, false));
        assert!(desktop_candidate(
            &Args {
                private: None,
                ..a.clone()
            },
            true
        ));
        assert!(!desktop_candidate(
            &Args {
                yes: false,
                ..a.clone()
            },
            true
        ));
        assert!(!desktop_candidate(
            &Args {
                text: None,
                ..a.clone()
            },
            true
        ));
        assert!(!desktop_candidate(&Args { fake: true, ..a }, true));
        assert_eq!(
            runner::parse_args(&["--mode".into(), "drive".into()]).unwrap().mode,
            freefall_client_core::protocol::Mode::Drive
        );
    }

    #[test]
    fn client_name_reports_the_package_release() {
        let release = CLIENT_NAME.strip_prefix("stardive-windows/").unwrap();
        assert!(release.split('.').eq(env!("CARGO_PKG_VERSION").split('.').take(2)));
    }

    #[test]
    fn the_disclosure_names_what_is_shared() {
        let full = runner::parse_args(&["--fake".to_string()]).unwrap();
        assert!(disclosure(&full).contains("full screen"));
        assert!(disclosure(&full).contains("Esc twice"));
        assert!(
            disclosure(&full).contains("running as administrator has focus"),
            "the hooks' known gap is said"
        );
        let private = runner::parse_args(&["--private".to_string(), "notepad".to_string()]).unwrap();
        assert!(disclosure(&private).contains("only the windows of notepad"));
    }

    #[test]
    fn a_refused_brain_says_how_to_start_one() {
        let refused = "cannot reach the brain: connection refused (os error 10061)".to_string();
        let explained = explain(refused.clone());
        assert!(explained.starts_with(&refused));
        assert!(explained.contains("stardive-brain.cmd"), "{explained}");
        assert!(explained.contains("stardive serve"), "{explained}");
        assert!(explained.contains("--host ::1 --port"), "{explained}");
        let other = "handshake failed: bad response".to_string();
        assert_eq!(explain(other.clone()), other);
    }

    #[test]
    fn catalog_prewarm_only_runs_for_full_screen_desktop_drive_sessions() {
        use freefall_client_core::protocol::Mode;

        let base = runner::parse_args(&["--yes".into(), "--text".into(), "打开飞书".into()]).unwrap();
        let drive_full = Args {
            mode: Mode::Drive,
            ..base.clone()
        };
        assert!(should_prewarm_catalog(&drive_full, true, true));
        assert!(!should_prewarm_catalog(&drive_full, false, true));
        assert!(!should_prewarm_catalog(&drive_full, true, false));
        assert!(!should_prewarm_catalog(
            &Args {
                private: Some("飞书".into()),
                ..drive_full.clone()
            },
            true,
            true
        ));
        assert!(!should_prewarm_catalog(
            &Args {
                mode: Mode::Background,
                ..base.clone()
            },
            true,
            true
        ));
    }

    #[test]
    fn spawn_breakaway_sets_flag_and_retries_only_on_access_denied() {
        let mut seen = Vec::new();
        let res = spawn_breakaway_with(0x0800_0000, |flags| {
            seen.push(flags);
            Ok("ok")
        });
        assert_eq!(res.unwrap(), "ok");
        assert_eq!(seen, vec![0x0800_0000 | CREATE_BREAKAWAY_FROM_JOB]);

        let mut seen = Vec::new();
        let res = spawn_breakaway_with(0, |flags| {
            seen.push(flags);
            if flags & CREATE_BREAKAWAY_FROM_JOB != 0 {
                Err(std::io::Error::from_raw_os_error(ERROR_ACCESS_DENIED))
            } else {
                Ok("fallback")
            }
        });
        assert_eq!(res.unwrap(), "fallback");
        assert_eq!(seen, vec![CREATE_BREAKAWAY_FROM_JOB, 0]);

        let mut seen = Vec::new();
        let err = spawn_breakaway_with(0, |flags| -> std::io::Result<()> {
            seen.push(flags);
            Err(std::io::Error::from_raw_os_error(2))
        })
        .unwrap_err();
        assert_eq!(err.raw_os_error(), Some(2));
        assert_eq!(seen, vec![CREATE_BREAKAWAY_FROM_JOB]);
    }

    #[test]
    fn real_backends_say_where_they_run() {
        #[cfg(not(windows))]
        assert!(
            real(&runner::parse_args(&[]).unwrap(), None, |_| {})
                .unwrap_err()
                .contains("Windows only")
        );
    }
}
