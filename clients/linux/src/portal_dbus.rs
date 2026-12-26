//! Wayland backends over xdg-desktop-portal (Linux only): ScreenCast capture
//! (frames from PipeWire), RemoteDesktop input for drive mode, and the
//! GlobalShortcuts stop shortcut.
//!
//! Never run on real Linux by its author: cross-checked from macOS. Needs a
//! portal backend (GNOME, KDE, wlroots, Hyprland) and, for frames, the
//! `pipewire` feature.

use std::collections::HashMap;
use std::rc::Rc;
use std::sync::mpsc::{self, RecvTimeoutError, Sender};
use std::time::Duration;

use freefall_client_core::backend::{Capture, Frame, Input};
use freefall_client_core::plan::{Held, PlannedEvent};
use freefall_client_core::privacy::{CapturePlan, TargetBinding, WindowInfo};
use freefall_client_core::protocol::{DisplayInfo, Mode};
use zbus::blocking::{Connection, MessageIterator};
use zbus::proxy::CacheProperties;
use zbus::zvariant::{ObjectPath, OwnedFd, OwnedObjectPath, OwnedValue, Value};

use crate::input::{self, Op};
use crate::keysyms;
use crate::monitor;
use crate::pixels::{self, Canvas, PixelFormat};
use crate::portal::{self, DESTINATION, OBJECT, Stream};

fn e<E: std::fmt::Display>(err: E) -> String {
    format!("portal: {err}")
}

type Options<'a> = HashMap<&'a str, Value<'a>>;

/// One portal session on the session bus (closed when dropped).
pub struct Portal {
    conn: Connection,
    tokens: u32,
}

/// A portal method call itself (not the user's answer) must not hang.
const CALL_TIMEOUT: Duration = Duration::from_secs(10);
/// How long a Response may take: the user may be looking at a picker.
const RESPONSE_TIMEOUT: Duration = Duration::from_secs(120);

impl Portal {
    pub fn connect() -> Result<Portal, String> {
        let conn = zbus::blocking::connection::Builder::session()
            .map_err(e)?
            .method_timeout(CALL_TIMEOUT)
            .build()
            .map_err(e)?;
        Ok(Portal { conn, tokens: 0 })
    }

    fn token(&mut self) -> String {
        self.tokens += 1;
        format!("freefall_{}_{}", std::process::id(), self.tokens)
    }

    /// Call a portal method that answers through a Request object, and wait
    /// for its Response (the user may be looking at a dialog).
    fn request<B>(
        &self,
        iface: &str,
        method: &str,
        token: &str,
        body: &B,
    ) -> Result<HashMap<String, OwnedValue>, String>
    where
        B: serde::Serialize + zbus::zvariant::DynamicType,
    {
        self.request_with_timeout(iface, method, token, body, RESPONSE_TIMEOUT)
    }

    fn request_with_timeout<B>(
        &self,
        iface: &str,
        method: &str,
        token: &str,
        body: &B,
        timeout: Duration,
    ) -> Result<HashMap<String, OwnedValue>, String>
    where
        B: serde::Serialize + zbus::zvariant::DynamicType,
    {
        let unique = self
            .conn
            .unique_name()
            .ok_or("no unique name on the session bus")?
            .to_string();
        let path = portal::request_path(&unique, token);
        let proxy = zbus::blocking::proxy::Builder::<zbus::blocking::Proxy>::new(&self.conn)
            .destination(DESTINATION)
            .map_err(e)?
            .path(path)
            .map_err(e)?
            .interface("org.freedesktop.portal.Request")
            .map_err(e)?
            .cache_properties(CacheProperties::No)
            .build()
            .map_err(e)?;
        // Subscribe before the call so the Response can not be missed; wait
        // for it on a helper thread so a portal that never answers times out.
        let mut responses = proxy.receive_signal("Response").map_err(e)?;
        let (answer, answered) = std::sync::mpsc::channel();
        std::thread::Builder::new()
            .name("freefall-portal-response".into())
            .spawn(move || {
                let _ = answer.send(responses.next());
            })
            .map_err(|err| format!("portal thread: {err}"))?;
        if let Err(err) = self
            .conn
            .call_method(Some(DESTINATION), OBJECT, Some(iface), method, body)
        {
            // Close the connection so the spawned response waiter thread
            // unblocks immediately instead of leaking on failed calls.
            let _ = self.conn.clone().close();
            return Err(e(err));
        }
        let msg = match answered.recv_timeout(timeout) {
            Ok(Some(msg)) => msg,
            Ok(None) => return Err("the portal went away".into()),
            Err(_) => {
                // The response iterator owns a connection clone. Close it to
                // release the blocked waiter when the portal never responds.
                let _ = self.conn.clone().close();
                return Err(format!(
                    "the portal did not answer {method} within {} s",
                    timeout.as_secs()
                ));
            }
        };
        let (code, results): (u32, HashMap<String, OwnedValue>) = msg.body().deserialize().map_err(e)?;
        portal::response(code)?;
        Ok(results)
    }

    fn session_handle(results: &HashMap<String, OwnedValue>) -> Result<OwnedObjectPath, String> {
        let v = results.get("session_handle").ok_or("no session handle")?;
        let s: String = match &**v {
            Value::Str(s) => s.to_string(),
            Value::ObjectPath(p) => p.to_string(),
            _ => return Err("bad session handle".into()),
        };
        OwnedObjectPath::try_from(s).map_err(e)
    }

    fn create_session(&mut self, iface: &str) -> Result<OwnedObjectPath, String> {
        let token = self.token();
        let session_token = self.token();
        let mut o = Options::new();
        o.insert("handle_token", Value::from(token.as_str()));
        o.insert("session_handle_token", Value::from(session_token.as_str()));
        let r = self.request(iface, "CreateSession", &token, &(o,))?;
        Self::session_handle(&r)
    }

    /// Start a screencast (and, for drive mode, remote input in the same
    /// session). Shows the compositor's picker.
    pub fn start(mut self, private: bool, remote: bool) -> Result<PortalSession, String> {
        const SC: &str = "org.freedesktop.portal.ScreenCast";
        const RD: &str = "org.freedesktop.portal.RemoteDesktop";
        let session = self.create_session(if remote { RD } else { SC })?;
        let handle = ObjectPath::from(&session);
        if remote {
            let token = self.token();
            let mut o = Options::new();
            o.insert("handle_token", Value::from(token.as_str()));
            o.insert("types", Value::from(portal::DEVICE_KEYBOARD | portal::DEVICE_POINTER));
            self.request(RD, "SelectDevices", &token, &(&handle, o))?;
        }
        // SelectSources is allowed only once per session. An unsupported
        // cursor mode closes it, so check first and let older portals default.
        let modes = self
            .conn
            .call_method(
                Some(DESTINATION),
                OBJECT,
                Some("org.freedesktop.DBus.Properties"),
                "Get",
                &(SC, "AvailableCursorModes"),
            )
            .ok()
            .and_then(|reply| reply.body().deserialize::<OwnedValue>().ok())
            .and_then(|value| u32::try_from(value).ok());
        let token = self.token();
        let o = source_options(&token, private, modes);
        self.request(SC, "SelectSources", &token, &(&handle, o))?;
        let token = self.token();
        let mut o = Options::new();
        o.insert("handle_token", Value::from(token.as_str()));
        let results = self.request(if remote { RD } else { SC }, "Start", &token, &(&handle, "", o))?;
        let streams = results.get("streams").map(|v| parse_streams(v)).unwrap_or_default();
        let stream = streams.into_iter().next().ok_or("the portal started no stream")?;
        if private && stream.source_type.is_some_and(|t| t != portal::SOURCE_WINDOW) {
            return Err("Private mode needs a window, and a whole screen was picked".into());
        }
        let fd: OwnedFd = self
            .conn
            .call_method(
                Some(DESTINATION),
                OBJECT,
                Some(SC),
                "OpenPipeWireRemote",
                &(&handle, Options::new()),
            )
            .map_err(e)?
            .body()
            .deserialize()
            .map_err(e)?;
        Ok(PortalSession {
            conn: self.conn,
            handle: session,
            stream,
            fd: Some(fd),
        })
    }
}

fn source_options(token: &str, private: bool, cursor_modes: Option<u32>) -> Options<'_> {
    let mut o = Options::new();
    o.insert("handle_token", Value::from(token));
    o.insert("types", Value::from(portal::source_type(private)));
    o.insert("multiple", Value::from(false));
    if cursor_modes.is_some_and(|m| m & portal::CURSOR_EMBEDDED != 0) {
        o.insert("cursor_mode", Value::from(portal::CURSOR_EMBEDDED));
    }
    o
}

fn parse_streams(v: &Value) -> Vec<Stream> {
    let v = if let Value::Value(inner) = v { &**inner } else { v };
    let Value::Array(items) = v else { return Vec::new() };
    let mut out = Vec::new();
    for item in items.iter() {
        let item = if let Value::Value(inner) = item { &**inner } else { item };
        let Value::Structure(s) = item else { continue };
        let (Some(Value::U32(node)), Some(Value::Dict(props))) = (s.fields().first(), s.fields().get(1)) else {
            continue;
        };
        let mut stream = Stream {
            node: *node,
            ..Default::default()
        };
        for (k, val) in props.iter() {
            let val = if let Value::Value(inner) = val { &**inner } else { val };
            let pair = |v: &Value| match v {
                Value::Structure(p) => match p.fields() {
                    [Value::I32(a), Value::I32(b)] => Some([*a, *b]),
                    _ => None,
                },
                _ => None,
            };
            match (k, val) {
                (Value::Str(k), v) if k.as_str() == "position" => stream.position = pair(v),
                (Value::Str(k), v) if k.as_str() == "size" => stream.size = pair(v),
                (Value::Str(k), Value::U32(t)) if k.as_str() == "source_type" => stream.source_type = Some(*t),
                (Value::Str(k), Value::U64(n)) if k.as_str() == "pipewire-serial" => stream.serial = Some(*n),
                _ => {}
            }
        }
        out.push(stream);
    }
    out
}

/// BindShortcuts results: `shortcuts` is `a(sa{sv})`; each id with its
/// `trigger_description` (empty when the compositor gives none).
fn parse_shortcuts(v: &Value) -> Vec<(String, String)> {
    let v = if let Value::Value(inner) = v { &**inner } else { v };
    let Value::Array(items) = v else { return Vec::new() };
    let mut out = Vec::new();
    for item in items.iter() {
        let item = if let Value::Value(inner) = item { &**inner } else { item };
        let Value::Structure(s) = item else { continue };
        let (Some(Value::Str(id)), Some(Value::Dict(props))) = (s.fields().first(), s.fields().get(1)) else {
            continue;
        };
        let mut trigger = String::new();
        for (k, val) in props.iter() {
            let val = if let Value::Value(inner) = val { &**inner } else { val };
            if let (Value::Str(k), Value::Str(t)) = (k, val)
                && k.as_str() == "trigger_description"
            {
                trigger = t.to_string();
            }
        }
        out.push((id.to_string(), trigger));
    }
    out
}

/// A started screencast (and remote desktop) session.
pub struct PortalSession {
    conn: Connection,
    handle: OwnedObjectPath,
    pub stream: Stream,
    /// The PipeWire remote; taken by the frame source.
    pub fd: Option<OwnedFd>,
}

impl PortalSession {
    fn notify<B>(&self, method: &str, body: &B) -> Result<(), String>
    where
        B: serde::Serialize + zbus::zvariant::DynamicType,
    {
        self.conn
            .call_method(
                Some(DESTINATION),
                OBJECT,
                Some("org.freedesktop.portal.RemoteDesktop"),
                method,
                body,
            )
            .map(|_| ())
            .map_err(e)
    }
}

impl Drop for PortalSession {
    fn drop(&mut self) {
        let _ = self.conn.call_method(
            Some(DESTINATION),
            &self.handle,
            Some("org.freedesktop.portal.Session"),
            "Close",
            &(),
        );
    }
}

// ------------------------------------------------------------------ frames

/// The newest frame PipeWire delivered.
#[derive(Debug, Clone)]
pub struct RawFrame {
    pub width: u32,
    pub height: u32,
    pub stride: usize,
    pub format: PixelFormat,
    pub data: Vec<u8>,
}

pub trait FrameSource {
    fn latest(&self) -> Result<Option<RawFrame>, String>;
}

/// Capture over a portal stream.
pub struct PortalCapture {
    session: Rc<PortalSession>,
    frames: Box<dyn FrameSource>,
    /// Private mode: the app instance the user picked the window for.
    target: Option<TargetBinding>,
}

impl PortalCapture {
    pub fn new(session: Rc<PortalSession>, frames: Box<dyn FrameSource>, target: Option<TargetBinding>) -> Self {
        PortalCapture {
            session,
            frames,
            target,
        }
    }

    fn frame_size(&self) -> Option<[u32; 2]> {
        self.frames.latest().ok().flatten().map(|f| [f.width, f.height])
    }

    fn bounds(&self) -> Option<[f64; 4]> {
        let b = self.session.stream.bounds(self.frame_size())?;
        // A window stream is its own display: origin at 0,0.
        Some(if self.target.is_some() {
            [0.0, 0.0, b[2], b[3]]
        } else {
            b
        })
    }
}

impl Capture for PortalCapture {
    fn displays(&self) -> Vec<DisplayInfo> {
        let Some(b) = self.bounds() else { return Vec::new() };
        let scale = self.frame_size().map(|f| f[0] as f64 / b[2]).unwrap_or(1.0);
        vec![DisplayInfo {
            id: 1,
            width_pt: b[2],
            height_pt: b[3],
            scale,
            origin: [b[0], b[1]],
        }]
    }

    fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
        (display == 1).then(|| self.bounds()).flatten()
    }

    fn windows(&self) -> Vec<WindowInfo> {
        match self.target {
            Some(t) => portal::private_window(&self.session.stream, t, self.frame_size()),
            None => Vec::new(),
        }
    }

    fn grab(&mut self, _display: u32, plan: &CapturePlan) -> Result<Frame, String> {
        let f = self.frames.latest()?.ok_or("no frame from the compositor yet")?;
        let bounds = self.bounds().ok_or("unknown stream size")?;
        let rgb = pixels::to_rgb(&f.data, f.width, f.height, f.stride, f.format)?;
        let full = Canvas {
            width: f.width,
            height: f.height,
            rgb,
        };
        // The plan's region in buffer pixels (HiDPI buffers are larger than points).
        let region = [
            plan.region[0] - bounds[0],
            plan.region[1] - bounds[1],
            plan.region[2],
            plan.region[3],
        ];
        let r = pixels::to_canvas(region, [0.0, 0.0, bounds[2], bounds[3]], [f.width, f.height]);
        let mut canvas = Canvas::black(r[2].max(1) as u32, r[3].max(1) as u32);
        canvas.paste(&full.rgb, full.width, full.height, -r[0], -r[1], [0, 0, r[2], r[3]]);
        let owner = match (plan.keep.is_some(), self.target) {
            (false, _) => None,
            // The compositor streams only the picked window.
            (true, Some(t)) if self.session.stream.source_type == Some(portal::SOURCE_WINDOW) => Some(t),
            (true, _) => return Err("Private mode without a window stream".into()),
        };
        let canvas = canvas.fit_width(pixels::frame_width());
        Ok(Frame {
            jpeg: canvas.jpeg(pixels::JPEG_QUALITY)?,
            width: canvas.width,
            height: canvas.height,
            owner,
        })
    }
}

// ------------------------------------------------------------------ drive-mode input

/// RemoteDesktop portal input for drive mode (the user allowed it in the
/// compositor's dialog). Tracks held keys/buttons for rollback and Drop release.
pub struct RemoteInput {
    session: Rc<PortalSession>,
    held: Held,
}

impl RemoteInput {
    pub fn new(session: Rc<PortalSession>) -> Self {
        RemoteInput {
            session,
            held: Held::default(),
        }
    }

    fn emit_op(&self, op: Op) -> Result<(), String> {
        let s = &self.session;
        let handle = ObjectPath::from(&s.handle);
        let origin = s.stream.position.unwrap_or([0, 0]);
        match op {
            Op::Motion { x, y } => s.notify(
                "NotifyPointerMotionAbsolute",
                &(
                    &handle,
                    Options::new(),
                    s.stream.node,
                    x - origin[0] as f64,
                    y - origin[1] as f64,
                ),
            ),
            Op::Button { button, press } => s.notify(
                "NotifyPointerButton",
                &(&handle, Options::new(), keysyms::evdev_button(button), press as u32),
            ),
            Op::Scroll { x_button, count } => {
                let axis: u32 = if x_button >= 6 { 1 } else { 0 };
                let steps = if x_button == 4 || x_button == 6 {
                    -(count as i32)
                } else {
                    count as i32
                };
                s.notify("NotifyPointerAxisDiscrete", &(&handle, Options::new(), axis, steps))
            }
            Op::Key { keysym, press } => s.notify(
                "NotifyKeyboardKeysym",
                &(&handle, Options::new(), keysym as i32, press as u32),
            ),
            Op::Sleep { ms } => {
                std::thread::sleep(std::time::Duration::from_millis(ms));
                Ok(())
            }
        }
    }

    fn release_with(&mut self, events: Vec<PlannedEvent>) -> Result<Vec<String>, String> {
        if self.held.is_empty() {
            return Ok(Vec::new());
        }
        let names = self.held.names();
        self.held.clear();
        let mut first_err: Option<String> = None;
        for op in input::ops(&events)? {
            if let Err(err) = self.emit_op(op)
                && first_err.is_none()
            {
                first_err = Some(err);
            }
        }
        if let Some(err) = first_err {
            return Err(err);
        }
        Ok(names)
    }
}

impl Drop for RemoteInput {
    fn drop(&mut self) {
        if !self.held.is_empty() {
            let _ = self.let_go();
        }
    }
}

impl Input for RemoteInput {
    fn name(&self) -> &'static str {
        "portal-remote-desktop"
    }

    fn post(
        &mut self,
        events: &[PlannedEvent],
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        if mode != Mode::Drive {
            return input::ElementsOnly.post(events, mode, target);
        }
        // Validate every key/character upfront before sending any portal call.
        let _ = input::ops(events)?;
        for ev in events {
            let ops = input::ops(std::slice::from_ref(ev))?;
            let mut held_char: Option<u32> = None;
            for op in ops {
                let res = self.emit_op(op.clone());
                match (&op, &res) {
                    (Op::Key { keysym, press: true }, Ok(())) if matches!(ev, PlannedEvent::Unicode { .. }) => {
                        held_char = Some(*keysym);
                    }
                    (Op::Key { keysym, press: false }, Ok(())) if held_char == Some(*keysym) => {
                        held_char = None;
                    }
                    _ => {}
                }
                if let Err(err) = res {
                    if let Some(sym) = held_char {
                        let _ = self.emit_op(Op::Key {
                            keysym: sym,
                            press: false,
                        });
                    }
                    let _ = self.let_go();
                    return Err(err);
                }
            }
            self.held.apply(ev);
        }
        Ok("hid-events")
    }

    fn held(&self) -> Vec<String> {
        self.held.names()
    }

    fn release_all(&mut self) -> Result<Vec<String>, String> {
        let events = self.held.release_events();
        self.release_with(events)
    }

    fn let_go(&mut self) -> Result<Vec<String>, String> {
        let events = self.held.let_go_events();
        self.release_with(events)
    }
}

// ------------------------------------------------------------------ stop shortcut

const GS: &str = "org.freedesktop.portal.GlobalShortcuts";
const REQUEST: &str = "org.freedesktop.portal.Request";
const SESSION: &str = "org.freedesktop.portal.Session";
const BUS: &str = "org.freedesktop.DBus";

/// The shortcut monitor has its own bus connection. Queue all shortcut,
/// session, and `BindShortcuts` Request.Response signals on a single
/// `MessageIterator` before calling `BindShortcuts` so FIFO ordering prevents
/// pre-bind empty `ShortcutsChanged` signals from racing past `armed`.
fn shortcut_signals(
    conn: &Connection,
    session: &OwnedObjectPath,
    bind_request: &str,
) -> zbus::Result<(MessageIterator, String)> {
    use zbus::{MatchRule, message::Type};
    let messages = MessageIterator::from(conn);
    let bus = zbus::blocking::fdo::DBusProxy::new(conn)?;
    let signal = || MatchRule::builder().msg_type(Type::Signal);
    bus.add_match_rule(
        signal()
            .sender(BUS)?
            .interface(BUS)?
            .member("NameOwnerChanged")?
            .add_arg(DESTINATION)?
            .build(),
    )?;
    let owner = bus.get_name_owner(DESTINATION.try_into()?)?.to_string();
    bus.add_match_rule(signal().sender(owner.as_str())?.path(OBJECT)?.interface(GS)?.build())?;
    bus.add_match_rule(
        signal()
            .sender(owner.as_str())?
            .path(session.as_str())?
            .interface(SESSION)?
            .member("Closed")?
            .build(),
    )?;
    bus.add_match_rule(
        signal()
            .sender(owner.as_str())?
            .path(bind_request)?
            .interface(REQUEST)?
            .member("Response")?
            .build(),
    )?;
    Ok((messages, owner))
}

/// RAII handle owning the GlobalShortcuts portal session and dedicated bus
/// connection. Dropping it closes the session and wakes the listener thread.
#[derive(Debug)]
#[must_use = "dropping this binding closes the GlobalShortcuts session"]
pub struct ShortcutBinding {
    conn: Connection,
    session: OwnedObjectPath,
}

impl Drop for ShortcutBinding {
    fn drop(&mut self) {
        let _ = self
            .conn
            .call_method(Some(DESTINATION), &self.session, Some(SESSION), "Close", &());
        let _ = self.conn.clone().close();
    }
}

#[derive(Debug, PartialEq, Eq)]
enum ShortcutEvent {
    Ignore,
    BindDone(Result<String, String>),
    Stop,
}

fn handle_shortcut_message(
    msg: &zbus::Message,
    owner: &str,
    session: &OwnedObjectPath,
    bind_request: &str,
    armed: &mut bool,
) -> ShortcutEvent {
    if msg.message_type() != zbus::message::Type::Signal {
        return ShortcutEvent::Ignore;
    }
    let h = msg.header();
    let sender = h.sender().map(|s| s.as_str());
    let interface = h.interface().map(|i| i.as_str());
    let member = h.member().map(|m| m.as_str());
    let path = h.path().map(|p| p.as_str());
    if (sender, interface, member) == (Some(BUS), Some(BUS), Some("NameOwnerChanged")) {
        return if msg
            .body()
            .deserialize::<(&str, &str, &str)>()
            .is_ok_and(|(name, old, _)| name == DESTINATION && old == owner)
        {
            ShortcutEvent::Stop
        } else {
            ShortcutEvent::Ignore
        };
    }
    if sender != Some(owner) {
        return ShortcutEvent::Ignore;
    }
    match (interface, member, path) {
        (Some(REQUEST), Some("Response"), Some(p)) if p == bind_request && !*armed => {
            let result = msg
                .body()
                .deserialize::<(u32, HashMap<String, OwnedValue>)>()
                .map_err(e)
                .and_then(|(code, results)| {
                    portal::response(code)?;
                    let keys = results.get("shortcuts").map(|v| parse_shortcuts(v)).unwrap_or_default();
                    monitor::bound_trigger(&keys)
                });
            if result.is_ok() {
                *armed = true;
            }
            ShortcutEvent::BindDone(result)
        }
        (Some(SESSION), Some("Closed"), Some(p)) if p == session.as_str() => ShortcutEvent::Stop,
        (Some(GS), Some("Activated"), Some(OBJECT)) => {
            if msg
                .body()
                .deserialize::<(OwnedObjectPath, String, u64, HashMap<String, OwnedValue>)>()
                .is_ok_and(|(handle, id, _, _)| handle == *session && monitor::shortcut_activated(&id).is_some())
            {
                ShortcutEvent::Stop
            } else {
                ShortcutEvent::Ignore
            }
        }
        (Some(GS), Some("ShortcutsChanged"), Some(OBJECT)) => {
            if !*armed {
                // Any ShortcutsChanged queued ahead of BindShortcuts's own
                // Request.Response on this single FIFO stream reflects pre-bind
                // state (e.g. an initial empty list) and must not self-kill.
                return ShortcutEvent::Ignore;
            }
            type Shortcuts = Vec<(String, HashMap<String, OwnedValue>)>;
            let Ok((handle, shortcuts)) = msg.body().deserialize::<(OwnedObjectPath, Shortcuts)>() else {
                return ShortcutEvent::Stop;
            };
            if handle == *session
                && !shortcuts.iter().any(|(id, props)| {
                    id == monitor::STOP_SHORTCUT_ID
                        && props
                            .get("trigger_description")
                            .is_some_and(|v| matches!(&**v, Value::Str(s) if !s.as_str().trim().is_empty()))
                })
            {
                ShortcutEvent::Stop
            } else {
                ShortcutEvent::Ignore
            }
        }
        _ => ShortcutEvent::Ignore,
    }
}

/// Bind the stop shortcut through the GlobalShortcuts portal and report its
/// activations from a thread. Fails when the portal backend lacks it.
pub fn start_shortcut_monitor(tx: Sender<monitor::Signal>) -> Result<ShortcutBinding, String> {
    let mut p = Portal::connect()?;
    // An unsandboxed client must name an app id on the bus before it can bind
    // GlobalShortcuts; GNOME refuses with "An app id is required" (public
    // #906). Registering must be the connection's first portal call, and it
    // is best-effort: older portals have no Registry (monitor::bind_error).
    let app_id = monitor::app_id(std::env::var("FREEFALL_APP_ID").ok());
    let registered = p
        .conn
        .call_method(
            Some(DESTINATION),
            OBJECT,
            Some("org.freedesktop.host.portal.Registry"),
            "Register",
            &(app_id.as_str(), Options::new()),
        )
        .map(|_| ())
        .map_err(e);
    let session = p.create_session(GS)?;
    let token = p.token();
    let unique = p
        .conn
        .unique_name()
        .ok_or("no unique name on the session bus")?
        .to_string();
    let bind_request = portal::request_path(&unique, &token);
    let (messages, owner) = shortcut_signals(&p.conn, &session, &bind_request).map_err(e)?;
    let mut o = Options::new();
    o.insert("handle_token", Value::from(token.as_str()));
    let mut props: HashMap<&str, Value> = HashMap::new();
    props.insert("description", Value::from("Stop StarDive (everything it is doing)"));
    props.insert("preferred_trigger", Value::from(monitor::STOP_SHORTCUT_TRIGGER));
    let shortcuts = vec![(monitor::STOP_SHORTCUT_ID, props)];
    // Consume ShortcutsChanged and BindShortcuts's Request.Response from the
    // exact same MessageIterator so `armed` flips to true strictly after every
    // pre-bind signal on this connection has been drained.
    let (bind_tx, bind_rx) = mpsc::sync_channel::<Result<String, String>>(1);
    let watched = session.clone();
    std::thread::Builder::new()
        .name("freefall-stop-shortcut".into())
        .spawn(move || {
            let mut armed = false;
            let mut bind_tx = Some(bind_tx);
            for message in messages {
                let Ok(msg) = message else { break };
                match handle_shortcut_message(&msg, &owner, &watched, &bind_request, &mut armed) {
                    ShortcutEvent::Ignore => {}
                    ShortcutEvent::BindDone(res) => {
                        let ok = res.is_ok();
                        if let Some(reply) = bind_tx.take() {
                            let _ = reply.send(res);
                        }
                        if !ok {
                            break;
                        }
                    }
                    ShortcutEvent::Stop => break,
                }
            }
            // ChannelMonitor reports the disconnected sender as one stop,
            // including when the bus itself disappears.
            drop(bind_tx);
            drop(tx);
        })
        .map_err(|err| format!("shortcut thread: {err}"))?;
    if let Err(err) = p.conn.call_method(
        Some(DESTINATION),
        OBJECT,
        Some(GS),
        "BindShortcuts",
        &(ObjectPath::from(&session), shortcuts, "", o),
    ) {
        let _ = p.conn.close();
        return Err(monitor::bind_error(e(err), &app_id, &registered));
    }
    let bound = match bind_rx.recv_timeout(RESPONSE_TIMEOUT) {
        Ok(res) => res,
        Err(RecvTimeoutError::Disconnected) => Err("the portal went away".into()),
        Err(RecvTimeoutError::Timeout) => Err(format!(
            "the portal did not answer BindShortcuts within {} s",
            RESPONSE_TIMEOUT.as_secs()
        )),
    };
    if let Err(err) = bound {
        // Do not leave a blocked signal reader behind after cancellation or timeout.
        let _ = p.conn.close();
        return Err(monitor::bind_error(err, &app_id, &registered));
    }
    Ok(ShortcutBinding { conn: p.conn, session })
}

#[cfg(test)]
mod tests {
    use super::*;
    use zbus::Message;

    const OWNER: &str = ":1.42";
    const HERE: &str = "/org/freedesktop/portal/desktop/session/test/here";
    const OTHER: &str = "/org/freedesktop/portal/desktop/session/test/other";
    const BIND_REQ: &str = "/org/freedesktop/portal/desktop/request/1_42/freefall_1_2";
    const OTHER_REQ: &str = "/org/freedesktop/portal/desktop/request/1_42/freefall_1_9";

    fn stops(msg: Message) -> bool {
        let mut armed = true;
        handle_shortcut_message(
            &msg,
            OWNER,
            &OwnedObjectPath::try_from(HERE).unwrap(),
            BIND_REQ,
            &mut armed,
        ) == ShortcutEvent::Stop
    }

    #[test]
    fn changes_must_leave_a_bound_stop_shortcut() {
        let changed = |path: &str, trigger: Option<&str>| {
            let mut shortcuts = Vec::new();
            if let Some(t) = trigger {
                let props = HashMap::from([("trigger_description", Value::from(t))]);
                shortcuts.push((monitor::STOP_SHORTCUT_ID, props));
            }
            Message::signal(OBJECT, GS, "ShortcutsChanged")
                .unwrap()
                .sender(OWNER)
                .unwrap()
                .build(&(ObjectPath::try_from(path).unwrap(), shortcuts))
                .unwrap()
        };
        let response = |req_path: &str, code: u32, trigger: Option<&str>| {
            let mut shortcuts: Vec<(&str, HashMap<&str, Value>)> = Vec::new();
            if let Some(t) = trigger {
                let props = HashMap::from([("trigger_description", Value::from(t))]);
                shortcuts.push((monitor::STOP_SHORTCUT_ID, props));
            }
            let results: HashMap<&str, Value> = if code == 0 {
                HashMap::from([("shortcuts", Value::from(shortcuts))])
            } else {
                HashMap::new()
            };
            Message::signal(req_path, REQUEST, "Response")
                .unwrap()
                .sender(OWNER)
                .unwrap()
                .build(&(code, results))
                .unwrap()
        };
        let session = OwnedObjectPath::try_from(HERE).unwrap();

        // Single-queue FIFO sequence: pre-bind empty ShortcutsChanged arrives
        // ahead of BindShortcuts Response and must be ignored; Response flips
        // `armed` in-place; post-bind empty ShortcutsChanged then stops.
        let mut armed = false;
        assert_eq!(
            handle_shortcut_message(&changed(HERE, None), OWNER, &session, BIND_REQ, &mut armed),
            ShortcutEvent::Ignore
        );
        assert!(!armed);
        // Unrelated Request path must not arm the monitor.
        assert_eq!(
            handle_shortcut_message(
                &response(OTHER_REQ, 0, Some("Ctrl+Alt+X")),
                OWNER,
                &session,
                BIND_REQ,
                &mut armed
            ),
            ShortcutEvent::Ignore
        );
        assert!(!armed);
        assert_eq!(
            handle_shortcut_message(
                &response(BIND_REQ, 0, Some("Ctrl+Alt+X")),
                OWNER,
                &session,
                BIND_REQ,
                &mut armed
            ),
            ShortcutEvent::BindDone(Ok("Ctrl+Alt+X".into()))
        );
        assert!(armed);
        assert_eq!(
            handle_shortcut_message(
                &changed(HERE, Some("Ctrl+Alt+X")),
                OWNER,
                &session,
                BIND_REQ,
                &mut armed
            ),
            ShortcutEvent::Ignore
        );
        assert_eq!(
            handle_shortcut_message(&changed(HERE, None), OWNER, &session, BIND_REQ, &mut armed),
            ShortcutEvent::Stop
        );

        // Cancelled BindShortcuts must leave `armed == false` and return BindDone(Err).
        let mut cancelled_armed = false;
        assert!(matches!(
            handle_shortcut_message(
                &response(BIND_REQ, 1, None),
                OWNER,
                &session,
                BIND_REQ,
                &mut cancelled_armed
            ),
            ShortcutEvent::BindDone(Err(_))
        ));
        assert!(!cancelled_armed);
        assert_eq!(
            handle_shortcut_message(&changed(HERE, None), OWNER, &session, BIND_REQ, &mut cancelled_armed),
            ShortcutEvent::Ignore
        );

        assert!(stops(changed(HERE, None)));
        assert!(stops(changed(HERE, Some(" "))));
        assert!(!stops(changed(HERE, Some("Ctrl+Alt+X"))));
        assert!(!stops(changed(OTHER, None)));
    }

    #[test]
    fn stop_only_for_our_shortcut_and_session() {
        let activated = |path: &str, id: &str| {
            Message::signal(OBJECT, GS, "Activated")
                .unwrap()
                .sender(OWNER)
                .unwrap()
                .build(&(ObjectPath::try_from(path).unwrap(), id, 1u64, Options::new()))
                .unwrap()
        };
        assert!(stops(activated(HERE, monitor::STOP_SHORTCUT_ID)));
        assert!(!stops(activated(HERE, "other")));
        assert!(!stops(activated(OTHER, monitor::STOP_SHORTCUT_ID)));

        let closed = |path: &str, sender: &str| {
            Message::signal(path, SESSION, "Closed")
                .unwrap()
                .sender(sender)
                .unwrap()
                .build(&Options::new())
                .unwrap()
        };
        assert!(stops(closed(HERE, OWNER)));
        assert!(!stops(closed(OTHER, OWNER)));
        assert!(!stops(closed(HERE, ":1.77")));
    }

    #[test]
    fn portal_exit_or_replacement_ends_the_session() {
        let change = |name: &str, old: &str, new: &str| {
            Message::signal("/org/freedesktop/DBus", BUS, "NameOwnerChanged")
                .unwrap()
                .sender(BUS)
                .unwrap()
                .build(&(name, old, new))
                .unwrap()
        };
        assert!(stops(change(DESTINATION, OWNER, "")));
        assert!(stops(change(DESTINATION, OWNER, ":1.12")));
        assert!(!stops(change(DESTINATION, "", OWNER)));
        assert!(!stops(change("org.example.Other", OWNER, "")));
    }

    #[test]
    fn select_sources_only_requests_an_advertised_embedded_cursor() {
        // Missing on ScreenCast v1, hidden only, or hidden and metadata.
        for modes in [None, Some(1), Some(1 | 4)] {
            let options = source_options("token", true, modes);
            assert!(!options.contains_key("cursor_mode"));
            assert_eq!(options["types"], Value::from(portal::SOURCE_WINDOW));
            assert_eq!(options["multiple"], Value::from(false));
        }
        let options = source_options("token", false, Some(1 | 2 | 4));
        assert_eq!(options["cursor_mode"], Value::from(portal::CURSOR_EMBEDDED));
        assert_eq!(options["types"], Value::from(portal::SOURCE_MONITOR));
    }

    struct SilentPortal;

    #[zbus::interface(name = "org.freedesktop.portal.ScreenCast")]
    impl SilentPortal {
        fn create_session(&self) -> OwnedObjectPath {
            OwnedObjectPath::try_from("/org/freedesktop/portal/desktop/request/test/test").unwrap()
        }
    }

    #[test]
    #[ignore = "starts a private dbus-daemon"]
    fn timed_out_request_releases_its_bus_connection() {
        use zbus::blocking::fdo::DBusProxy;

        use std::io::{BufRead, BufReader};
        use std::process::{Child, Command, Stdio};

        struct Daemon(Child);
        impl Drop for Daemon {
            fn drop(&mut self) {
                let _ = self.0.kill();
                let _ = self.0.wait();
            }
        }
        let mut daemon = Daemon(
            Command::new("dbus-daemon")
                .args(["--session", "--nofork", "--print-address=1"])
                .stdout(Stdio::piped())
                .spawn()
                .unwrap(),
        );
        let mut address = String::new();
        BufReader::new(daemon.0.stdout.take().unwrap())
            .read_line(&mut address)
            .unwrap();
        let connect = || {
            zbus::blocking::connection::Builder::address(address.trim())
                .unwrap()
                .build()
                .unwrap()
        };
        let service = connect();
        service.request_name(DESTINATION).unwrap();
        service.object_server().at(OBJECT, SilentPortal).unwrap();
        let client = Portal {
            conn: connect(),
            tokens: 0,
        };
        let name = client.conn.unique_name().unwrap().to_owned();
        let dbus = DBusProxy::new(&service).unwrap();
        assert!(dbus.name_has_owner(name.clone().into()).unwrap());
        let error = client
            .request_with_timeout(
                "org.freedesktop.portal.ScreenCast",
                "CreateSession",
                "test",
                &(),
                Duration::from_millis(30),
            )
            .unwrap_err();
        assert!(error.contains("did not answer"), "{error}");
        drop(client);
        for _ in 0..100 {
            if !dbus.name_has_owner(name.clone().into()).unwrap() {
                return;
            }
            std::thread::sleep(Duration::from_millis(10));
        }
        panic!("timed-out request kept its bus connection alive");
    }

    fn streams(props: HashMap<&'static str, Value<'static>>) -> Vec<Stream> {
        parse_streams(&Value::Value(Box::new(Value::from(vec![(99u32, props)]))))
    }

    #[test]
    fn a_stream_keeps_its_pipewire_serial() {
        let props = HashMap::from([
            ("source_type", Value::from(portal::SOURCE_MONITOR)),
            ("pipewire-serial", Value::from(4242u64)),
        ]);
        let want = Stream {
            node: 99,
            source_type: Some(portal::SOURCE_MONITOR),
            serial: Some(4242),
            ..Default::default()
        };
        assert_eq!(streams(props), vec![want]);
    }

    #[test]
    fn a_stream_without_a_serial_still_parses() {
        let props = HashMap::from([("size", Value::from((1920i32, 1080i32)))]);
        let want = Stream {
            node: 99,
            size: Some([1920, 1080]),
            ..Default::default()
        };
        assert_eq!(streams(props), vec![want]);
    }
}
