import CoreGraphics
import Foundation
import SwiftUI
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Offline: RecordingPoster records the click without posting to the OS, and the overlay is never shown.
@Suite(.serialized) struct PointerDispatchTests {
    static let display = DisplayGeometry(id: 1, x: 0, y: 0, widthPt: 1512, heightPt: 982, scale: 1)

    func waitUntil(_ timeout: Double = 2, _ cond: () -> Bool) async {
        let end = Date().addingTimeInterval(timeout)
        while !cond() && Date() < end { try? await Task.sleep(nanoseconds: 5_000_000) }
    }

    func session() -> (ClientSession, OverlayController) {
        var cfg = SessionConfig()
        cfg.mode = .drive
        cfg.recordInputOnly = true
        cfg.captureEnabled = false
        let overlay = OverlayController(model: BuddyModel(initialPointer: .zero))
        let s = ClientSession(config: cfg, overlay: overlay)
        let m = Mapping(shotW: 1512, shotH: 982, display: Self.display)
        s.frames[1] = m
        s.latest = m
        return (s, overlay)
    }

    /// A gate preview is immediate and never posts an event.
    @MainActor @Test func gateStartShowsTheTargetAndPostsNothing() async throws {
        func started(_ data: [String: JSONValue]) -> Envelope {
            Envelope(type: EventType.safetyStarted, ts: 0, data: .object(data))
        }
        let target: JSONValue = ["x": 900, "y": 500, "display": 1]
        let (s, overlay) = session()
        overlay.model.advance(pointer: .zero)
        var done = 0
        s.events.commandDone = { _, _ in done += 1 }
        s.handle(started(["cmd_id": "c1", "target": target, "frame_seq": 1]))
        let g = try #require(s.frames[1]).toGlobal(900, 500)  // frame pixels to global points (pixel centre)
        let want = CGPoint(x: g.x, y: g.y)
        #expect(overlay.model.pose.tip == want)
        #expect(done == 0 && s.queue.isEmpty && s.executor.postedCount == 0)

        let (quiet, quietOverlay) = session()
        quietOverlay.model.advance(pointer: .zero)
        quiet.handle(started(["cmd_id": "c2"]))
        #expect(!quietOverlay.model.previewing)
        quiet.userInput(.killAll)
        quiet.handle(started(["cmd_id": "c3", "target": target, "frame_seq": 1]))
        #expect(quietOverlay.model.pose.tip != want)
    }

    static let target: JSONValue = ["x": 900, "y": 500, "display": 1]

    static func safety(_ type: String, _ data: [String: JSONValue]) -> Envelope {
        Envelope(type: type, ts: 0, data: .object(data))
    }

    /// A session whose Drop is previewing cmd c1 at (900, 500) in frame 1; the global point.
    @MainActor func previewing() throws -> (ClientSession, OverlayController, CGPoint) {
        let (s, overlay) = session()
        overlay.model.advance(pointer: .zero)
        s.handle(Self.safety(EventType.safetyStarted, ["cmd_id": "c1", "target": Self.target, "frame_seq": 1]))
        let g = try #require(s.frames[1]).toGlobal(900, 500)
        #expect(overlay.model.previewing)
        return (s, overlay, CGPoint(x: g.x, y: g.y))
    }

    @MainActor @Test func aPreviewThatWillNotRunGoesBack() async throws {
        let cases: [(String, (ClientSession, BuddyModel) -> Void)] = [
            ("blocked", { s, _ in
                s.handle(Self.safety(EventType.safetyFinished, ["cmd_id": "c1", "outcome": "block", "reason": "risky"]))
            }),
            ("withdrawn (stale target, repeat guard)", { s, _ in
                s.handle(Self.safety(EventType.safetyFinished, ["cmd_id": "c1", "withdrawn": true]))
            }),
            ("confirmation declined", { s, m in
                s.handle(Envelope(type: EventType.confirmRequest, ts: 0,
                                  data: ["confirm_id": "k1", "cmd_id": "c1", "summary": "click 900 500", "countdown_s": 10]))
                #expect(m.confirm != nil)
                m.answerConfirm(false)
            }),
            ("confirmation timed out", { s, m in
                s.handle(Envelope(type: EventType.confirmRequest, ts: 0,
                                  data: ["confirm_id": "k1", "cmd_id": "c1", "summary": "click 900 500", "countdown_s": 1]))
                m.advance(pointer: .zero, now: BuddyModel.now + 30)
                #expect(m.confirm == nil)
            }),
            ("Esc twice", { s, _ in s.userInput(.killAll) }),
        ]
        for (name, end) in cases {
            let (s, overlay, want) = try previewing()
            let m = overlay.model
            end(s, m)
            #expect(!m.previewing, "\(name)")
            #expect(m.pose.tip != want, "\(name): parked on the target")
            #expect(s.executor.postedCount == 0, "\(name)")
        }
    }

    @MainActor @Test func dispatchClearsTheStaticPreview() async throws {
        let (s, overlay, want) = try previewing()
        overlay.islandMode = true
        #expect(overlay.model.showsPointer && overlay.model.pose.tip == want)
        s.handle(Self.safety(EventType.safetyFinished, ["cmd_id": "older", "withdrawn": true]))
        #expect(overlay.model.showsPointer)
        var done = 0
        s.events.commandDone = { _, _ in done += 1 }
        s.queue = [WireCommand(cmdID: "c1", line: "click 900 500", frameSeq: 1, mode: "drive")]
        s.pump()
        #expect(!overlay.model.previewing)
        await waitUntil { done == 1 }
        #expect(done == 1 && !overlay.model.showsPointer)
        #expect(s.executor.poster is RecordingPoster)
    }

    @MainActor @Test func elementActionDoesNotMoveThePointer() async throws {
        let (s, overlay) = session()
        var info = AXElementInfo(role: "AXButton", title: "Send", x: 880, y: 490, w: 40, h: 20)
        info.n = 1
        // launchd's pid: with no target app, executor refuses it before any AX read.
        let snap = ElementSnapshot(role: "AXButton", name: "Send", frame: [880, 490, 40, 20], enabled: true, pid: 1)
        let table = s.tables.add([ElementEntry(info: info, actionable: true, snapshot: snap, ref: AXNode.application(pid: 1))])
        overlay.islandMode = true
        var done: [ExecOutcome] = []
        s.events.commandDone = { _, out in done.append(out) }
        s.queue = [WireCommand(cmdID: "c1", line: "press #1", frameSeq: 1, mode: "drive",
                               element: .init(table: table, n: 1))]
        s.pump()
        await waitUntil { !done.isEmpty }
        let first = try #require(done.first)
        #expect(first.error == "no_target_app")
        #expect(!overlay.model.showsPointer)
        #expect(s.executor.postedCount == 0)
    }

    @MainActor @Test func stopBeforeTheActionReportsCancelsIt() async throws {
        let (s, overlay) = session()
        var done = 0
        s.events.commandDone = { _, _ in done += 1 }
        s.queue = [WireCommand(cmdID: "c1", line: "click 900 500", frameSeq: 1, mode: "drive")]
        s.pump()
        s.userStop()  // same main-queue turn: the result can no longer be reported
        overlay.model.advance(pointer: .zero, now: BuddyModel.now + 2)
        try await Task.sleep(nanoseconds: 100_000_000)
        #expect(done == 0 && s.inFlight == nil && s.queue.isEmpty)
    }

    /// Events the recording executor recorded: what a real run would have posted.
    func recorded(_ s: ClientSession) -> [OSEvent] {
        (s.executor.poster as? RecordingPoster)?.log.map(\.0) ?? []
    }

    /// The user stops while the approved click still waits on the executor
    /// queue: the click itself never runs, not just its result.
    @MainActor @Test func stopWhileTheActionIsQueuedPostsNothing() async throws {
        let (s, overlay) = session()
        overlay.model.advance(pointer: .zero)
        var done = 0
        s.events.commandDone = { _, _ in done += 1 }
        // Hold the executor queue so the stop arrives before the click runs.
        let gate = DispatchSemaphore(value: 0)
        s.work.async { gate.wait() }
        s.queue = [WireCommand(cmdID: "c1", line: "click 900 500", frameSeq: 1, mode: "drive")]
        s.pump()
        DispatchQueue.global().asyncAfter(deadline: .now() + .milliseconds(50)) { gate.signal() }
        s.userStop()  // waits on the executor queue, so the queued click runs after the stop
        overlay.model.advance(pointer: .zero, now: BuddyModel.now + 2)
        try await Task.sleep(nanoseconds: 100_000_000)
        #expect(done == 0 && s.inFlight == nil && s.queue.isEmpty)
        #expect(recorded(s).isEmpty)
        #expect(s.executor.postedCount == 0)
    }

    /// Every stop path drops a click still waiting on the executor queue, not
    /// only the Stop button: Esc twice, a takeover with the mouse or keyboard,
    /// and a spoken "stop" (the brain answers it with the Paused label).
    @MainActor @Test func everyStopPathDropsTheQueuedAction() async throws {
        let paths: [(String, (ClientSession) -> Void)] = [
            ("Esc twice", { $0.userInput(.killAll) }),
            ("takeover", { $0.userInput(.interrupt) }),
            ("spoken stop", {
                $0.handle(Envelope(type: EventType.labelUpdated, ts: 0, data: ["label": .string("Paused")]))
            }),
        ]
        for (name, stop) in paths {
            let (s, overlay) = session()
            overlay.model.advance(pointer: .zero)
            var done = 0
            s.events.commandDone = { _, _ in done += 1 }
            let gate = DispatchSemaphore(value: 0)
            s.work.async { gate.wait() }
            s.queue = [WireCommand(cmdID: "c1", line: "click 900 500", frameSeq: 1, mode: "drive")]
            s.pump()
            DispatchQueue.global().asyncAfter(deadline: .now() + .milliseconds(50)) { gate.signal() }
            stop(s)
            overlay.model.advance(pointer: .zero, now: BuddyModel.now + 2)
            try await Task.sleep(nanoseconds: 100_000_000)
            #expect(done == 0 && s.inFlight == nil && s.queue.isEmpty, "\(name)")
            #expect(recorded(s).isEmpty, "\(name)")
            #expect(s.executor.postedCount == 0, "\(name)")
        }
    }
}

@Suite(.serialized) struct IslandPointTests {
    @MainActor @Test func clickRecordsOneMappedPairWithoutShowingAPointer() async throws {
        let (session, overlay) = PointerDispatchTests().session()
        let model = overlay.model
        overlay.islandMode = true
        for state in [BuddyState.idle, .listening, .thinking, .working, .done] {
            model.state = state
            model.say("回答")
            model.advance(pointer: CGPoint(x: 40, y: 50))
            #expect(!model.showsPointer)
        }
        model.state = .working
        var result: ExecOutcome?
        let clock = session.executor.clock
        var completedAt: Double?
        session.events.commandDone = { _, out in
            completedAt = clock.now()
            result = out
        }
        let start = clock.now()
        session.queue = [WireCommand(cmdID: "point", line: "click 900 500", frameSeq: 1, mode: "drive")]
        session.pump()
        // The action must finish even if the overlay never advances.
        await PointerDispatchTests().waitUntil { result != nil }
        #expect(result?.ok == true && result?.via == "hid-events")
        // A busy main queue can deliver commandDone well after the executor records the click.
        let elapsed = try #require(result?.postedAt) - start
        let completed = try #require(completedAt) - start
        #expect(elapsed >= 0 && elapsed < 0.15 && elapsed <= completed,
                "click posted at \(Int(elapsed * 1000)) ms, callback at \(Int(completed * 1000)) ms")
        for offset in [0.0, 0.15, 0.45, 1.3] {
            model.advance(pointer: .zero, now: BuddyModel.now + offset)
            #expect(!model.showsPointer)
        }
        let clicks = PointerDispatchTests().recorded(session).filter { $0.kind == .mouseDown || $0.kind == .mouseUp }
        #expect(clicks == [OSEvent(.mouseDown, x: 900.5, y: 500.5), OSEvent(.mouseUp, x: 900.5, y: 500.5)])
        #expect(session.executor.poster is RecordingPoster)
    }

    @MainActor @Test func explicitPointHoldsEvenWhenIdle() throws {
        let overlay = OverlayController(model: BuddyModel(initialPointer: .zero))
        overlay.islandMode = true
        let model = overlay.model
        let target = CGPoint(x: 230, y: 140)
        model.point(to: target, hold: 1)
        let end = try #require(model.holdUntil)
        model.advance(pointer: .zero, now: end - 0.5)
        model.advance(pointer: .zero, now: end - 0.1)
        #expect(model.showsPointer && model.pose.tip == target)
        model.advance(pointer: .zero, now: end + 0.01)
        #expect(!model.showsPointer)
    }

    @MainActor @Test func switchingReleasesClicksAndPreservesCountdownAndInk() throws {
        let overlay = OverlayController(model: BuddyModel(initialPointer: .zero))
        let model = overlay.model
        let store = overlay.drawing.store
        let rect = CGRect(x: 20, y: 20, width: 100, height: 40)
        let answer = DrawItem(spec: DrawSpec(shape: .answer, text: "Answer"), place: DrawPlacement(rect: rect), start: BuddyModel.now)
        try store.add(answer)
        try store.add(DrawItem(spec: DrawSpec(shape: .box), place: DrawPlacement(rect: rect), start: BuddyModel.now))
        store.cardFrames[answer.id] = rect
        model.pillRect = rect
        var decisions: [Bool] = []
        model.onConfirm = { _, approved in decisions.append(approved) }
        model.requestConfirm(id: "approval", summary: "Review", countdown: 5)
        model.hoverConfirm(true)
        #expect(model.showsPointer)
        overlay.islandMode = true
        #expect(model.pillRect == nil && !model.showsPointer)
        #expect(store.items.map(\.spec.shape) == [.answer, .box] && store.cardFrames[answer.id] == rect)
        try store.add(DrawItem(spec: DrawSpec(shape: .answer, text: "新回答"), place: DrawPlacement(rect: rect), start: BuddyModel.now))
        #expect(store.board.items.count == 2)
        #expect(store.items.last?.spec.text == "新回答" && store.cardFrames[answer.id] == nil)
        let pending = try #require(model.confirm)
        #expect(pending.hoverStart == nil && decisions.isEmpty)
        model.advance(pointer: .zero, now: pending.start + pending.pausedFor + 5.1)
        #expect(decisions == [false] && model.confirm == nil)
        overlay.islandMode = false
        #expect(model.showsPointer && store.items.count == 2)
    }

    @MainActor @Test func renderedOverlayContainsOnlyTheTarget() throws {
        let (session, overlay) = PointerDispatchTests().session()
        let model = overlay.model
        overlay.islandMode = true
        model.say("正在听")
        model.set(state: .listening)

        func paintedBounds(_ scheme: ColorScheme) throws -> CGRect {
            let view = OverlayRootView(model: model, origin: .zero, size: CGSize(width: 320, height: 200))
            let image = try #require(ImageRenderer(content: view.background(Color.black).environment(\.colorScheme, scheme)).cgImage)
            let context = try #require(CGContext(data: nil, width: 320, height: 200, bitsPerComponent: 8,
                                                 bytesPerRow: 1280, space: CGColorSpaceCreateDeviceRGB(),
                                                 bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue))
            context.clear(CGRect(x: 0, y: 0, width: 320, height: 200))
            context.draw(image, in: CGRect(x: 0, y: 0, width: 320, height: 200))
            let pixels = try #require(context.data).assumingMemoryBound(to: UInt8.self)
            var bounds = CGRect.null
            for i in 0..<(320 * 200) where pixels[i * 4] > 0 || pixels[i * 4 + 1] > 0 || pixels[i * 4 + 2] > 0 {
                bounds = bounds.union(CGRect(x: i % 320, y: i / 320, width: 1, height: 1))
            }
            return bounds
        }

        session.queue = [WireCommand(cmdID: "click", line: "click 200 100", frameSeq: 1, mode: "drive")]
        session.pump()
        let start = BuddyModel.now
        for offset in [0.0, 0.25, 0.6, 1.3] {
            model.advance(pointer: .zero, now: start + offset)
            #expect(try paintedBounds(.light).isNull)
        }
        model.requestConfirm(id: "a", summary: "Approve", countdown: 20)
        #expect(try paintedBounds(.dark).isNull)
        model.point(to: CGPoint(x: 70, y: 60))
        for scheme in [ColorScheme.light, .dark] {
            let bounds = try paintedBounds(scheme)
            #expect(bounds.contains(CGPoint(x: 72, y: 62)))
            #expect(CGRect(x: 68, y: 58, width: 21, height: 21).contains(bounds))
        }
    }

    @MainActor @Test func idleIslandModePublishesNoPoseUpdatesForPointerMotionOrBreathing() {
        let model = BuddyModel(initialPointer: CGPoint(x: 100, y: 100))
        let overlay = OverlayController(model: model)
        overlay.islandMode = true
        model.visible = true
        model.followPointer = true
        let base = BuddyModel.now
        model.advance(pointer: CGPoint(x: 100, y: 100), now: base)
        let settledPose = model.pose
        #expect(!model.showsPointer)
        #expect(model.isIdleStatic)

        var publishes = 0
        let token = model.$pose.dropFirst().sink { _ in publishes += 1 }
        defer { token.cancel() }

        // Moving the cursor or idling past the 2 s breathing delay must not republish pose while hidden.
        for step in 1...10 {
            model.advance(pointer: CGPoint(x: 100 + CGFloat(step * 40), y: 200), now: base + 3.0 + Double(step) * 0.1)
        }
        #expect(publishes == 0)
        #expect(model.pose == settledPose)
        #expect(model.pose.breath == 0)
        #expect(model.isIdleStatic)
    }

    @MainActor @Test func islandListeningMeterDoesNotRepublishAnInvisibleClock() {
        let model = BuddyModel(initialPointer: .zero)
        model.islandMode = true
        model.state = .listening
        model.setMicLevel(0.03)
        model.advance(pointer: .zero, now: 1)
        let firstLevel = model.micLevel
        var publishes = 0
        let token = model.$pose.dropFirst().sink { _ in publishes += 1 }
        defer { token.cancel() }

        for tick in 1...60 {
            model.advance(pointer: .zero, now: 1 + Double(tick) / 60)
        }
        #expect(firstLevel > 0 && model.micLevel > firstLevel)
        model.setMicLevel(0)
        for tick in 1...120 {
            model.advance(pointer: .zero, now: 2 + Double(tick) / 60)
        }
        #expect(model.micLevel == 0 && publishes == 0)
    }

    @MainActor @Test func overlayReadsPointerOnlyWhenFollowingOrReturningFromAHold() throws {
        let model = BuddyModel(initialPointer: .zero)
        model.islandMode = true
        var reads = 0
        let sample = CGPoint(x: 72, y: 80)
        func read() -> CGPoint { reads += 1; return sample }

        model.advance(now: 1, pointer: read)
        model.point(to: CGPoint(x: 10, y: 20), hold: 1)
        let end = try #require(model.holdUntil)
        model.advance(now: end - 0.1, pointer: read)
        #expect(reads == 0 && model.pose.tip == CGPoint(x: 10, y: 20))
        model.advance(now: end, pointer: read)
        #expect(reads == 1 && model.holdUntil == nil)
        #expect(model.pose.tip == CGPoint(x: sample.x + Theme.Buddy.restOffset.width,
                                         y: sample.y + Theme.Buddy.restOffset.height))
        model.islandMode = false
        model.advance(now: end + 0.1, pointer: read)
        #expect(reads == 2)
    }
}
