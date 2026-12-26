import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

@Suite("Convergence and Abnormal-State Hardening")
struct ConvergenceHardeningTests {
    @Test("FrameHistory.isStale accepts unchanged scaled inspect vs cruise frames on same display")
    func frameHistoryIsStaleAllowsScaledSameSurface() {
        var history = FrameHistory(staleMs: 1500)
        let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1440, heightPt: 900, scale: 2)
        let cells = FrameGate.cols * FrameGate.rows
        let clean = [UInt8](repeating: 60, count: cells * 3)
        let inspectGrid = FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows,
                                        width: 2048, height: 1280, samples: clean)
        let cruiseGrid = FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows,
                                       width: 1280, height: 800, samples: clean)
        history.record(seq: 1, ts: 1.0, changedRect: nil, grid: inspectGrid, captured: 1.0, display: display)
        history.record(seq: 2, ts: 2.0, changedRect: [10, 10, 40, 40], grid: cruiseGrid, captured: 2.0, display: display)
        // >1.5s elapsed, different resolution on SAME display, target patch unchanged -> NOT stale!
        #expect(!history.isStale(seq: 1, now: 3.0, point: (1024, 640)))

        // Mutated patch on cruise frame -> MUST be stale!
        var mutated = clean
        let pc = 640 * FrameGate.cols / 1280
        let pr = 400 * FrameGate.rows / 800
        for dr in -2...2 {
            for dc in -2...2 {
                mutated[2 * cells + (pr + dr) * FrameGate.cols + (pc + dc)] = 230
            }
        }
        let mutGrid = FrameLumaGrid(cols: FrameGate.cols, rows: FrameGate.rows,
                                    width: 1280, height: 800, samples: mutated)
        history.record(seq: 3, ts: 2.5, changedRect: [600, 360, 80, 80], grid: mutGrid, captured: 2.5, display: display)
        #expect(history.isStale(seq: 1, now: 3.0, point: (1024, 640)))
    }

    @Test("LocalAXGuard covers Cmd+Return and Ctrl+Return submits while keeping Cmd+Space excluded")
    func localAXGuardCoversModifierReturnSubmit() {
        #expect(LocalAXGuard.isReturnSubmit(.press(keys: ["cmd", "return"])))
        #expect(LocalAXGuard.isReturnSubmit(.press(keys: ["command", "enter"])))
        #expect(LocalAXGuard.isReturnSubmit(.press(keys: ["ctrl", "return"])))
        #expect(LocalAXGuard.needsFocusReview(.press(keys: ["cmd", "return"])))
        #expect(LocalAXGuard.needsFocusReview(.press(keys: ["ctrl", "enter"])))
        #expect(!LocalAXGuard.isReturnSubmit(.press(keys: ["option", "return"])))
        #expect(!LocalAXGuard.needsFocusReview(.press(keys: ["cmd", "space"])))
        #expect(LocalAXGuard.needsFocusReview(.press(keys: ["space"])))
    }

    @Test @MainActor func recordInputOnlyDriveStartsWithoutInputMonitoringTap() {
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.recordInputOnly = true
        cfg.inputTap = false
        cfg.captureEnabled = false
        let session = ClientSession(config: cfg)
        var disconnectedWhy: String?
        var readyCalled = false
        session.events.disconnected = { disconnectedWhy = $0 }
        session.start(installTap: { _ in false }, ready: { readyCalled = true })
        #expect(readyCalled)
        #expect(disconnectedWhy == nil)
        session.close()
    }

    @Test @MainActor func screensSleptHaltsInFlightCommandAndNacks() {
        var cfg = SessionConfig()
        cfg.mode = .background
        cfg.captureEnabled = false
        cfg.inputTap = false
        let session = ClientSession(config: cfg)
        let sent = Box<[Envelope]>([])
        session.connection.sentTap = { sent.value.append($0) }
        session.opened()
        session.handle(Envelope(type: EventType.sessionCreated, ts: 0, data: ["session": "s1"]))
        session.handle(Envelope(type: EventType.commands, ts: 1, data: [
            "cmds": [["cmd_id": "w1", "line": "wait 5000", "mode": "background"]]
        ]))
        #expect(session.inputUnfinished)
        session.screensSlept()
        #expect(!session.inputUnfinished)
        #expect(sent.value.contains(where: { $0.type == EventType.inputNack }))
        session.close()
    }

    @Test @MainActor func haltOnUserInputDismissesOpenServerConfirmation() {
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.captureEnabled = false
        cfg.inputTap = false
        let overlay = OverlayController()
        let session = ClientSession(config: cfg, overlay: overlay)
        session.bindOverlay()
        session.opened()
        session.handle(Envelope(type: EventType.sessionCreated, ts: 0, data: ["session": "s1"]))
        session.handle(Envelope(type: EventType.confirmRequest, ts: 1, data: [
            "confirm_id": "srv_1", "summary": "Delete?", "countdown_s": 30,
        ]))
        #expect(overlay.model.confirm != nil)
        session.halt(nack: .userInput)
        #expect(overlay.model.confirm == nil)
        session.close()
    }

    @Test @MainActor func setMemoryIncludesEnabledAndClearFlags() {
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.captureEnabled = false
        cfg.inputTap = false
        let session = ClientSession(config: cfg)
        let sent = Box<[Envelope]>([])
        session.connection.sentTap = { sent.value.append($0) }
        session.opened()
        session.handle(Envelope(type: EventType.sessionCreated, ts: 0, data: ["session": "s1"]))

        session.setMemory("", enabled: true)
        session.setMemory("", enabled: true, clear: true)
        let memEvents = sent.value.filter { $0.type == EventType.memorySet }
        #expect(memEvents.count == 2)
        if case .object(let d0) = memEvents[0].data {
            #expect(d0["text"] == .string(""))
            #expect(d0["enabled"] == .bool(true))
            #expect(d0["clear"] == nil)
        } else { Issue.record("Expected object payload") }
        if case .object(let d1) = memEvents[1].data {
            #expect(d1["enabled"] == .bool(true))
            #expect(d1["clear"] == .bool(true))
        } else { Issue.record("Expected object payload") }
        session.close()
    }
}

private final class Box<T>: @unchecked Sendable {
    var value: T
    init(_ value: T) { self.value = value }
}
