import CoreGraphics
import Foundation
@testable import FreefallClient
import FreefallCore
import Testing

@Suite("LocalAXGuard ClickPacing & QwenDirect LiveProvider")
struct LocalAXGuardTests {
    @Test func combinedButtonLabelsKeepTheirAction() {
        for name in ["发送并关闭", "删除并关闭", "Send & Close", "Delete closed tabs", "Disclose & Pay"] {
            let button = AXTargetSnapshot(role: "AXButton", title: name)
            #expect(LocalAXGuard.matchRiskKeyword(in: button) != nil)
        }
        let mixed = AXTargetSnapshot(role: "AXButton", title: "Send", label: "Close")
        #expect(LocalAXGuard.matchRiskKeyword(in: mixed) == "send")
        for name in ["取消", "关闭", "Close", "Cancel", "Save draft", "Pay schedule"] {
            #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(title: name)) == nil)
        }
    }

    @Test("safe controls pass immediately without ClickPacing prompt")
    func safeControlsProceed() {
        var prompted = false
        let guardCheck = LocalAXGuard(
            reader: { _ in AXTargetSnapshot(role: "AXButton", title: "保存草稿", label: "Save draft") },
            prompt: { _ in
                prompted = true
                return .cancelled("should_not_prompt")
            }
        )
        #expect(guardCheck.review(point: CGPoint(x: 400, y: 300), verb: "click") == .proceed)
        #expect(!prompted)
    }

    @Test("destructive Chinese and English targets trigger ClickPacing prompt and honor cancel/proceed")
    func highRiskControlsPrompt() {
        var captured: ClickPacingRequest?
        let cancelGuard = LocalAXGuard(
            countdownSeconds: 2.5,
            reader: { _ in AXTargetSnapshot(role: "AXButton", title: "立即支付 ¥4280", label: "Confirm Payment") },
            prompt: { req in
                captured = req
                return .cancelled("user_rejected")
            }
        )
        let decision = cancelGuard.review(point: CGPoint(x: 620, y: 510), verb: "click")
        #expect(decision == .cancelled("user_rejected"))
        #expect(captured?.matchedKeyword == "支付")
        #expect(captured?.countdownSeconds == 2.5)

        let allowGuard = LocalAXGuard(
            reader: { _ in AXTargetSnapshot(role: "AXButton", title: "Delete file") },
            prompt: { _ in .proceed }
        )
        #expect(allowGuard.review(point: CGPoint(x: 100, y: 100), verb: "click") == .proceed)
    }

    @Test("word boundary protects safe English substrings like display")
    func englishWordBoundary() {
        let g = LocalAXGuard(
            reader: { _ in AXTargetSnapshot(role: "AXButton", title: "Display settings") },
            prompt: { _ in .cancelled("false_positive") }
        )
        #expect(g.review(point: CGPoint(x: 20, y: 20), verb: "click") == .proceed)
    }

    @Test("Review standalone confirm and pay buttons without matching status text")
    func standaloneButtons() {
        for name in ["确认", "Confirm", " PAY "] {
            let button = AXTargetSnapshot(role: "AXButton", title: name, label: "Dialog action")
            let named = AXTargetSnapshot(role: "AXButton", label: name)
            #expect(LocalAXGuard.matchRiskKeyword(in: button) != nil)
            #expect(LocalAXGuard.matchRiskKeyword(in: named) != nil)
            #expect(LocalAXGuard.matchRiskKeyword(in: button, riskKeywords: []) == nil)
        }
        for name in ["确认时间", "Confirm email settings", "Payment details", "Pay schedule", "保存草稿"] {
            #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXButton", title: name)) == nil)
        }
        #expect(LocalAXGuard.matchRiskKeyword(in: AXTargetSnapshot(role: "AXTextField", value: "确认")) == nil)
    }

    @Test("LiveProviders accepts qwen-direct while rejecting legacy qwen stub")
    func qwenDirectLiveProviderAllowed() {
        #expect(LiveProviders.forApp(LiveProviders.qwenDirect) == LiveProviders.qwenDirect)
        #expect(LiveProviders.forApp("qwen:qwen3.8-omni-flash-realtime") == LiveProviders.appDefault)
    }
}

extension LocalAXGuardTests {
    @MainActor @Test(arguments: ["ordinary", "approve", "deny", "timeout", "takeover", "changed", "headless",
                                "late", "queued", "surface", "frame", "lost", "double", "right",
                                "stopping", "starting", "restarted"])
    func sessionClick(_ scenario: String) async {
        await checkClick(scenario, provider: LiveProviders.qwenDirect)
    }

    @MainActor @Test(arguments: ["approve", "deny", "takeover", "starting", "stopping", "restarted"])
    func raixisSkydiveClick(_ scenario: String) async {
        await checkClick(scenario, provider: LiveProviders.raixisSkydive)
    }

    @MainActor @Test(arguments: ["distant", "target", "transient", "missing", "resized", "unknown", "drift"],
                     [LiveProviders.qwenDirect, LiveProviders.raixisSkydive])
    func clickChecksThePatchAcrossEveryFrame(_ change: String, provider: String) async {
        await checkClick("ordinary", provider: provider, change: change)
    }

    @MainActor private func checkClick(_ scenario: String, provider: String, change: String? = nil) async {
        var config = SessionConfig()
        config.mode = .drive
        config.driveConsent = true
        config.captureEnabled = false
        config.autoConfirm = true
        let poster = RecordingPoster()
        let overlay = OverlayController()
        let model = overlay.model
        var now = 0.0
        model.clock = { now }
        model.injectedReason = { nil }
        let session = ClientSession(config: config, overlay: scenario == "headless" ? nil : overlay, poster: poster)
        session.bindOverlay()
        let on = Envelope(type: EventType.liveState, ts: 0, data: ["on": true, "provider": .string(provider)])
        session.startLive(provider: provider)
        if scenario == "starting" {
            session.stopLive()
        }
        session.handle(on)
        let map = Mapping(shotW: change == nil ? 100 : 1280, shotH: change == nil ? 100 : 800,
                          display: PointerDispatchTests.display)
        session.latest = map
        session.frames[1] = map
        if let change {
            // Two distant updates put an unchanged button inside their bounding box.
            let cells = FrameGate.cols * FrameGate.rows
            func grid(_ delta: UInt8, distant: Bool = false) -> FrameLumaGrid {
                var samples = [UInt8](repeating: 0, count: cells * 3)
                samples[cells + cells / 2 + FrameGate.cols / 2] = delta
                if distant { samples[0] = 255; samples[cells - 1] = 255 }
                let width = distant && change == "resized" ? 640 : map.shotW
                return FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows, width: width,
                                     height: map.shotH, samples: samples)
            }
            let first = grid(0)
            let next = grid(change == "drift" ? 5 : ["target", "transient"].contains(change) ? 200 : 0, distant: true)
            var gate = FrameGate()
            _ = gate.feed(first.samples, width: map.shotW, height: map.shotH)
            let box = gate.feed(next.samples, width: map.shotW, height: map.shotH)
            #expect(box == [0, 0, map.shotW, map.shotH])
            session.history.record(seq: 1, ts: session.clock.now(), changedRect: nil, grid: first)
            session.history.record(seq: 2, ts: session.clock.now(), changedRect: change == "unknown" ? nil : box,
                                   grid: change == "missing" ? nil : next)
            if ["transient", "drift"].contains(change) {
                session.history.record(seq: 3, ts: session.clock.now(), changedRect: box,
                                       grid: change == "drift" ? grid(10) : first)
            }
        } else {
            session.history.record(seq: 1, ts: session.clock.now(), changedRect: nil)
        }
        if scenario == "stopping" || scenario == "restarted" {
            session.stopLive()
            if scenario == "restarted" {
                session.startLive(provider: provider)
                session.handle(Envelope(type: EventType.liveState, ts: 1, data: ["on": false, "provider": .string(provider)]))
                session.handle(on)
            }
        }
        let ordinary = ["ordinary", "stopping", "starting", "restarted"].contains(scenario)
        var reads = 0
        session.readClickTarget = { _ in
            #expect(!Thread.isMainThread)
            reads += 1
            if scenario == "lost" && reads > 1 { return nil }
            return AXTargetSnapshot(role: "AXButton", title: ordinary ? "保存草稿" :
                (scenario == "changed" && reads > 1 ? "付款" : "删除"))
        }
        var shown = 0
        session.events.confirmationShown = { _ in
            shown += 1
            DispatchQueue.main.async {
                #expect(poster.log.isEmpty)
                now = 1
                switch scenario {
                case "deny", "queued", "double", "right": model.answerConfirm(false)
                case "late":
                    now = 20
                    model.answerConfirm(true, source: .click)
                case "surface":
                    session.latest = nil
                    model.answerConfirm(true, source: .click)
                case "frame":
                    session.history.record(seq: 2, ts: session.clock.now(), changedRect: [5, 5, 20, 20])
                    model.answerConfirm(true, source: .click)
                case "approve":
                    model.answerConfirm(true)
                    model.answerConfirm(true, source: .voice)
                    #expect(model.confirm != nil)
                    model.pillRect = CGRect(x: 0, y: 0, width: 40, height: 40)
                    #expect(session.isReviewInteraction(.interrupt, ObservedInput(kind: .mouseDown, userData: 0,
                                                                                  time: 1, x: 20, y: 20)))
                    #expect(!session.isReviewInteraction(.interrupt, ObservedInput(kind: .keyDown, userData: 0, time: 1)))
                    model.answerConfirm(true, source: .click)
                case "timeout": model.advance(pointer: .zero, now: 20)
                case "takeover": session.userInput(.interrupt)
                default: model.answerConfirm(true, source: .click)
                }
                model.answerConfirm(true, source: .click)
            }
        }
        let line = scenario == "double" ? "double 10 10" : (scenario == "right" ? "click 10 10 right" : "click 10 10")
        let message = Envelope(type: EventType.commands, ts: 1, data: [
            "cmds": [["cmd_id": "c1", "line": .string(change == nil ? line : "click 640 400"),
                      "mode": .string(config.mode.rawValue), "frame_seq": 1]]
        ])
        session.handle(message)
        session.handle(message)
        if scenario == "queued" {
            session.handle(Envelope(type: EventType.commands, ts: 2, data: [
                "cmds": [["cmd_id": "c2", "line": "press enter", "mode": "drive"]]
            ]))
        }
        let deadline = ContinuousClock.now + .seconds(5)
        while session.inputUnfinished && ContinuousClock.now < deadline { await Task.yield() }
        #expect(!session.inputUnfinished)
        session.handle(message)
        #expect(!session.inputUnfinished)
        #expect(model.confirm == nil)
        let downs = poster.log.filter { $0.0.kind == .mouseDown }.count
        print("sky-ax \(scenario) prompts=\(shown) downs=\(downs) events=\(poster.log.count)")
        #expect(shown == (ordinary || scenario == "headless" ? 0 : 1))
        if ["ordinary", "approve", "restarted"].contains(scenario) && (change == nil || change == "distant") {
            #expect(downs == 1)
            #expect(poster.log.filter { $0.0.kind == .mouseUp }.count == 1)
        } else {
            #expect(poster.log.isEmpty)
        }
    }
}

extension LocalAXGuardTests {
    @MainActor @Test(arguments: ["ordinary", "canvas", "approve", "deny", "rebound", "unbound"])
    func privateClick(_ scenario: String) async {
        var config = SessionConfig()
        config.mode = .background
        config.captureMode = .app
        config.targetApp = "SyntheticCanvas"
        config.captureEnabled = false
        let poster = RecordingPoster()
        let overlay = OverlayController()
        let session = ClientSession(config: config, overlay: overlay, poster: poster)
        let bound = ProcessIdentity(pid: 2147483647, startSec: 1, startUsec: 0)
        var current: ProcessIdentity? = scenario == "unbound" ? nil : bound
        session.executor.boundTarget = { current }
        session.executor.targetAlive = { $0 == current }
        session.executor.preferAX = false
        var systemReads = 0
        var appReads: [pid_t] = []
        session.readClickTarget = { _ in systemReads += 1; return nil }
        session.readAppClickTarget = { pid, _ in
            appReads.append(pid)
            if scenario == "canvas" { return nil }
            return AXTargetSnapshot(role: "AXButton", title: scenario == "ordinary" ? "保存草稿" : "删除")
        }
        var now = 0.0
        overlay.model.clock = { now }
        overlay.model.injectedReason = { nil }
        session.bindOverlay()
        session.handle(Envelope(type: EventType.liveState, ts: 0,
                                data: ["on": true, "provider": .string(LiveProviders.qwenDirect)]))
        let map = Mapping(shotW: 100, shotH: 100, display: PointerDispatchTests.display)
        session.latest = map
        session.frames[1] = map
        session.history.record(seq: 1, ts: session.clock.now(), changedRect: nil)
        session.events.confirmationShown = { _ in
            #expect(poster.log.isEmpty)
            now = 1
            if scenario == "rebound" {
                current = ProcessIdentity(pid: bound.pid, startSec: 2, startUsec: 0)
            }
            overlay.model.answerConfirm(scenario != "deny", source: .click)
        }
        session.handle(Envelope(type: EventType.commands, ts: 1, data: [
            "cmds": [["cmd_id": "private", "line": "click 10 10", "mode": "background", "frame_seq": 1]]
        ]))
        let deadline = ContinuousClock.now + .seconds(5)
        while session.inputUnfinished && ContinuousClock.now < deadline { await Task.yield() }
        #expect(!session.inputUnfinished)
        let downs = poster.log.filter { $0.0.kind == .mouseDown }.count
        print("sky-ax private \(scenario) system=\(systemReads) app=\(appReads) downs=\(downs)")
        #expect(systemReads == 0)
        #expect(appReads == Array(repeating: bound.pid, count: scenario == "approve" ? 2 : scenario == "unbound" ? 0 : 1))
        #expect(poster.log.allSatisfy { $0.1 == .process(bound.pid) })
        if ["ordinary", "canvas", "approve"].contains(scenario) {
            #expect(downs == 1)
        } else {
            #expect(poster.log.isEmpty)
        }
    }
}
