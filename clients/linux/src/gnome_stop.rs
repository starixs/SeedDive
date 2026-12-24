//! Opt-in emergency shortcut for GNOME 46 Wayland background sessions.
//! The extension registers a single accelerator and sends its activation
//! to the requesting connection. No input or capture calls.

use crate::{Mode, monitor::ChannelMonitor};
use std::time::Duration;
use zbus::blocking::{Connection, MessageIterator, connection::Builder, fdo::DBusProxy};
use zbus::{MatchRule, message::Type};

const BUS: &str = "org.freedesktop.DBus";
const SHELL: &str = "org.gnome.Shell";
// Version 1 delivers Stop and Closed to the caller, so no broadcast
// subscription is required. An incompatible extension must fail at Arm.
const INTERFACE: &str = "org.gnome.Shell.Extensions.StarDiveStop1";
const OBJECT: &str = "/org/gnome/Shell/Extensions/StarDiveStop1";
const TRIGGER: &str = "<Control><Super>Escape";

/// Close the dedicated connection on session exit, waking the reader and
/// notifying the extension that it can release the accelerator.
#[derive(Debug)]
#[must_use = "dropping this binding releases the shortcut"]
pub struct Binding(Connection);

impl Drop for Binding {
    fn drop(&mut self) {
        let _ = self.0.clone().close();
    }
}

/// Only the Wayland branch of the client consults this setting.
pub(crate) fn requested(mode: Mode, setting: Option<&str>) -> bool {
    mode == Mode::Background && setting == Some("1")
}

/// Both outcomes stop the session. Only a key press passes the manual check.
#[derive(Debug, PartialEq, Eq)]
pub enum End {
    Pressed,
    Lost,
}

fn event(msg: &zbus::Message, owner: &str) -> Option<End> {
    if msg.message_type() != Type::Signal {
        return None;
    }
    let h = msg.header();
    let sender = h.sender().map(|n| n.as_str());
    let interface = h.interface().map(|n| n.as_str());
    let member = h.member().map(|n| n.as_str());
    if (sender, interface, member) == (Some(BUS), Some(BUS), Some("NameOwnerChanged")) {
        let body = msg.body();
        let (name, old, _) = body.deserialize::<(&str, &str, &str)>().ok()?;
        return (name == SHELL && old == owner).then_some(End::Lost);
    }
    if sender != Some(owner) || interface != Some(INTERFACE) || h.path().map(|p| p.as_str()) != Some(OBJECT) {
        return None;
    }
    match member? {
        "Stop" => Some(End::Pressed),
        "Closed" => Some(End::Lost),
        _ => None,
    }
}

fn bind() -> zbus::Result<(Binding, MessageIterator, String, String)> {
    let conn = Builder::session()?.method_timeout(Duration::from_secs(4)).build()?;
    // Queue unicast signals before Arm. Watch for Shell disappearing or
    // changing owners, even if the extension cannot send Closed.
    let messages = MessageIterator::from(&conn);
    let bus = DBusProxy::new(&conn)?;
    bus.add_match_rule(
        MatchRule::builder()
            .msg_type(Type::Signal)
            .sender(BUS)?
            .interface(BUS)?
            .member("NameOwnerChanged")?
            .add_arg(SHELL)?
            .build(),
    )?;
    let owner = bus.get_name_owner(SHELL.try_into()?)?.to_string();
    let trigger: String = conn
        .call_method(Some(owner.as_str()), OBJECT, Some(INTERFACE), "Arm", &())?
        .body()
        .deserialize()?;
    Ok((Binding(conn), messages, owner, trigger))
}

/// Arm a single shortcut and notify the caller once, including on bus loss.
pub fn listen(ended: impl FnOnce(End) + Send + 'static) -> Result<Binding, String> {
    let (binding, messages, owner, trigger) =
        bind().map_err(|err| format!("GNOME stop shortcut unavailable: {err}"))?;
    if trigger != TRIGGER {
        return Err("GNOME did not confirm Ctrl+Super+Escape".into());
    }
    std::thread::Builder::new()
        .name("stardive-gnome-stop".into())
        .spawn(move || {
            for message in messages {
                let Ok(message) = message else { break };
                if let Some(reason) = event(&message, &owner) {
                    return ended(reason);
                }
            }
            ended(End::Lost);
        })
        .map_err(|err| format!("GNOME stop listener: {err}"))?;
    Ok(binding)
}

/// As with the portal, disconnecting the only sender produces exactly
/// one stop on activation, extension shutdown or loss of the listener.
pub fn start() -> Result<ChannelMonitor, String> {
    let (mut monitor, tx) = ChannelMonitor::new();
    monitor.gnome = Some(listen(move |_| drop(tx))?);
    Ok(monitor)
}

#[cfg(test)]
mod tests {
    use super::*;
    use zbus::Message;

    #[test]
    fn only_explicit_background_sessions_use_the_extension() {
        assert!(requested(Mode::Background, Some("1")));
        for setting in [None, Some(""), Some("0")] {
            assert!(!requested(Mode::Background, setting));
        }
        for mode in [Mode::DryRun, Mode::Guide, Mode::Drive] {
            assert!(!requested(mode, Some("1")));
        }
    }

    #[test]
    fn only_activation_on_the_bound_object_counts_as_a_press() {
        let signal = |path: &str, interface: &str, member: &str| {
            Message::signal(path, interface, member)
                .unwrap()
                .sender(":1.7")
                .unwrap()
                .build(&())
                .unwrap()
        };
        let stop = signal(OBJECT, INTERFACE, "Stop");
        assert_eq!(event(&stop, ":1.7"), Some(End::Pressed));
        assert_eq!(event(&stop, ":1.8"), None);
        assert_eq!(event(&signal("/other", INTERFACE, "Stop"), ":1.7"), None);
        assert_eq!(event(&signal(OBJECT, BUS, "Stop"), ":1.7"), None);
        assert_eq!(event(&signal(OBJECT, INTERFACE, "Closed"), ":1.7"), Some(End::Lost));
    }

    #[test]
    fn shell_exit_or_replacement_stops_the_bound_session() {
        for new in ["", ":1.8"] {
            let lost = Message::signal("/org/freedesktop/DBus", BUS, "NameOwnerChanged")
                .unwrap()
                .sender(BUS)
                .unwrap()
                .build(&(SHELL, ":1.7", new))
                .unwrap();
            assert_eq!(event(&lost, ":1.7"), Some(End::Lost));
            assert_eq!(event(&lost, ":1.8"), None);
        }
    }
}
