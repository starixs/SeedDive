//! The WebView sees only a per-presentation ID. A delayed click cannot answer
//! a different request, even when a restarted Brain reuses its wire ID.
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

use freefall_client_core::ClientConfig;
use freefall_client_core::protocol::BrainEvent;
use freefall_client_core::safety::ConfirmPolicy;
use serde_json::Value;

pub fn enabled(req: &Value) -> bool {
    req["confirmRisky"].as_bool().unwrap_or(true)
}

pub fn configure(cfg: &mut ClientConfig, enabled: bool) {
    cfg.confirm = ConfirmPolicy::Defer;
    cfg.confirm_risky = enabled;
    cfg.confirmations = Some(enabled);
}

pub fn task_limit(req: &Value) -> Duration {
    Duration::from_secs(req["confirmTimeout"].as_i64().unwrap_or(3).clamp(1, 10) as u64)
}

pub const LIVE_LIMIT: Duration = Duration::from_secs(30);

pub fn invalidates_card(event: &BrainEvent) -> bool {
    match event {
        BrainEvent::TaskUpdated(t) => matches!(t.state.as_str(), "stopped" | "done"),
        BrainEvent::Label(l) => matches!(l.label.as_str(), "Paused" | "Listening"),
        BrainEvent::LiveActivity(a) => {
            a.cancel_actions == Some(true) || (a.interrupted == Some(true) && a.cancel_actions != Some(false))
        }
        BrainEvent::Error(_) => true,
        _ => false,
    }
}

pub struct Card {
    pub wire_id: String,
    pub id: String,
    pub deadline: Instant,
    allow_from: Instant,
}

impl Card {
    pub fn new(wire_id: &str, requested: f64, limit: Duration, now: Instant) -> Option<Self> {
        static NEXT: AtomicU64 = AtomicU64::new(1);
        if wire_id.trim().is_empty() || !requested.is_finite() || requested <= 0.0 {
            return None;
        }
        let wait = Duration::from_secs_f64(requested.min(limit.as_secs_f64()));
        let serial = NEXT.fetch_add(1, Ordering::Relaxed);
        let id = if wire_id.starts_with("local-") {
            format!("local-{serial}")
        } else {
            serial.to_string()
        };
        Some(Self {
            wire_id: wire_id.into(),
            id,
            deadline: now + wait,
            allow_from: now + Duration::from_millis(500),
        })
    }

    // Consume the matching decision exactly once. An early click is ignored,
    // but expiry always wins, including between timer ticks.
    pub fn decide(
        pending: &mut Option<Self>,
        decision: Option<(&str, bool)>,
        now: Instant,
        cancelled: bool,
    ) -> Option<(Self, bool)> {
        let card = pending.as_ref()?;
        let allow = if cancelled || now >= card.deadline {
            false
        } else {
            let (id, approved) = decision?;
            if id != card.id || (approved && now < card.allow_from) {
                return None;
            }
            approved
        };
        pending.take().map(|card| (card, allow))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn create_and_local_review_use_the_same_safe_default() {
        use freefall_client_core::Client;
        use freefall_client_core::fakes;
        use freefall_client_core::transport::{Incoming, Transport, mem_pair};
        for (req, expected) in [
            (json!({}), true),
            (json!({"confirmRisky":"false"}), true),
            (json!({"confirmRisky":false}), false),
            (json!({"confirmRisky":true}), true),
        ] {
            let mut cfg = ClientConfig::new(freefall_windows::CLIENT_NAME);
            configure(&mut cfg, enabled(&req));
            assert_eq!(cfg.confirm_risky, expected);
            assert_eq!(cfg.confirm, ConfirmPolicy::Defer);
            let (transport, mut peer) = mem_pair();
            let mut client = Client::new(cfg, transport, fakes::backends(None).0);
            let send = |peer: &mut freefall_client_core::transport::MemTransport, kind, data| {
                peer.send_text(json!({"type":kind, "id":"evt_b", "session":"s_1", "ts":1.0, "data":data}).to_string())
                    .unwrap();
            };
            send(
                &mut peer,
                "session.created",
                json!({"session":"s_1","brain":"freefall/0.2"}),
            );
            let wait = Duration::from_secs(1);
            client.start(wait).unwrap();
            let Some(Incoming::Text(t)) = peer.recv(wait).unwrap() else {
                panic!("missing session.create")
            };
            let envelope: Value = serde_json::from_str(&t).unwrap();
            assert_eq!(envelope["type"], "session.create");
            assert_eq!(envelope["data"]["confirmations"], expected);
            send(
                &mut peer,
                "confirm.request",
                json!({"confirm_id":"c1","summary":"Send","countdown_s":60}),
            );
            assert!(matches!(
                client.pump(wait).unwrap(),
                Some(BrainEvent::ConfirmRequest(_))
            ));
            assert!(peer.recv(Duration::ZERO).unwrap().is_none());
            client.send_confirm_reply("c1", false).unwrap();
            let Some(Incoming::Text(t)) = peer.recv(wait).unwrap() else {
                panic!("missing decline")
            };
            let reply: Value = serde_json::from_str(&t).unwrap();
            assert_eq!(reply["type"], "confirm.reply");
            assert_eq!(reply["data"], json!({"confirm_id":"c1","approved":false}));
        }
    }

    #[test]
    fn cancellation_and_playback_only_interruption_are_distinct() {
        for (kind, data, dismiss) in [
            (
                "live.activity",
                json!({"who":"agent","active":false,"interrupted":true,"cancel_actions":false}),
                false,
            ),
            (
                "live.activity",
                json!({"who":"agent","active":false,"interrupted":true}),
                true,
            ),
            (
                "task.updated",
                json!({"task_id":"a","state":"stopped","title":"test"}),
                true,
            ),
            ("computer.label.updated", json!({"label":"Paused"}), true),
            ("computer.label.updated", json!({"label":"Waiting for you"}), false),
        ] {
            let event =
                BrainEvent::parse(&json!({"type":kind,"id":"evt","session":"s","ts":1.0,"data":data}).to_string())
                    .unwrap();
            assert_eq!(invalidates_card(&event), dismiss);
        }
    }

    #[test]
    fn limits_follow_the_execution_path_and_never_extend_the_request() {
        let now = Instant::now();
        for seconds in [1, 3, 5, 10] {
            let req = json!({"confirmTimeout":seconds,"speech":"raixis-live"});
            let card = Card::new("delete", 60.0, task_limit(&req), now).unwrap();
            assert_eq!(card.deadline - now, Duration::from_secs(seconds));
        }
        for req in [
            json!({}),
            json!({"confirmTimeout":"10"}),
            json!({"confirmTimeout":true}),
        ] {
            assert_eq!(task_limit(&req), Duration::from_secs(3));
        }
        assert_eq!(task_limit(&json!({"confirmTimeout":-1})), Duration::from_secs(1));
        assert_eq!(task_limit(&json!({"confirmTimeout":11})), Duration::from_secs(10));
        assert_eq!(
            Card::new("send", 60.0, LIVE_LIMIT, now).unwrap().deadline - now,
            Duration::from_secs(30)
        );
        for limit in [LIVE_LIMIT, task_limit(&json!({}))] {
            assert_eq!(
                Card::new("send", 0.75, limit, now).unwrap().deadline - now,
                Duration::from_millis(750)
            );
            for invalid in [0.0, -1.0, f64::INFINITY, f64::NAN] {
                assert!(Card::new("send", invalid, limit, now).is_none());
            }
        }
    }

    #[test]
    fn local_cards_keep_their_label_without_reusing_wire_authority() {
        let now = Instant::now();
        let fresh = || Card::new("local-command", 30.0, LIVE_LIMIT, now).unwrap();
        let old = fresh();
        let mut pending = Some(fresh());
        assert!(old.id.starts_with("local-"));
        let id = pending.as_ref().unwrap().id.clone();
        let at = now + Duration::from_secs(1);
        for stale in [&old.id, &old.wire_id] {
            assert!(Card::decide(&mut pending, Some((stale, true)), at, false).is_none());
        }
        let (card, allowed) = Card::decide(&mut pending, Some((&id, true)), at, true).unwrap();
        assert!(!allowed);
        assert_eq!(card.wire_id, "local-command");
        assert!(pending.is_none());
    }

    #[test]
    fn decisions_are_single_use_and_scoped_to_one_presentation() {
        let now = Instant::now();
        let at = |ms| now + Duration::from_millis(ms);
        for (elapsed, answer, cancelled, expected) in [
            (1000, None, false, false),
            (999, Some(true), false, true),
            (1000, Some(true), false, false),
            (1200, Some(true), false, false),
            (700, Some(true), true, false),
            (100, Some(false), false, false),
        ] {
            let new_card = || Card::new("reused", 1.0, LIVE_LIMIT, now).unwrap();
            let old = new_card();
            let card = new_card();
            let id = card.id.clone();
            let mut pending = Some(card);
            let yes = Some((id.as_str(), true));
            assert!(Card::decide(&mut pending, yes, at(499), false).is_none());
            assert!(Card::decide(&mut pending, Some((&old.id, true)), at(600), false).is_none());
            let decision = answer.map(|ok| (id.as_str(), ok));
            let (done, approved) = Card::decide(&mut pending, decision, at(elapsed), cancelled).unwrap();
            assert_eq!(done.wire_id, "reused");
            assert_eq!(approved, expected);
            assert!(Card::decide(&mut pending, yes, at(elapsed), false).is_none());
        }
    }
}
