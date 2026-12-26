//! A whole client session against a scripted brain in memory, with the fake
//! OS backends. Nothing on this machine is captured or touched.

use std::time::{Duration, Instant};

use freefall_client_core::backend::{AxAction, Input};
use freefall_client_core::fakes::{self, FakeHandles};
use freefall_client_core::media;
use freefall_client_core::plan::PlannedEvent;
use freefall_client_core::privacy::{AxNode, CaptureScope, TargetBinding};
use freefall_client_core::protocol::*;
use freefall_client_core::safety::{ConfirmPolicy, Decision, UserEvent, UserEventKind};
use freefall_client_core::transport::{Incoming, MemTransport, Transport, mem_pair};
use freefall_client_core::{Client, ClientConfig};
use serde_json::{Value, json};

const APP: TargetBinding = TargetBinding {
    pid: 4242,
    start_time: 1,
};
const T: Duration = Duration::from_millis(200);

struct Brain(MemTransport);

impl Brain {
    fn say(&mut self, kind: &str, data: Value) {
        let env = json!({"type": kind, "id": "evt_b", "session": "s_1", "ts": 1.0, "data": data});
        self.0.send_text(env.to_string()).unwrap();
    }
    /// The next text event from the client (binary frames are returned as `media`).
    fn next(&mut self) -> (String, Value) {
        match self.0.recv(T).unwrap().expect("client sent nothing") {
            Incoming::Text(t) => {
                let v: Value = serde_json::from_str(&t).unwrap();
                (v["type"].as_str().unwrap().to_string(), v["data"].clone())
            }
            Incoming::Binary(b) => {
                let (kind, ts, seq, _) = media::decode(&b).unwrap();
                ("media".into(), json!({"kind": kind as u8, "ts": ts, "seq": seq}))
            }
            Incoming::Closed => panic!("closed"),
        }
    }
    fn expect(&mut self, kind: &str) -> Value {
        let (k, d) = self.next();
        assert_eq!(k, kind, "{d}");
        d
    }
    fn idle(&mut self) -> bool {
        self.0.recv(Duration::from_millis(20)).unwrap().is_none()
    }
}

fn session(mode: Mode, private: bool) -> (Client<MemTransport>, Brain, FakeHandles) {
    platform_session(mode, private, None)
}

fn platform_session(mode: Mode, private: bool, platform: Option<&str>) -> (Client<MemTransport>, Brain, FakeHandles) {
    let (client_end, brain_end) = mem_pair();
    let (backends, handles) = fakes::backends(private.then_some(APP));
    let mut cfg = ClientConfig::new("freefall-test/0.1");
    cfg.mode = mode;
    cfg.platform = platform.map(str::to_owned);
    if private {
        cfg.scope = CaptureScope::Private {
            display: 1,
            binding: APP,
            name: "FixtureApp".into(),
        };
    }
    let mut brain = Brain(brain_end);
    brain.say("session.created", json!({"session": "s_1", "brain": "freefall/0.2"}));
    let mut c = Client::new(cfg, client_end, backends);
    c.start(Duration::from_secs(1)).unwrap();
    let create = brain.expect("session.create");
    assert_eq!(create["mode"], json!(mode.as_str()));
    (c, brain, handles)
}

fn command(brain: &mut Brain, c: &mut Client<MemTransport>, cmds: Value) -> Vec<Value> {
    brain.say("computer.commands", json!({ "cmds": cmds }));
    c.pump(T).unwrap();
    brain.expect("computer.command.results")["results"]
        .as_array()
        .unwrap()
        .clone()
}

fn button(title: &str, rect: [i64; 4], enabled: bool) -> AxNode {
    AxNode {
        role: "button".into(),
        title: Some(title.into()),
        enabled,
        owner: Some(APP),
        rect,
        ..Default::default()
    }
}

#[test]
fn frames_say_they_were_captured_after_the_inputs_before_them() {
    // The brain's settle counts a frame captured after a command's `at` as
    // showing that command, even when the frame beats the acknowledgement.
    let (mut c, mut brain, _h) = session(Mode::Drive, false);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    let first = brain.expect("media.frame.meta")["captured"].as_f64().unwrap();
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "c1", "line": "click 640 360", "frame_seq": 1, "mode": "drive"}]),
    );
    let at = r[0]["at"].as_f64().unwrap();
    assert!(first <= at);
    std::thread::sleep(Duration::from_millis(2));
    assert!(c.capture_once().unwrap());
    let ts = brain.expect("media")["ts"].as_f64().unwrap();
    let captured = brain.expect("media.frame.meta")["captured"].as_f64().unwrap();
    assert!(at < captured && captured <= ts, "{at} < {captured} <= {ts}");
}

#[test]
fn commands_inherit_the_batch_frame_unless_they_name_their_own() {
    let (mut c, mut brain, h) = session(Mode::Drive, false);
    assert!(c.capture_once().unwrap());
    assert_eq!(brain.expect("media")["seq"], 1);
    brain.expect(ev::FRAME_META);
    let mut send = |batch| {
        brain.say(ev::COMMANDS, batch);
        c.pump(T).unwrap();
        brain.expect(ev::COMMAND_RESULTS)["results"].take()
    };

    let results = send(json!({"frame_seq": 1, "cmds": [
        {"cmd_id": "batch", "line": "click 10 20"},
        {"cmd_id": "legacy", "line": "click 10 20", "seq": 99},
        {"cmd_id": "own", "line": "click 10 20", "frame_seq": 0, "seq": 1}
    ]}));
    assert_eq!(results[0]["ok"], true, "{results}");
    assert_eq!(h.posted.borrow()[0].1.to_string(), "mouse_move 10.5 20.5");
    assert_eq!(results[1]["ok"], true);
    assert_eq!(results[2]["error"], "no_frame_mapping");

    let results = send(json!({"frame_seq": 99, "cmds": [
        {"cmd_id": "override", "line": "click 10 20", "frame_seq": 1},
        {"cmd_id": "unavailable", "line": "click 10 20", "seq": 1}
    ]}));
    assert_eq!(results[0]["ok"], true);
    assert_eq!(results[1]["error"], "no_frame_mapping");

    let results = send(json!({"cmds": [
        {"cmd_id": "legacy", "line": "click 10 20", "seq": 1},
        {"cmd_id": "missing", "line": "click 10 20"}
    ]}));
    assert_eq!(results[0]["ok"], true);
    assert_eq!(results[1]["error"], "no_frame_mapping");
    assert!(!h.posted.borrow().is_empty());
}

#[test]
fn full_screen_drive_dispatches_and_validates_modes() {
    let (mut c, mut brain, h) = session(Mode::Drive, false);
    assert!(c.capture_once().unwrap());
    assert_eq!(brain.expect("media")["seq"], json!(1));
    let meta = brain.expect("media.frame.meta");
    assert_eq!((meta["width"].clone(), meta.get("region")), (json!(1280), None));
    assert!(brain.idle(), "no element table without a bound target");
    brain.say("ax.query", json!({"query_id":"after-frame"}));
    c.pump(T).unwrap();
    let answer = brain.expect("ax.result");
    assert_eq!(answer["frame"], json!([meta["width"], meta["height"]]));
    assert_eq!(answer["elements"], json!([]));
    let r = command(
        &mut brain,
        &mut c,
        json!([
            {"cmd_id": "c1", "line": "click 640 360", "frame_seq": 1, "mode": "drive"},
            {"cmd_id": "c2", "line": "type \"hello\"", "frame_seq": 1, "mode": "drive"},
            {"cmd_id": "c3", "line": "say \"hi\"", "frame_seq": 1, "mode": "drive"},
            {"cmd_id": "c4", "line": "click 640 360", "frame_seq": 99, "mode": "drive"},
            {"cmd_id": "c5", "line": "click 640 360", "frame_seq": 1, "mode": "background"},
            {"cmd_id": "c6", "line": "press #1", "frame_seq": 1, "mode": "drive", "element": {"table": "t1", "n": 1}},
        ]),
    );
    assert_eq!(r[0]["observed"]["via"], json!("hid-events"));
    assert_eq!(r[1]["ok"], json!(true));
    assert_eq!(r[2]["observed"]["via"], json!("noop"));
    assert_eq!(r[3]["error"], json!("no_frame_mapping"));
    assert!(
        r[4]["error"]
            .as_str()
            .unwrap()
            .starts_with("bad_command: mode background")
    );
    assert_eq!(r[5]["error"], json!("no_target_app"));
    assert!(!h.posted.borrow().is_empty());
    assert!(h.ax_reads.borrow().is_empty(), "no app is read without a target");
}

#[test]
fn confirmations_are_denied_and_queries_never_read_other_apps() {
    let (mut c, mut brain, h) = session(Mode::Drive, false);
    assert_eq!(c.cfg.confirm, ConfirmPolicy::Deny);
    brain.say(
        "confirm.request",
        json!({"confirm_id": "k1", "cmd_id": "c1", "summary": "press return (send)", "countdown_s": 60}),
    );
    c.pump(T).unwrap();
    assert_eq!(
        brain.expect("confirm.reply"),
        json!({"confirm_id": "k1", "approved": false})
    );
    brain.say("ax.query", json!({"query_id": "q1"}));
    c.pump(T).unwrap();
    assert_eq!(
        brain.expect("ax.result"),
        json!({"query_id": "q1", "app": null, "elements": []})
    );
    assert!(h.ax_reads.borrow().is_empty());
}

#[test]
fn unsupported_single_window_commands_never_become_plain_keystrokes() {
    assert!(!CAPABILITIES.contains(&"input.single_window"));
    let (mut c, mut brain, h) = session(Mode::Background, true);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    assert_eq!(brain.expect(ev::FRAME_META)["windows"], 1);
    brain.expect(ev::AX_ELEMENTS);

    let plain = json!({"cmd_id": "plain", "line": "press left", "frame_seq": 1, "mode": "background"});
    for value in [json!(true), json!(false), Value::Null, json!("true"), json!(1)] {
        let mut guarded = plain.clone();
        guarded["single_window"] = value;
        guarded["cmd_id"] = json!("guarded");
        let r = command(&mut brain, &mut c, json!([guarded]));
        assert_eq!(r[0]["ok"], false);
        assert_eq!(r[0]["error"], "stale_target");
        assert!(h.posted.borrow().is_empty());
    }

    // Even an invalid guarded wait is rejected before it can delay the queue.
    let wait = json!({"cmd_id": "wait", "line": "wait 10000", "single_window": true});
    let r = command(&mut brain, &mut c, json!([wait, plain]));
    assert_eq!(r[0]["error"], "stale_target");
    assert_eq!(r[1]["cmd_id"], "plain");
    assert_eq!(r[1]["ok"], true);
    assert_eq!(h.posted.borrow().len(), 2);
}

#[test]
fn windows_folder_requires_a_matching_surface_and_never_downgrades_to_clicks() {
    let (mut c, mut brain, h) = platform_session(Mode::Background, true, Some("windows"));
    let mut row = button("ProofFolder", [100, 100, 80, 30], true);
    row.role = "row".into();
    row.id = Some("explorer-child-1234567890abcdef".into());
    h.tree.borrow_mut().push(row);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect("media.frame.meta");
    let table = brain.expect("ax.elements");
    let check = |id: &str, line: &str, display: u32| {
        json!({
            "cmd_id":id,"line":line,"mode":"background","frame_seq":1,
            "target":{"x":120,"y":115,"display":display},
            "open_folder":{"table":table["table"],"n":1}
        })
    };
    let results = command(
        &mut brain,
        &mut c,
        json!([
            check("correct", "double 120 115", 1),
            check("other_display", "double 120 115", 2),
            check("wrong_point", "double 123 115", 1),
            check("ordinary", "click 120 115", 1)
        ]),
    );
    assert_eq!(results[0]["ok"], true, "{:?}", results);
    for r in &results[1..] {
        assert_eq!(r["error"], "stale_target");
    }
    h.tree.borrow_mut()[0].id = Some("explorer-child-ffffffffffffffff".into());
    let r = command(&mut brain, &mut c, json!([check("new_parent", "double 120 115", 1)]));
    assert_eq!(r[0]["error"], "stale_target");
}

#[test]
fn private_background_session_acts_on_the_target_without_the_pointer() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    h.tree.borrow_mut().extend([
        button("Search", [600, 300, 80, 30], true),
        button("Later", [100, 100, 80, 30], false),
    ]);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    let meta = brain.expect("media.frame.meta");
    assert_eq!(meta["region"], json!([92.0, 92.0, 816.0, 516.0]));
    assert_eq!(meta["windows"], json!(1));
    let table = brain.expect("ax.elements");
    assert_eq!(table["table"], json!("t1"));
    assert_eq!(table["elements"][0]["title"], json!("Search"));
    assert_eq!(table["elements"][1]["enabled"], json!(false));
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect("media.frame.meta");
    assert_eq!(brain.expect("ax.elements")["unchanged"], json!(true));

    let el = |n| json!({"table": "t1", "n": n});
    let r = command(
        &mut brain,
        &mut c,
        json!([
            {"cmd_id": "c1", "line": "press #1", "frame_seq": 2, "mode": "background", "element": el(1)},
            {"cmd_id": "c2", "line": "type #1 \"Jev\"", "frame_seq": 2, "mode": "background", "element": el(1)},
            {"cmd_id": "c3", "line": "press #2", "frame_seq": 2, "mode": "background", "element": el(2)},
            {"cmd_id": "c4", "line": "press #1", "frame_seq": 2, "mode": "background", "element": {"table": "t9", "n": 1}},
            {"cmd_id": "c5", "line": "click 10 10", "frame_seq": 2, "mode": "background"},
        ]),
    );
    assert_eq!(r[0]["observed"]["via"], json!("ax-press"));
    assert_eq!(r[1]["observed"]["via"], json!("ax-insert"));
    assert_eq!(r[2]["error"], json!("element_disabled"));
    assert_eq!(r[3]["error"], json!("stale_target"));
    assert_eq!(r[4]["observed"]["via"], json!("pid-events"));
    assert_eq!(h.acted.borrow().len(), 2);
    assert!(h.posted.borrow().iter().all(|(m, _)| *m == Mode::Background));

    // The element moved: the old table no longer holds.
    h.tree.borrow_mut()[0].rect = [10, 10, 80, 30];
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "c6", "line": "press #1", "frame_seq": 2, "mode": "background", "element": el(1)}]),
    );
    assert_eq!(r[0]["error"], json!("stale_target"));
    // Queries answer with the target's elements only.
    brain.say("ax.query", json!({"query_id": "q1"}));
    c.pump(T).unwrap();
    let res = brain.expect("ax.result");
    assert_eq!(res["app"], json!("FixtureApp"));
    assert_eq!(res["elements"].as_array().unwrap().len(), 2);
    assert!(h.ax_reads.borrow().iter().all(|b| *b == APP));
}

#[test]
fn an_element_command_cannot_follow_an_ok_button_into_another_dialog() {
    let tree = |dialog: Option<&str>, x| {
        let ok = button("OK", [x, 300, 80, 30], true);
        match dialog {
            Some(title) => AxNode {
                role: "window".into(),
                title: Some(title.into()),
                owner: Some(APP),
                rect: [0, 0, 800, 480],
                dialog: true,
                children: vec![ok],
                ..Default::default()
            },
            None => ok,
        }
    };
    let open = Some("Open document?");
    let discard = Some("Discard changes?");
    for (before, after, x, stale) in [
        (open, open, 600, false),
        (open, open, 605, true),
        (open, discard, 600, true),
        (None, discard, 600, true),
        (open, None, 600, true),
    ] {
        let (mut c, mut brain, h) = session(Mode::Background, true);
        h.tree.borrow_mut().push(tree(before, 600));
        assert!(c.capture_once().unwrap());
        brain.expect("media");
        brain.expect("media.frame.meta");
        let table = brain.expect("ax.elements");
        assert_eq!(table["elements"][0]["dialog"], json!(before));

        h.tree.borrow_mut()[0] = tree(after, x);
        let result = command(
            &mut brain,
            &mut c,
            json!([{"cmd_id": "c1", "line": "press #1", "frame_seq": 1, "mode": "background",
                    "element": {"table": table["table"], "n": 1}}]),
        );
        if stale {
            assert_eq!(result[0]["error"], "stale_target", "{before:?} -> {after:?}");
            assert!(h.acted.borrow().is_empty());
            assert!(h.posted.borrow().is_empty());
            assert!(!c.stopped());
        } else {
            assert_eq!(result[0]["observed"]["via"], "ax-press");
            assert_eq!(h.acted.borrow().len(), 1);
        }
    }
}

#[test]
fn background_refuses_focus_stealing_element_lines_and_says_why() {
    // #747: in Background mode a focus line, or a press on a text field (which
    // focuses it), would pull the target to the front. The client refuses it
    // before the backend is called, and the refusal goes back to the brain as
    // a failed result with a reason, never dropped.
    let (mut c, mut brain, h) = session(Mode::Background, true);
    let field = AxNode {
        role: "field".into(),
        title: Some("Name".into()),
        enabled: true,
        owner: Some(APP),
        rect: [300, 400, 200, 30],
        ..Default::default()
    };
    h.tree
        .borrow_mut()
        .extend([button("Search", [600, 300, 80, 30], true), field]);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect("media.frame.meta");
    let table = brain.expect("ax.elements");
    assert_eq!(table["elements"][0]["title"], json!("Search"));
    assert_eq!(table["elements"][1]["role"], json!("field"));

    let el = |n| json!({"table": "t1", "n": n});
    let r = command(
        &mut brain,
        &mut c,
        json!([
            {"cmd_id": "c1", "line": "focus #1", "frame_seq": 1, "mode": "background", "element": el(1)},
            {"cmd_id": "c2", "line": "press #2", "frame_seq": 1, "mode": "background", "element": el(2)},
            {"cmd_id": "c3", "line": "focus #2", "frame_seq": 1, "mode": "background", "element": el(2)},
            {"cmd_id": "c4", "line": "press #1", "frame_seq": 1, "mode": "background", "element": el(1)},
            {"cmd_id": "c5", "line": "type #2 \"Ada\"", "frame_seq": 1, "mode": "background", "element": el(2)},
        ]),
    );
    assert_eq!(r.len(), 5, "every line gets a result: {r:?}");
    for (i, id) in ["c1", "c2", "c3"].iter().enumerate() {
        assert_eq!(r[i]["cmd_id"], json!(id));
        assert_eq!(r[i]["ok"], json!(false), "{id} is refused: {}", r[i]);
        let why = r[i]["error"].as_str().expect("a refusal carries its reason");
        assert!(why.starts_with("background_focus: "), "{why}");
        assert!(why.contains("Drive mode"), "the reason says what to do instead: {why}");
    }
    // Pressing a button and typing into a field still run in Background.
    assert_eq!(r[3]["observed"]["via"], json!("ax-press"));
    assert_eq!(r[4]["observed"]["via"], json!("ax-insert"));
    let acted = h.acted.borrow();
    assert_eq!(acted.len(), 2, "the refused lines never reached the backend: {acted:?}");
    assert!(acted.iter().all(|(_, a)| *a != AxAction::Focus));
}

fn item_row(id: Option<&str>) -> AxNode {
    let mut remove = button("Remove", [450, 120, 100, 26], true);
    remove.id = Some("remove".into());
    AxNode {
        role: "row".into(),
        owner: Some(APP),
        enabled: true,
        title: Some("Item".into()),
        id: id.map(str::to_owned),
        rect: [20, 100, 550, 60],
        children: vec![remove],
        ..Default::default()
    }
}

#[test]
fn numbered_button_rechecks_its_enclosing_row() {
    for (before, after, child_id, stale) in [
        (Some("A"), Some("B"), "remove", true),
        (Some("A"), None, "remove", true),
        (Some("A"), Some("A"), "remove", false),
        (Some("A"), Some("A"), "other", true),
        (None, Some("B"), "remove", false),
    ] {
        let (mut c, mut brain, h) = session(Mode::Background, true);
        h.tree.borrow_mut().push(item_row(before));
        assert!(c.capture_once().unwrap());
        brain.expect("media");
        brain.expect("media.frame.meta");
        let table = brain.expect("ax.elements");
        assert_eq!(table["elements"][0]["id"], json!(before));
        assert_eq!(table["elements"][1]["title"], "Remove");

        let mut row = item_row(after);
        row.children[0].id = Some(child_id.into());
        h.tree.borrow_mut()[0] = row;
        let result = command(
            &mut brain,
            &mut c,
            json!([{"cmd_id":"c1", "line":"press #2", "frame_seq":1, "mode":"background", "element":{"table":"t1","n":2}}]),
        );
        assert_eq!(h.ax_reads.borrow().len(), 2);
        if stale {
            assert_eq!(result[0]["error"], "stale_target", "{before:?} -> {after:?}");
            assert!(h.acted.borrow().is_empty());
        } else {
            assert_eq!(result[0]["observed"]["via"], "ax-press");
            assert_eq!(h.acted.borrow().len(), 1);
        }
    }
}

#[test]
fn nested_button_uses_the_nearest_row_with_an_id() {
    for (inner_id, stale) in [(Some("child"), false), (None, true), (Some(""), true)] {
        let (mut c, mut brain, h) = session(Mode::Background, true);
        let mut outer = item_row(Some("A"));
        outer.rect = [10, 80, 580, 100];
        outer.children = vec![item_row(inner_id)];
        h.tree.borrow_mut().push(outer);
        assert!(c.capture_once().unwrap());
        brain.expect("media");
        brain.expect("media.frame.meta");
        let table = brain.expect("ax.elements");
        assert_eq!(table["elements"][2]["title"], "Remove");

        h.tree.borrow_mut()[0].id = Some("B".into());
        let result = command(
            &mut brain,
            &mut c,
            json!([{"cmd_id":"c1", "line":"press #3", "frame_seq":1, "mode":"background", "element":{"table":"t1","n":3}}]),
        );
        assert_eq!(h.ax_reads.borrow().len(), 2);
        if stale {
            assert_eq!(result[0]["error"], "stale_target", "inner ID {inner_id:?}");
            assert!(h.acted.borrow().is_empty());
        } else {
            assert_eq!(result[0]["observed"]["via"], "ax-press");
            assert_eq!(h.acted.borrow().len(), 1);
        }
    }
}

#[test]
fn a_private_row_id_never_crosses_the_wire() {
    let mut row = item_row(Some("offscreen-row"));
    row.rect[2] = 4000;
    let (elements, _) = freefall_client_core::privacy::element_table(&[row], APP, [640, 400]);
    assert_eq!(elements.len(), 1);
    let button = &elements[0];
    assert!(button.local_row.is_some());
    assert!(!format!("{button:?}").contains("offscreen-row"));
    let mut wire = json!(button);
    assert!(wire.get("local_row").is_none());
    wire["local_row"] = json!("foreign-row");
    let decoded: AxElement = serde_json::from_value(wire).unwrap();
    assert!(decoded.local_row.is_none());
}

#[test]
fn changing_only_a_local_row_id_issues_a_fresh_table() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    let mut row = item_row(Some("local-row-A"));
    // Only the button is in frame. Its row's centre is outside the capture.
    row.rect = [20, 100, 4000, 60];
    h.tree.borrow_mut().push(row);
    let mut capture = || {
        assert!(c.capture_once().unwrap());
        brain.expect("media");
        brain.expect("media.frame.meta");
        brain.expect("ax.elements")
    };
    let first = capture();
    assert_eq!(first["elements"].as_array().unwrap().len(), 1);
    assert_eq!(first["elements"][0]["title"], "Remove");
    assert!(!first.to_string().contains("local-row-A"));
    assert_eq!(capture()["unchanged"], true);
    h.tree.borrow_mut()[0].id = Some("B".into());
    let next = capture();
    assert_ne!(first["table"], next["table"]);
    assert_eq!(first["elements"], next["elements"]);
    assert_eq!(capture()["unchanged"], true);
}

#[test]
fn typing_requires_a_fresh_table_after_a_field_value_changes() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    h.tree.borrow_mut().push(AxNode {
        role: "field".into(),
        value: Some("1".into()),
        ..button("Quantity", [20, 20, 80, 30], true)
    });
    for (seq, value) in [(1, "1"), (2, "10")] {
        assert!(c.capture_once().unwrap());
        brain.expect("media");
        brain.expect("media.frame.meta");
        let table = brain.expect("ax.elements");
        assert_eq!(table["elements"][0]["value"], value);
        // Only the value changes between capture and the first insert.
        h.tree.borrow_mut()[0].value = Some("10".into());
        let r = command(
            &mut brain,
            &mut c,
            json!([{"cmd_id": format!("c{seq}"), "line": "type #1 \"0\"", "frame_seq": seq,
                    "mode": "background", "element": {"table": table["table"], "n": 1}}]),
        );
        if seq == 1 {
            assert_eq!(r[0]["error"], "stale_target");
            assert!(h.acted.borrow().is_empty());
        } else {
            assert_eq!(r[0]["observed"]["via"], "ax-insert");
            assert_eq!(h.acted.borrow().len(), 1);
        }
    }
}

#[test]
fn an_insert_must_reconfirm_a_value_the_planner_saw() {
    for before in [Some("1"), Some(""), None] {
        let (mut c, mut brain, h) = session(Mode::Background, true);
        h.tree.borrow_mut().push(AxNode {
            role: "field".into(),
            value: before.map(str::to_owned),
            ..button("Quantity", [20, 20, 80, 30], true)
        });
        assert!(c.capture_once().unwrap());
        brain.expect("media");
        brain.expect("media.frame.meta");
        let table = brain.expect("ax.elements");
        h.tree.borrow_mut()[0].value = None;
        let r = command(
            &mut brain,
            &mut c,
            json!([{"cmd_id": "c1", "line": "type #1 \"0\"", "frame_seq": 1,
                    "mode": "background", "element": {"table": table["table"], "n": 1}}]),
        );
        assert_eq!(h.ax_reads.borrow().len(), 2);
        if before.is_some() {
            assert_eq!(r[0]["error"], "stale_target");
            assert!(h.acted.borrow().is_empty());
        } else {
            assert_eq!(r[0]["observed"]["via"], "ax-insert");
            assert_eq!(h.acted.borrow().len(), 1);
        }
    }
}

#[test]
fn private_capture_stops_for_good_when_the_pid_is_reused() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    assert!(c.capture_once().unwrap());
    while !brain.idle() {}
    h.alive.borrow_mut().insert(APP.pid, 999); // same pid, another process
    assert!(!c.capture_once().unwrap());
    h.alive.borrow_mut().insert(APP.pid, APP.start_time);
    assert!(!c.capture_once().unwrap(), "latched");
    assert!(brain.idle(), "nothing sent after the guard tripped");
    assert_eq!(*h.grabs.borrow(), 2);
    assert!(c.log.iter().any(|l| l.contains("pid was reused")));
}

#[test]
fn stop_during_a_refresh_discards_only_what_has_not_been_sent() {
    for stage in ["before", "grab", "tree"] {
        let (mut c, mut brain, h) = session(Mode::Background, true);
        assert!(c.capture_once().unwrap());
        brain.expect("media");
        brain.expect("media.frame.meta");
        brain.expect("ax.elements");

        let grabs = h.grabs.clone();
        let reads = h.ax_reads.clone();
        let mut stop = vec![esc(1.0), esc(1.1)];
        c.set_user_monitor(Box::new(move || {
            if stage == "before"
                || (stage == "grab" && *grabs.borrow() == 2)
                || (stage == "tree" && reads.borrow().len() == 2)
            {
                std::mem::take(&mut stop)
            } else {
                vec![]
            }
        }));
        let sent = c.capture_once().unwrap();
        assert!(c.stopped(), "{stage}");
        assert_eq!(sent, stage == "tree");
        assert_eq!(*h.grabs.borrow(), if stage == "before" { 1 } else { 2 });
        assert_eq!(h.ax_reads.borrow().len(), if sent { 2 } else { 1 });
        if sent {
            assert_eq!(brain.expect("media")["seq"], 2);
            assert_eq!(brain.expect("media.frame.meta")["seq"], 2);
        }
        assert_eq!(brain.expect("computer.input.nack")["scope"], "escape");
        assert!(!c.capture_once().unwrap());
        assert!(brain.0.recv(Duration::ZERO).unwrap().is_none());
    }
}

#[test]
fn a_stop_while_reading_a_query_keeps_the_result_local() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect("media.frame.meta");
    brain.expect("ax.elements");
    let mut stop = vec![esc(1.0), esc(1.1)];
    c.set_user_monitor(Box::new(move || {
        if h.ax_reads.borrow().len() == 2 {
            std::mem::take(&mut stop)
        } else {
            vec![]
        }
    }));
    brain.say("ax.query", json!({"query_id":"q1"}));
    c.pump(T).unwrap();
    assert!(c.stopped());
    assert_eq!(brain.expect("computer.input.nack")["scope"], "escape");
    assert!(brain.0.recv(Duration::ZERO).unwrap().is_none());
}

#[test]
fn a_single_escape_between_frames_keeps_sharing() {
    let (mut c, mut brain, _) = session(Mode::Background, true);
    c.set_user_monitor(monitor(vec![vec![esc(1.0)]]));
    assert!(c.capture_once().unwrap());
    assert!(!c.stopped());
    brain.expect("media");
    brain.expect("media.frame.meta");
    brain.expect("ax.elements");
    assert!(brain.0.recv(Duration::ZERO).unwrap().is_none());
}

#[test]
fn escape_twice_nacks_and_stops_every_later_command() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    c.capture_once().unwrap();
    while !brain.idle() {}
    let esc = |t| UserEvent {
        kind: UserEventKind::KeyDown { escape: true },
        tag: 0,
        t,
    };
    assert_eq!(c.on_user_event(esc(1.0)).unwrap(), Decision::Ignore);
    assert_eq!(c.on_user_event(esc(1.4)).unwrap(), Decision::KillAll);
    assert_eq!(
        brain.expect("computer.input.nack"),
        json!({"scope": "escape", "cmd_ids": [], "released": []})
    );
    assert!(c.stopped());
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "c1", "line": "click 10 10", "frame_seq": 1, "mode": "background"}]),
    );
    assert_eq!(r[0]["ok"], json!(false));
    assert!(h.posted.borrow().is_empty());
    assert!(!c.capture_once().unwrap());
}

#[test]
fn windows_private_session_announces_the_selected_display_before_the_first_frame() {
    use freefall_client_core::backend::{Capture, Frame};
    use freefall_client_core::privacy::{CapturePlan, WindowInfo};

    struct Screens(fakes::FakeCapture);

    impl Capture for Screens {
        fn displays(&self) -> Vec<DisplayInfo> {
            let screen = |id, origin| DisplayInfo {
                id,
                origin,
                ..self.0.display.clone()
            };
            vec![
                screen(1, [0.0, 0.0]),
                screen(3, [1280.0, 0.0]),
                screen(7, [-1280.0, -200.0]),
            ]
        }
        fn display_bounds(&self, display: u32) -> Option<[f64; 4]> {
            let d = self.displays().into_iter().find(|d| d.id == display)?;
            Some([d.origin[0], d.origin[1], d.width_pt, d.height_pt])
        }
        fn windows(&self) -> Vec<WindowInfo> {
            vec![WindowInfo {
                owner: APP,
                rect: [-1280.0, -200.0, 1280.0, 800.0],
                on_screen: true,
            }]
        }
        fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String> {
            self.0.grab(display, plan)
        }
    }

    let (client_end, brain_end) = mem_pair();
    let mut brain = Brain(brain_end);
    brain.say("session.created", json!({"session": "s_1", "brain": "test"}));
    let (mut backends, h) = fakes::backends(Some(APP));
    backends.capture = Box::new(Screens(fakes::FakeCapture {
        owner: Some(APP),
        ..Default::default()
    }));
    let mut cfg = ClientConfig::new("stardive-windows/0.1");
    cfg.scope = CaptureScope::Private {
        display: 7,
        binding: APP,
        name: "FixtureApp".into(),
    };
    let mut c = Client::new(cfg, client_end, backends);
    c.start(T).unwrap();
    let create: SessionCreate = serde_json::from_value(brain.expect("session.create")).unwrap();
    assert_eq!(create.displays.iter().map(|d| d.id).collect::<Vec<_>>(), [7, 1, 3]);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    let meta = brain.expect("media.frame.meta");
    assert_eq!(meta["display"], 7);
    assert_eq!(meta["region"], json!([-1280.0, -200.0, 1280.0, 800.0]));
    brain.expect("ax.elements");
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "p", "line": "click 10 10", "frame_seq": 1, "mode": "drive"}]),
    );
    assert_eq!(r[0]["ok"], true);
    assert_eq!(h.posted.borrow()[0].1.to_string(), "mouse_move -1269.5 -189.5");
}

#[test]
fn each_capture_cycle_reads_the_live_display_layout() {
    // Public #748: a monitor moved after startup. The session refreshes the
    // layout before it reads bounds, so the frame's region follows the
    // monitor instead of the startup coordinates (Private mode found no
    // target window there before).
    use freefall_client_core::backend::{Capture, Frame};
    use freefall_client_core::privacy::{CapturePlan, WindowInfo};
    use std::cell::Cell;
    use std::rc::Rc;

    struct Moving {
        inner: fakes::FakeCapture,
        /// Where the OS has the monitor now; `live` catches up on refresh.
        os: Rc<Cell<[f64; 2]>>,
        live: [f64; 2],
    }

    impl Capture for Moving {
        fn refresh(&mut self) {
            self.live = self.os.get();
        }
        fn displays(&self) -> Vec<DisplayInfo> {
            vec![DisplayInfo {
                origin: self.live,
                ..self.inner.display.clone()
            }]
        }
        fn display_bounds(&self, _display: u32) -> Option<[f64; 4]> {
            let d = &self.inner.display;
            Some([self.live[0], self.live[1], d.width_pt, d.height_pt])
        }
        fn windows(&self) -> Vec<WindowInfo> {
            // Windows are always read live, as on Windows.
            let o = self.os.get();
            vec![WindowInfo {
                owner: APP,
                rect: [o[0] + 10.0, o[1] + 10.0, 400.0, 300.0],
                on_screen: true,
            }]
        }
        fn grab(&mut self, display: u32, plan: &CapturePlan) -> Result<Frame, String> {
            self.inner.grab(display, plan)
        }
    }

    let os = Rc::new(Cell::new([0.0, 0.0]));
    let (client_end, brain_end) = mem_pair();
    let mut brain = Brain(brain_end);
    brain.say("session.created", json!({"session": "s_1", "brain": "test"}));
    let (mut backends, _h) = fakes::backends(Some(APP));
    backends.capture = Box::new(Moving {
        inner: fakes::FakeCapture {
            owner: Some(APP),
            ..Default::default()
        },
        os: os.clone(),
        live: [0.0, 0.0],
    });
    let mut cfg = ClientConfig::new("stardive-windows/0.1");
    cfg.scope = CaptureScope::Private {
        display: 1,
        binding: APP,
        name: "FixtureApp".into(),
    };
    let mut c = Client::new(cfg, client_end, backends);
    c.start(T).unwrap();
    brain.expect("session.create");
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    assert_eq!(
        brain.expect("media.frame.meta")["region"],
        json!([2.0, 2.0, 416.0, 316.0])
    );
    brain.expect("ax.elements");

    // The user moves the monitor 1280 points right and 200 down. The
    // window keeps its place on it; the region (8 points of padding)
    // follows.
    os.set([1280.0, 200.0]);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    assert_eq!(
        brain.expect("media.frame.meta")["region"],
        json!([1282.0, 202.0, 416.0, 316.0])
    );
}

#[test]
fn session_create_carries_the_platform() {
    let (client_end, brain_end) = mem_pair();
    let mut brain = Brain(brain_end);
    brain.say("session.created", json!({"session": "s_1", "brain": "freefall/0.2"}));
    let mut c = Client::new(
        ClientConfig::new("stardive-windows/0.1"),
        client_end,
        fakes::backends(None).0,
    );
    c.start(Duration::from_secs(1)).unwrap();
    assert_eq!(brain.expect("session.create")["platform"], json!("windows"));
    let (_, mut brain2) = {
        let (client_end, brain_end) = mem_pair();
        let mut b = Brain(brain_end);
        b.say("session.created", json!({"session": "s_2", "brain": "freefall/0.2"}));
        let mut c = Client::new(
            ClientConfig::new("freefall-test/0.1"),
            client_end,
            fakes::backends(None).0,
        );
        c.start(Duration::from_secs(1)).unwrap();
        (c, b)
    };
    assert_eq!(
        brain2.expect("session.create").get("platform"),
        None,
        "absent means macos"
    );
}

fn drive_session() -> (Client<MemTransport>, Brain, FakeHandles) {
    drive_session_with(std::convert::identity)
}

fn drive_session_with(
    wrap: impl FnOnce(Box<dyn Input>) -> Box<dyn Input>,
) -> (Client<MemTransport>, Brain, FakeHandles) {
    let (client_end, brain_end) = mem_pair();
    let (mut backends, handles) = fakes::backends(None);
    backends.input = wrap(backends.input);
    let mut cfg = ClientConfig::new("freefall-test/0.1");
    cfg.mode = Mode::Drive;
    let mut brain = Brain(brain_end);
    brain.say("session.created", json!({"session": "s_1", "brain": "freefall/0.2"}));
    let mut c = Client::new(cfg, client_end, backends);
    c.start(Duration::from_secs(1)).unwrap();
    brain.expect("session.create");
    assert!(c.capture_once().unwrap());
    while !brain.idle() {}
    (c, brain, handles)
}

fn cmd(id: &str, line: &str) -> Value {
    json!({"cmd_id": id, "line": line, "frame_seq": 1, "mode": "drive"})
}

/// A monitor that hands out one batch of user events per poll, in order.
fn monitor(polls: Vec<Vec<UserEvent>>) -> Box<dyn FnMut() -> Vec<UserEvent>> {
    let mut polls = polls.into_iter();
    Box::new(move || polls.next().unwrap_or_default())
}

const CLICK: UserEvent = UserEvent {
    kind: UserEventKind::MouseDown,
    tag: 0,
    t: 1.0,
};

fn esc(t: f64) -> UserEvent {
    UserEvent {
        kind: UserEventKind::KeyDown { escape: true },
        tag: 0,
        t,
    }
}

#[test]
fn bare_mouse_release_uses_the_held_button_across_batches() {
    for button in ["left", "right", "middle"] {
        let (mut c, mut brain, h) = drive_session();
        let down = cmd("down", &format!("hold mouse {button}"));
        let start = json!([cmd("key", "hold shift"), cmd("start", "move 10 70"), down]);
        assert!(command(&mut brain, &mut c, start).iter().all(|r| r["ok"] == true));
        let end = json!([cmd("end", "move 20 80"), cmd("up", "release mouse")]);
        let r = command(&mut brain, &mut c, end);
        assert_eq!(r[1]["cmd_id"], "up");
        assert_eq!(r[1]["observed"]["via"], "hid-events");
        let up = h.posted.borrow().last().unwrap().1.to_string();
        assert_eq!(up, format!("mouse_up {button}"));
        assert_eq!(h.held.borrow().names(), ["shift"]);
        assert_eq!(c.release_input(), ["shift"]);
    }
}

#[test]
fn bare_mouse_release_does_not_post_an_unheld_button() {
    let (mut c, mut brain, h) = drive_session();
    let batch = json!([cmd("key", "hold shift"), cmd("none", "release mouse")]);
    let r = command(&mut brain, &mut c, batch);
    assert_eq!(r[1]["ok"], true);
    assert_eq!(r[1]["observed"]["via"], "noop");
    assert_eq!(h.posted.borrow().len(), 1);
    assert_eq!(h.held.borrow().names(), ["shift"]);
}

#[test]
fn bare_mouse_release_never_guesses_between_buttons() {
    let (mut c, mut brain, h) = drive_session();
    let batch = json!([
        cmd("a", "hold mouse middle"),
        cmd("b", "hold mouse right"),
        cmd("unknown", "release mouse"),
        cmd("right", "release mouse right"),
        cmd("middle", "release mouse")
    ]);
    let r = command(&mut brain, &mut c, batch);
    assert_eq!(r[2]["ok"], false);
    assert!(r[2]["error"].as_str().unwrap().starts_with("bad_command:"));
    let posts: Vec<_> = h.posted.borrow().iter().map(|(_, e)| e.to_string()).collect();
    assert_eq!(
        posts,
        [
            "mouse_down middle",
            "mouse_down right",
            "mouse_up right",
            "mouse_up middle"
        ]
    );
    assert!(h.held.borrow().is_empty());
}

/// A backend with either no report or only the generic "mouse" name.
struct NoNamedButtons(Box<dyn Input>, bool);

impl Input for NoNamedButtons {
    fn name(&self) -> &'static str {
        "unreported"
    }

    fn held(&self) -> Vec<String> {
        if self.1 && self.0.held().iter().any(|s| s.starts_with("mouse_")) {
            vec!["mouse".into()]
        } else {
            Vec::new()
        }
    }

    fn post(
        &mut self,
        events: &[PlannedEvent],
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        self.0.post(events, mode, target)
    }
}

#[test]
fn bare_mouse_release_without_a_report_needs_a_successful_hold_in_this_session() {
    for generic in [false, true] {
        let (mut c, mut brain, h) = drive_session_with(|input| Box::new(NoNamedButtons(input, generic)));
        for button in ["left", "middle", "right"] {
            let down = cmd("down", &format!("hold mouse {button}"));
            command(&mut brain, &mut c, json!([down]));
            let up = json!([cmd("up", "release mouse"), cmd("again", "release mouse")]);
            let r = command(&mut brain, &mut c, up);
            assert_eq!(r[0]["observed"]["via"], "hid-events");
            assert_eq!(r[1]["observed"]["via"], "noop");
            let last = h.posted.borrow().last().unwrap().1.to_string();
            assert_eq!(last, format!("mouse_up {button}"));
            assert!(h.held.borrow().is_empty());
        }
        *h.fail_after.borrow_mut() = Some(0);
        let failed = json!([cmd("failed", "hold mouse right"), cmd("none", "release mouse")]);
        let r = command(&mut brain, &mut c, failed);
        assert_eq!(r[0]["ok"], false);
        assert_eq!(r[1]["observed"]["via"], "noop");
        assert_eq!(h.posted.borrow().len(), 6);
    }
}

#[test]
fn escape_twice_releases_what_the_agent_holds() {
    let (mut c, mut brain, h) = drive_session();
    let r = command(
        &mut brain,
        &mut c,
        json!([cmd("c1", "hold control"), cmd("c2", "hold mouse")]),
    );
    assert!(r.iter().all(|r| r["ok"] == json!(true)), "{r:?}");
    assert_eq!(h.held.borrow().names(), ["control", "mouse_left"]);
    c.on_user_event(esc(1.0)).unwrap();
    // The first Esc while the agent holds keys is already a takeover: it lets go.
    let first = brain.expect("computer.input.nack");
    assert_eq!(first["scope"], json!("user-input"));
    assert_eq!(first["released"], json!(["control", "mouse_left"]));
    assert_eq!(c.on_user_event(esc(1.3)).unwrap(), Decision::KillAll);
    assert_eq!(brain.expect("computer.input.nack")["scope"], json!("escape"));
    assert!(h.held.borrow().is_empty());
    let posted = h.posted.borrow();
    let tail: Vec<String> = posted.iter().rev().take(2).map(|(_, e)| e.to_string()).collect();
    assert_eq!(
        tail,
        ["key_up control", "mouse_up left"],
        "button up, then the key, actually posted"
    );
}

#[test]
fn a_stop_mid_drag_lets_go_where_the_button_went_down() {
    // Esc twice, a takeover or exit while the agent drags: letting go over
    // whatever the pointer was dragged onto would fire it.
    let lines = ["move 10 72", "hold mouse", "move 640 360"];
    for stop in ["esc", "exit"] {
        let (mut c, mut brain, h) = drive_session();
        let batch: Vec<Value> = lines
            .iter()
            .enumerate()
            .map(|(i, l)| cmd(&format!("c{i}"), l))
            .collect();
        let r = command(&mut brain, &mut c, json!(batch));
        assert!(r.iter().all(|r| r["ok"] == json!(true)), "{r:?}");
        let down = h.posted.borrow()[0].1.to_string(); // the move before the button went down
        if stop == "esc" {
            c.on_user_event(esc(1.0)).unwrap();
        } else {
            drop(c);
        }
        let posted = h.posted.borrow();
        let tail: Vec<String> = posted.iter().rev().take(2).rev().map(|(_, e)| e.to_string()).collect();
        assert_eq!(tail, [down.as_str(), "mouse_up left"], "{stop}");
        assert!(h.held.borrow().is_empty());
    }
    // The brain's own `release all` ends the drag where the pointer is.
    let (mut c, mut brain, h) = drive_session();
    let mut batch: Vec<Value> = lines
        .iter()
        .enumerate()
        .map(|(i, l)| cmd(&format!("c{i}"), l))
        .collect();
    batch.push(cmd("c9", "release all"));
    command(&mut brain, &mut c, json!(batch));
    let posted: Vec<String> = h.posted.borrow().iter().map(|(_, e)| e.to_string()).collect();
    assert_eq!(posted.len(), 4, "{posted:?}"); // no move back
    assert_eq!(posted[3], "mouse_up left");
}

#[test]
fn takeover_fires_while_a_batch_runs_and_the_rest_never_runs() {
    let (mut c, mut brain, h) = drive_session();
    // Nothing before c1; the user clicks before c2.
    c.set_user_monitor(monitor(vec![vec![], vec![CLICK]]));
    brain.say(
        "computer.commands",
        json!({"cmds": [cmd("c1", "hold shift"), cmd("c2", "press a"), cmd("c3", "press b")]}),
    );
    c.pump(T).unwrap();
    let nack = brain.expect("computer.input.nack");
    assert_eq!(
        nack,
        json!({"scope": "user-input", "cmd_ids": ["c2", "c3"], "released": ["shift"]})
    );
    let results = brain.expect("computer.command.results")["results"]
        .as_array()
        .unwrap()
        .clone();
    assert_eq!(results[0]["ok"], json!(true));
    for r in &results[1..] {
        assert_eq!(r["error"], json!("bad_command: interrupted by the user"));
    }
    let keys: Vec<String> = h.posted.borrow().iter().map(|(_, e)| e.to_string()).collect();
    assert_eq!(
        keys,
        ["key_down shift", "key_up shift"],
        "c2 and c3 never posted, shift let go"
    );
}

#[test]
fn escape_twice_mid_batch_stops_before_the_next_command_in_any_mode() {
    // Background: takeover is off, Esc twice still stops the batch at once.
    let (mut c, mut brain, h) = session(Mode::Background, true);
    c.capture_once().unwrap();
    while !brain.idle() {}
    c.set_user_monitor(monitor(vec![vec![], vec![esc(1.0), esc(1.2)]]));
    let bg = |id: &str, n: u32| json!({"cmd_id": id, "line": format!("click {n} {n}"), "frame_seq": 1, "mode": "background"});
    brain.say(
        "computer.commands",
        json!({"cmds": [bg("c1", 10), bg("c2", 20), bg("c3", 30)]}),
    );
    c.pump(T).unwrap();
    assert_eq!(
        brain.expect("computer.input.nack"),
        json!({"scope": "escape", "cmd_ids": ["c2", "c3"], "released": []})
    );
    let results = brain.expect("computer.command.results")["results"]
        .as_array()
        .unwrap()
        .clone();
    assert_eq!(
        results.iter().map(|r| r["ok"].as_bool().unwrap()).collect::<Vec<_>>(),
        [true, false, false]
    );
    assert!(c.stopped());
    assert_eq!(h.posted.borrow().len(), 3, "only c1's move, down and up");
    // Every later batch is refused.
    let r = command(&mut brain, &mut c, json!([bg("c4", 40)]));
    assert_eq!(r[0]["error"], json!("bad_command: stopped by the user"));
    assert_eq!(h.posted.borrow().len(), 3);
}

#[test]
fn the_runner_loop_sees_takeover_while_the_agent_holds_a_key() {
    // Between brain messages nothing is in flight; a held key still makes the agent busy.
    let (mut c, mut brain, h) = drive_session();
    command(&mut brain, &mut c, json!([cmd("c1", "hold control")]));
    c.set_user_monitor(monitor(vec![vec![CLICK]]));
    assert_eq!(c.poll_user().unwrap(), Decision::Interrupt);
    assert_eq!(brain.expect("computer.input.nack")["released"], json!(["control"]));
    assert!(h.held.borrow().is_empty());
    // Nothing held, nothing in flight: a click is the user's own business.
    c.set_user_monitor(monitor(vec![vec![CLICK]]));
    assert_eq!(c.poll_user().unwrap(), Decision::Ignore);
}

#[test]
fn background_mode_never_takes_over_but_esc_twice_still_stops() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    c.capture_once().unwrap();
    while !brain.idle() {}
    c.set_user_monitor(monitor(vec![vec![], vec![CLICK], vec![CLICK]]));
    let bg = |id: &str, line: &str| json!({"cmd_id": id, "line": line, "frame_seq": 1, "mode": "background"});
    let r = command(
        &mut brain,
        &mut c,
        json!([bg("c1", "click 10 10"), bg("c2", "click 20 20")]),
    );
    assert!(
        r.iter().all(|r| r["ok"] == json!(true)),
        "the user keeps working elsewhere: {r:?}"
    );
    assert_eq!(h.posted.borrow().len(), 6);
    c.set_user_monitor(monitor(vec![vec![esc(2.0), esc(2.2)]]));
    assert_eq!(c.poll_user().unwrap(), Decision::KillAll);
    assert!(c.stopped());
}

#[test]
fn a_failed_post_releases_and_so_do_release_all_and_exit() {
    let (mut c, mut brain, h) = drive_session();
    // Windows cuts the post short after the first event of `press control+c`.
    *h.fail_after.borrow_mut() = Some(1);
    let r = command(&mut brain, &mut c, json!([cmd("c1", "press control+c")]));
    assert_eq!(r[0]["ok"], json!(false));
    assert!(h.held.borrow().is_empty(), "control was let go");
    assert!(
        h.released.borrow().contains(&vec!["control".to_string()]),
        "{:?}",
        h.released.borrow()
    );
    assert_eq!(h.posted.borrow().last().unwrap().1.to_string(), "key_up control");
    // `release all` lets go of everything.
    command(&mut brain, &mut c, json!([cmd("c2", "hold shift")]));
    let r = command(&mut brain, &mut c, json!([cmd("c3", "release all")]));
    assert_eq!(r[0]["observed"]["released"], json!(["shift"]));
    // Exit (or an error unwinding the client) lets go too.
    command(&mut brain, &mut c, json!([cmd("c4", "hold option")]));
    drop(c);
    assert_eq!(h.released.borrow().last().unwrap(), &vec!["option".to_string()]);
    assert!(h.held.borrow().is_empty());
}

#[test]
fn windows_open_capability_requires_native_input_and_owner_full_screen_drive() {
    for (mode, private, owner, native, offered) in [
        (Mode::Drive, false, true, true, true),
        (Mode::Background, false, true, true, false),
        (Mode::Drive, true, true, true, false),
        (Mode::Drive, false, false, true, false),
        (Mode::Drive, false, true, false, false),
    ] {
        let mut cfg = ClientConfig::new("stardive-windows/test");
        cfg.mode = mode;
        cfg.owner_token = owner.then(|| "owner-secret".into());
        if private {
            cfg.scope = CaptureScope::Private {
                display: 1,
                binding: APP,
                name: "FixtureApp".into(),
            };
        }
        let (mut b, _) = fakes::backends(private.then_some(APP));
        if native {
            b.input = Box::new(OffTargetInput {
                inner: b.input,
                error: "off_target_window",
            });
        }
        let (_, _, create) = start_with_owner(cfg, b);
        assert_eq!(
            create["capabilities"]
                .as_array()
                .unwrap()
                .contains(&json!("input.open_app")),
            offered
        );
    }
}

#[test]
fn windows_open_only_reaches_backend_for_owner_drive_on_full_display() {
    for (private, owner, reaches_backend) in [(false, true, true), (false, false, false), (true, true, false)] {
        let (mut c, mut brain, h) = session(Mode::Drive, private);
        c.cfg.platform = Some("windows".into());
        c.cfg.owner_token = owner.then(|| "test".into());
        let open = json!([{"cmd_id":"c1","line":"open \"FixtureApp\"","frame_seq":1,"mode":"drive"}]);
        let result = command(&mut brain, &mut c, open);
        // FakeInput uses the trait default. Reaching it is distinct from
        // being refused by the mode/scope checks before app resolution.
        assert_eq!(result[0]["error"] == "unsupported_app", reaches_backend);
        assert_eq!(result[0]["ok"], false);
        assert!(h.posted.borrow().is_empty());
    }
}

#[test]
fn open_never_leaves_the_private_target() {
    let open = |name: &str, mode: &str| json!([{"cmd_id": "c1", "line": format!("open \"{name}\""), "frame_seq": 1, "mode": mode}]);
    let (mut c, mut brain, h) = session(Mode::Background, true);
    let r = command(&mut brain, &mut c, open("Notepad", "background"));
    assert_eq!(r[0]["error"], json!("off_target_app"));
    let r = command(&mut brain, &mut c, open("fixtureapp.exe", "background"));
    assert_eq!(
        r[0]["error"],
        json!("bad_command: this client cannot open apps or folders yet")
    );
    assert!(h.posted.borrow().is_empty());
}

#[test]
fn client_state_never_names_another_app() {
    let (mut c, mut brain, _) = session(Mode::Background, true);
    let other = TargetBinding { pid: 7, start_time: 7 };
    c.send_state(vec![], Point { x: 1.0, y: 2.0 }, Some(other)).unwrap();
    assert_eq!(brain.expect("client.state")["frontmost_app"], Value::Null);
    c.send_state(vec![], Point { x: 1.0, y: 2.0 }, Some(APP)).unwrap();
    assert_eq!(brain.expect("client.state")["frontmost_app"], json!("FixtureApp"));
}

#[test]
fn capture_auto_reports_frontmost_changes_and_deduplicates_in_private_mode() {
    let (mut c, mut brain, h) = session(Mode::Background, true);
    let other = TargetBinding { pid: 7, start_time: 7 };
    *h.frontmost.borrow_mut() = Some(Some(APP));
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect("media.frame.meta");
    brain.expect("ax.elements");
    assert_eq!(brain.expect("client.state")["frontmost_app"], json!("FixtureApp"));
    // Unchanged frontmost: no duplicate client.state.
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect("media.frame.meta");
    brain.expect("ax.elements");
    assert!(brain.idle());
    // Another app moves to front: frontmost_app transitions to null (never leaks its name).
    *h.frontmost.borrow_mut() = Some(Some(other));
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect("media.frame.meta");
    brain.expect("ax.elements");
    assert_eq!(brain.expect("client.state")["frontmost_app"], Value::Null);
}

#[test]
fn a_wait_holds_back_later_commands_and_the_session_stays_responsive() {
    let (mut c, mut brain, _) = session(Mode::Drive, false);
    let ids = |v: Value| -> Vec<Value> {
        let results = v["results"].as_array().unwrap();
        results.iter().map(|r| r["cmd_id"].clone()).collect()
    };
    let start = Instant::now();
    let line = |id: &str, line: &str| json!({"cmd_id": id, "line": line});
    brain.say(
        "computer.commands",
        json!({"cmds": [line("c1", "say \"a\""), line("c2", "wait 150"), line("c3", "say \"b\"")]}),
    );
    c.pump(T).unwrap();
    assert_eq!(ids(brain.expect("computer.command.results")), ["c1"]);
    // Frames, queries and more commands are handled while it waits.
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect("media.frame.meta");
    brain.say("ax.query", json!({"query_id": "q1"}));
    c.pump(T).unwrap();
    brain.expect("ax.result");
    brain.say("computer.commands", json!({"cmds": [line("c4", "say \"c\"")]}));
    c.pump(T).unwrap();
    assert!(brain.idle(), "c4 keeps its place in the queue");
    while c.results.len() < 4 {
        c.pump(Duration::from_secs(5)).unwrap(); // returns when the wait is over, not after 5 s
    }
    let took = start.elapsed();
    assert!(
        took >= Duration::from_millis(150) && took < Duration::from_secs(3),
        "{took:?}"
    );
    assert_eq!(ids(brain.expect("computer.command.results")), ["c2", "c3", "c4"]);
}

#[test]
fn stop_cuts_a_wait_short_and_drops_what_follows() {
    let batch = json!({"cmds": [cmd("c1", "hold shift"), cmd("c2", "wait 60"), cmd("c3", "press a")]});
    let (mut c, mut brain, h) = drive_session();
    brain.say("computer.commands", batch.clone());
    c.pump(T).unwrap();
    brain.expect("computer.command.results");
    assert_eq!(c.on_user_event(CLICK).unwrap(), Decision::Interrupt);
    assert_eq!(
        brain.expect("computer.input.nack"),
        json!({"scope": "user-input", "cmd_ids": ["c2", "c3"], "released": ["shift"]})
    );
    let refused = brain.expect("computer.command.results")["results"].clone();
    assert_eq!(refused[1]["error"], json!("bad_command: interrupted by the user"));

    // The brain ends the task: nothing is sent back, and Shift comes up.
    brain.say("computer.commands", batch);
    c.pump(T).unwrap();
    brain.expect("computer.command.results");
    brain.say("computer.label.updated", json!({"label": "Paused"}));
    std::thread::sleep(Duration::from_millis(80)); // the wait is over too, but the task ended first
    c.pump(T).unwrap();
    c.pump(Duration::ZERO).unwrap();
    assert!(brain.idle());
    let posted: Vec<String> = h.posted.borrow().iter().map(|(_, e)| e.to_string()).collect();
    let once = ["key_down shift", "key_up shift"];
    assert_eq!(posted, [once, once].concat(), "never `press a`");
}

/// Accept a move between refusals. Leave input classification to the session.
struct OffTargetInput {
    inner: Box<dyn Input>,
    error: &'static str,
}

impl Input for OffTargetInput {
    fn supports_open_app(&self) -> bool {
        true
    }

    fn open_app(&mut self, name: &str) -> Result<(), String> {
        if name == "FixtureApp" {
            Ok(())
        } else {
            Err("unsupported_app".into())
        }
    }

    fn open_state(&self) -> &'static str {
        "foreground"
    }

    fn name(&self) -> &'static str {
        self.inner.name()
    }

    fn post(
        &mut self,
        events: &[PlannedEvent],
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        if matches!(events, [PlannedEvent::MouseMove { .. }]) {
            self.inner.post(events, mode, target)
        } else {
            Err(self.error.into())
        }
    }

    fn release_all(&mut self) -> Result<Vec<String>, String> {
        self.inner.release_all()
    }
}

#[test]
fn foreground_readback_binds_latest_activation_and_never_returns_controls() {
    let (mut c, mut brain, _) = off_target_session("fixture", Mode::Drive, "off_target_window");
    c.cfg.platform = Some("windows".into());
    c.cfg.owner_token = Some("test".into());
    c.cfg.scope = CaptureScope::FullScreen { display: 1 };
    let check = |c: &mut Client<MemTransport>, brain: &mut Brain, id: &str, expected: &str| {
        brain.say("ax.query", json!({"query_id":"q", "open_cmd_id":id}));
        c.pump(T).unwrap();
        assert_eq!(
            brain.expect("ax.result"),
            json!({"query_id":"q","open_state":expected,"app":null,"elements":[]})
        );
    };
    check(&mut c, &mut brain, "c1", "unknown");
    let open = json!([{"cmd_id":"c1","line":"open \"FixtureApp\"","frame_seq":1,"mode":"drive"}]);
    assert_eq!(command(&mut brain, &mut c, open)[0]["ok"], true);
    check(&mut c, &mut brain, "stale", "unknown");
    check(&mut c, &mut brain, "c1", "foreground");
    let bad = json!([{"cmd_id":"c2","line":"open \"Missing\"","frame_seq":1,"mode":"drive"}]);
    assert_eq!(command(&mut brain, &mut c, bad)[0]["ok"], false);
    check(&mut c, &mut brain, "c1", "unknown");
}

fn off_target_session(client: &str, mode: Mode, error: &'static str) -> (Client<MemTransport>, Brain, FakeHandles) {
    let (client_end, brain_end) = mem_pair();
    let (mut backends, h) = fakes::backends(Some(APP));
    backends.input = Box::new(OffTargetInput {
        inner: backends.input,
        error,
    });
    let mut cfg = ClientConfig::new(client);
    cfg.mode = mode;
    cfg.scope = CaptureScope::Private {
        display: 1,
        binding: APP,
        name: "FixtureApp".into(),
    };
    let mut brain = Brain(brain_end);
    brain.say("session.created", json!({"session": "s_1", "brain": "freefall/0.2"}));
    let mut c = Client::new(cfg, client_end, backends);
    c.start(T).unwrap();
    brain.expect("session.create");
    assert!(c.capture_once().unwrap());
    while !brain.idle() {}
    (c, brain, h)
}

#[test]
fn background_off_target_window_refusals_get_distinct_local_hints() {
    let (mut c, mut brain, h) = off_target_session("stardive-windows/0.1", Mode::Background, "off_target_window");
    let bg = |id: &str, line: &str| json!({"cmd_id": id, "line": line, "frame_seq": 1, "mode": "background"});
    let r = command(
        &mut brain,
        &mut c,
        json!([
            bg("p1", "click 10 20"),
            bg("ok", "move 30 40"),
            bg("k1", r#"type "search words""#),
            bg("k2", "press return"),
            bg("p2", "scroll 20 30 0 1"),
        ]),
    );
    assert_eq!(r.len(), 5);
    for (res, id) in r.iter().zip(["p1", "ok", "k1", "k2", "p2"]) {
        assert_eq!(res["cmd_id"], id);
        assert_eq!(res["ok"], id == "ok");
        if id == "ok" {
            assert_eq!(res["observed"]["via"], "pid-events");
        } else {
            assert_eq!(res["error"], "off_target_window");
            assert!(res.get("observed").is_none());
        }
    }
    let pointer = "Background pointer input refused. Check that the requested point is inside the target window and unobstructed.";
    let keyboard = "Background keyboard/text input refused. Check that the target window is still open and the intended field is selected.";
    assert_eq!(
        c.refusal_hints().collect::<Vec<_>>(),
        [
            format!("p1: {pointer}"),
            format!("k1: {keyboard}"),
            format!("k2: {keyboard}"),
            format!("p2: {pointer}")
        ]
    );
    assert!(c.log.is_empty() && c.said.is_empty());
    assert_eq!(h.posted.borrow().len(), 1);
    assert_eq!(h.released.borrow().len(), 4);
}

#[test]
fn off_target_window_hints_stay_gated_to_exact_windows_background_post_failures() {
    let windows = "stardive-windows/0.1";
    for (client, mode, error) in [
        ("stardive-linux/0.1", Mode::Background, "off_target_window"),
        (windows, Mode::Drive, "off_target_window"),
        (
            windows,
            Mode::Background,
            "off_target_window: the target app is not in front",
        ),
        (windows, Mode::Background, "input: blocked part way (fake)"),
    ] {
        let (mut c, mut brain, _) = off_target_session(client, mode, error);
        let r = command(
            &mut brain,
            &mut c,
            json!([{"cmd_id": "c1", "line": "click 10 10", "frame_seq": 1}]),
        );
        assert_eq!(r[0]["error"], error);
        assert!(c.refusal_hints().next().is_none());
    }

    let (mut c, mut brain, _) = off_target_session(windows, Mode::Background, "off_target_window");
    let r = command(
        &mut brain,
        &mut c,
        json!([
            {"cmd_id": "c1", "line": "click 10 10", "frame_seq": 99},
            {"cmd_id": "c2", "line": "press #1", "frame_seq": 1, "element": {"table": "t9", "n": 1}},
        ]),
    );
    assert_eq!(r[0]["error"], "no_frame_mapping");
    assert_eq!(r[1]["error"], "stale_target");
    assert!(c.refusal_hints().next().is_none());

    c.cfg.scope = CaptureScope::FullScreen { display: 1 };
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "c3", "line": "press return", "frame_seq": 1}]),
    );
    assert_eq!(r[0]["error"], "no_target_app");
    assert!(c.refusal_hints().next().is_none());
}

#[test]
fn unsupported_directory_queries_do_not_expand_to_a_private_tree() {
    assert!(!CAPABILITIES.contains(&"ax.directory"));
    let (mut c, mut brain, h) = session(Mode::Background, true);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect(ev::FRAME_META);
    brain.expect(ev::AX_ELEMENTS);
    let count = h.ax_reads.borrow().len();
    for query in [
        json!({"query_id":"q3", "directory_side":"right"}),
        json!({"query_id":"q4", "directory_app":"Files"}),
        json!({"query_id":"q2", "directory_frame":1, "directory_names":["Folder"], "directory_gesture":"open"}),
    ] {
        brain.say("ax.query", query);
        c.pump(T).unwrap();
        let reply = brain.expect("ax.result");
        assert_eq!(reply["elements"], json!([]));
        assert_eq!(h.ax_reads.borrow().len(), count);
    }
}

#[test]
fn a_nearby_twin_on_either_read_refuses_the_element_action() {
    let one = button("Next", [10, 20, 30, 40], true);
    let twin = button("Next", [11, 20, 30, 40], true);
    for appeared in [false, true] {
        let (mut c, mut brain, h) = session(Mode::Background, true);
        let lone = vec![one.clone()];
        let both = vec![one.clone(), twin.clone()];
        let (before, after) = if appeared { (lone, both) } else { (both, lone) };
        *h.tree.borrow_mut() = before;
        assert!(c.capture_once().unwrap());
        brain.expect("media");
        brain.expect("media.frame.meta");
        let table = brain.expect("ax.elements");
        *h.tree.borrow_mut() = after;
        let cmd = json!({"cmd_id":"c1","line":"press #1","frame_seq":1,"mode":"background",
            "element":{"table":table["table"],"n":1}});
        let result = command(&mut brain, &mut c, json!([cmd]));
        assert_eq!(result[0]["error"], "off_target_element: more than one element matches");
        assert!(h.acted.borrow().is_empty() && h.posted.borrow().is_empty());
    }
}

type ObservedFrames = std::rc::Rc<std::cell::RefCell<Vec<(TargetBinding, [f64; 4], u32)>>>;
type GuardedCalls = std::rc::Rc<std::cell::RefCell<Vec<(TargetBinding, u32, u32)>>>;

struct PrivateClickSupportInput {
    inner: Box<dyn Input>,
    observed: ObservedFrames,
    guarded: GuardedCalls,
}

impl Input for PrivateClickSupportInput {
    fn supports_private_click(&self) -> bool {
        true
    }

    fn observe_private_frame(&mut self, target: TargetBinding, region: [f64; 4], seq: u32) {
        self.observed.borrow_mut().push((target, region, seq));
    }

    fn guarded_click(
        &mut self,
        _events: &[PlannedEvent],
        target: TargetBinding,
        source: u32,
        latest: u32,
    ) -> Result<&'static str, String> {
        self.guarded.borrow_mut().push((target, source, latest));
        Ok("pid-events")
    }

    fn name(&self) -> &'static str {
        self.inner.name()
    }

    fn post(
        &mut self,
        events: &[PlannedEvent],
        mode: Mode,
        target: Option<TargetBinding>,
    ) -> Result<&'static str, String> {
        self.inner.post(events, mode, target)
    }

    fn held(&self) -> Vec<String> {
        self.inner.held()
    }

    fn release_all(&mut self) -> Result<Vec<String>, String> {
        self.inner.release_all()
    }
}

fn start_with_owner(
    cfg: ClientConfig,
    backends: freefall_client_core::backend::Backends,
) -> (Client<MemTransport>, Brain, Value) {
    let (client_end, brain_end) = mem_pair();
    let mut brain = Brain(brain_end);
    let token = cfg.owner_token.clone();
    let mut c = Client::new(cfg, client_end, backends);
    let handle = std::thread::spawn(move || {
        let create = brain.expect("session.create");
        let mut created = json!({"session": "s_1", "brain": "freefall/0.2"});
        if let (Some(tok), Some(nonce)) = (token.as_deref(), create["owner_nonce"].as_str()) {
            created["owner_proof"] = json!(freefall_client_core::owner::proof(
                tok,
                freefall_client_core::owner::Role::Brain,
                nonce
            ));
        }
        brain.say("session.created", created);
        (brain, create)
    });
    c.start(Duration::from_secs(1)).unwrap();
    let (brain, create) = handle.join().unwrap();
    (c, brain, create)
}

#[test]
fn unsupported_private_click_commands_never_downgrade_or_wait() {
    assert!(!CAPABILITIES.contains(&"input.private_click"));
    let (backends, h) = fakes::backends(Some(APP));
    let mut cfg = ClientConfig::new("stardive-windows/0.1");
    cfg.mode = Mode::Background;
    cfg.owner_token = Some("owner-secret".into());
    cfg.scope = CaptureScope::Private {
        display: 1,
        binding: APP,
        name: "FixtureApp".into(),
    };
    let (mut c, mut brain, create) = start_with_owner(cfg, backends);
    let caps = create["capabilities"].as_array().unwrap();
    assert!(!caps.contains(&json!("input.private_click")));

    for _ in 0..2 {
        assert!(c.capture_once().unwrap());
        brain.expect("media");
        brain.expect(ev::FRAME_META);
        brain.expect(ev::AX_ELEMENTS);
    }

    let plain = json!({"cmd_id": "plain", "line": "click 640 400", "seq": 1, "frame_seq": 1, "mode": "background"});
    for value in [
        json!(2),
        json!(1),
        json!(0),
        json!(-1),
        json!(false),
        json!(true),
        Value::Null,
        json!("2"),
        json!(2.0),
        json!(4_294_967_296_u64),
    ] {
        let mut guarded = plain.clone();
        guarded["cmd_id"] = json!("guarded");
        guarded["private_click_seq"] = value;
        let r = command(&mut brain, &mut c, json!([guarded]));
        assert_eq!(r[0]["ok"], false);
        assert_eq!(r[0]["error"], "stale_target");
        assert!(h.posted.borrow().is_empty());
    }

    // Even an invalid guarded wait is rejected immediately without delaying the queue.
    for value in [json!(2), Value::Null, json!(false)] {
        let wait = json!({
            "cmd_id": "wait",
            "line": "wait 10000",
            "seq": 1,
            "frame_seq": 1,
            "private_click_seq": value,
            "mode": "background"
        });
        let r = command(&mut brain, &mut c, json!([wait, plain]));
        assert_eq!(r[0]["ok"], false);
        assert_eq!(r[0]["error"], "stale_target");
        assert_eq!(r[1]["cmd_id"], "plain");
        assert_eq!(r[1]["ok"], true);
    }
    assert_eq!(h.posted.borrow().len(), 9);
}

#[test]
fn private_click_capability_requires_windows_owner_private_background_and_backend() {
    use std::cell::RefCell;
    use std::rc::Rc;

    for (platform, token, private, mode, supported, want) in [
        (
            Some("windows"),
            Some("owner-secret"),
            true,
            Mode::Background,
            true,
            true,
        ),
        (Some("linux"), Some("owner-secret"), true, Mode::Background, true, false),
        (None, Some("owner-secret"), true, Mode::Background, true, false),
        (Some("windows"), None, true, Mode::Background, true, false),
        (Some("windows"), Some(""), true, Mode::Background, true, false),
        (Some("windows"), Some("   "), true, Mode::Background, true, false),
        (
            Some("windows"),
            Some("owner-secret"),
            false,
            Mode::Background,
            true,
            false,
        ),
        (Some("windows"), Some("owner-secret"), true, Mode::Drive, true, false),
        (
            Some("windows"),
            Some("owner-secret"),
            true,
            Mode::Background,
            false,
            false,
        ),
    ] {
        let (mut backends, h) = fakes::backends(private.then_some(APP));
        let observed = Rc::new(RefCell::new(Vec::new()));
        let guarded = Rc::new(RefCell::new(Vec::new()));
        if supported {
            backends.input = Box::new(PrivateClickSupportInput {
                inner: backends.input,
                observed: observed.clone(),
                guarded: guarded.clone(),
            });
        }
        let mut cfg = ClientConfig::new("freefall-test/0.1");
        cfg.platform = platform.map(str::to_owned);
        cfg.owner_token = token.map(str::to_owned);
        cfg.mode = mode;
        if private {
            cfg.scope = CaptureScope::Private {
                display: 1,
                binding: APP,
                name: "FixtureApp".into(),
            };
        }
        let (mut c, mut brain, create) = start_with_owner(cfg, backends);
        let caps = create["capabilities"].as_array().unwrap();
        assert_eq!(
            caps.contains(&json!("input.private_click")),
            want,
            "platform={platform:?} token={token:?} private={private} mode={mode:?} supported={supported}"
        );
        assert_eq!(create.get("capture"), want.then_some(&json!("app")));
        if want {
            // Without an active Raixis-Qwen live route, captures never observe private frames
            // and private_click_seq commands are still refused while ordinary clicks keep working.
            for _ in 0..2 {
                assert!(c.capture_once().unwrap());
                brain.expect("media");
                brain.expect(ev::FRAME_META);
                brain.expect(ev::AX_ELEMENTS);
            }
            assert!(observed.borrow().is_empty());
            let r = command(
                &mut brain,
                &mut c,
                json!([
                    {"cmd_id": "g", "line": "click 640 400", "seq": 1, "frame_seq": 1, "private_click_seq": 2, "mode": "background"},
                    {"cmd_id": "p", "line": "click 640 400", "seq": 2, "frame_seq": 2, "mode": "background"}
                ]),
            );
            assert_eq!(r[0]["ok"], false);
            assert_eq!(r[0]["error"], "stale_target");
            assert_eq!(r[1]["ok"], true);
            assert!(guarded.borrow().is_empty());
            assert_eq!(h.posted.borrow().len(), 3);
        }
    }
}

#[test]
fn readonly_mode_refuses_mutating_and_move_commands_but_allows_noop() {
    let (backends, h) = fakes::backends(None);
    let mut cfg = ClientConfig::new("freefall-test/0.1");
    cfg.mode = Mode::Drive;
    let (mut c, mut brain, _) = start_with_owner(cfg, backends);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect(ev::FRAME_META);

    let r = command(
        &mut brain,
        &mut c,
        json!([
            {"cmd_id": "ro_click", "line": "click 100 100", "frame_seq": 1, "mode": "drive", "readonly_mode": true},
            {"cmd_id": "ro_type", "line": "type \"hi\"", "frame_seq": 1, "mode": "drive", "readonly_mode": true},
            {"cmd_id": "ro_move", "line": "move 120 120", "frame_seq": 1, "mode": "drive", "readonly_mode": true},
            {"cmd_id": "ro_wait", "line": "wait 1", "frame_seq": 1, "mode": "drive", "readonly_mode": true, "elapsed_credit_ms": 50.0}
        ]),
    );
    assert_eq!(r[0]["ok"], false);
    assert_eq!(r[0]["error"], "readonly_mode");
    assert_eq!(r[0]["observed"]["via"], "none");
    assert_eq!(r[1]["ok"], false);
    assert_eq!(r[1]["error"], "readonly_mode");
    assert_eq!(r[1]["observed"]["via"], "none");
    assert_eq!(r[2]["ok"], false);
    assert_eq!(r[2]["error"], "readonly_mode");
    assert_eq!(r[2]["observed"]["via"], "none");
    assert_eq!(r[3]["ok"], true);
    assert!(h.posted.borrow().is_empty(), "readonly_mode must never post input");
}

#[test]
fn newer_epoch_command_preempts_queued_wait_and_releases_held_shift() {
    let (mut c, mut brain, h) = drive_session();
    // Turn 2: hold shift, wait 5000ms, press b, release shift.
    brain.say(
        "computer.commands",
        json!({
            "cmds": [
                {"cmd_id": "e2_hold", "line": "hold shift", "frame_seq": 1, "mode": "drive", "epoch": 2},
                {"cmd_id": "e2_wait", "line": "wait 5000", "frame_seq": 1, "mode": "drive", "epoch": 2},
                {"cmd_id": "e2_b", "line": "press b", "frame_seq": 1, "mode": "drive", "epoch": 2},
                {"cmd_id": "e2_rel", "line": "release shift", "frame_seq": 1, "mode": "drive", "epoch": 2}
            ]
        }),
    );
    c.pump(T).unwrap();
    let r1 = brain.expect("computer.command.results")["results"].clone();
    assert_eq!(r1.as_array().unwrap().len(), 1);
    assert_eq!(r1[0]["cmd_id"], "e2_hold");
    assert_eq!(r1[0]["ok"], true);

    // While Turn 2 is paused in `wait 5000`, Turn 3 arrives with `press a`.
    brain.say(
        "computer.commands",
        json!({
            "cmds": [
                {"cmd_id": "e3_a", "line": "press a", "frame_seq": 1, "mode": "drive", "epoch": 3}
            ]
        }),
    );
    c.pump(T).unwrap();
    let r2 = brain.expect("computer.command.results")["results"].clone();
    let rows = r2.as_array().unwrap();
    assert_eq!(rows.len(), 4);
    for (idx, id) in [(0, "e2_wait"), (1, "e2_b"), (2, "e2_rel")] {
        assert_eq!(rows[idx]["cmd_id"], id);
        assert_eq!(rows[idx]["ok"], false);
        assert_eq!(rows[idx]["error"], "stale_context");
        assert_eq!(rows[idx]["observed"]["via"], "none");
    }
    assert_eq!(rows[3]["cmd_id"], "e3_a");
    assert_eq!(rows[3]["ok"], true);

    let posted: Vec<String> = h.posted.borrow().iter().map(|(_, e)| e.to_string()).collect();
    assert_eq!(
        posted,
        vec!["key_down shift", "key_up shift", "key_down a", "key_up a"],
        "stale Shift+B must never run and Shift must be released before Turn 3 runs"
    );
}

#[test]
fn newer_epoch_ink_draw_preempts_queued_wait_and_releases_held_shift() {
    let (mut c, mut brain, h) = drive_session();
    brain.say(
        "computer.commands",
        json!({
            "cmds": [
                {"cmd_id": "e2_hold", "line": "hold shift", "frame_seq": 1, "mode": "drive", "epoch": 2},
                {"cmd_id": "e2_wait", "line": "wait 5000", "frame_seq": 1, "mode": "drive", "epoch": 2},
                {"cmd_id": "e2_b", "line": "press b", "frame_seq": 1, "mode": "drive", "epoch": 2},
                {"cmd_id": "e2_rel", "line": "release shift", "frame_seq": 1, "mode": "drive", "epoch": 2}
            ]
        }),
    );
    c.pump(T).unwrap();
    let _ = brain.expect("computer.command.results");

    // Turn 3 sends an annotation (`ink.draw`) advancing epoch to 3 while Turn 2 waits with Shift held.
    brain.say(
        "ink.draw",
        json!({
            "shape": "box",
            "coord_space": "norm_1000",
            "frame_seq": 1,
            "params": {"x": 100, "y": 100, "w": 200, "h": 100},
            "epoch": 3
        }),
    );
    c.pump(T).unwrap();
    let r2 = brain.expect("computer.command.results")["results"].clone();
    let rows = r2.as_array().unwrap();
    assert_eq!(rows.len(), 3);
    for (idx, id) in [(0, "e2_wait"), (1, "e2_b"), (2, "e2_rel")] {
        assert_eq!(rows[idx]["cmd_id"], id);
        assert_eq!(rows[idx]["ok"], false);
        assert_eq!(rows[idx]["error"], "stale_context");
        assert_eq!(rows[idx]["observed"]["via"], "none");
    }

    let posted: Vec<String> = h.posted.borrow().iter().map(|(_, e)| e.to_string()).collect();
    assert_eq!(
        posted,
        vec!["key_down shift", "key_up shift"],
        "advancing epoch via ink.draw must veto stale actions AND release held Shift"
    );
}

#[test]
fn wait_deducts_elapsed_credit_ms() {
    let (backends, _) = fakes::backends(None);
    let mut cfg = ClientConfig::new("freefall-test/0.1");
    cfg.mode = Mode::Drive;
    let (mut c, mut brain, _) = start_with_owner(cfg, backends);
    let t0 = std::time::Instant::now();
    let r = command(
        &mut brain,
        &mut c,
        json!([
            {"cmd_id": "w_credit", "line": "wait 5000", "mode": "drive", "elapsed_credit_ms": 5000.0}
        ]),
    );
    assert_eq!(r[0]["ok"], true);
    assert!(t0.elapsed() < std::time::Duration::from_secs(1));
}

#[test]
fn final_review_gate_vetoes_stale_epoch_and_annotations_and_respects_confirm_risky() {
    use freefall_client_core::ax_guard::{AxReadOutcome, AxTargetSnapshot};
    use freefall_client_core::backend::{Accessibility, Backends, Capture, Overlay};
    use freefall_client_core::privacy::{AxNode, CapturePlan, TargetBinding, WindowInfo};
    use freefall_client_core::protocol::{AxElement, DisplayInfo, InkDraw};
    use freefall_client_core::tile_diff::{TileDiffBackendKind, TileDiffSummary};
    use std::cell::RefCell;
    use std::rc::Rc;

    struct TestOverlay {
        pointer: Rc<RefCell<Vec<String>>>,
        drawn: Rc<RefCell<Vec<String>>>,
        cleared: Rc<RefCell<u32>>,
    }
    impl Overlay for TestOverlay {
        fn supports_draw(&self) -> bool {
            true
        }
        fn supports_norm1000(&self) -> bool {
            true
        }
        fn draw(&mut self, ink: &InkDraw, _region: [f64; 4], _frame: Option<[u32; 2]>) {
            self.drawn.borrow_mut().push(ink.shape.clone());
        }
        fn begin_pointer(
            &mut self,
            _serial: u64,
            _region: [f64; 4],
            _frame: [u32; 2],
            _x: f64,
            _y: f64,
            verb: &str,
            live: bool,
        ) {
            assert!(live);
            self.pointer.borrow_mut().push(format!("pointer:{verb}"));
        }
        fn finish_pointer(&mut self, _serial: u64, ok: bool, verb: &str) {
            if ok && verb == "click" {
                self.pointer.borrow_mut().push("ripple".into());
            }
        }
        fn clear(&mut self) {
            *self.cleared.borrow_mut() += 1;
        }
    }

    struct TileRoiCapture {
        inner: Box<dyn Capture>,
        mutated: Rc<RefCell<bool>>,
    }
    impl Capture for TileRoiCapture {
        fn displays(&self) -> Vec<DisplayInfo> {
            self.inner.displays()
        }
        fn display_bounds(&self, d: u32) -> Option<[f64; 4]> {
            self.inner.display_bounds(d)
        }
        fn windows(&self) -> Vec<WindowInfo> {
            self.inner.windows()
        }
        fn grab(&mut self, d: u32, p: &CapturePlan) -> Result<freefall_client_core::backend::Frame, String> {
            self.inner.grab(d, p)
        }
        fn supports_tile_grid(&self) -> bool {
            true
        }
        fn last_tile_diff(&self) -> Option<TileDiffSummary> {
            Some(TileDiffSummary {
                rgb: vec![64u8; 3072],
                luma: vec![64u8; 1024],
                tile_max_delta: vec![20u8; 1024],
                luma_change_ratio: 0.125,
                rgb_change_ratio: 0.125,
                max_delta: 20,
                fine_changed_tiles: 1,
                changed: true,
                changed_rect: Some([10, 20, 60, 34]),
                diff_tiles: vec![[34, 64, 20, 8, 8]],
                diff_tile_overflow: false,
                backend: TileDiffBackendKind::Cpu,
            })
        }
        fn check_roi_mutated(&mut self, _source_seq: u32, _x: i32, _y: i32, _radius: u32) -> bool {
            *self.mutated.borrow()
        }
    }

    struct RiskyAx {
        inner: Box<dyn Accessibility>,
        outcome: Rc<RefCell<AxReadOutcome>>,
    }
    impl Accessibility for RiskyAx {
        fn tree(&mut self, t: TargetBinding, r: [f64; 4], f: [u32; 2]) -> Result<Vec<AxNode>, String> {
            self.inner.tree(t, r, f)
        }
        fn act(
            &mut self,
            t: TargetBinding,
            e: &AxElement,
            a: &freefall_client_core::backend::AxAction,
        ) -> Result<&'static str, String> {
            self.inner.act(t, e, a)
        }
        fn review_point(&mut self, _x: f64, _y: f64, _t: Option<TargetBinding>) -> AxReadOutcome {
            self.outcome.borrow().clone()
        }
    }

    let (mut b, h) = fakes::backends(None);
    let drawn = Rc::new(RefCell::new(Vec::new()));
    let pointer = Rc::new(RefCell::new(Vec::new()));
    let cleared = Rc::new(RefCell::new(0));
    let mutated = Rc::new(RefCell::new(false));
    let risk_outcome = Rc::new(RefCell::new(AxReadOutcome::Resolved(AxTargetSnapshot {
        role: "Button".into(),
        title: "立即支付".into(),
        ..Default::default()
    })));
    b = Backends {
        capture: Box::new(TileRoiCapture {
            inner: b.capture,
            mutated: mutated.clone(),
        }),
        ax: Box::new(RiskyAx {
            inner: b.ax,
            outcome: risk_outcome.clone(),
        }),
        input: b.input,
        probe: b.probe,
        overlay: Some(Box::new(TestOverlay {
            pointer: pointer.clone(),
            drawn: drawn.clone(),
            cleared: cleared.clone(),
        })),
    };

    let mut cfg = ClientConfig::new("stardive-windows/0.2");
    cfg.mode = Mode::Drive;
    cfg.confirm_risky = true;
    let (mut c, mut brain, create) = start_with_owner(cfg, b);
    let caps = create["capabilities"].as_array().unwrap();
    assert!(caps.contains(&json!("vision.tile_grid")));
    assert!(caps.contains(&json!("ink.norm1000")));
    assert!(caps.contains(&json!("draw")));
    assert!(!caps.contains(&json!("input.open_app")));

    // Capture populates FrameMeta.tile_grid (4096 base64 chars = 3072 RGB bytes), ratios & changed_rect.
    assert!(c.capture_once().unwrap());
    let _jpeg = brain.0.recv(std::time::Duration::from_secs(1)).unwrap();
    let meta_raw = match brain.0.recv(std::time::Duration::from_secs(1)).unwrap().unwrap() {
        freefall_client_core::transport::Incoming::Text(t) => serde_json::from_str::<Value>(&t).unwrap(),
        other => panic!("expected frame meta, got {other:?}"),
    };
    assert_eq!(meta_raw["type"], "media.frame.meta");
    assert_eq!(meta_raw["data"]["tile_grid"].as_str().unwrap().len(), 4096);
    assert_eq!(meta_raw["data"]["tile_diff_ratio"], 0.125);
    assert_eq!(meta_raw["data"]["changed_rect"], json!([10, 20, 60, 34]));
    assert_eq!(meta_raw["data"]["diff_tiles"], json!([[34, 64, 20, 8, 8]]));
    assert_eq!(meta_raw["data"]["diff_tile_overflow"], json!(false));

    // Gate 4 with confirm_risky = true blocks click on "立即支付" (epoch present -> direct review).
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "pay1", "line": "click 100 100", "frame_seq": 1, "mode": "drive", "epoch": 1}]),
    );
    assert_eq!(r[0]["ok"], false);
    assert_eq!(r[0]["error"], "local_ax_guard_cancelled");
    assert!(h.posted.borrow().is_empty());

    // Gate 3 blocks click when 64x64 ROI mutated.
    *risk_outcome.borrow_mut() = AxReadOutcome::Empty;
    *mutated.borrow_mut() = true;
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "roi1", "line": "click 100 100", "frame_seq": 1, "mode": "drive", "epoch": 1}]),
    );
    assert_eq!(r[0]["ok"], false);
    assert_eq!(r[0]["error"], "stale_target");
    *mutated.borrow_mut() = false;

    // Local cursor and click feedback do not require the draw command vocabulary.
    c.cfg.pointer_visual = true;
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "click1", "line": "click 100 100", "frame_seq": 1, "mode": "drive", "epoch": 1}]),
    );
    assert_eq!(r[0]["ok"], true);
    assert_eq!(*pointer.borrow(), ["pointer:click", "ripple"]);

    // Gate 1: interrupt advances epoch floor to 2 and watermarks ts -> stale command & ink vetoed.
    c.final_gate().record_interrupt(50.0, true);
    let r = command(
        &mut brain,
        &mut c,
        json!([{"cmd_id": "old1", "line": "click 100 100", "frame_seq": 1, "mode": "drive", "frame_ts": 49.0, "epoch": 1}]),
    );
    assert_eq!(r[0]["ok"], false);
    assert_eq!(r[0]["error"], "stale_context");

    assert_eq!(pointer.borrow().iter().filter(|e| *e == "ripple").count(), 1);

    // Stale ink.draw is dropped; fresh ink.norm1000 renders.
    let stale_ink = json!({
        "type": "ink.draw",
        "data": {"shape": "rect", "params": {"x": 100, "y": 100, "w": 200, "h": 100}, "coord_space": "norm_1000", "frame_ts": 49.0, "epoch": 1}
    });
    brain.0.send_text(stale_ink.to_string()).unwrap();
    c.pump(std::time::Duration::from_millis(50)).unwrap();
    assert!(drawn.borrow().is_empty());

    let fresh_ink = json!({
        "type": "ink.draw",
        "data": {"shape": "rect", "params": {"x": 100, "y": 100, "w": 200, "h": 100}, "coord_space": "norm_1000", "frame_ts": 55.0, "epoch": 2}
    });
    brain.0.send_text(fresh_ink.to_string()).unwrap();
    c.pump(std::time::Duration::from_millis(50)).unwrap();
    assert_eq!(*drawn.borrow(), vec!["rect".to_string()]);
}

#[test]
fn epoch_zero_can_be_replaced_but_a_late_release_cannot_drop_the_new_hold() {
    let (mut c, mut brain, h) = platform_session(Mode::Drive, false, Some("windows"));
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect(ev::FRAME_META);
    brain.say(ev::COMMANDS, json!({"epoch":0, "cmds":[cmd("old","hold shift")]}));
    c.pump(T).unwrap();
    assert_eq!(brain.expect(ev::COMMAND_RESULTS)["results"][0]["ok"], true);
    brain.say(
        ev::COMMANDS,
        json!({"epoch":1, "cmds":[cmd("next","press a"),cmd("new","hold shift")]}),
    );
    c.pump(T).unwrap();
    assert_eq!(brain.expect(ev::COMMAND_RESULTS)["results"][1]["ok"], true);
    brain.say(ev::COMMANDS, json!({"epoch":0, "cmds":[cmd("late","release shift")]}));
    c.pump(T).unwrap();
    let late = brain.expect(ev::COMMAND_RESULTS);
    assert_eq!(late["results"][0]["error"], "stale_context");
    assert_eq!(late["results"][0]["observed"]["posted"], "0");
    let posted: Vec<_> = h.posted.borrow().iter().map(|(_, event)| event.to_string()).collect();
    assert_eq!(
        posted,
        [
            "key_down shift",
            "key_up shift",
            "key_down a",
            "key_up a",
            "key_down shift"
        ]
    );
    assert_eq!(h.held.borrow().names(), ["shift"]);
}

#[test]
fn a_windows_live_pause_keeps_input_but_an_explicit_stop_retires_it() {
    let (mut c, mut brain, h) = platform_session(Mode::Drive, false, Some("windows"));
    let provider = "raixis-realtime:qwen3.8-omni-flash-realtime";
    c.start_live(Some(provider), false).unwrap();
    brain.expect(ev::LIVE_START);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect(ev::FRAME_META);
    brain.say(
        ev::COMMANDS,
        json!({"epoch":2,"cmds":[cmd("hold","hold shift"),cmd("pause","wait 5000"),cmd("next","press a")]}),
    );
    c.pump(T).unwrap();
    assert_eq!(brain.expect(ev::COMMAND_RESULTS)["results"][0]["ok"], true);
    c.stop_live(true).unwrap();
    assert_eq!(brain.expect(ev::LIVE_STOP)["keep_task"], true);
    assert_eq!(h.held.borrow().names(), ["shift"]);

    c.stop_live(false).unwrap();
    assert!(h.held.borrow().is_empty());
    let cancelled = brain.expect(ev::COMMAND_RESULTS);
    for (i, id) in ["pause", "next"].iter().enumerate() {
        assert_eq!(cancelled["results"][i]["cmd_id"], *id);
        assert_eq!(cancelled["results"][i]["error"], "stale_context");
    }
    brain.expect(ev::LIVE_STOP);
    assert!(c.final_gate().last_interrupt_ts() > 0.0);
    assert_eq!(h.posted.borrow().len(), 2);

    c.start_live(Some(provider), false).unwrap();
    brain.expect(ev::LIVE_START);
    assert!(c.capture_once().unwrap());
    brain.expect("media");
    brain.expect(ev::FRAME_META);
    let mut fresh = cmd("fresh", "press b");
    fresh["seq"] = json!(2);
    fresh["frame_seq"] = json!(2);
    brain.say(ev::COMMANDS, json!({"epoch":0,"cmds":[fresh]}));
    c.pump(T).unwrap();
    assert_eq!(brain.expect(ev::COMMAND_RESULTS)["results"][0]["ok"], true);
    assert_eq!(h.posted.borrow().len(), 4);
}

#[test]
fn windows_interrupt_retires_actions_unless_it_only_stops_playback() {
    for interrupt in [
        json!({"who":"agent","active":true,"cancel_actions":true}),
        json!({"who":"agent","active":false,"interrupted":true}),
        json!({"who":"agent","active":false,"interrupted":true,"cancel_actions":true,"epoch":4}),
    ] {
        let (mut c, mut brain, h) = platform_session(Mode::Drive, false, Some("windows"));
        assert!(c.capture_once().unwrap());
        brain.expect("media");
        brain.expect(ev::FRAME_META);
        brain.say(
            ev::COMMANDS,
            json!({"cmds":[cmd("hold","hold shift"),cmd("delay","wait 5000"),cmd("up","release shift")]}),
        );
        c.pump(T).unwrap();
        assert_eq!(brain.expect(ev::COMMAND_RESULTS)["results"][0]["ok"], true);
        brain.say(
            ev::LIVE_ACTIVITY,
            json!({"who":"agent","active":false,"interrupted":true,"cancel_actions":false}),
        );
        c.pump(T).unwrap();
        assert_eq!(h.held.borrow().names(), ["shift"]);
        brain.say(
            ev::LIVE_ACTIVITY,
            json!({"who":"user","active":true,"manual_input":true,"cancel_actions":true}),
        );
        c.pump(T).unwrap();
        assert_eq!(h.held.borrow().names(), ["shift"]);
        let advances = interrupt["epoch"] == 4;
        brain.say(ev::LIVE_ACTIVITY, interrupt);
        c.pump(T).unwrap();
        assert!(h.held.borrow().is_empty());
        if advances {
            assert_eq!(c.final_gate().min_accepted_epoch(), 4);
        }
        let reply = brain.expect(ev::COMMAND_RESULTS);
        assert_eq!(reply["results"].as_array().unwrap().len(), 2);
        for (i, id) in ["delay", "up"].iter().enumerate() {
            assert_eq!(reply["results"][i]["cmd_id"], *id);
            assert_eq!(reply["results"][i]["error"], "stale_context");
            assert_eq!(reply["results"][i]["observed"]["via"], "none");
        }
        let late = command(&mut brain, &mut c, json!([cmd("late", "release shift")]));
        assert_eq!(late[0]["error"], "stale_context");
        assert_eq!(h.posted.borrow().len(), 2);
    }
}

#[test]
fn a_hook_fence_unwinds_the_old_hold_even_before_the_monitor_is_polled() {
    for tagged in [true, false] {
        let (mut c, mut b, h) = platform_session(Mode::Drive, false, Some("windows"));
        assert!(c.capture_once().unwrap());
        let ts = b.expect("media")["ts"].as_f64().unwrap();
        b.expect(ev::FRAME_META);
        let mut batch =
            json!({"frame_ts":ts,"cmds":[cmd("down","hold shift"),cmd("delay","wait 5000"),cmd("up","release shift")]});
        if tagged {
            batch["epoch"] = json!(2);
        }
        b.say(ev::COMMANDS, batch);
        c.pump(T).unwrap();
        assert_eq!(b.expect(ev::COMMAND_RESULTS)["results"][0]["ok"], true);
        c.final_gate().record_interrupt(ts + 5.0, tagged);
        c.pump(Duration::ZERO).unwrap();
        assert!(h.held.borrow().is_empty());
        assert_eq!(b.expect(ev::COMMAND_RESULTS)["results"][1]["error"], "stale_context");
    }
}
