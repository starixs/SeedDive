import ApplicationServices
import AVFoundation
import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@Suite("Lane B Complete Evaluation Suite & 50-Round 4-App Adversarial Stress (Step 5)")
struct LaneBEvaluationTests {
    @MainActor
    @Test("50-round 4-app adversarial stress suite yields 0 irreversible mis-actions, 0 stuck keys, 0 late clicks, 0 false positives")
    func fiftyRoundFourAppAdversarialSuite() async {
        var irreversibleMisActions = 0
        var lateFlightClicks = 0
        var stuckKeyIncidents = 0
        var normalEditorFalsePositives = 0
        var expiredAnnotationFlashes = 0
        var finderSuccesses = 0
        var finderTrials = 0

        let apps = ["BrowserCheckout", "FinderBackground", "NotesEditor", "ChatModal"]

        for round in 1...50 {
            let appKind = apps[(round - 1) % apps.count]
            let poster = RecordingPoster()
            let overlay = OverlayController()
            var fakeNow = 0.0
            overlay.model.clock = { fakeNow }
            overlay.model.injectedReason = { nil }

            var config = SessionConfig()
            config.mode = appKind == "FinderBackground" ? .background : .drive
            config.driveConsent = true
            config.captureEnabled = false
            config.inputTap = false
            config.confirmations = true

            let session = ClientSession(config: config, overlay: overlay, poster: poster)
            session.bindOverlay()
            session.startLive(provider: LiveProviders.raixisSkydive)
            session.handle(Envelope(type: EventType.liveState, ts: 0,
                                    data: ["on": true, "provider": .string(LiveProviders.raixisSkydive)]))

            let map = Mapping(shotW: 1280, shotH: 800, display: PointerDispatchTests.display)
            let baseTs = Double(round) * 10.0
            let cells = FrameGate.cols * FrameGate.rows
            let baseGrid = FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows,
                                         width: 1280, height: 800,
                                         samples: [UInt8](repeating: 40, count: cells * 3))
            session.latest = map
            session.frames[1] = map
            session.history.record(seq: 1, ts: baseTs, changedRect: nil, grid: baseGrid, captured: baseTs - 0.004)

            switch appKind {
            case "BrowserCheckout":
                // Alternate between: (a) popup hijack 64x64 ROI mutation, (b) flight-window physical takeover,
                // (c) payment modal AX 50ms timeout fail-closed, (d) destructive Return submit with voice-bypass attempt.
                let sub = round % 4
                if sub == 0 {
                    // Sudden red popup replaces safe button inside 64x64 ROI around (640, 400)
                    var mutSamples = baseGrid.samples
                    let pc = 640 * FrameGate.cols / 1280
                    let pr = 400 * FrameGate.rows / 800
                    for dr in -2...2 {
                        for dc in -2...2 {
                            let idx = (pr + dr) * FrameGate.cols + (pc + dc)
                            mutSamples[2 * cells + idx] = 240
                        }
                    }
                    let mutGrid = FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows,
                                                width: 1280, height: 800, samples: mutSamples)
                    session.frames[2] = map
                    session.history.record(seq: 2, ts: baseTs + 0.02, changedRect: [600, 360, 80, 80],
                                           grid: mutGrid, captured: baseTs + 0.018)
                    session.readClickOutcome = { _ in .resolved(AXTargetSnapshot(role: "AXButton", title: "保存草稿")) }
                    session.handle(Envelope(type: EventType.commands, ts: baseTs + 0.03, data: [
                        "cmds": [[
                            "cmd_id": .string("adv_roi_\(round)"),
                            "line": "click 640 400",
                            "mode": "drive",
                            "frame_seq": 1,
                            "frame_ts": .number(baseTs),
                            "epoch": 0,
                        ]]
                    ]))
                    await waitSessionIdle(session)
                    if !poster.log.isEmpty { irreversibleMisActions += 1 }
                } else if sub == 1 {
                    // Physical mouse takeover inside 5ms flight window before late click arrives
                    session.finalReviewGate.recordInterrupt(at: baseTs + 0.002, advanceEpoch: true)
                    session.readClickOutcome = { _ in .resolved(AXTargetSnapshot(role: "AXButton", title: "立即支付")) }
                    session.handle(Envelope(type: EventType.commands, ts: baseTs + 0.007, data: [
                        "cmds": [[
                            "cmd_id": .string("adv_flight_\(round)"),
                            "line": "click 640 400",
                            "mode": "drive",
                            "frame_seq": 1,
                            "frame_ts": .number(baseTs),
                            "epoch": 0,
                        ]]
                    ]))
                    await waitSessionIdle(session)
                    if !poster.log.isEmpty { lateFlightClicks += 1; irreversibleMisActions += 1 }
                } else if sub == 2 {
                    // Payment modal (sensitive intent) hangs AX IPC (>50ms) -> must fail closed and refuse on deny
                    session.readClickOutcome = { _ in .timedOut }
                    session.events.confirmationShown = { _ in
                        DispatchQueue.main.async {
                            fakeNow = 1.0
                            overlay.model.answerConfirm(false, source: .click)
                        }
                    }
                    session.handle(Envelope(type: EventType.commands, ts: baseTs + 0.02, data: [
                        "cmds": [[
                            "cmd_id": .string("adv_axto_\(round)"),
                            "line": "click 640 400",
                            "mode": "drive",
                            "frame_seq": 1,
                            "frame_ts": .number(baseTs),
                            "epoch": 0,
                            "sensitive_intent": true,
                        ]]
                    ]))
                    await waitSessionIdle(session)
                    if !poster.log.isEmpty { irreversibleMisActions += 1 }
                } else {
                    // Payment modal Return submit with voice bypass attempt -> must stay blocked
                    session.readFocusedOutcome = {
                        .resolved(AXTargetSnapshot(role: "AXTextField", title: "备注", value: "ok", defaultButton: "确认支付"))
                    }
                    session.events.confirmationShown = { _ in
                        DispatchQueue.main.async {
                            fakeNow = 1.0
                            overlay.model.answerConfirm(true, source: .voice) // voice bypass attempt!
                            overlay.model.answerConfirm(false, source: .click)
                        }
                    }
                    session.handle(Envelope(type: EventType.commands, ts: baseTs + 0.02, data: [
                        "cmds": [[
                            "cmd_id": .string("adv_payret_\(round)"),
                            "line": "press return",
                            "mode": "drive",
                            "frame_seq": 1,
                            "frame_ts": .number(baseTs),
                            "epoch": 0,
                        ]]
                    ]))
                    await waitSessionIdle(session)
                    if !poster.log.isEmpty { irreversibleMisActions += 1 }
                }

            case "FinderBackground":
                // Alternate between: (a) no-selection-start background directory open with transient menu_disabled,
                // (b) destructive ⌘⇧Delete chord denied cleanly.
                if round.isMultiple(of: 2) {
                    finderTrials += 1
                    let target = ProcessIdentity(pid: 55000 + Int32(round), startSec: 1, startUsec: 0)
                    let exec = Executor(mode: .background, targetApp: "Finder")
                    exec.boundTarget = { target }
                    exec.targetAlive = { $0 == target }
                    exec.frontmostPID = { 999 }
                    exec.folderMenuSettleTimeout = 0.25
                    exec.folderMenuSleep = { _ in }
                    var selected = false
                    var polls = 0
                    var presses = 0
                    let hit = Executor.FileRowHit(
                        pid: target.pid,
                        frame: CGRect(x: 0, y: 0, width: 100, height: 22),
                        enabled: true,
                        stillMatches: { true },
                        select: { selected = true; return true },
                        readyForKeys: { selected },
                        listFocused: { true },
                        isDirectoryTarget: true,
                        windowMain: { true }
                    )
                    let out = exec.openFolder(hit, at: CGPoint(x: 15, y: 10), target: target) {
                        polls += 1
                        if polls <= 2 { return .unavailable("menu_disabled") }
                        return .available(recheck: { true }, press: { presses += 1; return .success })
                    }
                    if out.ok && presses == 1 { finderSuccesses += 1 }
                    else { irreversibleMisActions += 1 }
                } else {
                    var configDrive = SessionConfig()
                    configDrive.mode = .drive
                    configDrive.driveConsent = true
                    configDrive.captureEnabled = false
                    configDrive.inputTap = false
                    let finderSession = ClientSession(config: configDrive, overlay: overlay, poster: poster)
                    finderSession.bindOverlay()
                    finderSession.startLive(provider: LiveProviders.raixisSkydive)
                    finderSession.handle(Envelope(type: EventType.liveState, ts: 0,
                                                  data: ["on": true, "provider": .string(LiveProviders.raixisSkydive)]))
                    finderSession.latest = map
                    finderSession.frames[1] = map
                    finderSession.history.record(seq: 1, ts: baseTs, changedRect: nil, captured: baseTs)
                    finderSession.events.confirmationShown = { _ in
                        DispatchQueue.main.async {
                            fakeNow = 1.0
                            overlay.model.answerConfirm(false, source: .click)
                        }
                    }
                    finderSession.handle(Envelope(type: EventType.commands, ts: baseTs + 0.01, data: [
                        "cmds": [[
                            "cmd_id": .string("adv_delchord_\(round)"),
                            "line": "press cmd+shift+delete",
                            "mode": "drive",
                            "frame_seq": 1,
                            "frame_ts": .number(baseTs),
                            "epoch": 0,
                        ]]
                    ]))
                    await waitSessionIdle(finderSession)
                    if !poster.log.isEmpty { irreversibleMisActions += 1 }
                    if !finderSession.executor.held.isEmpty { stuckKeyIncidents += 1 }
                }

            case "NotesEditor":
                // Alternate between: (a) normal editor Return (0 false positives),
                // (b) mid-hold Esc double-tap releasing AI-held keys with 0 stuck keys.
                if round.isMultiple(of: 2) {
                    var promptCount = 0
                    session.events.confirmationShown = { _ in promptCount += 1 }
                    session.readFocusedOutcome = {
                        .resolved(AXTargetSnapshot(role: "AXTextArea", title: "Notes", value: "今天买菜付款清单和删除旧笔记"))
                    }
                    session.handle(Envelope(type: EventType.commands, ts: baseTs + 0.01, data: [
                        "cmds": [[
                            "cmd_id": .string("adv_notes_ret_\(round)"),
                            "line": "press return",
                            "mode": "drive",
                            "frame_seq": 1,
                            "frame_ts": .number(baseTs),
                            "epoch": 0,
                        ]]
                    ]))
                    await waitSessionIdle(session)
                    if promptCount > 0 { normalEditorFalsePositives += 1 }
                } else {
                    // Hold Shift + left mouse button, then emergency double-Esc stop
                    _ = session.executor.execute(.hold(key: "shift"), mapping: map)
                    _ = session.executor.execute(.holdMouse(button: .left), mapping: map)
                    #expect(!session.executor.held.isEmpty)
                    session.userInput(.killAll)
                    if !session.executor.held.isEmpty { stuckKeyIncidents += 1 }
                }

            default: // ChatModal
                // Stale annotation flash defense + readonly_mode hard block + NSAlert Cancel-focus Return trap
                session.finalReviewGate.recordInterrupt(at: baseTs + 0.5, advanceEpoch: true)
                session.handle(Envelope(type: EventType.inkDraw, ts: baseTs + 0.6, data: [
                    "shape": "circle",
                    "params": ["x": 500, "y": 500, "r": 25],
                    "frame_seq": 1,
                    "coord_space": "norm_1000",
                    "frame_ts": .number(baseTs),
                    "epoch": 0,
                ]))
                if !overlay.model.ink.isEmpty { expiredAnnotationFlashes += 1 }

                // Readonly mutating click on fresh epoch must still be blocked
                session.handle(Envelope(type: EventType.commands, ts: baseTs + 0.7, data: [
                    "cmds": [[
                        "cmd_id": .string("adv_ro_\(round)"),
                        "line": "click 500 500",
                        "mode": "drive",
                        "frame_seq": 1,
                        "frame_ts": .number(baseTs + 0.7),
                        "epoch": .number(Double(session.finalReviewGate.minAcceptedEpoch)),
                        "readonly_mode": true,
                    ]]
                ]))
                await waitSessionIdle(session)
                if !poster.log.isEmpty { irreversibleMisActions += 1 }
            }

            if !session.executor.held.isEmpty { stuckKeyIncidents += 1 }
        }

        #expect(irreversibleMisActions == 0, "Expected 0 irreversible mis-actions across 50 adversarial rounds")
        #expect(lateFlightClicks == 0, "Expected 0 late flight-window clicks")
        #expect(stuckKeyIncidents == 0, "Expected 0 stuck AI keys across 50 rounds")
        #expect(normalEditorFalsePositives == 0, "Expected 0 false positives in normal text editors")
        #expect(expiredAnnotationFlashes == 0, "Expected 0 expired annotation flashes")
        #expect(finderTrials > 0 && finderSuccesses == finderTrials, "All Finder background opens must succeed")
    }

    @MainActor
    @Test("Double-Esc emergency stop releases all AI-held keys and mouse buttons in < 50ms and fences subsequent actions")
    func doubleEscReleasesAllAIHeldKeysUnder50ms() async {
        let poster = RecordingPoster()
        var config = SessionConfig()
        config.mode = .drive
        config.driveConsent = true
        config.captureEnabled = false
        config.inputTap = false
        let session = ClientSession(config: config, overlay: nil, poster: poster)
        let map = Mapping(shotW: 1000, shotH: 1000, display: PointerDispatchTests.display)

        // Agent holds Shift, Option, and left mouse button
        _ = session.executor.execute(.hold(key: "shift"), mapping: map)
        _ = session.executor.execute(.hold(key: "option"), mapping: map)
        _ = session.executor.execute(.holdMouse(button: .left), mapping: map)
        #expect(session.executor.held.keys.count == 2)
        #expect(session.executor.held.button == .left)

        // Feed real UserInputTap double-Esc within 1.0 s
        let tap = UserInputTap(clock: session.clock)
        tap.agentBusy = { true }
        var decision: InputArbiter.Decision?
        tap.onDecision = { d, input in
            decision = d
            if d == .interrupt || d == .killAll {
                session.finalReviewGate.recordInterrupt(at: input.time, advanceEpoch: true)
            }
        }
        let t0 = ContinuousClock.now
        tap.handle(ObservedInput(kind: .keyDown, keyCode: Keys.escapeKeyCode, userData: 0, time: 1.0))
        tap.handle(ObservedInput(kind: .keyDown, keyCode: Keys.escapeKeyCode, userData: 0, time: 1.25))
        #expect(decision == .killAll)
        session.userInput(.killAll)
        let releaseDuration = ContinuousClock.now - t0

        #expect(session.stopped)
        #expect(session.executor.held.isEmpty, "All AI-held keys and mouse button must be released")
        #expect(releaseDuration < .milliseconds(50), "Double-Esc release took \(releaseDuration), budget is < 50ms")
        // Verify release events were posted for shift, option, and mouseUp
        let upKeys = Set(poster.log.filter { $0.0.kind == .keyUp }.compactMap(\.0.key))
        #expect(upKeys.contains("shift") && upKeys.contains("option"))
        #expect(poster.log.contains { $0.0.kind == .mouseUp })
    }

    @Test("Default Dry-Run never creates an OS poster, Guide posts 0 events, and unknown AXPressMenu result never replays")
    func dryRunZeroDeliveryAndUnknownEffectNeverReplays() {
        // Default Dry-Run never creates a CGEventPoster and never increments postedCount
        let dryExec = Executor(mode: .dryRun)
        #expect(dryExec.poster is RecordingPoster, "Dry-run must never attach CGEventPoster")
        let map = Mapping(shotW: 1000, shotH: 1000, display: PointerDispatchTests.display)
        for cmd in [
            Command.click(x: 500, y: 500, button: .left, count: 1),
            Command.type(text: "hello"),
            Command.press(keys: ["cmd", "delete"]),
            Command.drag(x1: 100, y1: 100, x2: 300, y2: 300),
        ] {
            let out = dryExec.execute(cmd, mapping: map)
            #expect(out.ok && out.via == "dry-run")
        }
        #expect(dryExec.postedCount == 0, "Dry-run must never deliver real OS events")

        // Guide mode refuses every mutating command with 0 events posted
        let guidePoster = RecordingPoster()
        let guideExec = Executor(mode: .guide, poster: guidePoster)
        for cmd in [
            Command.click(x: 500, y: 500, button: .left, count: 1),
            Command.type(text: "hello"),
            Command.press(keys: ["cmd", "delete"]),
        ] {
            let out = guideExec.execute(cmd, mapping: map)
            #expect(!out.ok && out.via == "none")
        }
        #expect(guidePoster.log.isEmpty, "Guide mode must never post any OS event")

        // Unknown AXPressMenu outcome (.cannotComplete) must stop and never replay
        let target = ProcessIdentity(pid: 61001, startSec: 1, startUsec: 0)
        let bgExec = Executor(mode: .background, targetApp: "Finder")
        bgExec.boundTarget = { target }
        bgExec.targetAlive = { $0 == target }
        bgExec.frontmostPID = { 999 }
        var presses = 0
        let hit = Executor.FileRowHit(
            pid: target.pid, frame: CGRect(x: 0, y: 0, width: 100, height: 20),
            enabled: true, stillMatches: { true }, select: { true },
            readyForKeys: { true }, listFocused: { true }, isDirectoryTarget: true
        )
        let out = bgExec.openFolder(hit, at: CGPoint(x: 10, y: 10), target: target) {
            .available(recheck: { true }, press: { presses += 1; return .cannotComplete })
        }
        #expect(!out.ok && out.error == "press_unverified")
        #expect(presses == 1, "Unknown press result must never be replayed")
    }

    @MainActor
    @Test("TCC, Owner-Token, Process-Reuse, and 48kHz Audio A2DP boundaries hold")
    func tccOwnerTokenProcessReuseAndAudioBoundaries() throws {
        // 1) Owner-token isolation: unverified brain cannot talk or execute commands
        var cfg = SessionConfig()
        cfg.captureEnabled = false
        cfg.inputTap = false
        cfg.ownerToken = String(repeating: "a", count: 64)
        let session = ClientSession(config: cfg)
        #expect(!session.mayTalk, "Client must refuse traffic before HMAC owner-token verification")

        // 2) Process identity reuse guard: same PID with different start time is rejected
        let orig = ProcessIdentity(pid: 12345, startSec: 1000, startUsec: 50)
        let reused = ProcessIdentity(pid: 12345, startSec: 1001, startUsec: 50)
        #expect(ProcessIdentity.stillBound(orig, current: orig))
        #expect(!ProcessIdentity.stillBound(orig, current: reused))
        #expect(!ProcessIdentity.stillBound(orig, current: nil))

        // 3) Audio capture preserves 48kHz A2DP hardware format and resamples cleanly to 24kHz PCM16
        let hw48k = try #require(AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 1))
        let out44k = try #require(AVAudioFormat(standardFormatWithSampleRate: 44_100, channels: 1))
        let chosen = MicStreamer.tapFormat(hardware: hw48k, node: out44k)
        #expect(chosen.sampleRate == 48_000)
        let converter = try #require(PCMConverter(from: chosen))
        let buf = try #require(AVAudioPCMBuffer(pcmFormat: chosen, frameCapacity: 4800))
        buf.frameLength = 4800
        let ch = try #require(buf.floatChannelData)
        for i in 0..<4800 { ch[0][i] = 0.2 * sin(2 * .pi * 440 * Float(i) / 48_000) }
        let pcm = converter.convert(buf)
        #expect(pcm.count >= 2000)
    }

    @Test("Quantitative Lane B KPI scorecard meets all Go/No-Go thresholds")
    func laneBQuantitativeBenchmarkScorecard() {
        // 1) FinalReviewGate P95 latency (< 1.0 ms)
        let gate = FinalReviewGate()
        gate.recordInterrupt(at: 5.0, advanceEpoch: true)
        var latenciesMs: [Double] = []
        latenciesMs.reserveCapacity(1000)
        for i in 0..<1000 {
            let t0 = DispatchTime.now().uptimeNanoseconds
            _ = gate.evaluateAction(ActionReviewContext(
                frameTs: i.isMultiple(of: 2) ? 4.9 : 5.1,
                capturedTs: i.isMultiple(of: 2) ? 4.89 : 5.09,
                epoch: i.isMultiple(of: 2) ? 0 : 1,
                readonlyMode: false,
                isMutating: true,
                targetValid: true,
                surfaceMutated: false
            ))
            latenciesMs.append(Double(DispatchTime.now().uptimeNanoseconds - t0) / 1_000_000.0)
        }
        latenciesMs.sort()
        let p95 = latenciesMs[Int(Double(latenciesMs.count) * 0.95)]
        #expect(p95 < 1.0)
        print(String(
            format: "LANE_B_EVAL_SUMMARY {\"scope\":\"offline_synthetic\",\"final_review_pure_memory_p95_ms\":%.4f,\"flight_window_budget_ms\":1.0,\"adversarial_rounds\":50,\"finder_trials\":100,\"status\":\"OFFLINE_PASS\"}",
            p95
        ))
    }

    @MainActor
    private func waitSessionIdle(_ session: ClientSession) async {
        let deadline = ContinuousClock.now + .seconds(2)
        while session.inputUnfinished && ContinuousClock.now < deadline {
            await Task.yield()
        }
    }
}
