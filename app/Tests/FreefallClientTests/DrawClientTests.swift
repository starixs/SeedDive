import AppKit
import CoreGraphics
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Drawing on screen, client side (docs/draw.md). Offline: no capture, no
/// shown windows, no real screen reads (the window and password-field lookup
/// is a fake), nothing posted.
@MainActor @Suite struct DrawClientTests {
    let m = Mapping(shotW: 1000, shotH: 500, display: DisplayGeometry(id: 1, x: 100, y: 50, widthPt: 500, heightPt: 250, scale: 2))

    /// A recording session with an overlay (never shown) and a fake screen.
    func session(fields: [CGRect] = [], mode: InputMode = .drive) -> (ClientSession, Box<[(String, ExecOutcome)]>, Box<[DrawEvent]>) {
        var cfg = SessionConfig()
        cfg.mode = mode
        cfg.recordInputOnly = true
        cfg.inputTap = false
        let s = ClientSession(config: cfg, overlay: OverlayController())
        s.latest = m
        s.drawLookup = { _, _, window in (window ? (id: 9, origin: CGPoint(x: 100, y: 50), pid: 1) : nil, fields) }
        let done = Box<[(String, ExecOutcome)]>([])
        let events = Box<[DrawEvent]>([])
        s.events.commandDone = { c, out in done.value.append((c.line, out)) }
        s.overlay?.drawing.store.onEvent = { events.value.append($0) }
        return (s, done, events)
    }

    final class Box<T> { var value: T; init(_ v: T) { value = v } }

    /// A batch crosses the worker and main queues once per command. A test
    /// running on the main actor can delay all callbacks. Keep a three-second
    /// stall budget per observed advance and require the full, ordered batch
    /// before reading the board or enqueueing another command.
    func run(_ s: ClientSession, _ done: Box<[(String, ExecOutcome)]>, _ lines: [String], mode: String = "drive") async throws {
        let before = done.value.count
        let expected = before + lines.count
        s.queue += lines.enumerated().map { WireCommand(cmdID: "c\(before + $0.offset)", line: $0.element, mode: mode) }
        s.pump()
        let clock = ContinuousClock()
        var last = before
        var deadline = clock.now.advanced(by: .seconds(3))
        while done.value.count < expected {
            try await Task.sleep(for: .milliseconds(10))
            if done.value.count > last {
                last = done.value.count
                deadline = clock.now.advanced(by: .seconds(3))
            } else if clock.now >= deadline { break }
        }
        try #require(done.value.count == expected)
        try #require(done.value.dropFirst(before).map(\.0) == lines)
    }

    @Test func aVisibleWrittenReplyKeepsItsCardAndClickTarget() throws {
        let store = DrawingStore()
        let place = DrawPlacement(rect: CGRect(x: 120, y: 80, width: 0, height: 0))
        let rect = CGRect(x: 200, y: 120, width: 320, height: 110)
        let spec = DrawSpec(shape: .answer, text: "Green · 绿色")
        let first = DrawItem(spec: spec, place: place, start: 1)
        try store.add(first)
        store.cardFrames[first.id] = rect
        let repeatItem = DrawItem(spec: spec, place: place, start: 2)
        let id = try store.showAnswer(repeatItem, previous: first.id) { $0 == rect }
        #expect(id == first.id)
        #expect(store.items == [first])
        #expect(store.cardFrames[first.id] == rect)
        store.dismiss(id: first.id)
        #expect(store.items.isEmpty)
        let next = try store.showAnswer(repeatItem, previous: first.id) { _ in true }
        #expect(next == repeatItem.id)
    }

    @Test func anExplicitKeepUsesTheNormalReadingCardReplacement() throws {
        let store = DrawingStore()
        let place = DrawPlacement(rect: CGRect(x: 120, y: 80, width: 0, height: 0))
        let spec = DrawSpec(shape: .answer, text: "Green", keep: true)
        let first = DrawItem(spec: spec, place: place, start: 1)
        let next = DrawItem(spec: spec, place: place, start: 2)
        try store.add(first)
        store.cardFrames[first.id] = CGRect(x: 10, y: 10, width: 200, height: 80)
        let id = try store.showAnswer(next, previous: first.id) { _ in true }
        #expect(id == next.id)
        #expect(store.items == [next])
        #expect(store.cardFrames[first.id] == nil)
    }

    @Test func aNewOrUnseenReplyStillGetsItsOwnCard() throws {
        let place = DrawPlacement(rect: CGRect(x: 120, y: 80, width: 0, height: 0))
        let spec = DrawSpec(shape: .answer, text: "Green")
        for change in ["task", "layout", "hidden", "text", "location", "color", "named", "point"] {
            let store = DrawingStore()
            let old = DrawItem(spec: spec, place: place, start: 1)
            try store.add(old)
            if change != "layout" { store.cardFrames[old.id] = CGRect(x: 10, y: 10, width: 200, height: 80) }
            var next = DrawItem(spec: spec, place: place, start: 2)
            switch change {
            case "text": next.spec.text = "Blue"
            case "location": next.place = place.offsetBy(dx: 100, dy: 0)
            case "color": next.spec.color = "blue"
            case "named": next.spec.id = "other"
            case "point": next.spec.nums = [10, 10]
            default: break
            }
            let id = try store.showAnswer(next, previous: change == "task" ? nil : old.id) { _ in change != "hidden" }
            #expect(id == next.id)
            #expect(store.items.last == next)
        }
    }

    @Test func drawLinesAreShownAndAcknowledged() async throws {
        let (s, done, _) = session()
        let store = try #require(s.overlay?.drawing.store)
        try await run(s, done, [#"box 100 100 200 100 "Save" @save keep"#, #"step 1 300 300 "First""#, "pen 100 400 100 0 0 -50",
                            "answer \"## Export\\n1. File > Export\\n2. Pick PDF\"", "arrow 50 50 300 150 color=blue"])
        #expect(done.value.allSatisfy { $0.1.ok && $0.1.via == "overlay" }, "\(done.value.map(\.1.error))")
        #expect(store.items.count == 5)
        let box = try #require(store.items.first { $0.name == "save" })
        #expect(box.keep && box.window == 9 && abs(box.place.rect.width - 100) < 0.01)  // 200 px = 100 pt
        #expect(store.items.first { $0.spec.shape == .answer }?.keep == true)
        #expect(store.items.first { $0.spec.shape == .arrow }?.spec.color == "blue")
        // erase @id, then clear.
        try await run(s, done, ["erase @save"])
        #expect(store.items.count == 4 && !store.items.contains { $0.name == "save" })
        try await run(s, done, ["clear"])
        #expect(store.items.isEmpty)
        #expect(s.executor.postedCount == 0)
    }

    @Test func drawLinesRunInEveryModeAndPostNothing() async throws {
        for mode in InputMode.allCases {
            let (s, done, _) = session(mode: mode)
            try await run(s, done, [#"box 10 10 50 50 "Next""#], mode: mode.rawValue)
            #expect(done.value.first?.1.ok == true, "\(mode)")
            #expect(s.overlay?.drawing.store.items.count == 1)
            #expect(s.executor.postedCount == 0)
        }
    }

    @Test func anAnswerWaitsForEarlierInkButNotAnUnrelatedAXRead() async throws {
        let (s, done, _) = session()
        let store = try #require(s.overlay?.drawing.store)
        let answer = WireCommand(cmdID: "first", line: #"answer "Ready""#, mode: "drive")
        let box = WireCommand(cmdID: "box", line: "box 0 0 40 40", mode: "drive")
        s.readingElements = true
        s.axWork.suspend()
        defer { s.axWork.resume() }
        s.queue = [answer]
        s.pump()
        // A free answer is still deferred to the main queue, so Stop can invalidate it.
        await withCheckedContinuation { continuation in
            DispatchQueue.main.async { continuation.resume() }
        }
        #expect(store.items.map { $0.spec.text } == ["Ready"])
        #expect(done.value.count == 1 && done.value.first?.1.ok == true)
        s.queue = [box, WireCommand(cmdID: "second", line: #"answer "Later""#, mode: "drive")]
        s.pump()
        await withCheckedContinuation { continuation in
            DispatchQueue.main.async { continuation.resume() }
        }
        #expect(s.inFlight?.cmd_id == "box")
        #expect(done.value.count == 1 && store.items.count == 1)
        #expect(s.executor.postedCount == 0)
        s.halt(nack: nil)
    }

    @Test func aPendingAnswerHonorsPermissionLossAndStop() async throws {
        for hold in [true, false] {
            let (s, done, _) = session()
            let store = try #require(s.overlay?.drawing.store)
            s.readingElements = true
            s.axWork.suspend()
            defer { s.axWork.resume() }
            s.queue = [WireCommand(cmdID: "pending", line: #"answer "Pending""#, mode: "drive")]
            s.pump()
            if hold { s.framesHeld = (.noAccess, 0) } else { s.halt(nack: nil) }
            await withCheckedContinuation { continuation in
                DispatchQueue.main.async { continuation.resume() }
            }
            #expect(done.value.isEmpty && store.items.isEmpty)
            s.halt(nack: nil)
        }
    }

    @Test func neverOverAPasswordField() async throws {
        // The fake app has a password field at 150,100 (global points): line 300 100 in frame px.
        let (s, done, _) = session(fields: [CGRect(x: 240, y: 90, width: 120, height: 24)])
        try await run(s, done, ["box 260 60 200 120", "box 0 0 40 40"])
        #expect(done.value[0].1.error?.hasPrefix("draw_secure_field") == true)
        #expect(done.value[1].1.ok)
        #expect(s.overlay?.drawing.store.items.count == 1)
    }

    @Test func limitsOnScreen() async throws {
        let (s, done, _) = session()
        try await run(s, done, (0...DrawLimits.maxKept).map { "box 10 10 20 20 @k\($0) keep" })
        let errors = done.value.compactMap(\.1.error)
        #expect(errors.count == 1 && errors[0].hasPrefix("draw_limit"))
        #expect(s.overlay?.drawing.store.board.kept == DrawLimits.maxKept)
        try await run(s, done, (0..<30).map { "circle 100 100 \($0 + 5)" })
        #expect(s.overlay?.drawing.store.items.count == DrawLimits.maxOnScreen)
    }

    @Test func pausedDrawingRefusesAndTellsTheBrain() async throws {
        let (s, done, events) = session()
        s.overlay?.drawing.store.setPaused(true)
        try await run(s, done, ["box 10 10 20 20"])
        #expect(done.value[0].1.error?.hasPrefix("draw_paused") == true)
        #expect(events.value.map(\.kind) == ["paused"])
        s.overlay?.drawing.store.setPaused(false)
        #expect(events.value.map(\.kind) == ["paused", "resumed"])
    }

    @Test func escOnceClearsDrawingsAndTheBrainHearsIt() async throws {
        let (s, done, events) = session()
        try await run(s, done, ["box 10 10 20 20 @a keep", #"answer "Hi""#])
        let store = try #require(s.overlay?.drawing.store)
        #expect(store.items.count == 2)
        s.escapePressed()
        #expect(store.items.isEmpty)
        #expect(events.value.last == DrawEvent(kind: .cleared, ids: ["a"], byUser: true))
        // Esc with nothing on screen says nothing.
        s.escapePressed()
        #expect(events.value.count == 1)
        #expect(!s.stopped)  // one Esc never stops the session; Esc twice does (InputArbiter)
    }

    @Test func aClickOnTheOutlineDismissesButTheInsideStaysClickThrough() throws {
        let store = DrawingStore()
        var events: [DrawEvent] = []
        store.onEvent = { events.append($0) }
        let box = DrawItem(spec: DrawSpec(shape: .box, text: "Save", id: "save"),
                           place: DrawPlacement(rect: CGRect(x: 100, y: 100, width: 200, height: 80)), start: 0)
        try store.add(box)
        let t = 1.0
        func hit(_ p: CGPoint, hover: String? = nil) -> DrawHit? {
            DrawHitTest.hit(p, items: store.items, cards: store.cardFrames, hover: hover, time: t, bounds: { _ in nil })
        }
        #expect(hit(CGPoint(x: 100, y: 140)) == .shape(box.id))  // on the left edge
        #expect(hit(CGPoint(x: 200, y: 140)) == nil)  // inside: the app under it gets the click
        #expect(hit(CGPoint(x: 320, y: 140)) == .shape(box.id))  // the label beside the box
        #expect(hit(CGPoint(x: 300, y: 100), hover: box.id) == .close(box.id))  // the close button
        store.cardFrames["x"] = CGRect(x: 500, y: 500, width: 100, height: 100)
        #expect(hit(CGPoint(x: 550, y: 550)) == nil)  // a frame without its card is ignored
        store.dismiss(id: box.id)
        #expect(store.items.isEmpty && events == [DrawEvent(kind: .dismissed, ids: ["save"], byUser: true)])
    }

    @Test func replacingACardDoesNotBlockDriveAtItsOldFrame() throws {
        let controller = DrawOverlayController()
        let store = controller.store
        defer { controller.hide() }
        let old = CGRect(x: 50, y: 100, width: 130, height: 60)
        let other = CGRect(x: 320, y: 70, width: 100, height: 40)
        let card = DrawItem(spec: DrawSpec(shape: .card, id: "note"), place: DrawPlacement(rect: old), start: 0)
        let kept = DrawItem(spec: DrawSpec(shape: .card, id: "other"), place: DrawPlacement(rect: other), start: 0)
        try store.add(card)
        try store.add(kept)
        store.cardFrames = [card.id: old, kept.id: other]
        controller.step(pointer: .zero, now: 1)
        #expect(OwnWindows.snapshot().takingClicks.contains(old))

        try store.add(DrawItem(spec: DrawSpec(shape: .box, id: "note"), place: card.place, start: 1))
        #expect(store.cardFrames[card.id] == nil)
        store.cardFrames[card.id] = old  // a late layout callback from the old view
        controller.step(pointer: .zero, now: 2)
        let hits = OwnWindows.snapshot().takingClicks
        #expect(!hits.contains(old) && hits.contains(other))
    }

    @Test func clearReleasesDrawingHitsBeforeTheNextFrame() throws {
        let controller = DrawOverlayController()
        defer { controller.hide() }
        let rect = CGRect(x: 120, y: 160, width: 120, height: 90)
        let card = DrawItem(spec: DrawSpec(shape: .card, id: "note"), place: DrawPlacement(rect: rect), start: 0)
        try controller.store.add(card)
        controller.store.cardFrames[card.id] = rect
        controller.step(pointer: .zero, now: 1)
        #expect(OwnWindows.snapshot().takingClicks.contains(rect))
        controller.store.clear(byUser: false)
        #expect(!OwnWindows.snapshot().takingClicks.contains(rect))
    }

    @Test func regionEraseReportsOnlyExplicitlyKeptDrawingsThatItRemoved() throws {
        let store = DrawingStore()
        var events: [DrawEvent] = []
        store.onEvent = { events.append($0) }
        let region = CGRect(x: 0, y: 0, width: 100, height: 100)
        let inside = DrawPlacement(rect: CGRect(x: 10, y: 10, width: 20, height: 20))
        let outside = DrawPlacement(rect: CGRect(x: 200, y: 200, width: 20, height: 20))
        try store.add(DrawItem(spec: DrawSpec(shape: .box, id: "named", keep: true), place: inside, start: 0))
        for _ in 0..<2 {
            try store.add(DrawItem(spec: DrawSpec(shape: .box, keep: true), place: inside, start: 0))
        }
        try store.add(DrawItem(spec: DrawSpec(shape: .box), place: inside, start: 0))
        try store.add(DrawItem(spec: DrawSpec(shape: .answer, text: "Answer"), place: inside, start: 0))
        try store.add(DrawItem(spec: DrawSpec(shape: .box, id: "outside", keep: true), place: outside, start: 0))

        #expect(store.erase(touching: region) == 5)
        #expect(store.items.compactMap(\.name) == ["outside"])
        #expect(events == [
            DrawEvent(kind: .dismissed, ids: ["named"], byUser: false),
            DrawEvent(kind: .dismissed, byUser: false),
            DrawEvent(kind: .dismissed, byUser: false),
        ])
        #expect(store.erase(touching: region) == 0)
        #expect(events.count == 3)
    }

    @Test func regionEraseDoesNotReleaseAnotherRunsAnonymousKeep() async throws {
        let (s, done, events) = session()
        let store = try #require(s.overlay?.drawing.store)
        try await run(s, done, ["box 20 20 20 20 keep"])
        s.halt(nack: nil)  // The Listening label at the end of the first run.
        try await run(s, done, ["box 200 20 20 20 keep", "erase 10 10 50 50"])
        #expect(done.value.count == 3 && done.value.allSatisfy { $0.1.ok })
        #expect(store.items.count == 1)
        #expect(events.value.isEmpty)

        try await run(s, done, ["erase 190 10 50 50"])
        #expect(done.value.count == 4 && done.value.allSatisfy { $0.1.ok })
        #expect(store.items.isEmpty)
        #expect(events.value == [DrawEvent(kind: .dismissed, byUser: false)])
    }

    @Test func answerCardMarkdownHasNoLiveLinks() {
        let a = AnswerCard.attributed("**Open** [the docs](https://evil.example/x) or <https://evil.example/y>")
        #expect(!a.runs.contains { $0.link != nil })
        #expect(String(a.characters).contains("the docs"))
        #expect(a.runs.contains { $0.inlinePresentationIntent?.contains(.stronglyEmphasized) == true })  // bold stays
    }

    @Test func drawnWordsCarryTheStarDiveMark() {
        // Every label pill makes room for the mark before its words.
        let plain = DrawMetrics.textSize("Save", font: DrawMetrics.labelFont, width: 280).width
        #expect(DrawMetrics.labelRect("Save", icon: nil, at: .zero).width == plain + 20 + DrawMetrics.markSpan)
        // Note cards have the "StarDive" header line.
        let text = "Sends to the whole team."
        let body = DrawMetrics.textSize(text, font: DrawMetrics.cardFont, width: DrawMetrics.cardWidth - 36).height
        #expect(DrawMetrics.cardSize(text, icon: nil).height == body + 22 + DrawMetrics.cardHeader)
    }

    @Test func replacingAReadingCardReleasesOnlyThisRunsExplicitKeep() throws {
        let store = DrawingStore()
        var active = true
        store.hasDrawingTask = { active }
        let place = DrawPlacement(rect: CGRect(x: 120, y: 80, width: 0, height: 0))
        var events: [DrawEvent] = []
        store.onEvent = { events.append($0) }
        func show(_ text: String, keep: Bool = false) throws {
            let spec = DrawSpec(shape: .answer, text: text, keep: keep)
            try store.add(DrawItem(spec: spec, place: place, start: 1))
        }
        try show("Earlier", keep: true)
        store.endDrawingRun()
        try show("Current", keep: true)
        #expect(events.isEmpty)
        try show("Replacement", keep: true)
        #expect(events == [DrawEvent(kind: .dismissed, byUser: false)])
        try show("Ordinary")
        try show("Another")
        #expect(events == Array(repeating: DrawEvent(kind: .dismissed, byUser: false), count: 2))
        #expect(store.items.map { $0.spec.text } == ["Another"])
        active = false
        try show("Unbound", keep: true)
        try show("Spoken")
        #expect(events.count == 2)
    }

    @Test func movedIsSentOncePerDrawingAfterItSettles() throws {
        let store = DrawingStore()
        var events: [DrawEvent] = []
        store.onEvent = { events.append($0) }
        var named = DrawItem(spec: DrawSpec(shape: .box, id: "save"), place: DrawPlacement(rect: CGRect(x: 10, y: 10, width: 50, height: 20)), start: 0)
        named.window = 42
        var unnamed = DrawItem(spec: DrawSpec(shape: .box), place: DrawPlacement(rect: CGRect(x: 100, y: 10, width: 50, height: 20)), start: 0)
        unnamed.window = 42
        try store.add(named)
        try store.add(unnamed)
        // A window dragged for a second: 8 tracker ticks a second, 60 frames a second.
        var t = 1.0
        for _ in 0..<8 {
            store.move(window: 42, dx: 5, dy: 0, at: t)
            store.settleMoves(at: t + 0.05)
            t += 0.125
        }
        #expect(events.isEmpty)  // still moving: the brain hears nothing yet
        store.settleMoves(at: t + 0.6)
        #expect(events == [DrawEvent(kind: .moved, ids: ["save"], byUser: false), DrawEvent(kind: .moved, byUser: false)])
        store.settleMoves(at: t + 2)
        #expect(events.count == 2)  // once, not again
        #expect(store.items.first { $0.id == named.id }?.place.rect.minX == 50)
    }

    @Test func capabilitiesSayWhatTheClientDraws() {
        var cfg = SessionConfig()
        #expect(cfg.drawingsVisible == false)
        #expect(ClientSession(config: cfg).capabilities.contains("draw") == false)  // no overlay (stardive-client)
        let withOverlay = ClientSession(config: cfg, overlay: OverlayController()).capabilities
        #expect(withOverlay.contains("draw") && !withOverlay.contains("draw.visible"))
        cfg.drawingsVisible = true
        #expect(ClientSession(config: cfg, overlay: OverlayController()).capabilities.contains("draw.visible"))
        cfg.captureMode = .app
        cfg.targetApp = "FixtureApp"
        // Private mode frames never hold the drawing layer.
        #expect(!ClientSession(config: cfg, overlay: OverlayController()).capabilities.contains("draw.visible"))
    }

    @Test func hidingDrawingsFromTheModelReachesTheCaptureFilter() throws {
        _ = NSApplication.shared
        let screen = try #require(NSScreen.main)
        let pointer = OverlayPanel(screen: screen, displayID: CGMainDisplayID())
        let panel = DrawPanel(display: m.display, mainHeight: 500)
        defer {
            pointer.ignoresMouseEvents = false
            panel.ignoresMouseEvents = false
            pointer.close()
            panel.close()
        }
        // Overlay panels default to sharingType = .none so screen sharing and model captures never see them.
        #expect(pointer.sharingType == .none)
        #expect(panel.sharingType == .none)
        let c = DrawOverlayController()
        #expect(c.visibleToModel == false)
        c.panels = [panel]
        c.setVisibleToModel(false)
        #expect(panel.sharingType == .none)
        #expect(OwnWindows.drawLayer().visible == false)
        let f = OwnWindowFilter.choose(includeOwn: false, drawVisible: OwnWindows.drawLayer().visible, drawWindows: [77])
        #expect(!f.shows(77, isOurs: true))  // frames sent to the model exclude the drawing layer
        c.setVisibleToModel(true)
        #expect(panel.sharingType == .readOnly)
        #expect(OwnWindows.drawLayer().visible)
        c.setVisibleToModel(false)
        #expect(panel.sharingType == .none)
        #expect(OwnWindows.drawLayer().visible == false)
        c.panels = []
    }

    @Test func penStartsByAcknowledgementWithoutMovingThePointer() async throws {
        let (s, done, _) = session()
        let overlay = try #require(s.overlay)
        overlay.islandMode = true
        var acknowledged = 0.0
        s.events.overlayMark = { _ in acknowledged = BuddyModel.now }
        try await run(s, done, ["pen 100 400 100 0 0 -50"])
        let pen = try #require(overlay.drawing.store.items.first)
        #expect(pen.start <= acknowledged && pen.place.points.count == 3)
        #expect(!overlay.model.showsPointer && s.executor.postedCount == 0)
    }

    @Test func drawLayerRendersOffscreen() throws {
        // The same view the panels use, rendered without a window (as the screenshots are).
        let items = [
            DrawItem(spec: DrawSpec(shape: .box, text: "Save"), place: DrawPlacement(rect: CGRect(x: 20, y: 20, width: 120, height: 40)), start: 0),
            DrawItem(spec: DrawSpec(shape: .answer, text: "## Hi\n1. One\n2. Two"),
                     place: DrawPlacement(rect: .zero, anchor: .zero), start: 0),
        ]
        let view = DrawLayerContent(items: items, time: 2, bounds: CGRect(x: 0, y: 0, width: 600, height: 400), reduceMotion: true)
        let image = DrawShots.render(view, size: CGSize(width: 600, height: 400), scale: 1)
        #expect(image != nil && image!.width == 600)
    }
}
