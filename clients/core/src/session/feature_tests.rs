use super::*;
use crate::ax_guard::{AxReadOutcome, AxTargetSnapshot};
use crate::backend::{Accessibility, Capture, Frame, Overlay};
use crate::fakes::{self, FakeHandles};
use crate::transport::{MemTransport, mem_pair};
use std::{
    cell::{Cell, RefCell},
    rc::Rc,
};

#[derive(Clone, Default)]
struct Desktop {
    evidence: Rc<Cell<u8>>,
    copied: Rc<Cell<Option<[u32; 4]>>>,
    drawn: Rc<RefCell<Vec<String>>>,
    secure: Rc<Cell<bool>>,
}
impl Capture for Desktop {
    fn displays(&self) -> Vec<DisplayInfo> {
        vec![]
    }
    fn display_bounds(&self, _: u32) -> Option<[f64; 4]> {
        None
    }
    fn windows(&self) -> Vec<privacy::WindowInfo> {
        vec![]
    }
    fn grab(&mut self, _: u32, _: &privacy::CapturePlan) -> Result<Frame, String> {
        unreachable!()
    }
    fn review_stamp(&mut self, _: u32, _: Option<(i32, i32)>) -> Option<Vec<u8>> {
        Some(vec![self.evidence.get()])
    }
    fn copy_region(&mut self, seq: u32, r: [u32; 4]) -> Result<(), String> {
        assert_eq!(seq, 1);
        self.copied.set(Some(r));
        Ok(())
    }
}
impl Accessibility for Desktop {
    fn tree(&mut self, _: TargetBinding, _: [f64; 4], _: [u32; 2]) -> Result<Vec<privacy::AxNode>, String> {
        unreachable!()
    }
    fn act(&mut self, _: TargetBinding, _: &AxElement, _: &AxAction) -> Result<&'static str, String> {
        unreachable!()
    }
    fn review_point(&mut self, x: f64, _: f64, _: Option<TargetBinding>) -> AxReadOutcome {
        if x > 50. {
            return AxReadOutcome::TimedOut;
        }
        AxReadOutcome::Resolved(AxTargetSnapshot {
            role: "Button".into(),
            title: "删除 secret".into(),
            value: "draft".into(),
            ..Default::default()
        })
    }
}
impl Overlay for Desktop {
    fn dismiss_latest(&mut self) -> Option<Vec<String>> {
        Some(vec!["foo".into()])
    }
    fn supports_draw(&self) -> bool {
        true
    }
    fn check_area(&mut self, _: &str, _: &Value, _: Mapping) -> Result<(), String> {
        if self.secure.get() {
            Err("secure_input".into())
        } else {
            Ok(())
        }
    }
    fn annotate(&mut self, shape: &str, args: Value, m: Mapping) -> Result<(), String> {
        self.check_area(shape, &args, m)?;
        self.drawn.borrow_mut().push(shape.into());
        Ok(())
    }
    fn draw(&mut self, _: &InkDraw, _: [f64; 4], _: Option<[u32; 2]>) {}
    fn clear(&mut self) {
        self.drawn.borrow_mut().push("clear".into());
    }
}

fn fixture() -> (Client<MemTransport>, MemTransport, Desktop, FakeHandles) {
    let (tx, rx) = mem_pair();
    let (mut b, h) = fakes::backends(None);
    let d = Desktop::default();
    b.capture = Box::new(d.clone());
    b.ax = Box::new(d.clone());
    b.overlay = Some(Box::new(d.clone()));
    let mut cfg = ClientConfig::new("windows");
    cfg.platform = Some("windows".into());
    cfg.owner_token = Some("owner".into());
    cfg.confirm = ConfirmPolicy::Defer;
    let mut c = Client::new(cfg, tx, b);
    c.session = Some("test".into());
    c.frames.push_back((
        1,
        Mapping {
            frame: [800, 600],
            region: [0., 0., 800., 600.],
        },
    ));
    c.seq = 1;
    (c, rx, d, h)
}

fn cmd(line: &str) -> WireCommand {
    serde_json::from_value(json!({"cmd_id":"c1","line":line,"seq":1,"frame_seq":1,"mode":"drive"})).unwrap()
}

#[test]
fn local_gate_only_releases_the_exact_approved_action_once() {
    for line in ["click 10 20", "click 100 40", "press alt+f4"] {
        for case in [
            "accept",
            "deny",
            "timeout",
            "no_decision",
            "drift",
            "restored",
            "mismatch",
            "token",
            "missing",
            "wrong_id",
            "interrupt",
            "epoch",
            "read_only",
            "stop",
        ] {
            let (mut c, _peer, d, h) = fixture();
            let mut a = cmd(line);
            a.confirm_handoff = Some(true);
            a.sensitive_intent = Some(true);
            let refusal = c.execute(&a);
            assert_eq!(refusal.error.as_deref(), Some("local_ax_guard_confirm"), "{line}");
            let obs = refusal.observed.unwrap();
            assert_eq!(obs["posted"], "0");
            assert_eq!(obs["via"], "none");
            assert!(!obs.to_string().contains("secret") && !obs.to_string().contains("draft"));
            assert!(h.posted.borrow().is_empty());
            let id = "local-c1";
            c.handle(&BrainEvent::ConfirmRequest(ConfirmRequest {
                confirm_id: id.into(),
                cmd_id: Some("c1".into()),
                summary: obs["confirm_summary"].as_str().unwrap().into(),
                countdown_s: 30.,
            }))
            .unwrap();
            if case == "timeout" {
                c.review.as_mut().unwrap().deadline = Instant::now();
            }
            if case != "no_decision" {
                c.send_confirm_reply(id, case != "deny").unwrap();
            }
            a.confirm_token = Some(obs["confirm_token"].as_str().unwrap().into());
            a.confirm_handoff = None;
            match case {
                "drift" => d.evidence.set(1),
                "restored" => {
                    d.evidence.set(1);
                    c.review.as_mut().unwrap().checked -= Duration::from_secs(1);
                    c.poll_user().unwrap();
                    d.evidence.set(0);
                }
                "mismatch" => a.line = "click 7 8".into(),
                "missing" => {
                    a.confirm_token = None;
                    a.sensitive_intent = None;
                }
                "wrong_id" => a.cmd_id = "another".into(),
                "interrupt" => {
                    c.final_gate.record_interrupt(1., true);
                }
                "token" => a.confirm_token = Some("wrong".into()),
                "epoch" => a.epoch = Some(9),
                "read_only" => a.readonly_mode = Some(true),
                "stop" => {
                    c.release_input();
                }
                _ => {}
            }
            let result = c.execute(&a);
            assert_eq!(result.ok, case == "accept", "{line} {case} {result:?}");
            let count = h.posted.borrow().len();
            assert_eq!(count > 0, case == "accept");
            a.confirm_token = Some(obs["confirm_token"].as_str().unwrap().into());
            assert!(!c.execute(&a).ok);
            assert_eq!(h.posted.borrow().len(), count);
        }
    }
}

#[test]
fn a_cancelled_live_turn_retires_its_card_before_the_next_poll() {
    for (activity, keep) in [
        (json!({"who":"agent","active":false,"cancel_actions":true}), false),
        (json!({"who":"agent","active":false,"interrupted":true}), false),
        (
            json!({"who":"agent","active":false,"interrupted":true,"cancel_actions":false}),
            true,
        ),
    ] {
        let (mut c, _peer, _, h) = fixture();
        let mut offer = cmd("click 10 20");
        offer.confirm_handoff = Some(true);
        offer.sensitive_intent = Some(true);
        assert_eq!(c.execute(&offer).error.as_deref(), Some("local_ax_guard_confirm"));
        let id = "local-c1";
        let summary = c.review.as_ref().unwrap().summary.to_owned();
        c.handle(&BrainEvent::ConfirmRequest(ConfirmRequest {
            confirm_id: id.into(),
            cmd_id: Some("c1".into()),
            summary,
            countdown_s: 30.,
        }))
        .unwrap();
        assert!(c.review_active(id));

        let event = BrainEvent::parse(&json!({"type":"live.activity","data":activity}).to_string()).unwrap();
        c.handle(&event).unwrap();
        assert_eq!(c.review_active(id), keep);
        assert!(h.posted.borrow().is_empty());
    }
}

#[test]
fn command_stream_draws_copies_and_clears_without_injecting_input() {
    let (mut c, mut peer, d, h) = fixture();
    for line in [
        "box 1 2 80 40 @foo keep",
        "circle 8 9 3",
        "ellipse 1 2 30 40",
        "line 0 1 2 3",
        "arrow 1 2 3 4",
        "stroke 1 2 3 4",
        "pen 1 2 3 4",
        "step 2 20 30",
        "label 20 30 \"hi\"",
        "card 20 30 \"hi\"",
        "text 20 30 \"hi\"",
        "marker 20 30 1 2",
        "highlight 1 2 3 4",
        "erase @foo",
        "erase 1 2 3 4",
        "clear",
        "answer \"ok\"",
    ] {
        let result = c.execute(&cmd(line));
        assert!(result.ok, "{line}: {result:?}");
        assert_eq!(
            d.drawn.borrow().last().unwrap(),
            line.split_whitespace().next().unwrap()
        );
    }
    let mut copy = cmd("copy 1 2 40 30");
    copy.readonly_mode = Some(true);
    assert!(!c.execute(&copy).ok);
    copy.readonly_mode = None;
    d.secure.set(true);
    assert!(!c.execute(&copy).ok);
    assert!(!c.execute(&cmd("box 1 2 40 30")).ok);
    d.secure.set(false);
    for bad in [
        "box 790 5 50 50",
        "copy -1 0 8 8",
        "copy 1 2 900 50",
        "step 100 5 5",
        "stroke 1 1",
    ] {
        assert!(!c.execute(&cmd(bad)).ok, "{bad}");
    }
    assert!(d.copied.get().is_none());
    let receipt = c.execute(&copy).observed.unwrap();
    assert_eq!(receipt["copied"], "picture");
    assert_eq!(receipt["highlighted"], true);
    assert_eq!(d.copied.get(), Some([1, 2, 40, 30]));
    c.on_user_event(UserEvent {
        kind: safety::UserEventKind::KeyDown { escape: true },
        tag: 0,
        t: 1.,
    })
    .unwrap();
    assert_eq!(d.drawn.borrow().last().unwrap(), "clear");
    let Some(Incoming::Text(msg)) = peer.recv(Duration::ZERO).unwrap() else {
        panic!()
    };
    assert!(msg.contains("draw.event") && msg.contains("cleared"));
    c.dismiss_latest().unwrap();
    let Some(Incoming::Text(msg)) = peer.recv(Duration::ZERO).unwrap() else {
        panic!()
    };
    assert!(msg.contains("dismissed") && msg.contains("foo"));
    assert!(h.posted.borrow().is_empty());
}
