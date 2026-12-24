//! End to end on a real Windows desktop (the windows-latest runner): the real
//! backends against the Win32 fixture app and the real brain with a scripted
//! fake model. Private mode, background mode: the client reads the fixture's
//! UI Automation tree, the scripted planner types into the Name field and
//! presses the button by element number, and the fixture reports the press.
//! Also: a full-screen frame, and the hooks seeing Esc twice.
//!
//! These inject input and capture the screen, so they only run when
//! FREEFALL_WINDOWS_E2E=1 (CI sets it); elsewhere they return at once. With
//! it set, the Private-mode test needs FREEFALL_PYTHON pointing at a Python
//! with the brain installed, and fails without it rather than skipping.
#![cfg(windows)]

use std::cell::RefCell;
use std::io::{BufRead, BufReader};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::rc::Rc;
use std::sync::mpsc::{Receiver, channel};
use std::time::{Duration, Instant};

use freefall_client_core::backend::{Accessibility, AxAction, Capture, Frame};
use freefall_client_core::privacy::{self, AxNode, CapturePlan, CaptureScope, TargetBinding, WindowInfo};
use freefall_client_core::protocol::{AxElement, BrainEvent, DisplayInfo, Mode};
use freefall_client_core::safety::{Decision, InputArbiter};
use freefall_client_core::transport::WsTransport;
use freefall_client_core::{Client, ClientConfig};
use freefall_windows::{CLIENT_NAME, win};

const SECRET: &str = "fixture-secret-7f3a";

fn enabled() -> bool {
    if std::env::var("FREEFALL_WINDOWS_E2E").as_deref() != Ok("1") {
        eprintln!("skipped: set FREEFALL_WINDOWS_E2E=1 on a Windows desktop you can give to the test");
        return false;
    }
    true
}

fn repo() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("..").join("..")
}

struct Proc(Child);

impl Drop for Proc {
    fn drop(&mut self) {
        drop(self.0.stdin.take());
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

fn lines(child: &mut Child) -> Receiver<String> {
    let (tx, rx) = channel();
    let out = child.stdout.take().unwrap();
    std::thread::spawn(move || {
        for line in BufReader::new(out).lines().map_while(Result::ok) {
            if tx.send(line).is_err() {
                break;
            }
        }
    });
    rx
}

/// The real brain with the scripted fake model, reading its replies from `script`.
/// Only called once `enabled()`: with FREEFALL_WINDOWS_E2E=1 a missing
/// FREEFALL_PYTHON fails the test, so a CI step without it cannot pass by
/// skipping.
fn brain(script: &PathBuf) -> (Proc, String) {
    let python = std::env::var("FREEFALL_PYTHON")
        .expect("FREEFALL_WINDOWS_E2E=1 needs FREEFALL_PYTHON: a Python with the brain installed");
    let root = repo();
    let data = root.join(".scratch").join("fake-brain-windows");
    std::fs::create_dir_all(&data).unwrap();
    let mut child = Command::new(python)
        .arg(root.join("clients").join("scripts").join("fake_brain.py"))
        .args(["--provider", "fake:scripted", "--data-dir"])
        .arg(&data)
        .current_dir(&root)
        .env("FREEFALL_FAKE_SCRIPT_FILE", script)
        .env_remove("OPENAI_API_KEY")
        .env_remove("ANTHROPIC_API_KEY")
        .env_remove("GEMINI_API_KEY")
        .env_remove("OPENROUTER_API_KEY")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit())
        .spawn()
        .expect("start the fake brain");
    let rx = lines(&mut child);
    let line = rx
        .recv_timeout(Duration::from_secs(30))
        .expect("fake brain printed no port");
    let port = line
        .trim()
        .strip_prefix("PORT ")
        .unwrap_or_else(|| panic!("fake brain said {line:?}"))
        .to_string();
    (Proc(child), format!("ws://127.0.0.1:{port}/v1/session"))
}

struct Fixture {
    _proc: Proc,
    pid: u32,
    out: Receiver<String>,
}

fn fixture() -> Fixture {
    launch_fixture(&[])
}

/// Win32 can give an inactive thread a local focus while UI Automation still
/// reports no keyboard focus. Only these tests need an active fixture window.
fn foreground_fixture(fx: &Fixture, focused_control: Option<i32>) {
    use windows::Win32::UI::WindowsAndMessaging::{
        GUITHREADINFO, GetDlgCtrlID, GetForegroundWindow, GetGUIThreadInfo, SetForegroundWindow,
    };

    let window = win::probe::raw_windows()
        .into_iter()
        .find(|w| w.pid == fx.pid && w.visible && w.class == "FreefallFixture")
        .expect("the test window was not created");
    let root = win::probe::hwnd(window.hwnd);
    // SAFETY: only the fixture launched for this test can be brought forward.
    // Do not try to force activation if Windows denies the request.
    unsafe {
        assert_eq!(win::probe::pid_of(root), fx.pid);
        let activated = GetForegroundWindow() == root || SetForegroundWindow(root).as_bool();
        let deadline = Instant::now() + Duration::from_secs(2);
        loop {
            let mut info = GUITHREADINFO {
                cbSize: size_of::<GUITHREADINFO>() as u32,
                ..Default::default()
            };
            if GetForegroundWindow() == root
                && focused_control.is_none_or(|id| {
                    GetGUIThreadInfo(0, &mut info).is_ok()
                        && info.hwndActive == root
                        && win::probe::pid_of(info.hwndFocus) == fx.pid
                        && GetDlgCtrlID(info.hwndFocus) == id
                })
            {
                return;
            }
            assert!(
                Instant::now() < deadline,
                "fixture did not receive foreground focus (requested={activated}, foreground={}, control={focused_control:?})",
                GetForegroundWindow() == root
            );
            std::thread::sleep(Duration::from_millis(16));
        }
    }
}

fn launch_fixture(args: &[&str]) -> Fixture {
    let mut child = Command::new(env!("CARGO_BIN_EXE_stardive-fixture"))
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()
        .expect("start the fixture");
    let out = lines(&mut child);
    let ready = out.recv_timeout(Duration::from_secs(10)).expect("fixture not ready");
    let pid = ready
        .strip_prefix("ready pid=")
        .and_then(|p| p.parse().ok())
        .unwrap_or_else(|| panic!("{ready:?}"));
    Fixture {
        _proc: Proc(child),
        pid,
        out,
    }
}

/// Records every tree the real backend returns.
struct RecordingAx {
    inner: Box<dyn Accessibility>,
    trees: Rc<RefCell<Vec<Vec<AxNode>>>>,
    reads: Rc<RefCell<Vec<TargetBinding>>>,
}

impl Accessibility for RecordingAx {
    fn tree(&mut self, target: TargetBinding, region: [f64; 4], frame: [u32; 2]) -> Result<Vec<AxNode>, String> {
        self.reads.borrow_mut().push(target);
        let t = self.inner.tree(target, region, frame)?;
        self.trees.borrow_mut().push(t.clone());
        Ok(t)
    }
    fn act(&mut self, target: TargetBinding, element: &AxElement, action: &AxAction) -> Result<&'static str, String> {
        self.inner.act(target, element, action)
    }
}

/// Owner, width and height of one captured frame.
type FrameRecord = (Option<TargetBinding>, u32, u32);

/// Records the owner and size of every frame.
struct RecordingCapture {
    inner: Box<dyn Capture>,
    frames: Rc<RefCell<Vec<FrameRecord>>>,
}

impl Capture for RecordingCapture {
    fn displays(&self) -> Vec<DisplayInfo> {
        self.inner.displays()
    }
    fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
        self.inner.display_bounds(display)
    }
    fn windows(&self) -> Vec<WindowInfo> {
        self.inner.windows()
    }
    fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String> {
        let f = self.inner.grab(display, plan)?;
        assert_eq!(&f.jpeg[..2], &[0xFF, 0xD8], "a JPEG");
        self.frames.borrow_mut().push((f.owner, f.width, f.height));
        Ok(f)
    }
}

fn values(nodes: &[AxNode], out: &mut Vec<String>) {
    for n in nodes {
        out.extend(n.value.clone());
        out.extend(n.title.clone());
        out.extend(n.label.clone());
        values(&n.children, out);
    }
}

#[test]
fn private_background_session_types_and_presses_through_ui_automation() {
    if !enabled() {
        return;
    }
    let script = repo().join(".scratch").join("windows-e2e-script.txt");
    std::fs::create_dir_all(script.parent().unwrap()).unwrap();
    std::fs::write(&script, "done \"nothing yet\"\n").unwrap();
    let (_brain, url) = brain(&script);
    let _com_apartment = win::init().unwrap();
    let fx = fixture();

    let deadline = Instant::now() + Duration::from_secs(10);
    let target = loop {
        match win::find_target("stardive-fixture") {
            Ok(t) => break t,
            Err(e) if Instant::now() > deadline => panic!("{e}"),
            Err(_) => std::thread::sleep(Duration::from_millis(100)),
        }
    };
    assert_eq!(target.pid, fx.pid);

    // A Background session: focus-stealing UIA actions are refused (#747);
    // typing (SetValue) and pressing (Invoke) still run.
    let mut b = win::backends(Some(target), true).unwrap();
    let trees = Rc::new(RefCell::new(Vec::new()));
    let reads = Rc::new(RefCell::new(Vec::new()));
    let frames = Rc::new(RefCell::new(Vec::new()));
    b.ax = Box::new(RecordingAx {
        inner: b.ax,
        trees: trees.clone(),
        reads: reads.clone(),
    });
    b.capture = Box::new(RecordingCapture {
        inner: b.capture,
        frames: frames.clone(),
    });

    let mut cfg = ClientConfig::new(CLIENT_NAME);
    cfg.mode = Mode::Background;
    cfg.scope = CaptureScope::Private {
        display: 1,
        binding: target,
        name: "stardive-fixture".into(),
    };
    assert_eq!(cfg.platform.as_deref(), Some("windows"));
    let t = WsTransport::connect(&url, Duration::from_secs(5)).unwrap();
    let mut c = Client::new(cfg, t, b);
    c.start(Duration::from_secs(10)).unwrap();
    assert!(c.capture_once().unwrap(), "first Private-mode frame: {:?}", c.log);

    // Number the elements exactly as the client did, then script the planner.
    let (owner, w, h) = *frames.borrow().last().unwrap();
    assert_eq!(owner, Some(target), "Private-mode frames come from the target only");
    let tree = trees.borrow().last().unwrap().clone();
    let (table, _) = privacy::element_table(&tree, target, [w, h]);
    let field = table
        .iter()
        .find(|e| e.role == "field")
        .unwrap_or_else(|| panic!("no field in {table:?}"));
    let button = table
        .iter()
        .find(|e| e.title.as_deref() == Some("Press me"))
        .unwrap_or_else(|| panic!("no button in {table:?}"));
    assert_eq!(
        table.iter().filter(|e| e.role == "field").count(),
        1,
        "the password field is never listed: {table:?}"
    );
    std::fs::write(
        &script,
        format!(
            "type #{} \"hello from freefall\"\npress #{}\ndone \"typed and pressed\"\n",
            field.n.unwrap(),
            button.n.unwrap()
        ),
    )
    .unwrap();

    c.send_text("fill in the name and press the button").unwrap();
    let deadline = Instant::now() + Duration::from_secs(40);
    let mut last = Instant::now();
    loop {
        assert!(
            Instant::now() < deadline,
            "task did not finish: {:?} {:?}",
            c.results,
            c.log
        );
        if let Some(BrainEvent::TaskUpdated(t)) = c.pump(Duration::from_millis(100)).unwrap()
            && t.state == "done"
        {
            break;
        }
        if last.elapsed() > Duration::from_millis(500) {
            c.capture_once().unwrap();
            last = Instant::now();
        }
    }
    let via: Vec<String> = c
        .results
        .iter()
        .map(|r| r.observed.as_ref().map(|o| o["via"].to_string()).unwrap_or_default())
        .collect();
    assert!(c.results.iter().all(|r| r.ok), "{:?}", c.results);
    assert!(via.iter().any(|v| v.contains("ax-value")), "{via:?}");
    assert!(via.iter().any(|v| v.contains("ax-press")), "{via:?}");
    let pressed = fx
        .out
        .recv_timeout(Duration::from_secs(5))
        .expect("the fixture saw no press");
    assert_eq!(pressed, "pressed name=hello from freefall");

    // Privacy: the secret never left the client, nothing else was read.
    let mut seen = Vec::new();
    for t in trees.borrow().iter() {
        values(t, &mut seen);
    }
    assert!(
        !seen.iter().any(|v| v.contains(SECRET)),
        "the password field was read: {seen:?}"
    );
    assert!(reads.borrow().iter().all(|r| *r == target));
    assert!(frames.borrow().iter().all(|(o, _, _)| *o == Some(target)));
}

#[test]
fn full_screen_capture_sends_the_primary_display() {
    if !enabled() {
        return;
    }
    // Each step is logged first, so a crash in native code names its call.
    eprintln!("capture e2e: backends");
    let _com_apartment = win::init().unwrap();
    let mut b = win::backends(None, false).unwrap();
    let bounds = b.capture.display_bounds(1).unwrap();
    eprintln!("capture e2e: display 1 is {bounds:?}, grabbing");
    let plan = privacy::plan_capture(&CaptureScope::FullScreen { display: 1 }, bounds, &[]).unwrap();
    let f = b.capture.grab(1, &plan).unwrap();
    eprintln!("capture e2e: frame {}x{}", f.width, f.height);
    assert_eq!(&f.jpeg[..2], &[0xFF, 0xD8]);
    assert_eq!(f.owner, None);
    assert!(f.width as f64 <= bounds[2] && f.width <= 1920 && f.height > 0);
}

/// Use the real full-screen mapping and both input paths. The frame stays in
/// memory. Only the test fixture's Name field and button may receive input.
#[test]
#[ignore = "starts Calculator on the selected display, verifies real foreground and only reads its buttons"]
fn activate_windows_calculator() {
    use windows::Win32::UI::WindowsAndMessaging::GetForegroundWindow;
    assert!(std::env::var_os("STARDIVE_DISPLAY").is_some());
    let _com = win::init().unwrap();
    let mut b = win::backends(None, false).unwrap();
    let display = b
        .capture
        .displays()
        .into_iter()
        .find(|d| d.origin == [0., 0.])
        .unwrap()
        .id;
    let region = b.capture.display_bounds(display).unwrap();
    b.input.open_app("计算器").unwrap();
    for _ in 0..20 {
        // SAFETY: foreground read-only query. Never inspect any other app.
        let front = unsafe { GetForegroundWindow() };
        let pid = win::probe::owner_of(front).0;
        if win::probe::image_path(pid).is_some_and(|p| p.to_ascii_lowercase().ends_with("\\calculatorapp.exe")) {
            let info = b.ax.inspect(None, region, [1280, 720]).unwrap();
            if info
                .elements
                .iter()
                .any(|e| e.role == "button" && e.title.as_deref().is_some_and(|s| matches!(s, "七" | "7" | "Seven")))
            {
                assert!(info.elements.iter().all(|e| e.n.is_none() && e.value.is_none()));
                eprintln!("activation verified: CalculatorApp in foreground with visible numeral 7");
                return;
            }
        }
        std::thread::sleep(Duration::from_millis(150));
    }
    panic!("no foreground calculator button proof");
}

#[test]
#[ignore = "read-only inspection of a running Windows Calculator"]
fn calculator_window_controls() {
    let _com = win::init().unwrap();
    let target = win::find_target("CalculatorApp.exe")
        .map_err(|_| "calculator unavailable")
        .unwrap();
    let mut b = win::backends(Some(target), false).unwrap();
    let display = b
        .capture
        .displays()
        .into_iter()
        .find(|d| d.origin == [0., 0.])
        .unwrap()
        .id;
    let region = b.capture.display_bounds(display).unwrap();
    for _ in 0..2 {
        let info = b.ax.inspect(Some(target), region, [1280, 720]).unwrap();
        eprintln!(
            "windows={} controls={} buttons={}",
            info.windows.len(),
            info.elements.len(),
            info.elements.iter().filter(|e| e.role == "button").count()
        );
        assert_eq!(info.windows.len(), 1);
        assert!(info.elements.iter().any(|e| e.id.as_deref() == Some("num7Button")));
        assert!(info.elements.iter().any(|e| e.id.as_deref() == Some("equalButton")));
    }
}

#[test]
#[ignore = "only on a dedicated blank Calculator window with explicit test inputs"]
fn calculator_native_result() {
    use freefall_client_core::{lines, plan};
    let _com = win::init().unwrap();
    let target = win::find_target("CalculatorApp.exe")
        .map_err(|_| "calculator unavailable")
        .unwrap();
    let mut b = win::backends(Some(target), true).unwrap();
    let display = b
        .capture
        .displays()
        .into_iter()
        .find(|d| d.origin == [0., 0.])
        .unwrap()
        .id;
    let region = b.capture.display_bounds(display).unwrap();
    let frame = [region[2] as u32, region[3] as u32];
    let mapping = plan::Mapping { region, frame };
    let sequence = std::env::var("STARDIVE_CALC_CASE").unwrap();
    let expected = match sequence.as_str() {
        "C23+19=" => "42",
        "C16+21=" => "37",
        _ => panic!("unsupported test case"),
    };
    for key in sequence.chars() {
        let id = match key {
            'C' => "clearButton".into(),
            '+' => "plusButton".into(),
            '=' => "equalButton".into(),
            digit => format!("num{digit}Button"),
        };
        let info = b.ax.inspect(Some(target), region, frame).unwrap();
        assert_eq!(info.windows.len(), 1);
        let mut buttons = info
            .elements
            .iter()
            .filter(|e| e.id.as_ref() == Some(&id) && e.role == "button");
        let item = buttons.next().expect("missing calculator button");
        assert!(buttons.next().is_none());
        let line = lines::parse(&format!("click {} {}", item.x + item.w / 2, item.y + item.h / 2)).unwrap();
        let via = b
            .input
            .post(&plan::plan(&line, &mapping).unwrap(), Mode::Background, Some(target))
            .unwrap();
        eprintln!("calculator button={key} channel={via}");
        assert_eq!(via, "ax-press");
        std::thread::sleep(Duration::from_millis(150));
    }
    let mut verified = false;
    for _ in 0..8 {
        let info = b.ax.inspect(Some(target), region, frame).unwrap();
        if info.elements.iter().any(|e| {
            e.id.as_deref() == Some("CalculatorResults")
                && e.title
                    .as_ref()
                    .is_some_and(|t| t.split_whitespace().last() == Some(expected))
        }) {
            verified = true;
            break;
        }
        std::thread::sleep(Duration::from_millis(120));
    }
    assert!(verified, "result not observed");
    eprintln!("verified CalculatorResults={expected}");
}

#[test]
fn guarded_arrow_requires_non_editable_focus() {
    if !enabled() {
        return;
    }
    use freefall_client_core::{lines, plan};
    let _com = win::init().unwrap();
    for flag in ["--arrow-button", "--arrow-edit", "--arrow-button", "--arrow-edit"] {
        let fx = launch_fixture(&[flag]);
        let target = TargetBinding {
            pid: fx.pid,
            start_time: win::probe::start_time(fx.pid).unwrap(),
        };
        let mut b = win::backends(Some(target), true).unwrap();
        let region = b.capture.display_bounds(1).unwrap();
        let keys = plan::plan(
            &lines::parse("press right").unwrap(),
            &plan::Mapping {
                region,
                frame: [1280, 720],
            },
        )
        .unwrap();
        foreground_fixture(&fx, Some(if flag == "--arrow-button" { 3 } else { 1 }));
        b.input.observe_receiver(target, region);
        let reply = b.input.guarded_arrow(&keys, target);
        eprintln!("receiver={flag} result={reply:?}");
        if flag == "--arrow-button" {
            assert!(reply.is_ok());
            assert_eq!(fx.out.recv_timeout(Duration::from_secs(1)).unwrap(), "arrow right");
            assert!(
                b.input.guarded_arrow(&keys, target).is_err(),
                "proof cannot be replayed"
            );
        } else {
            assert!(reply.is_err());
        }
        assert!(fx.out.recv_timeout(Duration::from_millis(80)).is_err());
    }
}

#[test]
fn inspect_visible_native_controls() {
    if !enabled() {
        return;
    }
    let _com = win::init().unwrap();
    let mut b = win::backends(None, false).unwrap();
    let display = b
        .capture
        .displays()
        .into_iter()
        .find(|d| d.origin == [0., 0.])
        .unwrap()
        .id;
    let region = b.capture.display_bounds(display).unwrap();
    for _ in 0..2 {
        let fx = fixture();
        let target = TargetBinding {
            pid: fx.pid,
            start_time: win::probe::start_time(fx.pid).unwrap(),
        };
        for scope in [Some(target), None] {
            if scope.is_none() {
                foreground_fixture(&fx, None);
                let foreground = unsafe { windows::Win32::UI::WindowsAndMessaging::GetForegroundWindow() };
                assert_eq!(win::probe::pid_of(foreground), fx.pid, "fixture not foreground");
            }
            let info = b.ax.inspect(scope, region, [1280, 720]).unwrap();
            assert_eq!(info.windows.len(), 1);
            assert!(
                info.elements
                    .iter()
                    .any(|e| e.title.as_deref() == Some("Press me") && e.role == "button")
            );
            assert!(!format!("{:?}", info.elements).contains(SECRET));
            if scope.is_none() {
                assert!(info.elements.iter().all(|e| e.value.is_none() && e.n.is_none()));
            }
            eprintln!(
                "native inspect bound={} controls={} secret=false",
                scope.is_some(),
                info.elements.len()
            );
        }
    }
}

#[test]
fn whole_screen_fixture_clicks() {
    use freefall_client_core::{lines, plan};
    use windows::Win32::Foundation::POINT;
    use windows::Win32::UI::WindowsAndMessaging::{
        GUITHREADINFO, GetCursorPos, GetDlgCtrlID, GetForegroundWindow, GetGUIThreadInfo, GetWindowThreadProcessId,
        SetCursorPos, WindowFromPoint,
    };
    if !enabled() || std::env::var("STARDIVE_FIXTURE_SCREEN").as_deref() != Ok("1") {
        return;
    }
    let _com = win::init().unwrap();
    let mut b = win::backends(None, false).unwrap();
    let display = b
        .capture
        .displays()
        .into_iter()
        .find(|d| d.origin == [0., 0.])
        .unwrap()
        .id;
    let region = b.capture.display_bounds(display).unwrap();
    let fx = launch_fixture(&["--fullscreen-fixture"]);
    std::thread::sleep(Duration::from_millis(350));
    let scope = CaptureScope::FullScreen { display };
    let capture = privacy::plan_capture(&scope, region, &[]).unwrap();
    let frame = b.capture.grab(display, &capture).unwrap();
    assert!(frame.owner.is_none() && frame.jpeg.starts_with(&[0xff, 0xd8]));
    let mapping = plan::Mapping {
        region,
        frame: [frame.width, frame.height],
    };
    eprintln!("display={display} frame={:?} region={region:?}", mapping.frame);
    drop(frame);
    let px = (170. * mapping.frame[0] as f64 / region[2]) as i64;
    let py = (127. * mapping.frame[1] as f64 / region[3]) as i64;
    let events = plan::plan(&lines::parse(&format!("click {px} {py}")).unwrap(), &mapping).unwrap();
    let (x, y) = mapping.to_global(px, py).unwrap();
    let at = POINT {
        x: x.floor() as i32,
        y: y.floor() as i32,
    };
    let mut original = POINT::default();
    // SAFETY: the output pointer lives until the call returns.
    unsafe { GetCursorPos(&mut original).unwrap() };
    let field_y = (25. * mapping.frame[1] as f64 / region[3]) as i64;
    let focus = plan::plan(&lines::parse(&format!("click {px} {field_y}")).unwrap(), &mapping).unwrap();
    let field = POINT {
        x: at.x,
        y: mapping.to_global(px, field_y).unwrap().1.floor() as i32,
    };
    let checked_child = |point, expected| {
        let mut pid = 0;
        // SAFETY: queries on the child window under the mapped point.
        unsafe {
            let child = WindowFromPoint(point);
            let thread = GetWindowThreadProcessId(child, Some(&mut pid));
            assert_eq!((pid, GetDlgCtrlID(child)), (fx.pid, expected), "test window obscured");
            (child, thread)
        }
    };
    let mut expected = String::from("pressed name=");
    for (mode, word) in [(Mode::Background, "甲"), (Mode::Drive, "乙")] {
        let (edit, thread) = checked_child(field, 1);
        b.input.post(&focus, mode, None).unwrap();
        std::thread::sleep(Duration::from_millis(100));
        let mut gui = GUITHREADINFO {
            cbSize: std::mem::size_of::<GUITHREADINFO>() as u32,
            ..Default::default()
        };
        // SAFETY: query the test thread and verify focus before typing.
        unsafe {
            GetGUIThreadInfo(thread, &mut gui).unwrap();
            assert_eq!(gui.hwndFocus, edit, "fixture edit lost focus");
            if mode == Mode::Drive {
                assert_eq!(GetWindowThreadProcessId(GetForegroundWindow(), None), thread);
            }
        }
        let typing = plan::plan(&lines::parse(&format!("type \"{word}\"")).unwrap(), &mapping).unwrap();
        b.input.post(&typing, mode, None).unwrap();
        expected.push_str(word);
        checked_child(at, 3);
        let via = b.input.post(&events, mode, None).unwrap();
        assert_eq!(fx.out.recv_timeout(Duration::from_secs(2)).unwrap(), expected);
        eprintln!("{mode:?} via {via}: fixture confirmed Unicode input and button press");
        if mode == Mode::Drive {
            let mut actual = POINT::default();
            // SAFETY: read the physical position after the target independently acknowledged the button.
            unsafe { windows::Win32::UI::WindowsAndMessaging::GetPhysicalCursorPos(&mut actual).unwrap() };
            let error = (actual.x - at.x, actual.y - at.y);
            eprintln!("physical hotspot error={error:?}");
            assert_eq!(error, (0, 0));
        }
        assert!(b.input.held().is_empty());
        let after = b.capture.grab(display, &capture).unwrap();
        assert_eq!([after.width, after.height], mapping.frame);
    }
    // A real overlapping process must not receive events intended for the obscured window.
    let bound = TargetBinding {
        pid: fx.pid,
        start_time: win::probe::start_time(fx.pid).unwrap(),
    };
    let cover = launch_fixture(&["--fullscreen-fixture"]);
    std::thread::sleep(Duration::from_millis(300));
    let mut top = 0;
    // SAFETY: read-only hit-test, both windows belong to this test.
    unsafe { GetWindowThreadProcessId(WindowFromPoint(at), Some(&mut top)) };
    assert_eq!(top, cover.pid);
    assert!(
        b.input
            .post(&events, Mode::Background, Some(bound))
            .unwrap_err()
            .starts_with("off_target_window")
    );
    assert!(cover.out.recv_timeout(Duration::from_millis(100)).is_err());
    assert!(fx.out.recv_timeout(Duration::from_millis(100)).is_err());
    eprintln!("occluded receiver rejected, no button event in either fixture");
    drop(cover);
    // SAFETY: restore only if the user has not moved away from the test button.
    unsafe {
        let mut now = POINT::default();
        GetCursorPos(&mut now).unwrap();
        if (now.x - at.x).abs() <= 1 && (now.y - at.y).abs() <= 1 {
            SetCursorPos(original.x, original.y).unwrap();
        }
    }
}

/// Opening capture on a second thread must not fault: each thread has its own
/// apartment, and the WinRT statics must be activated per call, not through a
/// process-wide cache that holds a pointer one apartment owns. (Regression:
/// `GraphicsCaptureSession::IsSupported()` crashed with c0000005 on the second
/// thread on Windows 11 26200.)
#[test]
fn capture_opens_on_a_second_thread() {
    if !enabled() {
        return;
    }
    let open = || {
        std::thread::spawn(|| {
            let _com_apartment = win::init().unwrap();
            win::backends(None, false).map(|_| ()).unwrap();
        })
    };
    open().join().unwrap();
    open().join().unwrap();
}

#[test]
fn the_hooks_see_the_users_escape_twice_and_ignore_the_agents() {
    if !enabled() {
        return;
    }
    use windows::Win32::UI::Input::KeyboardAndMouse::{
        INPUT, INPUT_0, INPUT_KEYBOARD, KEYBD_EVENT_FLAGS, KEYBDINPUT, KEYEVENTF_KEYUP, SendInput, VK_ESCAPE,
    };
    let monitor = win::monitor::Monitor::start().unwrap();
    let esc = |extra: usize| {
        let key = |flags| INPUT {
            r#type: INPUT_KEYBOARD,
            Anonymous: INPUT_0 {
                ki: KEYBDINPUT {
                    wVk: VK_ESCAPE,
                    wScan: 0,
                    dwFlags: flags,
                    time: 0,
                    dwExtraInfo: extra,
                },
            },
        };
        let inputs = [key(KEYBD_EVENT_FLAGS(0)), key(KEYEVENTF_KEYUP)];
        // SAFETY: two initialized keyboard records.
        unsafe { SendInput(&inputs, size_of::<INPUT>() as i32) };
        std::thread::sleep(Duration::from_millis(50));
    };
    // The agent's own Esc (tagged) twice: ignored.
    esc(freefall_windows::keys::EXTRA_INFO);
    esc(freefall_windows::keys::EXTRA_INFO);
    std::thread::sleep(Duration::from_millis(200));
    let mut a = InputArbiter::new();
    let decisions: Vec<Decision> = monitor.drain().into_iter().map(|e| a.observe(e, true)).collect();
    assert!(!decisions.is_empty(), "the hooks saw nothing");
    assert!(decisions.iter().all(|d| *d == Decision::Ignore), "{decisions:?}");
    // The same keys untagged (as if the user pressed them): Esc twice stops everything.
    esc(0);
    esc(0);
    std::thread::sleep(Duration::from_millis(200));
    let decisions: Vec<Decision> = monitor.drain().into_iter().map(|e| a.observe(e, true)).collect();
    assert!(decisions.contains(&Decision::KillAll), "{decisions:?}");
}

/// Drive mode is not reachable from the binary yet (runner.rs refuses it);
/// this drives the real input backend directly on the runner's desktop.
#[test]
fn drive_holds_are_tracked_released_and_kept_on_the_target() {
    if !enabled() {
        return;
    }
    use freefall_client_core::plan::PlannedEvent;
    use windows::Win32::UI::Input::KeyboardAndMouse::GetAsyncKeyState;
    let _com_apartment = win::init().unwrap();
    let fx = fixture();
    let deadline = Instant::now() + Duration::from_secs(10);
    let target = loop {
        match win::find_target("stardive-fixture") {
            Ok(t) => break t,
            Err(e) if Instant::now() > deadline => panic!("{e}"),
            Err(_) => std::thread::sleep(Duration::from_millis(100)),
        }
    };
    assert_eq!(target.pid, fx.pid);
    let mut b = win::backends(Some(target), false).unwrap();
    // SAFETY: reads key state only.
    let lshift_down = || unsafe { GetAsyncKeyState(0xA0) } < 0;

    // Full screen drive: hold shift, then a second post is not blocked by
    // the agent's own shift (the modifier guard leaves it out).
    let hold = [PlannedEvent::KeyDown { key: "shift".into() }];
    assert_eq!(b.input.post(&hold, Mode::Drive, None).unwrap(), "hid-events");
    assert!(lshift_down());
    assert_eq!(b.input.held(), ["shift"]);
    assert!(
        b.input
            .post(&[PlannedEvent::Sleep { ms: 1 }], Mode::Drive, None)
            .is_ok(),
        "own hold is not the user's"
    );
    // Esc twice, takeover and exit all go through release_all.
    assert_eq!(b.input.release_all().unwrap(), ["shift"]);
    assert!(!lshift_down(), "shift is up again");
    assert!(b.input.held().is_empty());

    // Private mode drive: a point far outside the fixture's window is refused
    // before anything is sent (the fixture sits at 120,120, 440x200).
    let away = [
        PlannedEvent::MouseMove { x: 5.0, y: 5.0 },
        PlannedEvent::MouseDown {
            button: freefall_client_core::lines::Button::Left,
        },
    ];
    assert!(
        b.input
            .post(&away, Mode::Drive, Some(target))
            .unwrap_err()
            .contains("off_target_window")
    );
    assert!(b.input.held().is_empty(), "nothing went down");
}

#[test]
#[ignore = "real Windows desktop latency and frame benchmark"]
fn benchmark_frame_edge_placement_and_change_detection() {
    use freefall_windows::{frame, win::jpeg::Jpeg, winlist};
    use windows::Win32::UI::WindowsAndMessaging::{GetForegroundWindow, SW_MINIMIZE, ShowWindowAsync};

    let _com = win::init().unwrap();

    // 1. Compare 1920 vs 1280 downscale + WIC JPEG encode on a real 1920x1080 BGRA frame.
    let mut b_screen = win::backends(None, false).unwrap();
    let bounds = b_screen.capture.display_bounds(1).unwrap();
    let plan = CapturePlan {
        region: bounds,
        keep: None,
        windows: None,
    };
    let t_grab = Instant::now();
    let f1280 = b_screen.capture.grab(1, &plan).unwrap();
    let grab_ms = t_grab.elapsed().as_secs_f64() * 1000.0;
    assert_eq!(frame::MAX_EDGE, 1280);
    assert!(f1280.width.max(f1280.height) <= 1280);

    // Build a realistic patterned 1920x1080 image to measure exact fit+JPEG encode 1920 vs 1280.
    let mut src = frame::Bgra::black(1920, 1080);
    for y in 0..1080usize {
        for x in 0..1920usize {
            let i = (y * 1920 + x) * 4;
            src.data[i] = ((x * 7 + y * 3) & 255) as u8;
            src.data[i + 1] = ((x * 3 + y * 11) & 255) as u8;
            src.data[i + 2] = (((x ^ y) * 5) & 255) as u8;
        }
    }
    let enc = Jpeg::new().unwrap();
    let mut t1920_ms = 0.0;
    let mut t1280_ms = 0.0;
    let mut bytes_1920 = 0usize;
    let mut bytes_1280 = 0usize;
    for _ in 0..5 {
        let s = Instant::now();
        let fitted = frame::fit(src.clone(), 1920);
        let j = enc.encode(&fitted).unwrap();
        t1920_ms += s.elapsed().as_secs_f64() * 1000.0;
        bytes_1920 = j.len();

        let s = Instant::now();
        let fitted = frame::fit(src.clone(), 1280);
        let j = enc.encode(&fitted).unwrap();
        t1280_ms += s.elapsed().as_secs_f64() * 1000.0;
        bytes_1280 = j.len();
    }
    eprintln!(
        "BENCH_FRAME live_frame={}x{} live_jpeg_kb={:.1} live_grab_ms={:.2} | 1920_encode_ms={:.2} ({:.1} KB) -> 1280_encode_ms={:.2} ({:.1} KB)",
        f1280.width,
        f1280.height,
        f1280.jpeg.len() as f64 / 1024.0,
        grab_ms,
        t1920_ms / 5.0,
        bytes_1920 as f64 / 1024.0,
        t1280_ms / 5.0,
        bytes_1280 as f64 / 1024.0,
    );

    // 2. Local window placement check (< 1 ms) + minimize/restore + WGC change detection on real fixture.
    let fx = launch_fixture(&[]);
    let deadline = Instant::now() + Duration::from_secs(5);
    let target = loop {
        match win::find_target("stardive-fixture") {
            Ok(t) => break t,
            Err(e) if Instant::now() > deadline => panic!("{e}"),
            Err(_) => std::thread::sleep(Duration::from_millis(50)),
        }
    };
    let mut front_us = 0.0;
    for _ in 0..10 {
        let s = Instant::now();
        let _ = win::probe::frontmost();
        front_us += s.elapsed().as_secs_f64() * 1_000_000.0;
    }
    let s = Instant::now();
    let raws = win::probe::raw_windows();
    let fg = unsafe { GetForegroundWindow() }.0 as isize;
    let memo = win::probe::memo_start_time();
    let placement_before = winlist::classify_placement(&raws, target, fg, &memo);
    let placement_ms = s.elapsed().as_secs_f64() * 1000.0;

    // Minimize the fixture, verify Minimized state, then restore via prepare_target (Drive mode).
    let fx_hwnd = raws
        .iter()
        .find(|w| w.pid == fx.pid && w.on_screen())
        .map(|w| w.hwnd)
        .unwrap();
    unsafe {
        let _ = ShowWindowAsync(win::probe::hwnd(fx_hwnd), SW_MINIMIZE);
    }
    std::thread::sleep(Duration::from_millis(150));
    let raws_min = win::probe::raw_windows();
    let fg_min = unsafe { GetForegroundWindow() }.0 as isize;
    let placement_min = winlist::classify_placement(&raws_min, target, fg_min, &win::probe::memo_start_time());
    assert_eq!(placement_min, winlist::WindowPlacement::Minimized);

    let t_restore = Instant::now();
    let restored = win::prepare_target("stardive-fixture", Some(target), false).unwrap();
    let restore_ms = t_restore.elapsed().as_secs_f64() * 1000.0;
    assert_eq!(restored, target);
    let raws_after = win::probe::raw_windows();
    let fg_after = unsafe { GetForegroundWindow() }.0 as isize;
    let placement_after = winlist::classify_placement(&raws_after, target, fg_after, &win::probe::memo_start_time());

    eprintln!(
        "BENCH_PLACEMENT frontmost_avg_us={:.1} classify_ms={:.2} | before={:?} -> minimized={:?} -> after_drive_prepare={:?} (restore_ms={:.1})",
        front_us / 10.0,
        placement_ms,
        placement_before,
        placement_min,
        placement_after,
        restore_ms,
    );

    // 3. Real WGC change-gated frame detection latency after a UIA SetValue paint.
    let mut b_priv = win::backends(Some(target), true).unwrap();
    let d_bounds = b_priv.capture.display_bounds(1).unwrap();
    let p_plan = privacy::plan_capture(
        &CaptureScope::Private {
            display: 1,
            binding: target,
            name: "stardive-fixture".into(),
        },
        d_bounds,
        &b_priv.capture.windows(),
    )
    .unwrap();
    let first = b_priv.capture.grab(1, &p_plan).unwrap();
    let tree = b_priv
        .ax
        .tree(target, p_plan.region, [first.width, first.height])
        .unwrap();
    let (table, _) = privacy::element_table(&tree, target, [first.width, first.height]);
    let field = table.iter().find(|e| e.role == "field").unwrap();
    // Drain any initial compositor settle frames, then mutate the UI via UIA and time has_pending_frame().
    std::thread::sleep(Duration::from_millis(200));
    let _ = b_priv.capture.grab(1, &p_plan).unwrap();
    let idle_pending = b_priv.capture.has_pending_frame();

    let t_mutate = Instant::now();
    b_priv
        .ax
        .act(target, field, &AxAction::Insert("fast-frame-check".into()))
        .unwrap();
    let mut detected_ms = None;
    let wait_until = Instant::now() + Duration::from_secs(1);
    while Instant::now() < wait_until {
        if b_priv.capture.has_pending_frame() {
            detected_ms = Some(t_mutate.elapsed().as_secs_f64() * 1000.0);
            break;
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    eprintln!(
        "BENCH_CHANGE_GATE idle_pending={} detected_ms={:?} (vs old 1000ms heartbeat)",
        idle_pending, detected_ms
    );
    assert!(!idle_pending, "idle window should not report pending frame");
    assert!(detected_ms.is_some(), "WGC should detect UI paint within 1s");
}
