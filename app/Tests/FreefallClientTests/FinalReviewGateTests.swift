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

    @Test("Executor.postAll mid-batch veto stops remaining events and releases held keys cleanly")
    func executorMidBatchVetoReleasesHeldKeys() {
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
        #expect(executor.held.isEmpty, "Held keys must be released on mid-batch veto")
        // Only cmd keyDown followed by automatic cmd keyUp should have been posted; "s" was never posted!
        #expect(poster.log.map { $0.0.key } == ["cmd", "cmd"])
        #expect(poster.log.map { $0.0.kind } == [.keyDown, .keyUp])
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
}
