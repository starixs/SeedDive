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

    /// A Guide session with an overlay (never shown) and a fake screen.
    func session(fields: [CGRect] = [], mode: InputMode = .guide) -> (ClientSession, Box<[(String, ExecOutcome)]>, Box<[DrawEvent]>) {
        var cfg = SessionConfig()
        cfg.mode = mode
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
    func run(_ s: ClientSession, _ done: Box<[(String, ExecOutcome)]>, _ lines: [String], mode: String = "guide") async throws {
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
        for mode in [InputMode.dryRun, .background] {
            let (s, done, _) = session(mode: mode)
            try await run(s, done, [#"box 10 10 50 50 "Next""#], mode: mode.rawValue)
            #expect(done.value.first?.1.ok == true, "\(mode)")
            #expect(s.overlay?.drawing.store.items.count == 1)
            #expect(s.executor.postedCount == 0)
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
        #expect(ClientSession(config: cfg).capabilities.contains("draw") == false)  // no overlay (stardive-client)
        let withOverlay = ClientSession(config: cfg, overlay: OverlayController()).capabilities
        #expect(withOverlay.contains("draw") && withOverlay.contains("draw.visible"))
        cfg.drawingsVisible = false
        #expect(!ClientSession(config: cfg, overlay: OverlayController()).capabilities.contains("draw.visible"))
        cfg.drawingsVisible = true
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
        #expect(pointer.sharingType == .readOnly)
        let c = DrawOverlayController()
        c.panels = [panel]
        c.setVisibleToModel(false)
        #expect(panel.sharingType == .readOnly)
        #expect(OwnWindows.drawLayer().visible == false)
        let f = OwnWindowFilter.choose(includeOwn: false, drawVisible: OwnWindows.drawLayer().visible, drawWindows: [77])
        #expect(!f.shows(77, isOurs: true))  // frames sent to the model exclude the drawing layer
        c.panels = []
        c.setVisibleToModel(true)
        #expect(OwnWindows.drawLayer().visible)
    }

    @Test func theCompanionFollowsThePen() {
        let b = BuddyModel()
        let pts = [CGPoint(x: 100, y: 100), CGPoint(x: 300, y: 100)]
        let delay = b.trace(pts, duration: 1)
        guard !Theme.Motion.reduce else { #expect(delay == 0); return }
        #expect(delay > 0.5)
        let t0 = BuddyModel.now + delay
        b.advance(pointer: .zero, now: t0 + 0.5)
        #expect(abs(b.pose.tip.x - 200) < 2 && abs(b.pose.tip.y - 100) < 2)
        b.advance(pointer: .zero, now: t0 + 1.2)
        b.advance(pointer: .zero, now: t0 + 1.3)  // done: it stays where the pen stopped
        #expect(abs(b.pose.tip.x - 300) < 2)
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
