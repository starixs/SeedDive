import Foundation
import Testing
@testable import FreefallCore

@Suite("FinalReviewGate 5-Gate Pure Logic & Latency (Lane B Step 2)")
struct FinalReviewGateCoreTests {
    @Test("Gate 1 vetoes stale frame_ts, capturedTs before interrupt, invalid floats, and superseded epochs")
    func gate1TemporalAndEpochFence() {
        let gate = FinalReviewGate()

        // Turn 0 passes cleanly and records highestObservedEpoch = 0
        #expect(gate.evaluateAction(ActionReviewContext(frameTs: 1.000, epoch: 0)) == .allow(remainingWaitMs: nil))

        // Interrupt at t = 1.050s advances minAcceptedEpoch to 1
        let fence = gate.recordInterrupt(at: 1.050, advanceEpoch: true)
        #expect(fence.lastInterruptTs == 1.050)
        #expect(fence.minAcceptedEpoch == 1)

        // Idempotent second interrupt before server advances epoch keeps minAcceptedEpoch == 1
        let fence2 = gate.recordInterrupt(at: 1.055, advanceEpoch: true)
        #expect(fence2.lastInterruptTs == 1.055)
        #expect(fence2.minAcceptedEpoch == 1)

        // Stale frame_ts < lastInterruptTs -> stale_context
        let staleTs = gate.evaluateAction(ActionReviewContext(frameTs: 1.040, epoch: 1))
        #expect(staleTs == .veto(gate: .gate1TemporalEpoch, error: "stale_context", detail: "frame_ts_before_interrupt"))

        // True capture time predates interrupt even when encode finish ts is after interrupt -> stale_context
        let staleCap = gate.evaluateAction(ActionReviewContext(frameTs: 1.060, capturedTs: 1.050, epoch: 1))
        #expect(staleCap == .veto(gate: .gate1TemporalEpoch, error: "stale_context", detail: "frame_ts_before_interrupt"))

        // Superseded epoch 0 even with fresh frame_ts -> stale_context
        let staleEpoch = gate.evaluateAction(ActionReviewContext(frameTs: 1.100, epoch: 0))
        #expect(staleEpoch == .veto(gate: .gate1TemporalEpoch, error: "stale_context", detail: "epoch_superseded"))

        // Invalid frame_ts (NaN, +inf, negative) and negative epoch -> fail-closed stale_context
        for badTs in [Double.nan, Double.infinity, -0.001] {
            let v = gate.evaluateAction(ActionReviewContext(frameTs: badTs, epoch: 1))
            #expect(v.errorCode == "stale_context")
        }
        #expect(gate.evaluateAction(ActionReviewContext(frameTs: 2.0, epoch: -1)).errorCode == "stale_context")
        #expect(gate.evaluateAnnotation(frameTs: 2, epoch: Int.max).errorCode == "stale_context")
        #expect(gate.minAcceptedEpoch == 1)

        // Fresh turn with frame_ts >= 1.055 and epoch == 1 passes
        #expect(gate.evaluateAction(ActionReviewContext(frameTs: 1.060, capturedTs: 1.055, epoch: 1)) == .allow(remainingWaitMs: nil))

        // frame_ts == nil STILL checks local capturedTs < lastInterruptTs -> stale_context
        let nilFrameTsStaleCap = gate.evaluateAction(ActionReviewContext(frameTs: nil, capturedTs: 1.040, epoch: 1))
        #expect(nilFrameTsStaleCap == .veto(gate: .gate1TemporalEpoch, error: "stale_context", detail: "frame_ts_before_interrupt"))
        // frame_ts == nil with fresh capturedTs passes
        #expect(gate.evaluateAction(ActionReviewContext(frameTs: nil, capturedTs: 1.060, epoch: 1)) == .allow(remainingWaitMs: nil))

        // Observing a higher server epoch (e.g. 3) raises minAcceptedEpoch so out-of-order epoch 2 is vetoed
        #expect(gate.evaluateAction(ActionReviewContext(frameTs: 1.100, epoch: 3)) == .allow(remainingWaitMs: nil))
        #expect(gate.minAcceptedEpoch == 3)
        #expect(gate.evaluateAction(ActionReviewContext(frameTs: 1.150, epoch: 2)).errorCode == "stale_context")

        // advanceEpochFloor bumps minAcceptedEpoch without double-counting interruptsRecorded
        let interruptsBefore = gate.stats.interruptsRecorded
        #expect(gate.advanceEpochFloor() == 4)
        #expect(gate.stats.interruptsRecorded == interruptsBefore)

        // Starting a fresh Live run resets epoch to 0 while preserving monotonic lastInterruptTs
        gate.resetEpochForNewLiveRun()
        #expect(gate.minAcceptedEpoch == 0)
        #expect(gate.lastInterruptTs == 1.055)
        #expect(gate.evaluateAction(ActionReviewContext(frameTs: 1.050, epoch: 0)).errorCode == "stale_context")
        #expect(gate.evaluateAction(ActionReviewContext(frameTs: 1.200, epoch: 0)) == .allow(remainingWaitMs: nil))
    }

    @Test("All five gates enforce strict sequential short-circuit priority")
    func fiveGateSequentialPriority() {
        let gate = FinalReviewGate()
        gate.recordInterrupt(at: 5.0, advanceEpoch: true)

        // All gates failing -> Gate 1 wins
        let v1 = gate.evaluateAction(ActionReviewContext(
            frameTs: 4.0, epoch: 0, readonlyMode: true, isMutating: true,
            targetValid: false, surfaceMutated: true, highRiskError: "local_ax_guard_cancelled"
        ))
        #expect(v1.errorCode == "stale_context")

        // Gate 1 passes, Gates 2+3+4 fail -> Gate 2 (readonly_mode) wins
        let v2a = gate.evaluateAction(ActionReviewContext(
            frameTs: 6.0, epoch: 1, readonlyMode: true, isMutating: true,
            targetValid: false, surfaceMutated: true, highRiskError: "local_ax_guard_cancelled"
        ))
        #expect(v2a == .veto(gate: .gate2ReadOnlyOrTarget, error: "readonly_mode", detail: "readonly_mutating_action"))

        // Readonly allows non-mutating, so targetValid == false wins next
        let v2b = gate.evaluateAction(ActionReviewContext(
            frameTs: 6.0, epoch: 1, readonlyMode: true, isMutating: false,
            targetValid: false, targetRefusalError: "read_only_display",
            surfaceMutated: true, highRiskError: "local_ax_guard_cancelled"
        ))
        #expect(v2b == .veto(gate: .gate2ReadOnlyOrTarget, error: "read_only_display", detail: "target_identity_invalid"))

        // Gates 1 & 2 pass, Gates 3 & 4 fail -> Gate 3 (surface mutation) wins
        let v3 = gate.evaluateAction(ActionReviewContext(
            frameTs: 6.0, epoch: 1, readonlyMode: false, isMutating: true,
            targetValid: true, surfaceMutated: true, highRiskError: "local_ax_guard_cancelled"
        ))
        #expect(v3 == .veto(gate: .gate3SurfaceMutation, error: "stale_target", detail: "local_roi_mutated"))

        // Gates 1..3 pass, Gate 4 fails -> Gate 4 wins
        let v4 = gate.evaluateAction(ActionReviewContext(
            frameTs: 6.0, epoch: 1, readonlyMode: false, isMutating: true,
            targetValid: true, surfaceMutated: false, highRiskError: "local_ax_guard_timeout"
        ))
        #expect(v4 == .veto(gate: .gate4HighRiskSemantic, error: "local_ax_guard_timeout", detail: "high_risk_semantic_veto"))

        // Gates 1..4 pass -> Gate 5 deducts wait credit
        let v5 = gate.evaluateAction(ActionReviewContext(
            frameTs: 6.0, epoch: 1, readonlyMode: true, isMutating: false,
            targetValid: true, surfaceMutated: false, waitMs: 500, elapsedCreditMs: 140.6
        ))
        #expect(v5 == .allow(remainingWaitMs: 359))

        let s = gate.stats
        #expect(s.totalActionsEvaluated == 6)
        #expect(s.actionsAllowed == 1)
        #expect(s.vetoedGate1TemporalEpoch == 1)
        #expect(s.vetoedGate2ReadOnlyOrTarget == 2)
        #expect(s.vetoedGate3SurfaceMutation == 1)
        #expect(s.vetoedGate4HighRisk == 1)
        #expect(s.waitCreditsApplied == 1)
    }

    @Test("Gate 3 64x64 ROI mutation catches popup hijacks while ignoring distant edits and caret blink")
    func gate3LocalROIMutationAndCaretImmunity() {
        let cols = 256, rows = 160, width = 1280, height = 800
        let cells = cols * rows
        let base = FrameLumaGrid(cols: cols, rows: rows, width: width, height: height,
                                 samples: [UInt8](repeating: 40, count: cells * 3))

        // Unrelated change 400 px away -> NOT mutated around (640, 400)
        var distantSamples = base.samples
        distantSamples[0] = 220
        let distant = FrameLumaGrid(cols: cols, rows: rows, width: width, height: height, samples: distantSamples)
        #expect(!FinalReviewGate.isROIMutated(source: base, latest: distant, around: (640, 400)))

        // 1-column vertical caret blink (3 grid rows, 1 grid col) at (640, 400) -> NOT mutated
        var caretSamples = base.samples
        let cc = 640 * cols / width
        let cr = 400 * rows / height
        for dr in 0..<3 {
            caretSamples[(cr + dr) * cols + cc] = 240
        }
        let caret = FrameLumaGrid(cols: cols, rows: rows, width: width, height: height, samples: caretSamples)
        #expect(!FinalReviewGate.isROIMutated(source: base, latest: caret, around: (640, 400), allowCaretBlink: true))

        // 20x20 red icon replacement inside 64x64 ROI (even offset 24px from center) -> MUTATED
        var popupSamples = base.samples
        let pc = (640 + 24) * cols / width
        let pr = (400 + 20) * rows / height
        for dr in 0..<4 {
            for dc in 0..<4 {
                let idx = (pr + dr) * cols + (pc + dc)
                popupSamples[idx] = 20 // B
                popupSamples[cells + idx] = 20 // G
                popupSamples[2 * cells + idx] = 240 // R
            }
        }
        let popup = FrameLumaGrid(cols: cols, rows: rows, width: width, height: height, samples: popupSamples)
        #expect(FinalReviewGate.isROIMutated(source: base, latest: popup, around: (640, 400)))
    }

    @Test("Gate 5 wait credit deduction handles boundary and non-finite inputs safely")
    func gate5WaitCreditEdgeCases() {
        #expect(FinalReviewGate.deductWaitCredit(waitMs: 500, elapsedCreditMs: nil) == 500)
        #expect(FinalReviewGate.deductWaitCredit(waitMs: 500, elapsedCreditMs: 0) == 500)
        #expect(FinalReviewGate.deductWaitCredit(waitMs: 500, elapsedCreditMs: -100) == 500)
        #expect(FinalReviewGate.deductWaitCredit(waitMs: 500, elapsedCreditMs: .nan) == 500)
        #expect(FinalReviewGate.deductWaitCredit(waitMs: 500, elapsedCreditMs: .infinity) == 500)
        #expect(FinalReviewGate.deductWaitCredit(waitMs: 500, elapsedCreditMs: 120.4) == 380)
        #expect(FinalReviewGate.deductWaitCredit(waitMs: 500, elapsedCreditMs: 120.6) == 379)
        #expect(FinalReviewGate.deductWaitCredit(waitMs: 500, elapsedCreditMs: 650.0) == 0)
        #expect(FinalReviewGate.deductWaitCredit(waitMs: -50, elapsedCreditMs: 10) == 0)
    }

    @Test("Pure local FinalReviewGate evaluation meets P95 < 1.0 ms latency budget over 2,000 runs")
    func finalReviewLatencyUnderOneMillisecondP95() {
        let gate = FinalReviewGate()
        gate.recordInterrupt(at: 10.0, advanceEpoch: true)
        var samplesMs: [Double] = []
        samplesMs.reserveCapacity(2000)

        for i in 0..<2000 {
            let ctx = ActionReviewContext(
                frameTs: i.isMultiple(of: 2) ? 10.5 : 9.5,
                capturedTs: i.isMultiple(of: 2) ? 10.4 : 9.4,
                epoch: i.isMultiple(of: 2) ? 1 : 0,
                readonlyMode: false,
                isMutating: true,
                targetValid: true,
                surfaceMutated: false
            )
            let t0 = DispatchTime.now().uptimeNanoseconds
            _ = gate.evaluateAction(ctx)
            let dtMs = Double(DispatchTime.now().uptimeNanoseconds - t0) / 1_000_000.0
            samplesMs.append(dtMs)
        }
        samplesMs.sort()
        let p50 = samplesMs[samplesMs.count / 2]
        let p95 = samplesMs[Int(Double(samplesMs.count) * 0.95)]
        let p99 = samplesMs[Int(Double(samplesMs.count) * 0.99)]
        print(String(format: "FinalReviewGate latency (2000 runs): p50=%.4fms p95=%.4fms p99=%.4fms", p50, p95, p99))
        #expect(p95 < 1.0, "P95 latency \(p95)ms exceeded 1.0ms budget")
        #expect(p99 < 2.0, "P99 latency \(p99)ms unexpectedly high")
    }
}
