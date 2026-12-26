//! Cross-platform 5-gate client final-review fence (`FinalReviewGate`).
//!
//! 1:1 Rust port of macOS `app/Sources/FreefallCore/FinalReviewGate.swift` (PR #449 / #490),
//! shared by Windows and Linux clients. Pure memory, zero PII, sub-microsecond lock path.
//!
//! Five sequential veto gates executed right before OS input dispatch or overlay rendering:
//! 1. Temporal & epoch fence (`frame_ts < last_interrupt_ts` or `epoch < min_accepted_epoch` -> `stale_context`)
//! 2. Read-only & target identity (`readonly_mode` on mutating command -> `readonly_mode`; invalid target -> `stale_target`)
//! 3. Local fine-grained ROI surface mutation (`64x64` pixel patch -> `stale_target`)
//! 4. High-risk semantic review (`ax_guard` -> `local_ax_guard_cancelled` / `local_ax_guard_timeout`)
//! 5. `wait` elapsed-credit deduction (`remaining_wait_ms = max(0, wait_ms - round(elapsed_credit_ms))`)

use std::sync::{
    Arc, Mutex,
    atomic::{AtomicBool, AtomicU64, Ordering},
};

/// One local task lifetime. A stopped token is never reset, even on a reused
/// connection. Wire epochs belong to the brain and are checked separately.
#[derive(Clone, Debug)]
pub struct RunInterrupt {
    id: u64,
    stopped: Arc<AtomicBool>,
}

impl Default for RunInterrupt {
    fn default() -> Self {
        static NEXT: AtomicU64 = AtomicU64::new(1);
        Self {
            id: NEXT.fetch_add(1, Ordering::Relaxed),
            stopped: Arc::default(),
        }
    }
}

impl RunInterrupt {
    pub fn id(&self) -> u64 {
        self.id
    }
    pub fn stop(&self) -> bool {
        !self.stopped.swap(true, Ordering::AcqRel)
    }
    pub fn stopped(&self) -> bool {
        self.stopped.load(Ordering::Acquire)
    }
    pub fn check(&self) -> Result<(), String> {
        if self.stopped() {
            Err("input: stopped".into())
        } else {
            Ok(())
        }
    }
}

/// Identifies which of the sequential client-side veto gates rejected an action.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FinalReviewVetoGate {
    Gate1TemporalEpoch,
    Gate2ReadOnlyOrTarget,
    Gate3SurfaceMutation,
    Gate4HighRiskSemantic,
}

impl FinalReviewVetoGate {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Gate1TemporalEpoch => "gate1_temporal_epoch",
            Self::Gate2ReadOnlyOrTarget => "gate2_readonly_or_target",
            Self::Gate3SurfaceMutation => "gate3_surface_mutation",
            Self::Gate4HighRiskSemantic => "gate4_high_risk_semantic",
        }
    }
}

/// Result of evaluating an action or annotation through [`FinalReviewGate`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum FinalReviewVerdict {
    /// Passed all applicable gates. `remaining_wait_ms` is populated for `wait` commands
    /// after Gate 5 elapsed-credit deduction.
    Allow { remaining_wait_ms: Option<u64> },
    /// Hard-vetoed before OS event dispatch or overlay rendering.
    Veto {
        gate: FinalReviewVetoGate,
        error: String,
        detail: &'static str,
    },
}

impl FinalReviewVerdict {
    pub fn is_allowed(&self) -> bool {
        matches!(self, Self::Allow { .. })
    }

    pub fn error_code(&self) -> Option<&str> {
        match self {
            Self::Veto { error, .. } => Some(error.as_str()),
            Self::Allow { .. } => None,
        }
    }
}

/// Pure-memory, privacy-free diagnostic counters for [`FinalReviewGate`].
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct FinalReviewStats {
    pub total_actions_evaluated: u64,
    pub actions_allowed: u64,
    pub vetoed_gate1_temporal_epoch: u64,
    pub vetoed_gate2_readonly_or_target: u64,
    pub vetoed_gate3_surface_mutation: u64,
    pub vetoed_gate4_high_risk: u64,
    pub annotations_evaluated: u64,
    pub annotations_vetoed: u64,
    pub wait_credits_applied: u64,
    pub interrupts_recorded: u64,
}

/// Inputs for evaluating a single action through all five sequential veto gates.
#[derive(Debug, Clone, PartialEq)]
pub struct ActionReviewContext {
    /// Source frame timestamp from wire protocol (`WireCommand.frame_ts`), on the session clock.
    pub frame_ts: Option<f64>,
    /// True capture instant on the session clock, if known locally.
    pub captured_ts: Option<f64>,
    /// Turn/arbitration epoch from wire protocol (`WireCommand.epoch`).
    pub epoch: Option<u64>,
    /// Gate 2: read-only flag from protocol (`WireCommand.readonly_mode == Some(true)`).
    pub readonly_mode: bool,
    /// Gate 2: whether this command mutates OS state.
    pub is_mutating: bool,
    /// Gate 2: whether shared scope, display, and target process identity remain valid.
    pub target_valid: bool,
    /// Gate 2: error code to return if `target_valid` is false.
    pub target_refusal_error: String,
    /// Gate 3: true when local pixel ROI (e.g. `64x64` around target) mutated since source frame.
    pub surface_mutated: bool,
    /// Gate 4: `Some(error_code)` when local high-risk semantic review refused or timed out.
    pub high_risk_error: Option<String>,
    /// Gate 5: requested wait duration in milliseconds (for `wait` commands).
    pub wait_ms: Option<u64>,
    /// Gate 5: elapsed milliseconds since frame capture already credited toward `wait_ms`.
    pub elapsed_credit_ms: Option<f64>,
}

impl Default for ActionReviewContext {
    fn default() -> Self {
        Self {
            frame_ts: None,
            captured_ts: None,
            epoch: None,
            readonly_mode: false,
            is_mutating: true,
            target_valid: true,
            target_refusal_error: "stale_target".into(),
            surface_mutated: false,
            high_risk_error: None,
            wait_ms: None,
            elapsed_credit_ms: None,
        }
    }
}

#[derive(Default)]
struct State {
    run: Option<RunInterrupt>,
    last_interrupt_ts: f64,
    min_accepted_epoch: u64,
    highest_observed_epoch: Option<u64>,
    stats: FinalReviewStats,
}

/// Thread-safe, pure-memory client final-review gate executed in the last sub-millisecond
/// before OS input dispatch or screen annotation rendering.
#[derive(Default)]
pub struct FinalReviewGate {
    state: Mutex<State>,
}

impl FinalReviewGate {
    /// Default half-width (in frame pixels) for local `64x64` ROI mutation checks.
    pub const DEFAULT_ROI_PATCH_RADIUS: u32 = 32;

    pub fn new() -> Self {
        Self::default()
    }

    pub fn bind_run(&self, run: RunInterrupt) {
        self.state.lock().unwrap_or_else(|e| e.into_inner()).run = Some(run);
    }

    pub fn run(&self) -> Option<RunInterrupt> {
        self.state.lock().unwrap_or_else(|e| e.into_inner()).run.clone()
    }

    pub fn stopped(&self) -> bool {
        self.state
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .run
            .as_ref()
            .is_some_and(RunInterrupt::stopped)
    }

    /// Current monotonic interrupt watermark on the session clock.
    pub fn last_interrupt_ts(&self) -> f64 {
        self.state.lock().unwrap_or_else(|e| e.into_inner()).last_interrupt_ts
    }

    /// Minimum turn/arbitration epoch currently accepted by Gate 1.
    pub fn min_accepted_epoch(&self) -> u64 {
        self.state.lock().unwrap_or_else(|e| e.into_inner()).min_accepted_epoch
    }

    /// True once at least one wire command or annotation carrying an `epoch` has been observed.
    pub fn has_observed_epoch(&self) -> bool {
        self.state
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .highest_observed_epoch
            .is_some()
    }

    /// Snapshot of pure-memory gate statistics (zero PII).
    pub fn stats(&self) -> FinalReviewStats {
        self.state.lock().unwrap_or_else(|e| e.into_inner()).stats
    }

    /// Record a veto produced by downstream Gate 1/2/3/4 checks.
    pub fn record_veto(&self, gate: FinalReviewVetoGate) {
        let mut st = self.state.lock().unwrap_or_else(|e| e.into_inner());
        match gate {
            FinalReviewVetoGate::Gate1TemporalEpoch => st.stats.vetoed_gate1_temporal_epoch += 1,
            FinalReviewVetoGate::Gate2ReadOnlyOrTarget => st.stats.vetoed_gate2_readonly_or_target += 1,
            FinalReviewVetoGate::Gate3SurfaceMutation => st.stats.vetoed_gate3_surface_mutation += 1,
            FinalReviewVetoGate::Gate4HighRiskSemantic => st.stats.vetoed_gate4_high_risk += 1,
        }
    }

    /// Record a physical takeover, Esc kill-switch, or voice/server interruption
    /// synchronously on the session clock. Safe to call directly from low-level hook
    /// callbacks before any cross-thread hop.
    pub fn record_interrupt(&self, ts: f64, advance_epoch: bool) -> (f64, u64) {
        let mut st = self.state.lock().unwrap_or_else(|e| e.into_inner());
        if ts.is_finite() && ts > st.last_interrupt_ts {
            st.last_interrupt_ts = ts;
        }
        if advance_epoch {
            let next_epoch = st.highest_observed_epoch.unwrap_or(0).saturating_add(1);
            if next_epoch > st.min_accepted_epoch {
                st.min_accepted_epoch = next_epoch;
            }
        }
        st.stats.interrupts_recorded += 1;
        (st.last_interrupt_ts, st.min_accepted_epoch)
    }

    /// Advance the minimum accepted epoch floor after confirming an `input.nack`
    /// is transmitted to a live server, without double-counting `interrupts_recorded`.
    pub fn advance_epoch_floor(&self) -> u64 {
        let mut st = self.state.lock().unwrap_or_else(|e| e.into_inner());
        let next_epoch = st.highest_observed_epoch.unwrap_or(0).saturating_add(1);
        if next_epoch > st.min_accepted_epoch {
            st.min_accepted_epoch = next_epoch;
        }
        st.min_accepted_epoch
    }

    /// Reset epoch tracking when a fresh Live provider session starts (server-side
    /// `_interrupt_seq` restarts at 0), while preserving monotonic `last_interrupt_ts`.
    pub fn reset_epoch_for_new_live_run(&self) {
        let mut st = self.state.lock().unwrap_or_else(|e| e.into_inner());
        st.min_accepted_epoch = 0;
        st.highest_observed_epoch = None;
    }

    /// Pure Gate 1 check for temporal & epoch validity (sub-microsecond).
    pub fn check_temporal_and_epoch(
        &self,
        frame_ts: Option<f64>,
        captured_ts: Option<f64>,
        epoch: Option<u64>,
        record_epoch: bool,
    ) -> FinalReviewVerdict {
        let mut st = self.state.lock().unwrap_or_else(|e| e.into_inner());
        evaluate_gate1_locked(&mut st, frame_ts, captured_ts, epoch, record_epoch)
    }

    /// Evaluate an action through all five sequential veto gates.
    pub fn evaluate_action(&self, ctx: &ActionReviewContext) -> FinalReviewVerdict {
        let mut st = self.state.lock().unwrap_or_else(|e| e.into_inner());
        st.stats.total_actions_evaluated += 1;

        // Gate 1: Temporal & Epoch fence
        let g1 = evaluate_gate1_locked(&mut st, ctx.frame_ts, ctx.captured_ts, ctx.epoch, true);
        if !g1.is_allowed() {
            st.stats.vetoed_gate1_temporal_epoch += 1;
            return g1;
        }

        // Gate 2: Read-only & Target Identity
        if ctx.readonly_mode && ctx.is_mutating {
            st.stats.vetoed_gate2_readonly_or_target += 1;
            return FinalReviewVerdict::Veto {
                gate: FinalReviewVetoGate::Gate2ReadOnlyOrTarget,
                error: "readonly_mode".into(),
                detail: "readonly_mutating_action",
            };
        }
        if !ctx.target_valid {
            st.stats.vetoed_gate2_readonly_or_target += 1;
            return FinalReviewVerdict::Veto {
                gate: FinalReviewVetoGate::Gate2ReadOnlyOrTarget,
                error: ctx.target_refusal_error.clone(),
                detail: "target_identity_invalid",
            };
        }

        // Gate 3: Local 64x64 ROI / Surface Mutation
        if ctx.surface_mutated {
            st.stats.vetoed_gate3_surface_mutation += 1;
            return FinalReviewVerdict::Veto {
                gate: FinalReviewVetoGate::Gate3SurfaceMutation,
                error: "stale_target".into(),
                detail: "local_roi_mutated",
            };
        }

        // Gate 4: High-risk Semantic Review
        if let Some(err) = &ctx.high_risk_error {
            st.stats.vetoed_gate4_high_risk += 1;
            return FinalReviewVerdict::Veto {
                gate: FinalReviewVetoGate::Gate4HighRiskSemantic,
                error: err.clone(),
                detail: "high_risk_semantic_veto",
            };
        }

        // Gate 5: Wait Elapsed Credit Deduction
        let remaining_wait_ms = ctx.wait_ms.map(|wait_ms| {
            let remaining = Self::deduct_wait_credit(wait_ms, ctx.elapsed_credit_ms);
            if remaining < wait_ms {
                st.stats.wait_credits_applied += 1;
            }
            remaining
        });

        st.stats.actions_allowed += 1;
        FinalReviewVerdict::Allow { remaining_wait_ms }
    }

    /// Evaluate a screen annotation (`ink.draw`) against Gate 1 so expired annotations
    /// never flash-render after an interrupt or superseded turn.
    pub fn evaluate_annotation(
        &self,
        frame_ts: Option<f64>,
        captured_ts: Option<f64>,
        epoch: Option<u64>,
    ) -> FinalReviewVerdict {
        let mut st = self.state.lock().unwrap_or_else(|e| e.into_inner());
        st.stats.annotations_evaluated += 1;
        let g1 = evaluate_gate1_locked(&mut st, frame_ts, captured_ts, epoch, true);
        if !g1.is_allowed() {
            st.stats.annotations_vetoed += 1;
        }
        g1
    }

    /// Pure Gate 5 helper: deduct already-elapsed milliseconds from a `wait` command.
    pub fn deduct_wait_credit(wait_ms: u64, elapsed_credit_ms: Option<f64>) -> u64 {
        let Some(credit) = elapsed_credit_ms.filter(|v| v.is_finite() && *v > 0.0) else {
            return wait_ms;
        };
        let deducted = credit.round().clamp(0.0, u64::MAX as f64) as u64;
        wait_ms.saturating_sub(deducted)
    }
}

fn evaluate_gate1_locked(
    st: &mut State,
    frame_ts: Option<f64>,
    captured_ts: Option<f64>,
    epoch: Option<u64>,
    record_epoch: bool,
) -> FinalReviewVerdict {
    if st.run.as_ref().is_some_and(RunInterrupt::stopped) {
        return FinalReviewVerdict::Veto {
            gate: FinalReviewVetoGate::Gate1TemporalEpoch,
            error: "stale_context".into(),
            detail: "local_stop",
        };
    }
    let mut effective_ts: Option<f64> = None;
    if let Some(ts) = frame_ts {
        if !ts.is_finite() || ts < 0.0 {
            return FinalReviewVerdict::Veto {
                gate: FinalReviewVetoGate::Gate1TemporalEpoch,
                error: "stale_context".into(),
                detail: "invalid_frame_ts",
            };
        }
        effective_ts = Some(ts);
    }
    if let Some(cap) = captured_ts {
        if !cap.is_finite() {
            return FinalReviewVerdict::Veto {
                gate: FinalReviewVetoGate::Gate1TemporalEpoch,
                error: "stale_context".into(),
                detail: "invalid_captured_ts",
            };
        }
        effective_ts = match effective_ts {
            Some(existing) if cap >= 0.0 => Some(existing.min(cap)),
            Some(existing) => Some(existing),
            None if st.last_interrupt_ts > 0.0 => Some(cap),
            None => None,
        };
    }
    if let Some(ts) = effective_ts
        && ts < st.last_interrupt_ts
    {
        return FinalReviewVerdict::Veto {
            gate: FinalReviewVetoGate::Gate1TemporalEpoch,
            error: "stale_context".into(),
            detail: "frame_ts_before_interrupt",
        };
    }
    if let Some(e) = epoch {
        if e == u64::MAX {
            return FinalReviewVerdict::Veto {
                gate: FinalReviewVetoGate::Gate1TemporalEpoch,
                error: "stale_context".into(),
                detail: "invalid_epoch",
            };
        }
        if e < st.min_accepted_epoch {
            return FinalReviewVerdict::Veto {
                gate: FinalReviewVetoGate::Gate1TemporalEpoch,
                error: "stale_context".into(),
                detail: "epoch_superseded",
            };
        }
        if record_epoch {
            st.highest_observed_epoch = Some(st.highest_observed_epoch.map_or(e, |prev| prev.max(e)));
            if e > st.min_accepted_epoch {
                st.min_accepted_epoch = e;
            }
        }
    }
    FinalReviewVerdict::Allow {
        remaining_wait_ms: None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn gate1_temporal_and_epoch_fencing_blocks_stale_commands_and_annotations() {
        let gate = FinalReviewGate::new();
        // Initial command at frame_ts=10.0, epoch=2 succeeds and raises observed epoch.
        let ok = gate.evaluate_action(&ActionReviewContext {
            frame_ts: Some(10.0),
            epoch: Some(2),
            ..Default::default()
        });
        assert!(ok.is_allowed());
        assert_eq!(gate.min_accepted_epoch(), 2);

        // User interrupts at ts=12.5 -> advances epoch floor to 3.
        let (ts, floor) = gate.record_interrupt(12.5, true);
        assert_eq!((ts, floor), (12.5, 3));

        // Stale frame_ts (< 12.5) is vetoed even with fresh epoch.
        let stale_ts = gate.evaluate_action(&ActionReviewContext {
            frame_ts: Some(12.49),
            epoch: Some(3),
            ..Default::default()
        });
        assert_eq!(stale_ts.error_code(), Some("stale_context"));

        // Superseded epoch (< 3) is vetoed even with fresh frame_ts.
        let stale_epoch = gate.evaluate_action(&ActionReviewContext {
            frame_ts: Some(13.0),
            epoch: Some(2),
            ..Default::default()
        });
        assert_eq!(stale_epoch.error_code(), Some("stale_context"));

        // Stale annotation is also vetoed before rendering.
        let stale_ink = gate.evaluate_annotation(Some(11.0), None, Some(2));
        assert_eq!(stale_ink.error_code(), Some("stale_context"));

        // Fresh live run resets epoch floor to 0 but keeps monotonic last_interrupt_ts.
        gate.reset_epoch_for_new_live_run();
        assert_eq!(gate.min_accepted_epoch(), 0);
        assert_eq!(gate.last_interrupt_ts(), 12.5);
        assert!(gate.evaluate_annotation(Some(12.6), None, Some(0)).is_allowed());
        assert_eq!(
            gate.evaluate_annotation(Some(12.4), None, Some(0)).error_code(),
            Some("stale_context")
        );

        let s = gate.stats();
        assert_eq!(s.vetoed_gate1_temporal_epoch, 2);
        assert_eq!(s.annotations_evaluated, 3);
        assert_eq!(s.annotations_vetoed, 2);
        assert_eq!(s.interrupts_recorded, 1);
    }

    #[test]
    fn gates_2_3_4_and_5_enforce_order_and_wait_credit_deduction() {
        let gate = FinalReviewGate::new();

        // Gate 2: readonly mode vetoes mutating actions, allows non-mutating.
        let ro_mut = gate.evaluate_action(&ActionReviewContext {
            readonly_mode: true,
            is_mutating: true,
            ..Default::default()
        });
        assert_eq!(ro_mut.error_code(), Some("readonly_mode"));
        let ro_wait = gate.evaluate_action(&ActionReviewContext {
            readonly_mode: true,
            is_mutating: false,
            wait_ms: Some(500),
            elapsed_credit_ms: Some(180.6),
            ..Default::default()
        });
        assert_eq!(
            ro_wait,
            FinalReviewVerdict::Allow {
                remaining_wait_ms: Some(319)
            }
        );

        // Gate 2: invalid target identity.
        let bad_target = gate.evaluate_action(&ActionReviewContext {
            target_valid: false,
            target_refusal_error: "off_target_window".into(),
            ..Default::default()
        });
        assert_eq!(bad_target.error_code(), Some("off_target_window"));

        // Gate 3: local 64x64 ROI mutation.
        let mutated = gate.evaluate_action(&ActionReviewContext {
            surface_mutated: true,
            ..Default::default()
        });
        assert_eq!(mutated.error_code(), Some("stale_target"));

        // Gate 4: high-risk semantic veto.
        let risky = gate.evaluate_action(&ActionReviewContext {
            high_risk_error: Some("local_ax_guard_cancelled".into()),
            ..Default::default()
        });
        assert_eq!(risky.error_code(), Some("local_ax_guard_cancelled"));

        // Gate 5: credit larger than wait_ms clamps cleanly to 0.
        assert_eq!(FinalReviewGate::deduct_wait_credit(300, Some(999.9)), 0);
        assert_eq!(FinalReviewGate::deduct_wait_credit(300, Some(f64::NAN)), 300);

        let s = gate.stats();
        assert_eq!(s.vetoed_gate2_readonly_or_target, 2);
        assert_eq!(s.vetoed_gate3_surface_mutation, 1);
        assert_eq!(s.vetoed_gate4_high_risk, 1);
        assert_eq!(s.wait_credits_applied, 1);
    }
}
