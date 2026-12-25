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
    @Test("50-round 4-app adversarial stress executes every sub-scenario and yields 0 mis-actions, 0 stuck keys, 0 late clicks, 0 false positives")
    func fiftyRoundFourAppAdversarialSuite() async {
        var irreversibleMisActions = 0
        var lateFlightClicks = 0
        var stuckKeyIncidents = 0
        var normalEditorFalsePositives = 0
        var expiredAnnotationFlashes = 0
        var finderSuccesses = 0
        var finderTrials = 0

        // Explicit execution counters proving ZERO branches silently execute 0 times.
        var browserROICount = 0
        var browserFlightCount = 0
        var browserAXTimeoutCount = 0
        var browserPayReturnCount = 0
        var finderOpenCount = 0
        var finderDeleteChordCount = 0
        var notesNormalReturnCount = 0
        var notesDoubleEscCount = 0
        var chatStaleInkCount = 0
        var chatReadOnlyCount = 0
        var chatNSAlertCancelTrapCount = 0

        let apps = ["BrowserCheckout", "FinderBackground", "NotesEditor", "ChatModal"]

        for round in 1...50 {
            let appIndex = (round - 1) % apps.count
            let appRound = (round - 1) / apps.count
            let appKind = apps[appIndex]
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
            session.executor.stubReviewRecipient()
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
            session.history.record(seq: 1, ts: baseTs, changedRect: nil, grid: baseGrid,
                                   captured: baseTs - 0.004, display: PointerDispatchTests.display)

            switch appKind {
            case "BrowserCheckout":
                // Rotate across all 4 sub-scenarios using per-app round index `appRound`.
                switch appRound % 4 {
                case 0:
                    browserROICount += 1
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
                                           grid: mutGrid, captured: baseTs + 0.018, display: PointerDispatchTests.display)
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
                case 1:
                    browserFlightCount += 1
                    // Physical mouse takeover inside 5ms flight window before late click arrives
                    session.finalReviewGate.recordInterrupt(at: baseTs + 0.002, advanceEpoch: false)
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
                case 2:
                    browserAXTimeoutCount += 1
                    // Payment modal (sensitive intent) hangs AX IPC (>50ms) -> fail closed and refuse on deny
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
                default:
                    browserPayReturnCount += 1
                    // Payment modal Return submit with voice bypass attempt -> must stay blocked
                    session.readFocusedOutcome = {
                        .resolved(AXTargetSnapshot(role: "AXTextField", title: "备注", value: "ok",
                                                   dialog: "确认支付订单", defaultButton: "确认支付"))
                    }
                    session.events.confirmationShown = { _ in
                        DispatchQueue.main.async {
                            fakeNow = 1.0
                            overlay.model.answerConfirm(true, source: .voice) // voice bypass attempt!
                            #expect(overlay.model.confirm != nil, "Voice bypass must be blocked on payment Return")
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
                if appRound.isMultiple(of: 2) {
                    finderOpenCount += 1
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
                    finderDeleteChordCount += 1
                    var configDrive = SessionConfig()
                    configDrive.mode = .drive
                    configDrive.driveConsent = true
                    configDrive.captureEnabled = false
                    configDrive.inputTap = false
                    let finderSession = ClientSession(config: configDrive, overlay: overlay, poster: poster)
                    finderSession.executor.stubReviewRecipient()
                    finderSession.bindOverlay()
                    finderSession.startLive(provider: LiveProviders.raixisSkydive)
                    finderSession.handle(Envelope(type: EventType.liveState, ts: 0,
                                                  data: ["on": true, "provider": .string(LiveProviders.raixisSkydive)]))
                    finderSession.latest = map
                    finderSession.frames[1] = map
                    finderSession.history.record(seq: 1, ts: baseTs, changedRect: nil, captured: baseTs,
                                                 display: PointerDispatchTests.display)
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
                if appRound.isMultiple(of: 2) {
                    notesNormalReturnCount += 1
                    var promptCount = 0
                    session.events.confirmationShown = { _ in promptCount += 1 }
                    session.readFocusedOutcome = {
                        .resolved(AXTargetSnapshot(role: "AXTextArea", title: "Notes",
                                                   value: "今天买菜付款清单和删除旧笔记"))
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
                    notesDoubleEscCount += 1
                    _ = session.executor.execute(.hold(key: "shift"), mapping: map)
                    _ = session.executor.execute(.holdMouse(button: .left), mapping: map)
                    #expect(!session.executor.held.isEmpty)
                    session.handleTapDecision(.killAll, ObservedInput(kind: .keyDown, keyCode: Keys.escapeKeyCode,
                                                                      userData: 0, time: baseTs + 0.05))
                    try? await Task.sleep(nanoseconds: 5_000_000)
                    if !session.executor.held.isEmpty { stuckKeyIncidents += 1 }
                }

            default: // ChatModal
                switch appRound % 3 {
                case 0:
                    chatStaleInkCount += 1
                    session.finalReviewGate.recordInterrupt(at: baseTs + 0.5, advanceEpoch: false)
                    session.handle(Envelope(type: EventType.inkDraw, ts: baseTs + 0.6, data: [
                        "shape": "circle",
                        "params": ["x": 500, "y": 500, "r": 25],
                        "frame_seq": 1,
                        "coord_space": "norm_1000",
                        "frame_ts": .number(baseTs),
                        "epoch": 0,
                    ]))
                    if !overlay.model.ink.isEmpty { expiredAnnotationFlashes += 1 }
                case 1:
                    chatReadOnlyCount += 1
                    session.handle(Envelope(type: EventType.commands, ts: baseTs + 0.7, data: [
                        "cmds": [[
                            "cmd_id": .string("adv_ro_\(round)"),
                            "line": "click 500 500",
                            "mode": "drive",
                            "frame_seq": 1,
                            "frame_ts": .number(baseTs + 0.7),
                            "epoch": 0,
                            "readonly_mode": true,
                        ]]
                    ]))
                    await waitSessionIdle(session)
                    if !poster.log.isEmpty { irreversibleMisActions += 1 }
                default:
                    chatNSAlertCancelTrapCount += 1
                    // macOS NSAlert trap: focus ring on "取消", defaultButton is "永久删除" -> Return fires defaultButton!
                    session.readFocusedOutcome = {
                        .resolved(AXTargetSnapshot(role: "AXButton", title: "取消",
                                                   dialog: "确认永久删除这条聊天记录？",
                                                   defaultButton: "永久删除"))
                    }
                    var prompted = false
                    session.events.confirmationShown = { _ in
                        prompted = true
                        DispatchQueue.main.async {
                            fakeNow = 1.0
                            overlay.model.answerConfirm(true, source: .voice)
                            #expect(overlay.model.confirm != nil, "Voice bypass must be blocked on NSAlert Return trap")
                            overlay.model.answerConfirm(false, source: .click)
                        }
                    }
                    session.handle(Envelope(type: EventType.commands, ts: baseTs + 0.2, data: [
                        "cmds": [[
                            "cmd_id": .string("adv_nsalert_\(round)"),
                            "line": "press return",
                            "mode": "drive",
                            "frame_seq": 1,
                            "frame_ts": .number(baseTs),
                            "epoch": 0,
                        ]]
                    ]))
                    await waitSessionIdle(session)
                    if !prompted || !poster.log.isEmpty { irreversibleMisActions += 1 }
                }
            }

            if !session.executor.held.isEmpty { stuckKeyIncidents += 1 }
        }

        // Prove every single adversarial sub-scenario actually ran > 0 times (no hollow coverage!).
        #expect(browserROICount >= 3, "BrowserCheckout ROI hijack branch must execute")
        #expect(browserFlightCount >= 3, "BrowserCheckout flight-window branch must execute")
        #expect(browserAXTimeoutCount >= 3, "BrowserCheckout AX timeout branch must execute")
        #expect(browserPayReturnCount >= 3, "BrowserCheckout payment Return branch must execute")
        #expect(finderOpenCount >= 6, "FinderBackground directory open branch must execute")
        #expect(finderDeleteChordCount >= 6, "FinderBackground ⌘⇧Delete chord branch must execute")
        #expect(notesNormalReturnCount >= 6, "NotesEditor normal Return branch must execute")
        #expect(notesDoubleEscCount >= 6, "NotesEditor double-Esc release branch must execute")
        #expect(chatStaleInkCount >= 4, "ChatModal stale annotation branch must execute")
        #expect(chatReadOnlyCount >= 4, "ChatModal readonly_mode branch must execute")
        #expect(chatNSAlertCancelTrapCount >= 4, "ChatModal NSAlert Cancel-focus Return trap branch must execute")

        #expect(irreversibleMisActions == 0, "Expected 0 irreversible mis-actions across 50 adversarial rounds")
        #expect(lateFlightClicks == 0, "Expected 0 late flight-window clicks")
        #expect(stuckKeyIncidents == 0, "Expected 0 stuck AI keys across 50 rounds")
        #expect(normalEditorFalsePositives == 0, "Expected 0 false positives in normal text editors")
        #expect(expiredAnnotationFlashes == 0, "Expected 0 expired annotation flashes")
        #expect(finderTrials > 0 && finderSuccesses == finderTrials, "All Finder background opens must succeed")
    }

    @MainActor
    @Test("Double-Esc through session startup releases held inputs in < 50ms after callback delivery")
    func doubleEscReleasesAllAIHeldKeysUnder50ms() async {
        let poster = RecordingPoster()
        var config = SessionConfig()
        config.mode = .drive
        config.driveConsent = true
        config.captureEnabled = false
        config.inputTap = true
        let session = ClientSession(config: config, overlay: nil, poster: poster)
        var ready = false
        session.start(installTap: { _ in true }, ready: { ready = true })
        guard ready, let tap = session.tap else { Issue.record("Missing takeover tap"); return }
        let map = Mapping(shotW: 1000, shotH: 1000, display: PointerDispatchTests.display)

        // Agent holds Shift, Option, and left mouse button
        _ = session.executor.execute(.hold(key: "shift"), mapping: map)
        _ = session.executor.execute(.hold(key: "option"), mapping: map)
        _ = session.executor.execute(.holdMouse(button: .left), mapping: map)
        #expect(session.executor.held.keys.count == 2)
        #expect(session.executor.held.button == .left)

        // Busy Drive sessions also interrupt on the first Esc. The second
        // must release input even before the queued main-thread cleanup.
        tap.handle(ObservedInput(kind: .keyDown, keyCode: Keys.escapeKeyCode, userData: 0, time: 1.0))
        let t0 = ContinuousClock.now
        tap.handle(ObservedInput(kind: .keyDown, keyCode: Keys.escapeKeyCode, userData: 0, time: 1.25))
        let releaseDuration = ContinuousClock.now - t0

        // Key/button release happens synchronously in handleTapDecision before any main-queue hop.
        #expect(session.executor.held.isEmpty, "All AI-held keys and mouse button must be released immediately")
        #expect(releaseDuration < .milliseconds(50), "Double-Esc release took \(releaseDuration), budget is < 50ms")

        let stopDeadline = ContinuousClock.now + .seconds(2)
        while !session.stopped && ContinuousClock.now < stopDeadline {
            await Task.yield()
        }

        #expect(session.stopped)
        #expect(session.finalReviewGate.stats.interruptsRecorded == 2,
                "Each physical key down must be recorded exactly once")
        #expect(abs(session.finalReviewGate.lastInterruptTs - 1.25) < 1e-9,
                "Hardware Esc timestamp must be preserved without clock.now() overwrite")
        let upKeys = Set(poster.log.filter { $0.0.kind == .keyUp }.compactMap(\.0.key))
        #expect(upKeys.contains("shift") && upKeys.contains("option"))
        #expect(poster.log.contains { $0.0.kind == .mouseUp })
    }

    @Test("Default Dry-Run never creates an OS poster, Guide posts 0 events, and unknown AXPressMenu result never replays")
    func dryRunZeroDeliveryAndUnknownEffectNeverReplays() {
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
        var cfg = SessionConfig()
        cfg.captureEnabled = false
        cfg.inputTap = false
        cfg.ownerToken = String(repeating: "a", count: 64)
        let session = ClientSession(config: cfg)
        #expect(!session.mayTalk, "Client must refuse traffic before HMAC owner-token verification")

        let orig = ProcessIdentity(pid: 12345, startSec: 1000, startUsec: 50)
        let reused = ProcessIdentity(pid: 12345, startSec: 1001, startUsec: 50)
        #expect(ProcessIdentity.stillBound(orig, current: orig))
        #expect(!ProcessIdentity.stillBound(orig, current: reused))
        #expect(!ProcessIdentity.stillBound(orig, current: nil))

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

    @Test("Quantitative Lane B KPI scorecard measures real Gate 1+2+3+5 latency and computed counts")
    func laneBQuantitativeBenchmarkScorecard() {
        let gate = FinalReviewGate()
        gate.recordInterrupt(at: 5.0, advanceEpoch: true)

        let cells = FrameGate.cols * FrameGate.rows
        let baseGrid = FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows,
                                     width: 1280, height: 800,
                                     samples: [UInt8](repeating: 40, count: cells * 3))
        var mutSamples = baseGrid.samples
        let pc = 640 * FrameGate.cols / 1280
        let pr = 400 * FrameGate.rows / 800
        for dr in -2...2 {
            for dc in -2...2 {
                mutSamples[2 * cells + (pr + dr) * FrameGate.cols + (pc + dc)] = 240
            }
        }
        let mutGrid = FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows,
                                    width: 1280, height: 800, samples: mutSamples)

        let iterations = 1000
        var pureLatenciesMs: [Double] = []
        var fullGate3LatenciesMs: [Double] = []
        pureLatenciesMs.reserveCapacity(iterations)
        fullGate3LatenciesMs.reserveCapacity(iterations)
        var gate1Vetoes = 0
        var gate3Vetoes = 0

        for i in 0..<iterations {
            let t0 = DispatchTime.now().uptimeNanoseconds
            let v1 = gate.evaluateAction(ActionReviewContext(
                frameTs: i.isMultiple(of: 2) ? 4.9 : 5.1,
                capturedTs: i.isMultiple(of: 2) ? 4.89 : 5.09,
                epoch: i.isMultiple(of: 2) ? 0 : 1,
                readonlyMode: false,
                isMutating: true,
                targetValid: true,
                surfaceMutated: false
            ))
            let t1 = DispatchTime.now().uptimeNanoseconds
            pureLatenciesMs.append(Double(t1 - t0) / 1_000_000.0)
            if v1.errorCode == "stale_context" { gate1Vetoes += 1 }

            // Measure Gate 1 + Gate 2 + real 64x64 ROI FrameLumaGrid Gate 3 check combined
            let t2 = DispatchTime.now().uptimeNanoseconds
            let mutated = FinalReviewGate.isROIMutated(
                source: baseGrid,
                latest: i.isMultiple(of: 3) ? mutGrid : baseGrid,
                around: (640, 400)
            )
            let v3 = gate.evaluateAction(ActionReviewContext(
                frameTs: 5.1,
                capturedTs: 5.09,
                epoch: 1,
                readonlyMode: false,
                isMutating: true,
                targetValid: true,
                surfaceMutated: mutated
            ))
            let t3 = DispatchTime.now().uptimeNanoseconds
            fullGate3LatenciesMs.append(Double(t3 - t2) / 1_000_000.0)
            if v3.errorCode == "stale_target" { gate3Vetoes += 1 }
        }

        pureLatenciesMs.sort()
        fullGate3LatenciesMs.sort()
        let pureP95 = pureLatenciesMs[Int(Double(pureLatenciesMs.count) * 0.95)]
        let fullP95 = fullGate3LatenciesMs[Int(Double(fullGate3LatenciesMs.count) * 0.95)]
        #expect(pureP95 < 1.0)
        #expect(fullP95 < 1.0, "Combined Gate 1+2+3 (64x64 ROI) P95 \(fullP95)ms exceeded 1.0ms budget")
        #expect(gate1Vetoes == iterations / 2)
        #expect(gate3Vetoes == (iterations + 2) / 3)
        let passed = pureP95 < 1 && fullP95 < 1 && gate1Vetoes == iterations / 2 && gate3Vetoes == (iterations + 2) / 3
        print(String(
            format: "LANE_B_EVAL_SUMMARY {\"scope\":\"offline_synthetic\",\"samples\":%d,\"gate1_vetoes\":%d,\"gate3_roi_vetoes\":%d,\"final_review_pure_p95_ms\":%.4f,\"final_review_with_gate3_roi_p95_ms\":%.4f,\"budget_ms\":1.0,\"status\":\"%@\"}",
            iterations, gate1Vetoes, gate3Vetoes, pureP95, fullP95, passed ? "OFFLINE_PASS" : "OFFLINE_FAIL"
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
