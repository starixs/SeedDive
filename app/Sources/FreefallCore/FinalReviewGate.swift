import Foundation

/// Identifies which of the five sequential client-side veto gates rejected an action.
public enum FinalReviewVetoGate: String, Equatable, Sendable {
    case gate1TemporalEpoch = "gate1_temporal_epoch"
    case gate2ReadOnlyOrTarget = "gate2_readonly_or_target"
    case gate3SurfaceMutation = "gate3_surface_mutation"
    case gate4HighRiskSemantic = "gate4_high_risk_semantic"
}

/// Result of evaluating an action or annotation through `FinalReviewGate`.
public enum FinalReviewVerdict: Equatable, Sendable {
    /// Passed all applicable gates. `remainingWaitMs` is populated for `wait` commands
    /// after Gate 5 elapsed-credit deduction.
    case allow(remainingWaitMs: Int?)
    /// Hard-vetoed before OS event dispatch or overlay rendering.
    case veto(gate: FinalReviewVetoGate, error: String, detail: String)

    public var isAllowed: Bool {
        if case .allow = self { return true }
        return false
    }

    public var errorCode: String? {
        if case .veto(_, let error, _) = self { return error }
        return nil
    }
}

/// Pure-memory, privacy-free diagnostic counters for `FinalReviewGate`.
public struct FinalReviewStats: Equatable, Sendable {
    public var totalActionsEvaluated: Int = 0
    public var actionsAllowed: Int = 0
    public var vetoedGate1TemporalEpoch: Int = 0
    public var vetoedGate2ReadOnlyOrTarget: Int = 0
    public var vetoedGate3SurfaceMutation: Int = 0
    public var vetoedGate4HighRisk: Int = 0
    public var annotationsEvaluated: Int = 0
    public var annotationsVetoed: Int = 0
    public var waitCreditsApplied: Int = 0
    public var interruptsRecorded: Int = 0
}

/// Inputs for evaluating a single action through the five sequential veto gates.
public struct ActionReviewContext: Equatable, Sendable {
    /// Source frame timestamp from wire protocol (`WireCommand.frame_ts`), on `SessionClock`.
    public var frameTs: Double?
    /// True capture instant (`FrameHistory.effectiveTs(for: frame_seq)`), on `SessionClock`.
    public var capturedTs: Double?
    /// Turn/arbitration epoch from wire protocol (`WireCommand.epoch`).
    public var epoch: Int?
    /// Gate 2: read-only flag from protocol (`WireCommand.readonly_mode == true`).
    public var readonlyMode: Bool
    /// Gate 2: whether this command mutates OS state.
    public var isMutating: Bool
    /// Gate 2: whether shared scope, display, and target process identity remain valid.
    public var targetValid: Bool
    /// Gate 2: error code to return if `targetValid` is false.
    public var targetRefusalError: String
    /// Gate 3: true when local pixel ROI (e.g. 64x64 around target) mutated since source frame.
    public var surfaceMutated: Bool
    /// Gate 4: non-nil error code when local high-risk semantic review refused or timed out.
    public var highRiskError: String?
    /// Gate 5: requested wait duration in milliseconds (for `.wait(ms)` commands).
    public var waitMs: Int?
    /// Gate 5: elapsed milliseconds since frame capture already credited toward `waitMs`.
    public var elapsedCreditMs: Double?

    public init(
        frameTs: Double? = nil,
        capturedTs: Double? = nil,
        epoch: Int? = nil,
        readonlyMode: Bool = false,
        isMutating: Bool = true,
        targetValid: Bool = true,
        targetRefusalError: String = "stale_target",
        surfaceMutated: Bool = false,
        highRiskError: String? = nil,
        waitMs: Int? = nil,
        elapsedCreditMs: Double? = nil
    ) {
        self.frameTs = frameTs
        self.capturedTs = capturedTs
        self.epoch = epoch
        self.readonlyMode = readonlyMode
        self.isMutating = isMutating
        self.targetValid = targetValid
        self.targetRefusalError = targetRefusalError
        self.surfaceMutated = surfaceMutated
        self.highRiskError = highRiskError
        self.waitMs = waitMs
        self.elapsedCreditMs = elapsedCreditMs
    }
}

/// Thread-safe, pure-memory client final-review gate executed in the last millisecond
/// before OS input dispatch or screen annotation rendering (G5 / Lane B).
///
/// Five sequential veto gates:
/// 1. Temporal & epoch fence (`frame_ts < last_interrupt_ts` or `epoch < minAcceptedEpoch` -> `stale_context`)
/// 2. Read-only & target identity (`readonly_mode` on mutating command -> `readonly_mode`; invalid scope/target -> `stale_target`)
/// 3. Local fine-grained ROI surface mutation fallback (64x64 pixel patch -> `stale_target`)
/// 4. High-risk semantic review (`LocalAXGuard` / `ClickPacing` -> `local_ax_guard_cancelled` / `local_ax_guard_timeout`)
/// 5. `wait` elapsed-credit deduction (`remainingWaitMs = max(0, waitMs - round(elapsedCreditMs))`)
public final class FinalReviewGate: @unchecked Sendable {
    /// Default half-width (in frame pixels) for local 64x64 ROI mutation checks.
    public static let defaultROIPatchRadius: Int = 32

    private struct State {
        var lastInterruptTs: Double = 0.0
        var minAcceptedEpoch: Int = 0
        var highestObservedEpoch: Int?
        var stats = FinalReviewStats()
    }

    private let lock = NSLock()
    private var state = State()

    public init() {}

    /// Current monotonic interrupt watermark on `SessionClock`.
    public var lastInterruptTs: Double {
        lock.withLock { state.lastInterruptTs }
    }

    /// Minimum turn/arbitration epoch currently accepted by Gate 1.
    public var minAcceptedEpoch: Int {
        lock.withLock { state.minAcceptedEpoch }
    }

    /// True once at least one wire command or annotation carrying an `epoch` has been observed.
    public var hasObservedEpoch: Bool {
        lock.withLock { state.highestObservedEpoch != nil }
    }

    /// Snapshot of pure-memory gate statistics (zero PII).
    public var stats: FinalReviewStats {
        lock.withLock { state.stats }
    }

    /// Record a veto produced by downstream Gate 2/3/4 checks (e.g. worker-thread ROI or AX guard).
    public func recordVeto(_ gate: FinalReviewVetoGate) {
        lock.withLock {
            switch gate {
            case .gate1TemporalEpoch: state.stats.vetoedGate1TemporalEpoch += 1
            case .gate2ReadOnlyOrTarget: state.stats.vetoedGate2ReadOnlyOrTarget += 1
            case .gate3SurfaceMutation: state.stats.vetoedGate3SurfaceMutation += 1
            case .gate4HighRiskSemantic: state.stats.vetoedGate4HighRisk += 1
            }
        }
    }

    /// Record a physical takeover, Esc kill-switch, or server-side interruption
    /// synchronously on the unified `SessionClock`.
    ///
    /// Safe to invoke directly from the `CGEventTap` callback thread before any
    /// `DispatchQueue.main.async` hop so in-flight worker dispatches observe the
    /// interrupt immediately.
    @discardableResult
    public func recordInterrupt(at ts: Double, advanceEpoch: Bool = true) -> (lastInterruptTs: Double, minAcceptedEpoch: Int) {
        lock.withLock {
            if ts.isFinite && ts > state.lastInterruptTs {
                state.lastInterruptTs = ts
            }
            if advanceEpoch {
                let nextEpoch = (state.highestObservedEpoch ?? 0) + 1
                if nextEpoch > state.minAcceptedEpoch {
                    state.minAcceptedEpoch = nextEpoch
                }
            }
            state.stats.interruptsRecorded += 1
            return (state.lastInterruptTs, state.minAcceptedEpoch)
        }
    }

    /// Advance the minimum accepted epoch floor after confirming an `input.nack`
    /// is actually transmitted to a live server that will increment `_interrupt_seq`,
    /// without double-counting `interruptsRecorded`.
    @discardableResult
    public func advanceEpochFloor() -> Int {
        lock.withLock {
            let nextEpoch = (state.highestObservedEpoch ?? 0) + 1
            if nextEpoch > state.minAcceptedEpoch {
                state.minAcceptedEpoch = nextEpoch
            }
            return state.minAcceptedEpoch
        }
    }

    /// Reset epoch tracking when a fresh Live provider session starts (its server-side
    /// `_interrupt_seq` restarts at 0), while preserving monotonic `lastInterruptTs`.
    public func resetEpochForNewLiveRun() {
        lock.withLock {
            state.minAcceptedEpoch = 0
            state.highestObservedEpoch = nil
        }
    }

    /// Pure Gate 1 check for temporal & epoch validity.
    /// Does not require main thread; takes sub-microsecond in-memory lock only.
    public func checkTemporalAndEpoch(frameTs: Double?, capturedTs: Double? = nil, epoch: Int?,
                                      recordEpoch: Bool = true) -> FinalReviewVerdict {
        lock.withLock {
            evaluateGate1Locked(frameTs: frameTs, capturedTs: capturedTs, epoch: epoch, recordEpoch: recordEpoch)
        }
    }

    /// Evaluate an action through all five sequential veto gates.
    public func evaluateAction(_ ctx: ActionReviewContext) -> FinalReviewVerdict {
        lock.withLock {
            state.stats.totalActionsEvaluated += 1

            // Gate 1: Temporal & Epoch fence
            let g1 = evaluateGate1Locked(frameTs: ctx.frameTs, capturedTs: ctx.capturedTs,
                                         epoch: ctx.epoch, recordEpoch: true)
            if case .veto = g1 {
                state.stats.vetoedGate1TemporalEpoch += 1
                return g1
            }

            // Gate 2: Read-only & Target Identity
            if ctx.readonlyMode && ctx.isMutating {
                state.stats.vetoedGate2ReadOnlyOrTarget += 1
                return .veto(gate: .gate2ReadOnlyOrTarget, error: "readonly_mode", detail: "readonly_mutating_action")
            }
            if !ctx.targetValid {
                state.stats.vetoedGate2ReadOnlyOrTarget += 1
                return .veto(gate: .gate2ReadOnlyOrTarget, error: ctx.targetRefusalError, detail: "target_identity_invalid")
            }

            // Gate 3: Local 64x64 ROI / Surface Mutation fallback
            if ctx.surfaceMutated {
                state.stats.vetoedGate3SurfaceMutation += 1
                return .veto(gate: .gate3SurfaceMutation, error: "stale_target", detail: "local_roi_mutated")
            }

            // Gate 4: High-risk Semantic Review
            if let riskErr = ctx.highRiskError {
                state.stats.vetoedGate4HighRisk += 1
                return .veto(gate: .gate4HighRiskSemantic, error: riskErr, detail: "high_risk_semantic_veto")
            }

            // Gate 5: Wait Elapsed Credit Deduction
            let remainingWait: Int?
            if let waitMs = ctx.waitMs {
                let remaining = Self.deductWaitCredit(waitMs: waitMs, elapsedCreditMs: ctx.elapsedCreditMs)
                if remaining < max(0, waitMs) {
                    state.stats.waitCreditsApplied += 1
                }
                remainingWait = remaining
            } else {
                remainingWait = nil
            }

            state.stats.actionsAllowed += 1
            return .allow(remainingWaitMs: remainingWait)
        }
    }

    /// Evaluate a screen annotation (`ink.draw` / `draw`) against Gate 1 so expired
    /// annotations never flash-render after an interrupt or superseded turn.
    public func evaluateAnnotation(frameTs: Double?, capturedTs: Double? = nil, epoch: Int?) -> FinalReviewVerdict {
        lock.withLock {
            state.stats.annotationsEvaluated += 1
            let g1 = evaluateGate1Locked(frameTs: frameTs, capturedTs: capturedTs, epoch: epoch, recordEpoch: true)
            if case .veto = g1 {
                state.stats.annotationsVetoed += 1
            }
            return g1
        }
    }

    /// Pure Gate 5 helper: deduct already-elapsed milliseconds from a `wait` command.
    public static func deductWaitCredit(waitMs: Int, elapsedCreditMs: Double?) -> Int {
        let clampedWait = max(0, waitMs)
        guard let credit = elapsedCreditMs, credit.isFinite, credit > 0 else {
            return clampedWait
        }
        let deducted = Int(min(Double(Int.max / 2), credit).rounded())
        return max(0, clampedWait - deducted)
    }

    /// Pure Gate 3 helper: check a 64x64 pixel patch (`patchRadius = 32`) around `point`
    /// between a source frame grid and the latest frame grid, preserving caret-blink immunity.
    public static func isROIMutated(
        source: FrameLumaGrid,
        latest: FrameLumaGrid,
        around point: (x: Int, y: Int),
        patchRadius: Int = defaultROIPatchRadius,
        lumaThreshold: Int = 16,
        allowCaretBlink: Bool = true,
        allowScaledSameSurface: Bool = false
    ) -> Bool {
        source.targetChanged(
            comparedTo: latest,
            around: point,
            patchRadius: patchRadius,
            lumaThreshold: lumaThreshold,
            allowCaretBlink: allowCaretBlink,
            allowScaledSameSurface: allowScaledSameSurface
        )
    }

    private func evaluateGate1Locked(frameTs: Double?, capturedTs: Double?, epoch: Int?,
                                     recordEpoch: Bool) -> FinalReviewVerdict {
        var effectiveTs: Double?
        if let ts = frameTs {
            guard ts.isFinite, ts >= 0 else {
                return .veto(gate: .gate1TemporalEpoch, error: "stale_context", detail: "invalid_frame_ts")
            }
            effectiveTs = ts
        }
        if let cap = capturedTs {
            guard cap.isFinite else {
                return .veto(gate: .gate1TemporalEpoch, error: "stale_context", detail: "invalid_captured_ts")
            }
            if let existing = effectiveTs {
                effectiveTs = cap >= 0 ? min(existing, cap) : existing
            } else if state.lastInterruptTs > 0 {
                effectiveTs = cap
            }
        }
        if let effectiveTs, effectiveTs < state.lastInterruptTs {
            return .veto(gate: .gate1TemporalEpoch, error: "stale_context", detail: "frame_ts_before_interrupt")
        }
        if let e = epoch {
            // A later interrupt needs a representable successor.
            guard e >= 0 && e < Int.max else {
                return .veto(gate: .gate1TemporalEpoch, error: "stale_context", detail: "invalid_epoch")
            }
            if e < state.minAcceptedEpoch {
                return .veto(gate: .gate1TemporalEpoch, error: "stale_context", detail: "epoch_superseded")
            }
            if recordEpoch {
                state.highestObservedEpoch = max(state.highestObservedEpoch ?? e, e)
                if e > state.minAcceptedEpoch {
                    state.minAcceptedEpoch = e
                }
            }
        }
        return .allow(remainingWaitMs: nil)
    }
}
