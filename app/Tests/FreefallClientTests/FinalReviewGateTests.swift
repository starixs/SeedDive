import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@Suite("ClientSession FinalReviewGate Integration & 200-Round Flight-Window Preemption (Lane B Step 2)")
struct FinalReviewGateTests {
    @MainActor private func makeSkydiveSession(poster: RecordingPoster, overlay: OverlayController? = nil) -> ClientSession {
        var config = SessionConfig()
        config.mode = .drive
        config.driveConsent = true
        config.captureEnabled = false
        config.inputTap = false
        config.confirmations = false
        let session = ClientSession(config: config, overlay: overlay, poster: poster)
        session.bindOverlay()
        session.startLive(provider: LiveProviders.raixisSkydive)
        session.handle(Envelope(type: EventType.liveState, ts: 0,
                                data: ["on": true, "provider": .string(LiveProviders.raixisSkydive)]))
        let map = Mapping(shotW: 1000, shotH: 1000, display: PointerDispatchTests.display)
        session.latest = map
        session.frames[1] = map
        session.history.record(seq: 1, ts: 0.01, changedRect: nil, captured: 0.005)
        return session
    }

    @MainActor @Test("200-round flight-window preemption race yields 0/200 late clicks")
    func twoHundredRoundFlightWindowPreemptionZeroLateClicks() async {
        let poster = RecordingPoster()
        let session = makeSkydiveSession(poster: poster)
        var results: [(String, Bool, String?)] = []
        session.events.commandDone = { cmd, out in
            results.append((cmd.cmd_id, out.ok, out.error))
        }

        // Simulate 200 flight-window preemption rounds where an interrupt occurs
        // synchronously (just like UserInputTap's callback) within a 0..10ms window
        // while the server's in-flight command carrying the pre-interrupt frame_ts
        // and superseded epoch arrives on the client.
        var epoch = 0
        for round in 1...200 {
            let baseTs = Double(round) * 1.0
            let seq = UInt32(round + 1)
            let map = Mapping(shotW: 1000, shotH: 1000, display: PointerDispatchTests.display)
            session.latest = map
            session.frames[seq] = map
            session.history.record(seq: seq, ts: baseTs + 0.004, changedRect: nil, captured: baseTs)

            // User physically takes over 2..9 ms after capture (inside inter-process flight window).
            let interruptTs = baseTs + 0.002 + Double(round % 8) * 0.001
            session.finalReviewGate.recordInterrupt(at: interruptTs, advanceEpoch: true)

            // In-flight late click arrives from server carrying pre-interrupt frame_ts & old epoch.
            let cmdID = "flight_\(round)"
            let env = Envelope(type: EventType.commands, ts: interruptTs + 0.005, data: [
                "cmds": [[
                    "cmd_id": .string(cmdID),
                    "line": "click 500 500",
                    "mode": "drive",
                    "frame_seq": .number(Double(seq)),
                    "frame_ts": .number(baseTs + 0.004),
                    "epoch": .number(Double(epoch)),
                ]]
            ])
            session.handle(env)

            let deadline = ContinuousClock.now + .seconds(2)
            while session.inputUnfinished && ContinuousClock.now < deadline { await Task.yield() }
            #expect(!session.inputUnfinished)
            epoch += 1
        }

        // Strict G5 pass criterion: 0/200 late clicks posted!
        #expect(poster.log.isEmpty, "Expected 0 late clicks in 200 flight-window races, got \(poster.log.count) OS events")
        #expect(results.count == 200)
        #expect(results.allSatisfy { !$0.1 && $0.2 == "stale_context" })

        // Verify recovery: a fresh post-interrupt frame and matching epoch executes cleanly!
        let freshTs = 250.0
        let freshEpoch = session.finalReviewGate.minAcceptedEpoch
        session.frames[999] = session.latest
        session.history.record(seq: 999, ts: freshTs, changedRect: nil, captured: freshTs)
        session.handle(Envelope(type: EventType.commands, ts: freshTs, data: [
            "cmds": [[
                "cmd_id": "fresh_ok",
                "line": "click 500 500",
                "mode": "drive",
                "frame_seq": 999,
                "frame_ts": .number(freshTs),
                "epoch": .number(Double(freshEpoch)),
            ]]
        ]))
        let deadline = ContinuousClock.now + .seconds(2)
        while session.inputUnfinished && ContinuousClock.now < deadline { await Task.yield() }
        #expect(poster.log.filter { $0.0.kind == .mouseDown }.count == 1)
        #expect(results.last?.0 == "fresh_ok" && results.last?.1 == true)
    }

    @MainActor @Test("Synchronous interrupt while worker is queued vetoes command before Executor posts")
    func workerQueueFlightRaceVetoedBeforeExecutorPost() async {
        let poster = RecordingPoster()
        let session = makeSkydiveSession(poster: poster)
        var outcome: ExecOutcome?
        session.events.commandDone = { _, out in outcome = out }

        let releaseWork = DispatchSemaphore(value: 0)
        // Occupy `work` briefly so the command sits queued on `work` while the tap interrupt fires.
        await withCheckedContinuation { (cont: CheckedContinuation<Void, Never>) in
            session.work.async {
                cont.resume()
                _ = releaseWork.wait(timeout: .now() + 2.0)
            }
        }

        let frameTs = 10.0
        session.frames[2] = session.latest
        session.history.record(seq: 2, ts: frameTs, changedRect: nil, captured: frameTs)
        session.handle(Envelope(type: EventType.commands, ts: frameTs, data: [
            "cmds": [[
                "cmd_id": "in_work_queue",
                "line": "click 400 400",
                "mode": "drive",
                "frame_seq": 2,
                "frame_ts": .number(frameTs),
                "epoch": 0,
            ]]
        ]))

        // Tap interrupt lands synchronously BEFORE `work` executes the queued click.
        session.finalReviewGate.recordInterrupt(at: 10.005, advanceEpoch: true)
        releaseWork.signal()

        let deadline = ContinuousClock.now + .seconds(2)
        while session.inputUnfinished && ContinuousClock.now < deadline { await Task.yield() }
        #expect(poster.log.isEmpty)
        #expect(outcome?.ok == false && outcome?.error == "stale_context")
    }

    @MainActor @Test("Expired ink.draw and draw commands produce 0 flash renders")
    func expiredAnnotationsProduceZeroFlashDraws() async {
        let poster = RecordingPoster()
        let overlay = OverlayController()
        let session = makeSkydiveSession(poster: poster, overlay: overlay)

        session.finalReviewGate.recordInterrupt(at: 20.0, advanceEpoch: true)

        // 50 stale ink.draw events (stale frame_ts or superseded epoch) -> 0 flash draws!
        for i in 0..<50 {
            let staleFrameTs = i.isMultiple(of: 2) ? 19.5 : 21.0
            let staleEpoch = i.isMultiple(of: 2) ? 1 : 0
            session.handle(Envelope(type: EventType.inkDraw, ts: 21.0, data: [
                "shape": "circle",
                "params": ["x": 500, "y": 500, "r": 30],
                "frame_seq": 1,
                "coord_space": "norm_1000",
                "frame_ts": .number(staleFrameTs),
                "epoch": .number(Double(staleEpoch)),
                "ttl_ms": 5000,
            ]))
        }
        #expect(overlay.model.ink.isEmpty, "Expired ink.draw annotations must never flash-draw")
        #expect(session.finalReviewGate.stats.annotationsVetoed == 50)

        // Stale `draw` command -> vetoed with stale_context, 0 items added to drawing store
        var drawOutcome: ExecOutcome?
        session.events.commandDone = { _, out in drawOutcome = out }
        session.handle(Envelope(type: EventType.commands, ts: 21.0, data: [
            "cmds": [[
                "cmd_id": "stale_draw",
                "line": "circle 500 500 30",
                "mode": "drive",
                "frame_seq": 1,
                "frame_ts": 19.0,
                "epoch": 0,
            ]]
        ]))
        let deadline = ContinuousClock.now + .seconds(2)
        while session.inputUnfinished && ContinuousClock.now < deadline { await Task.yield() }
        #expect(drawOutcome?.ok == false && drawOutcome?.error == "stale_context")
        #expect(overlay.drawing.store.items.isEmpty)

        // Fresh ink.draw with valid frame_ts and epoch renders normally, and clear still clears
        session.frames[2] = session.latest
        session.history.record(seq: 2, ts: 21.0, changedRect: nil, captured: 21.0)
        session.handle(Envelope(type: EventType.inkDraw, ts: 21.1, data: [
            "shape": "circle",
            "params": ["x": 500, "y": 500, "r": 30],
            "frame_seq": 2,
            "coord_space": "norm_1000",
            "frame_ts": 21.0,
            "epoch": 1,
            "ttl_ms": 5000,
        ]))
        #expect(overlay.model.ink.count == 1)

        session.handle(Envelope(type: EventType.inkDraw, ts: 21.2, data: [
            "shape": "clear",
            "params": [:],
        ]))
        #expect(overlay.model.ink.isEmpty)
    }

    @Test("Executor.postAll veto distinguishes zero-delivery (via=none) vs partial-delivery (actual via & postedAt) and releases held keys")
    func executorMidBatchVetoReleasesHeldKeys() {
        // 1) Zero-delivery veto before event #1 -> via == "none", postedAt == nil, 0 events posted
        let zeroPoster = RecordingPoster()
        let zeroExec = Executor(mode: .drive, poster: zeroPoster)
        let zeroOut = zeroExec.execute(.press(keys: ["cmd", "s"]), mapping: nil, preDispatchCheck: { "stale_context" })
        #expect(!zeroOut.ok && zeroOut.error == "stale_context")
        #expect(zeroOut.via == "none" && zeroOut.postedAt == nil)
        #expect(zeroPoster.log.isEmpty)

        // 2) Mid-batch veto after posting "cmd" keyDown -> reports real via + postedAt + posted count, releases "cmd", never posts "s"
        let poster = RecordingPoster()
        let executor = Executor(mode: .drive, poster: poster)
        var calls = 0
        // Allow entry check (1) and keyDown "cmd" (2), veto before main key "s" (3).
        let outcome = executor.execute(.press(keys: ["cmd", "s"]), mapping: nil, preDispatchCheck: {
            calls += 1
            return calls >= 3 ? "stale_context" : nil
        })
        #expect(!outcome.ok)
        #expect(outcome.error == "stale_context")
        #expect(outcome.via == "hid-events", "Partial delivery must NOT report via == none")
        #expect(outcome.postedAt != nil)
        #expect(outcome.observed["posted"] == "1")
        #expect(executor.held.isEmpty, "Held keys must be released on mid-batch veto")
        // Only cmd keyDown followed by automatic cmd keyUp should have been posted; "s" was never posted!
        #expect(poster.log.map { $0.0.key } == ["cmd", "cmd"])
        #expect(poster.log.map { $0.0.kind } == [.keyDown, .keyUp])

        // 3) Background AX channel (axType & open) honors activePreDispatchCheck with 0 side effects
        let bgExec = Executor(mode: .background, poster: RecordingPoster())
        var wrote = false
        let field = Executor.AXTextField(
            readValue: { "old" },
            isSettable: { _ in true },
            set: { _, _ in wrote = true; return true }
        )
        bgExec.activePreDispatchCheck = { "stale_context" }
        let axOut = bgExec.axType("new", field: field, planned: [])
        #expect(axOut?.ok == false && axOut?.error == "stale_context" && axOut?.via == "none")
        #expect(!wrote, "Vetoed axType must not mutate the text field")
        bgExec.activePreDispatchCheck = nil
    }

    @MainActor @Test("ClientSession enforces Gate 2 readonly_mode and Gate 5 wait elapsed_credit_ms")
    func sessionReadOnlyAndWaitCredit() async {
        let poster = RecordingPoster()
        let session = makeSkydiveSession(poster: poster)
        var done: [String: ExecOutcome] = [:]
        session.events.commandDone = { cmd, out in done[cmd.cmd_id] = out }

        // Gate 2: readonly_mode vetoes mutating click with zero OS events
        session.handle(Envelope(type: EventType.commands, ts: 1.0, data: [
            "cmds": [[
                "cmd_id": "ro_click",
                "line": "click 100 100",
                "mode": "drive",
                "frame_seq": 1,
                "frame_ts": 1.0,
                "epoch": 0,
                "readonly_mode": true,
            ]]
        ]))
        let d1 = ContinuousClock.now + .seconds(2)
        while session.inputUnfinished && ContinuousClock.now < d1 { await Task.yield() }
        #expect(done["ro_click"]?.ok == false && done["ro_click"]?.error == "readonly_mode")
        #expect(poster.log.isEmpty)

        // Gate 5: wait 500 with full 500ms credit finishes immediately without sleeping 500ms
        let t0 = ContinuousClock.now
        session.handle(Envelope(type: EventType.commands, ts: 1.1, data: [
            "cmds": [[
                "cmd_id": "credited_wait",
                "line": "wait 500",
                "mode": "drive",
                "frame_seq": 1,
                "frame_ts": 1.1,
                "epoch": 0,
                "elapsed_credit_ms": 500.0,
            ]]
        ]))
        let d2 = ContinuousClock.now + .seconds(2)
        while session.inputUnfinished && ContinuousClock.now < d2 { await Task.yield() }
        let elapsed = ContinuousClock.now - t0
        #expect(done["credited_wait"]?.ok == true && done["credited_wait"]?.via == "noop")
        #expect(elapsed < .milliseconds(250), "Fully credited wait should not sleep")
    }

    @MainActor @Test("ADR 0001: playback-only live.activity (interrupted=true, cancel_actions=false) never fences actions")
    func playbackOnlyLiveActivityDoesNotFenceActions() async {
        let poster = RecordingPoster()
        let session = makeSkydiveSession(poster: poster)
        var outcome: ExecOutcome?
        session.events.commandDone = { _, out in outcome = out }

        session.handle(Envelope(type: EventType.liveActivity, ts: 1.0, data: [
            "who": "agent",
            "active": false,
            "interrupted": true,
            "cancel_actions": false,
        ]))
        #expect(session.finalReviewGate.lastInterruptTs == 0.0)
        #expect(session.finalReviewGate.minAcceptedEpoch == 0)

        session.handle(Envelope(type: EventType.commands, ts: 1.1, data: [
            "cmds": [[
                "cmd_id": "after_playback_cancel",
                "line": "click 500 500",
                "mode": "drive",
                "frame_seq": 1,
                "frame_ts": 0.01,
                "epoch": 0,
            ]]
        ]))
        let deadline = ContinuousClock.now + .seconds(2)
        while session.inputUnfinished && ContinuousClock.now < deadline { await Task.yield() }
        #expect(outcome?.ok == true)
        #expect(poster.log.filter { $0.0.kind == .mouseDown }.count == 1)
    }

    @MainActor @Test("Idle takeover without nack keeps epoch aligned and preserves exact hardware timestamp")
    func idleTakeoverWithoutNackPreservesEpochAndHardwareTs() async {
        let poster = RecordingPoster()
        let session = makeSkydiveSession(poster: poster)
        var outcome: ExecOutcome?
        session.events.commandDone = { _, out in outcome = out }

        // Hardware interrupt at t=0.005 via real handleTapDecision path while session is idle.
        // Because no input.nack is sent to the server, minAcceptedEpoch must stay 0,
        // interruptsRecorded must be exactly 1 (never double-counted), and hwTs is preserved.
        let hwTs = 0.005
        let beforeInterrupts = session.finalReviewGate.stats.interruptsRecorded
        session.handleTapDecision(.interrupt, ObservedInput(kind: .mouseDown, userData: 0, time: hwTs))
        await Task.yield()
        try? await Task.sleep(nanoseconds: 10_000_000)

        #expect(session.finalReviewGate.minAcceptedEpoch == 0)
        #expect(session.finalReviewGate.stats.interruptsRecorded == beforeInterrupts + 1,
                "A single physical takeover must increment interruptsRecorded exactly once")
        #expect(abs(session.finalReviewGate.lastInterruptTs - hwTs) < 1e-9,
                "Main-thread userInput/halt must not overwrite hardware interrupt timestamp with later clock.now()")

        // Next frame captured right after hwTs (0.008) with server epoch 0 executes cleanly.
        session.frames[2] = session.latest
        session.history.record(seq: 2, ts: 0.009, changedRect: nil, captured: 0.008, display: PointerDispatchTests.display)
        session.handle(Envelope(type: EventType.commands, ts: 0.01, data: [
            "cmds": [[
                "cmd_id": "post_idle_takeover",
                "line": "click 500 500",
                "mode": "drive",
                "frame_seq": 2,
                "frame_ts": 0.009,
                "epoch": 0,
            ]]
        ]))
        let deadline = ContinuousClock.now + .seconds(2)
        while session.inputUnfinished && ContinuousClock.now < deadline { await Task.yield() }
        #expect(outcome?.ok == true)
        #expect(poster.log.filter { $0.0.kind == .mouseDown }.count == 1)
    }

    @MainActor @Test("High-res inspect click survives subsequent cruise frame on same surface and records Gate 3 ROI vetoes")
    func inspectClickSurvivesCruiseFrameAndRecordsGate3Veto() async {
        let poster = RecordingPoster()
        let overlay = OverlayController()
        var config = SessionConfig()
        config.mode = .drive
        config.driveConsent = true
        config.captureEnabled = false
        config.inputTap = false
        config.confirmations = true
        let session = ClientSession(config: config, overlay: overlay, poster: poster)
        session.bindOverlay()
        session.startLive(provider: LiveProviders.raixisSkydive)
        session.handle(Envelope(type: EventType.liveState, ts: 0,
                                data: ["on": true, "provider": .string(LiveProviders.raixisSkydive)]))
        session.readClickOutcome = { _ in .empty }

        let display = PointerDispatchTests.display
        let cells = FrameGate.cols * FrameGate.rows
        let cleanSamples = [UInt8](repeating: 40, count: cells * 3)
        let cruiseGrid = FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows,
                                       width: 1280, height: 800, samples: cleanSamples)
        let inspectGrid = FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows,
                                        width: 2048, height: 1280, samples: cleanSamples)

        // Seq 1: cruise 1280x800, Seq 2: high-res inspect 2048x1280, Seq 3: cruise 1280x800 heartbeat.
        session.recordFrame(CapturedFrame(jpeg: Data([0xFF, 0xD8]), seq: 1, ts: 1.0, width: 1280, height: 800,
                                          display: display, changedRect: nil, captured: 0.99, lumaGrid: cruiseGrid))
        session.recordFrame(CapturedFrame(jpeg: Data([0xFF, 0xD8]), seq: 2, ts: 1.1, width: 2048, height: 1280,
                                          display: display, changedRect: [], captured: 1.09, lumaGrid: inspectGrid))
        session.recordFrame(CapturedFrame(jpeg: Data([0xFF, 0xD8]), seq: 3, ts: 1.5, width: 1280, height: 800,
                                          display: display, changedRect: [], captured: 1.49, lumaGrid: cruiseGrid))

        var outcomes: [String: ExecOutcome] = [:]
        session.events.commandDone = { cmd, out in outcomes[cmd.cmd_id] = out }

        // Click computed from high-res seq 2 (center 1024, 640) must NOT fail when seq 3 cruise heartbeat arrived!
        session.handle(Envelope(type: EventType.commands, ts: 1.6, data: [
            "cmds": [[
                "cmd_id": "inspect_click_ok",
                "line": "click 1024 640",
                "mode": "drive",
                "frame_seq": 2,
                "frame_ts": 1.1,
                "epoch": 0,
            ]]
        ]))
        let d1 = ContinuousClock.now + .seconds(2)
        while session.inputUnfinished && ContinuousClock.now < d1 { await Task.yield() }
        #expect(outcomes["inspect_click_ok"]?.ok == true)
        #expect(poster.log.filter { $0.0.kind == .mouseDown }.count == 1)

        // Seq 4: cruise 1280x800 frame where a popup hijacked the center 64x64 ROI -> Gate 3 must veto!
        var mutSamples = cleanSamples
        let pc = 640 * FrameGate.cols / 1280
        let pr = 400 * FrameGate.rows / 800
        for dr in -2...2 {
            for dc in -2...2 {
                mutSamples[2 * cells + (pr + dr) * FrameGate.cols + (pc + dc)] = 240
            }
        }
        let mutCruise = FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows,
                                      width: 1280, height: 800, samples: mutSamples)
        session.recordFrame(CapturedFrame(jpeg: Data([0xFF, 0xD8]), seq: 4, ts: 1.8, width: 1280, height: 800,
                                          display: display, changedRect: [600, 360, 80, 80], captured: 1.79, lumaGrid: mutCruise))

        session.handle(Envelope(type: EventType.commands, ts: 1.9, data: [
            "cmds": [[
                "cmd_id": "inspect_click_mutated",
                "line": "click 1024 640",
                "mode": "drive",
                "frame_seq": 2,
                "frame_ts": 1.1,
                "epoch": 0,
            ]]
        ]))
        let d2 = ContinuousClock.now + .seconds(2)
        while session.inputUnfinished && ContinuousClock.now < d2 { await Task.yield() }
        #expect(outcomes["inspect_click_mutated"]?.ok == false)
        #expect(outcomes["inspect_click_mutated"]?.error == "stale_target")
        #expect(session.finalReviewGate.stats.vetoedGate3SurfaceMutation >= 1)
    }

    @Test("Executor entry veto preserves prior selectedAll state instead of wiping it before rejection")
    func executorEntryVetoPreservesPriorSelection() {
        let poster = RecordingPoster()
        let executor = Executor(mode: .background, poster: poster)
        var text = "hello"
        var selected = NSRange(location: 0, length: 0)
        let field = Executor.AXTextField(
            readValue: { text },
            isSettable: { _ in true },
            set: { _, v in text = v; return true }
        )
        var mutableField = field
        mutableField.readRange = { selected }
        mutableField.setRange = { r in selected = r; return true }

        let selOut = executor.selectAll(field: mutableField, pid: 100, planned: []) { _ in true }
        #expect(selOut.ok)
        #expect(executor.selectedAll != nil)

        // A command vetoed by preDispatchCheck must not wipe `selectedAll`.
        let vetoed = executor.execute(.press(keys: ["a"]), mapping: nil, preDispatchCheck: { "stale_context" })
        #expect(!vetoed.ok && vetoed.error == "stale_context")
        #expect(executor.selectedAll != nil, "Entry-vetoed command must not wipe prior step selection state")
    }
}
