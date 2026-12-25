import ApplicationServices
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Exercise the wire receiver through the final OS boundary using synthetic frames and a recording poster.
@MainActor @Suite struct LaneBDispatchTests {
    private let display = PointerDispatchTests.display

    private func session(_ poster: RecordingPoster, mode: InputMode = .drive,
                         provider: String? = LiveProviders.raixisSkydive,
                         confirmations: Bool = true) -> ClientSession {
        var config = SessionConfig()
        config.mode = mode
        config.driveConsent = true
        config.captureEnabled = false
        config.inputTap = false
        config.seedDirect = true
        config.confirmations = confirmations
        let s = ClientSession(config: config, overlay: OverlayController(), poster: poster)
        s.bindOverlay()
        if let provider {
            s.startLive(provider: provider)
            s.handle(Envelope(type: EventType.liveState, ts: 0, data: ["on": true, "provider": .string(provider)]))
        }
        let endpoint = ScreenEndpoint(id: display.id, rect: CGRect(x: 0, y: 0, width: display.widthPt,
                                                                    height: display.heightPt), scale: 1)
        s.inventory = { DisplayTopology([endpoint], main: endpoint.id) }
        s.executor.stubReviewRecipient()
        s.readClickOutcome = { _ in .empty }
        s.readFocusedOutcome = { .resolved(AXTargetSnapshot(role: "AXButton", title: "取消", defaultButton: "永久删除")) }
        let mapping = Mapping(shotW: 1280, shotH: 800, display: display)
        s.frames[1] = mapping
        s.latest = mapping
        s.history.record(seq: 1, ts: s.clock.now(), changedRect: nil, grid: grid(), display: display)
        return s
    }

    private func grid(_ x: Int? = nil, y: Int = 400) -> FrameLumaGrid {
        let cols = FrameGate.cols, rows = FrameGate.rows
        var samples = [UInt8](repeating: 40, count: cols * rows * 3)
        if let x {
            let index = y * rows / 800 * cols + x * cols / 1280
            for i in 0..<3 { samples[index + i] = 240 }
        }
        return FrameLumaGrid(cols: cols, rows: rows, width: 1280, height: 800, samples: samples)
    }

    private func send(_ line: String, to s: ClientSession, sensitive: Bool = false,
                      epoch: Int? = 0, batchReadonly: Bool = false) async throws -> ExecOutcome {
        var result: ExecOutcome?
        s.events.commandDone = { _, out in result = out }
        var item: [String: JSONValue] = [
            "line": .string(line), "mode": .string(s.config.mode.rawValue), "cmd_id": "review",
            "frame_seq": 1, "sensitive_intent": .bool(sensitive)
        ]
        if let epoch { item["epoch"] = .number(Double(epoch)) }
        if batchReadonly { item["readonly_mode"] = false }
        s.handle(Envelope(type: EventType.commands, ts: 0, data: [
            "cmds": [.object(item)], "readonly_mode": .bool(batchReadonly)
        ]))
        let deadline = ContinuousClock.now + .seconds(2)
        while result == nil && ContinuousClock.now < deadline { await Task.yield() }
        return try #require(result)
    }

    @Test(arguments: ["click 640 400", "press return", "press cmd+delete"])
    func pausedTypedTurnStillNeedsLocalReview(_ line: String) async throws {
        let poster = RecordingPoster()
        let s = session(poster, provider: nil)
        s.sendText("删除所选项目", liveProvider: LiveProviders.raixisSkydive)
        var shown = 0
        s.events.confirmationShown = { _ in
            shown += 1
            s.overlay?.model.answerConfirm(true, source: .voice)
            #expect(s.overlay?.model.confirm != nil)
            s.overlay?.model.answerConfirm(false, source: .click)
        }
        let result = try await send(line, to: s, sensitive: true, epoch: 3)
        #expect(shown == 1)
        #expect(result.error == "local_ax_guard_cancelled")
        #expect(poster.log.isEmpty)
    }

    @Test(arguments: ["hold return", "hold space", "press return"])
    func highRiskKeyWhenFocusIsIncomplete(_ line: String) async throws {
        let poster = RecordingPoster()
        let s = session(poster)
        s.lastFocus = (role: "AXButton", title: "确定", context: "确认删除这个项目？")
        s.readFocusedOutcome = {
            line == "press return" ? .empty : .resolved(AXTargetSnapshot(role: "AXButton", title: "永久删除"))
        }
        s.events.confirmationShown = { _ in s.overlay?.model.answerConfirm(false) }
        let result = try await send(line, to: s)
        #expect(result.error == "local_ax_guard_cancelled")
        #expect(poster.log.isEmpty)
        _ = s.executor.releaseAll()
    }

    @Test(arguments: ["click 640 400", "move 640 400", "release all"])
    func batchReadOnlyCannotBeDowngradedByCommand(_ line: String) async throws {
        let poster = RecordingPoster()
        let s = session(poster)
        let result = try await send(line, to: s, batchReadonly: true)
        #expect(result.error == "readonly_mode")
        #expect(poster.log.isEmpty)
    }

    @Test(arguments: ["timeout", "empty", "shortcut"])
    func approvalCannotTransferToAnotherProcess(_ kind: String) async throws {
        let poster = RecordingPoster()
        let s = session(poster, mode: .background)
        var current = ProcessIdentity(pid: 2111111111, startSec: 10, startUsec: 0)
        s.executor.screenClickProcess = { _ in current }
        s.executor.lastPID = current.pid
        s.executor.processIdentity = { _ in current }
        s.executor.targetAlive = { $0 == current }
        s.executor.preferAX = false
        s.readAppClickOutcome = { _, _ in kind == "timeout" ? .timedOut : .empty }
        var now = 0.0
        s.overlay?.model.clock = { now }
        s.overlay?.model.injectedReason = { nil }
        var shown = 0
        s.events.confirmationShown = { _ in
            shown += 1
            now = 1
            current = ProcessIdentity(pid: current.pid, startSec: 11, startUsec: 0)
            s.overlay?.model.answerConfirm(true, source: .click)
        }
        let result = try await send(kind == "shortcut" ? "press cmd+delete" : "click 640 400",
                                    to: s, sensitive: true)
        #expect(shown == 1)
        #expect(result.error == "stale_target")
        #expect(poster.log.isEmpty)
    }

    @Test(arguments: ["drag", "offset", "no-prompts", "late"])
    func rejectChangedPatchBeforeDispatch(_ kind: String) async throws {
        let poster = RecordingPoster()
        let s = session(poster, mode: kind == "late" ? .background : .drive,
                        provider: kind == "drag" ? LiveProviders.seedRealtime : LiveProviders.raixisSkydive,
                        confirmations: kind != "no-prompts")
        let x = kind == "offset" ? 655 : 640
        let next = grid(x)
        var gate = FrameGate()
        gate.commit(grid().samples)
        let changed = try #require(gate.diff(next.samples, width: 1280, height: 800))
        let update = {
            s.history.record(seq: 2, ts: s.clock.now(), changedRect: changed, grid: next, display: self.display)
        }
        if kind == "late" {
            let target = ProcessIdentity(pid: 2111111111, startSec: 10, startUsec: 0)
            s.executor.screenClickProcess = { _ in target }
            s.executor.targetAlive = { _ in true }
            s.readAppClickOutcome = { _, _ in .empty }
            s.executor.pixelHit = { _, _ in update(); return nil }
        } else {
            update()
        }
        let result = try await send(kind == "drag" ? "drag 100 100 640 400" : "click 640 400",
                                    to: s, epoch: kind == "drag" ? nil : 0)
        #expect(result.error == "stale_target")
        #expect(poster.log.isEmpty)
    }
}

extension Executor {
    /// No real app lookup in tests that approve a drive-mode prompt.
    func stubReviewRecipient() {
        let process = ProcessIdentity(pid: 2111111111, startSec: 1, startUsec: 0)
        screenClickProcess = { _ in process }
        targetAlive = { $0 == process }
        frontmostPID = { process.pid }
        processIdentity = { $0 == process.pid ? process : nil }
    }
}

@Suite struct LaneBNativeBoundaryTests {
    @Test func interruptionDuringKeyTargetCheckPreventsKeyDown() {
        let poster = RecordingPoster()
        let ex = Executor(mode: .drive, poster: poster)
        var interrupted = false
        ex.activePreDispatchCheck = { interrupted ? "stale_context" : nil }
        #expect(throws: Executor.FinalReviewVetoed.self) {
            try ex.postAll([OSEvent(.keyDown, key: "return")], to: .system, beforeKey: {
                interrupted = true
                return true
            })
        }
        #expect(poster.log.isEmpty)
    }

    @Test func backgroundCancellationAfterFirstKeyReportsPartialDelivery() {
        final class StopAfterKey: EventPoster {
            weak var executor: Executor?
            var keys: [OSEvent.Kind] = []
            func post(_ e: OSEvent, to target: PostTarget) {
                keys.append(e.kind)
                if e.kind == .keyDown { executor?.cancel() }
            }
        }
        let recorder = StopAfterKey()
        let ex = Executor(mode: .background, poster: recorder)
        recorder.executor = ex
        ex.preferAX = false
        ex.lastPID = 2111111111
        let out = ex.execute(.press(keys: ["cmd", "s"]), mapping: nil)
        #expect(!out.ok)
        #expect(out.via == "pid-events")
        #expect(out.postedAt != nil)
        #expect(out.observed["posted"] == "1")
        #expect(recorder.keys == [.keyDown, .keyUp])
        #expect(ex.held.isEmpty)
    }

    @Test(arguments: ["select", "replace"])
    func interruptedAXSelectionMakesNoFurtherWrite(_ step: String) throws {
        let input = BackgroundSelectAllTests.Field()
        let ex = Executor(mode: .background, poster: RecordingPoster())
        let field = input.field()
        if step == "replace" {
            try #require(ex.selectAll(field: field, pid: 42, planned: []) { _ in true }.ok)
        }
        ex.activePreDispatchCheck = { "stale_context" }
        let before = input.range
        let out: ExecOutcome
        if step == "select" {
            out = ex.selectAll(field: field, pid: 42, planned: []) { _ in true }
        } else {
            let selection = try #require(ex.selectedAll)
            out = ex.replaceSelection(selection, text: "replacement", pid: 42, requested: nil, planned: [])
        }
        #expect(out.error == "stale_context")
        #expect(input.range == before)
        #expect(input.writes.isEmpty)
    }

    @Test(arguments: ["beforeSelection", "finalAXRead"])
    func directoryVetoBeforeEachNativeWrite(_ phase: String) {
        let ex = Executor(mode: .background, poster: RecordingPoster())
        let target = ProcessIdentity(pid: 2111111111, startSec: 2, startUsec: 3)
        ex.boundTarget = { target }
        ex.targetAlive = { $0 == target }
        ex.frontmostPID = { nil }
        var selected = 0, pressed = 0
        var finalRead = false, interrupted = phase == "beforeSelection"
        ex.activePreDispatchCheck = { interrupted ? "stale_context" : nil }
        let hit = Executor.FileRowHit(
            pid: target.pid, frame: CGRect(x: 0, y: 0, width: 100, height: 30), enabled: true,
            stillMatches: { true }, select: { selected += 1; return true },
            readyForKeys: { if finalRead { interrupted = true }; return true },
            listFocused: { true }, isDirectoryTarget: true
        )
        let out = ex.openFolder(hit, at: CGPoint(x: 10, y: 10), target: target) {
            .available(recheck: { finalRead = true; return true }, press: { pressed += 1; return .success })
        }
        #expect(out.error == "stale_context")
        #expect(selected == (phase == "beforeSelection" ? 0 : 1))
        #expect(pressed == 0)
    }
}
