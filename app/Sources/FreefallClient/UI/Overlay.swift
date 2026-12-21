import AppKit
import FreefallCore
import SwiftUI

/// Transparent panel covering one screen at screen-saver level. Click-through
/// everywhere except over a pill (stop, cancel, now): `OverlayController`
/// turns mouse events on only while the pointer is over one. Never activates
/// StarDive. `sharingType = .none` keeps it out of ScreenCaptureKit unless the
/// user lets the model see StarDive.
final class OverlayPanel: NSPanel {
    let displayID: CGDirectDisplayID

    init(screen: NSScreen, displayID: CGDirectDisplayID) {
        self.displayID = displayID
        super.init(contentRect: screen.frame, styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
        level = .screenSaver
        isOpaque = false
        backgroundColor = .clear
        hasShadow = false
        ignoresMouseEvents = true
        isReleasedWhenClosed = false
        hidesOnDeactivate = false
        becomesKeyOnlyIfNeeded = true
        collectionBehavior = [.canJoinAllSpaces, .stationary, .fullScreenAuxiliary, .ignoresCycle]
        sharingType = .none
        setFrame(screen.frame, display: false)
    }
    /// Drive mode lets clicks through this window only while it ignores mouse events.
    override var ignoresMouseEvents: Bool {
        didSet { OwnWindows.set(windowNumber, ignoresMouseEvents: ignoresMouseEvents) }
    }
    override var canBecomeKey: Bool { true }  // Esc on the confirmation pill
    override var canBecomeMain: Bool { false }

    /// Input StarDive posted itself never reaches the pill: the agent cannot
    /// answer its own question.
    override func sendEvent(_ event: NSEvent) {
        if Self.dropsInjected(event.type, event.cgEvent) { return }
        super.sendEvent(event)
    }

    static let inputTypes: Set<NSEvent.EventType> = [
        .keyDown, .keyUp, .flagsChanged, .leftMouseDown, .leftMouseUp, .rightMouseDown, .rightMouseUp,
        .otherMouseDown, .otherMouseUp,
    ]

    static func dropsInjected(_ type: NSEvent.EventType, _ event: CGEvent?) -> Bool {
        inputTypes.contains(type) && InjectedInput.isOurs(event)
    }
}

struct PillFrameKey: PreferenceKey {
    static var defaultValue: CGRect = .null
    static func reduce(value: inout CGRect, nextValue: () -> CGRect) {
        let n = nextValue()
        if !n.isNull { value = n }
    }
}

/// A panel is anchored in Quartz points. Use its measured size, including
/// localized action buttons. Non-owning displays never overwrite its hit area.
struct OverlayPlacement: Layout {
    let center: CGPoint
    let visible: CGRect

    static func owner(of point: CGPoint, among screens: [CGRect]) -> CGRect? {
        if let exact = screens.first(where: { $0.contains(point) }) { return exact }
        func distance(_ frame: CGRect) -> CGFloat {
            hypot(max(0, frame.minX - point.x, point.x - frame.maxX), max(0, frame.minY - point.y, point.y - frame.maxY))
        }
        return screens.min { distance($0) < distance($1) }
    }

    static func controls(_ panel: CGSize, center: CGPoint, visible: CGRect) -> CGRect {
        let safe = visible.insetBy(dx: 10, dy: 10)
        let below = center.y + Theme.Buddy.pillGap
        let above = center.y - Theme.Buddy.pillGap - panel.height
        let x = max(safe.minX, min(center.x - panel.width / 2, safe.maxX - panel.width))
        let preferred = below + panel.height <= safe.maxY ? below : above
        let y = max(safe.minY, min(preferred, safe.maxY - panel.height))
        return CGRect(x: x, y: y, width: panel.width, height: panel.height)
    }

    static func caption(_ panel: CGSize, center: CGPoint, visible: CGRect) -> CGRect {
        let safe = visible.insetBy(dx: 9, dy: 9)
        let avail = safe.maxX - center.x
        let preferred = avail >= panel.width + 21 ? center.x + 21 : center.x - 21 - panel.width
        let x = max(safe.minX, min(preferred, safe.maxX - panel.width))
        let y = max(safe.minY, min(center.y - panel.height / 2, safe.maxY - panel.height))
        return CGRect(x: x, y: y, width: panel.width, height: panel.height)
    }

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        proposal.replacingUnspecifiedDimensions()
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        for view in subviews {
            let size = view.sizeThatFits(.unspecified)
            let rect = Self.controls(size, center: center, visible: visible)
            view.place(at: CGPoint(x: bounds.minX + rect.minX, y: bounds.minY + rect.minY),
                       anchor: .topLeading, proposal: ProposedViewSize(size))
        }
    }
}

/// Separate click-through window so capture can omit motion without hiding ink or controls.
private struct PointerLayer: View {
    @ObservedObject var model: BuddyModel
    let origin: CGPoint
    let size: CGSize

    func local(_ p: CGPoint) -> CGPoint { CGPoint(x: p.x - origin.x, y: p.y - origin.y) }

    var body: some View {
        let pose = model.pose
        let tip = local(pose.tip)
        let screen = CGRect(origin: .zero, size: size)
        ZStack(alignment: .topLeading) {
            Color.clear
            if model.showsPointer && !pose.trail.isEmpty && !Theme.Motion.reduce {
                Canvas { ctx, _ in
                    var previous: CGPoint?
                    for dot in pose.trail {
                        let at = local(dot.point)
                        ctx.opacity = dot.alpha
                        if let last = previous {
                            var line = Path()
                            line.move(to: last)
                            line.addLine(to: at)
                            ctx.stroke(line, with: model.islandMode ? .color(Theme.Palette.brand) : .linearGradient(Gradient(colors: [Theme.Palette.cyan, Theme.Palette.indigo]),
                                                                  startPoint: last, endPoint: at),
                                       style: StrokeStyle(lineWidth: max(0.5, dot.size * 0.54), lineCap: .round))
                        }
                        previous = at
                    }
                }.allowsHitTesting(false)
            }
            if !model.islandMode, let ripple = model.ripple, !Theme.Motion.reduce {
                let progress = min(1, max(0, (pose.time - ripple.time) / 0.54))
                ZStack {
                    Circle().fill(Theme.Palette.sky.opacity(0.13))
                    Circle().stroke(Theme.Palette.sky, lineWidth: 1.6)
                    Circle().trim(from: 0.54, to: 0.93).stroke(Theme.Palette.cyan, lineWidth: 2.3)
                }.frame(width: 27, height: 27)
                    .scaleEffect(0.28 + 1.44 * progress)
                    .opacity(0.82 * (1 - progress))
                    .position(local(ripple.point)).allowsHitTesting(false)
            }
            if model.showsPointer && screen.insetBy(dx: -30, dy: -30).contains(tip) {
                Group {
                    if model.islandMode {
                        LandingPointer()
                    } else {
                        GuidePointer(state: model.state, micLevel: model.micLevel, time: pose.time, breath: pose.breath,
                                     burst: model.burstStart.map { pose.time - $0 })
                    }
                }
                    .scaleEffect(pose.scale, anchor: UnitPoint(x: 3 / 28, y: 3 / 28))
                    .rotationEffect(.degrees(pose.tilt), anchor: UnitPoint(x: 3 / 28, y: 3 / 28))
                    .position(x: tip.x + 11 + (model.islandMode ? 0 : pose.shake), y: tip.y + 11)
                    .allowsHitTesting(false)
            }
        }
        .frame(width: size.width, height: size.height)
        .accessibilityHidden(true)
    }
}

struct OverlayRootView: View {
    @ObservedObject var model: BuddyModel
    /// Quartz origin of this screen (global points, top-left).
    let origin: CGPoint
    let size: CGSize
    var safeRect: CGRect? = nil
    var displays: [CGRect] = []
    var includesPointer = true  // standalone previews

    func local(_ p: CGPoint) -> CGPoint { CGPoint(x: p.x - origin.x, y: p.y - origin.y) }

    var body: some View {
        let pose = model.pose
        let tip = local(pose.tip)
        let center = CGPoint(x: tip.x + Theme.Buddy.tipToCenter.width, y: tip.y + Theme.Buddy.tipToCenter.height)
        let screen = CGRect(origin: .zero, size: size)
        let safe = safeRect ?? screen
        let global = CGRect(origin: origin, size: size)
        let onThisScreen = displays.isEmpty ? screen.contains(tip) : OverlayPlacement.owner(of: pose.tip, among: displays) == global
        ZStack(alignment: .topLeading) {
            Color.clear
            if !model.ink.isEmpty { InkLayer(inks: model.ink, origin: origin, time: pose.time) }
            if model.islandMode && !model.questionPoints.isEmpty {
                ForEach(Array(model.questionPoints.enumerated()), id: \.offset) { index, location in
                    let point = local(location)
                    if screen.contains(point) {
                        QuestionMarkView(index: index, point: point, bounds: screen)
                    }
                }
                .allowsHitTesting(false)
            }
            if includesPointer { PointerLayer(model: model, origin: origin, size: size) }
            if onThisScreen && !model.islandMode {
                if model.visible, let bubble = model.bubble, model.confirm == nil {
                    let area = OverlayPlacement.caption(CGSize(width: 234, height: 130), center: center, visible: safe)
                    let right = area.midX >= center.x
                    VoiceCaption(bubble: bubble, time: pose.time, tailOnLeft: right)
                        .frame(width: area.width, height: area.height, alignment: right ? .leading : .trailing)
                        .position(x: area.midX, y: area.midY).allowsHitTesting(false)
                }
                // Hiding the decorative pointer never hides a pending decision.
                if model.visible || model.confirm != nil {
                    OverlayPlacement(center: center, visible: safe) {
                        PillContent(model: model, time: pose.time, room: safe.width)
                            .background(GeometryReader { g in
                                Color.clear.preference(key: PillFrameKey.self, value: g.frame(in: .named("overlay")))
                            })
                    }
                }
            }
        }
        .coordinateSpace(name: "overlay")
        .frame(width: size.width, height: size.height)
        .onPreferenceChange(PillFrameKey.self) { rect in
            guard !model.islandMode else { return }
            let owns = CGRect(origin: origin, size: size)
            if rect.isNull || rect.isEmpty {
                if let current = model.pillRect, owns.contains(CGPoint(x: current.midX, y: current.midY)) {
                    model.pillRect = nil
                }
            } else {
                model.pillRect = rect.offsetBy(dx: origin.x, dy: origin.y)
            }
        }
        .accessibilityHidden(model.confirm == nil && model.state == .idle)
    }
}

/// All ink on one screen, drawn in one canvas. Shapes are clipped to their
/// `clip` rects (the target app's windows); labels are not, so a label next
/// to a window edge stays readable.
struct InkLayer: View {
    let inks: [BuddyModel.Ink]
    let origin: CGPoint
    let time: Double

    var body: some View {
        Canvas { ctx, size in
            for ink in inks {
                var c = ctx
                c.opacity = ink.opacity(at: time)
                let r = ink.rect.offsetBy(dx: -origin.x, dy: -origin.y)
                if let clip = ink.clip, ink.shape != "label" {
                    var p = Path()
                    for w in clip { p.addRect(w.offsetBy(dx: -origin.x, dy: -origin.y)) }
                    c.clip(to: p)
                }
                switch ink.shape {
                case "circle":
                    c.stroke(Path(ellipseIn: r), with: .color(ink.color), lineWidth: 2.5)
                case "highlight":
                    let p = Path(roundedRect: r.insetBy(dx: -3, dy: -3), cornerRadius: 10)
                    c.fill(p, with: .color(ink.color.opacity(0.085)))
                    c.stroke(p, with: .color(ink.color), lineWidth: 2.5)
                case "arrow":
                    guard let e = ink.end else { continue }
                    Self.arrow(&c, from: r.origin, to: CGPoint(x: e.x - origin.x, y: e.y - origin.y), color: ink.color)
                case "label":
                    Self.label(&c, ink.text ?? "", near: r, size: size, color: ink.color)
                case "text":
                    c.draw(c.resolve(Text(ink.text ?? "").font(Theme.Typography.headline).foregroundColor(ink.color)),
                           at: CGPoint(x: r.midX, y: r.midY))
                default:  // rect (inspect)
                    c.stroke(Path(roundedRect: r, cornerRadius: 10), with: .color(ink.color),
                             style: StrokeStyle(lineWidth: 2, lineCap: .round, dash: [10, 5]))
                }
            }
        }
        .allowsHitTesting(false)
    }

    static func arrow(_ c: inout GraphicsContext, from a: CGPoint, to b: CGPoint, color: Color) {
        let angle = atan2(b.y - a.y, b.x - a.x), head: CGFloat = min(15, hypot(b.y-a.y, b.x-a.x)*0.62)
        var line = Path()
        line.move(to: a)
        line.addLine(to: CGPoint(x: b.x - cos(angle) * head * 0.6, y: b.y - sin(angle) * head * 0.6))
        c.stroke(line, with: .color(Theme.Palette.midnight.opacity(0.25)), style: StrokeStyle(lineWidth: 5, lineCap: .round))
        c.stroke(line, with: .color(color), style: StrokeStyle(lineWidth: 2.8, lineCap: .round))
        c.fill(Path(ellipseIn: CGRect(x: a.x - 3.5, y: a.y - 3.5, width: 7, height: 7)), with: .color(color))
        var tip = Path()
        tip.move(to: b)
        tip.addLine(to: CGPoint(x: b.x - cos(angle - .pi / 7) * head, y: b.y - sin(angle - .pi / 7) * head))
        tip.addLine(to: CGPoint(x: b.x - cos(angle) * head * 0.67, y: b.y - sin(angle) * head * 0.67))
        tip.addLine(to: CGPoint(x: b.x - cos(angle + .pi / 7) * head, y: b.y - sin(angle + .pi / 7) * head))
        tip.closeSubpath()
        c.fill(tip, with: .color(color))
    }

    /// A bubble below the target (above it near the bottom edge), kept on screen.
    static func label(_ c: inout GraphicsContext, _ text: String, near r: CGRect, size: CGSize, color: Color) {
        guard !text.isEmpty else { return }
        let t = c.resolve(Text(text).font(Theme.Typography.label).foregroundColor(Theme.Palette.ink))
        let m = t.measure(in: CGSize(width: 280, height: 80))
        let w = m.width + 40, h = m.height + 16
        let below = r.maxY + 10 + h < size.height
        let x = min(max(8, r.midX - w / 2), size.width - w - 8)
        let y = max(8, below ? r.maxY + 10 : r.minY - 10 - h)
        let box = CGRect(x: x, y: y, width: w, height: h)
        let panel = Path(roundedRect: box, cornerRadius: 10)
        c.fill(panel, with: .color(Theme.Palette.surface))
        c.stroke(panel, with: .color(Theme.Palette.hairlineStrong), lineWidth: 1)
        DrawRenderer.mark(at: CGPoint(x: x + 16, y: box.midY), disc: color, ink: .white, in: &c)
        c.draw(t, in: CGRect(x: x + 29, y: y + 8, width: m.width + 1, height: m.height))
    }
}

/// Confirmation pill when a confirm is pending, else the label pill.
struct PillContent: View {
    @ObservedObject var model: BuddyModel
    let time: Double
    var room: CGFloat = 620
    var body: some View {
        Group {
            if let c = model.confirm {
                DecisionBar(summary: c.summary, remaining: c.remaining(at: time), total: c.total, hovering: c.hoverStart != nil, availableWidth: room,
                            onApprove: { model.answerConfirm(true, source: $0) }, onCancel: { model.answerConfirm(false) })
                    .onHover { model.hoverConfirm($0) }
            } else if model.state != .idle && !model.labelText.isEmpty {
                ActivityBadge(state: model.state, text: model.labelText, time: time, onStop: { model.onStop?() })
            }
        }
        .animation(Theme.Motion.snappy, value: model.state)
    }
}

/// Owns the overlay windows and steps the model at 60 Hz.
public final class OverlayController {
    public let model: BuddyModel
    /// The drawing layer: shapes, ink and the answer card (DrawOverlay.swift).
    public let drawing = DrawOverlayController()

    public var followQuestion: ((CGPoint) -> Void)?
    public var islandMode: Bool = false {
        didSet {
            guard oldValue != islandMode else { return }
            if model.confirm?.hoverStart != nil { model.hoverConfirm(false) }
            model.pillRect = nil
            model.islandMode = islandMode
            panels.forEach { $0.ignoresMouseEvents = true }
            OwnWindows.setTakingClicks([])
        }
    }
    var panels: [OverlayPanel] = []
    private var pointers: [OverlayPanel] = []
    var timer: Timer?
    var observer: NSObjectProtocol?
    private var timerInterval: TimeInterval = 0
    private var lastPointer: CGPoint = .zero
    private var lastPointerMovedAt: Double = 0
    private var lastPublishedPill: CGRect?

    public init(model: BuddyModel = BuddyModel()) {
        self.model = model
    }

    public func show() {
        rebuild()
        drawing.show()  // publishes both sets of window IDs
        model.onNeedsDisplay = { [weak self] in self?.schedule(interval: 1.0 / 60) }
        lastPointer = Displays.pointer
        lastPointerMovedAt = BuddyModel.now
        schedule(interval: 1.0 / 60)
        if observer == nil {
            observer = NotificationCenter.default.addObserver(
                forName: NSApplication.didChangeScreenParametersNotification, object: nil, queue: .main
            ) { [weak self] _ in
                self?.rebuild()
                self?.drawing.rebuild()
            }
        }
    }

    private func schedule(interval: TimeInterval) {
        guard timer == nil || abs(timerInterval - interval) > 0.001 else { return }
        timer?.invalidate()
        timerInterval = interval
        let t = Timer(timeInterval: interval, repeats: true) { [weak self] _ in self?.step() }
        t.tolerance = interval >= 0.1 ? 0.05 : 0.002
        RunLoop.main.add(t, forMode: .common)
        timer = t
    }

    public func hide() {
        timer?.invalidate()
        timer = nil
        timerInterval = 0
        lastPublishedPill = nil
        (panels + pointers).forEach { $0.orderOut(nil) }
        OwnWindows.setTakingClicks([])
        drawing.hide()
    }

    /// Let the model see StarDive: include the overlay in screen capture.
    public func setVisibleToCapture(_ on: Bool) {
        visibleToCapture = on
        panels.forEach { $0.sharingType = on ? .readOnly : .none }
    }

    /// True when the user lets the model see StarDive: then anything on the
    /// pill can reach the model through a frame.
    public private(set) var visibleToCapture = false

    /// Window numbers to exclude from capture by id (belt and braces).
    public var windowNumbers: [Int] { panels.map(\.windowNumber) }

    func rebuild() {
        model.pillRect = nil
        for p in panels {
            p.orderOut(nil)
            OwnWindows.set(p.windowNumber, ignoresMouseEvents: false)  // the number may go to another window of ours
        }
        let screens = NSScreen.screens
        let frames = screens.map { screen in
            CGDisplayBounds((screen.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber)?.uint32Value ?? CGMainDisplayID())
        }
        // Keep the excluded window number stable when a display moves or resizes.
        var previous = pointers
        pointers = screens.enumerated().map { index, screen in
            let id = (screen.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber)?.uint32Value ?? CGMainDisplayID()
            let p: OverlayPanel
            if let i = previous.firstIndex(where: { $0.displayID == id }) {
                p = previous.remove(at: i)
                p.setFrame(screen.frame, display: false)
            } else {
                p = OverlayPanel(screen: screen, displayID: id)
            }
            let b = frames[index]
            p.contentView = NSHostingView(rootView: PointerLayer(model: model, origin: b.origin, size: b.size))
            p.orderFrontRegardless()
            OwnWindows.set(p.windowNumber, ignoresMouseEvents: true)
            return p
        }
        for p in previous {
            p.orderOut(nil)
            OwnWindows.set(p.windowNumber, ignoresMouseEvents: false)
        }
        OwnWindows.setPointerWindows(pointers.map { UInt32($0.windowNumber) })
        panels = screens.map { screen in
            let id = (screen.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber)?.uint32Value ?? CGMainDisplayID()
            let p = OverlayPanel(screen: screen, displayID: id)
            let b = CGDisplayBounds(id)
            let visible = screen.visibleFrame
            let safe = CGRect(x: visible.minX - screen.frame.minX, y: screen.frame.maxY - visible.maxY,
                              width: visible.width, height: visible.height)
            p.sharingType = visibleToCapture ? .readOnly : .none
            let host = NSHostingView(rootView: OverlayRootView(model: model, origin: b.origin, size: b.size, safeRect: safe, displays: frames, includesPointer: false))
            p.contentView = host
            p.orderFrontRegardless()
            OwnWindows.set(p.windowNumber, ignoresMouseEvents: p.ignoresMouseEvents)
            return p
        }
    }

    func step() {
        let now = BuddyModel.now
        let pointer = Displays.pointer
        followQuestion?(pointer)
        let pointerMoved = abs(pointer.x - lastPointer.x) > 0.5 || abs(pointer.y - lastPointer.y) > 0.5
        if pointerMoved {
            lastPointer = pointer
            lastPointerMovedAt = now
        }
        let idle = model.isIdleStatic && drawing.store.items.isEmpty && model.pillRect == nil
        if !idle || pointerMoved || now - lastPointerMovedAt < 0.6 {
            model.advance(pointer: pointer, now: now)
            if !drawing.store.items.isEmpty { drawing.step(pointer: pointer, now: now) }
            schedule(interval: 1.0 / 60)
        } else {
            // Keep idle polling light so an unused overlay does not burn 60 Hz CPU/SwiftUI redraws.
            let restingRate: TimeInterval = model.visible && !Theme.Motion.reduce ? 1.0 / 12 : 0.25
            if model.visible && !Theme.Motion.reduce { model.advance(pointer: pointer, now: now) }
            schedule(interval: restingRate)
        }
        // Clicks pass through except over a pill.
        guard !islandMode else { return }
        let pill = model.pillRect?.insetBy(dx: -2, dy: -2)
        if pill != lastPublishedPill {
            lastPublishedPill = pill
            // The pill takes clicks once the pointer reaches it, so drive mode
            // treats it as a window on top even while the panel lets clicks through.
            OwnWindows.setTakingClicks(pill.map { [$0] } ?? [])
        }
        let overPill = pill?.contains(pointer) ?? false
        if overPill || panels.contains(where: { !$0.ignoresMouseEvents }) {
            for panel in panels {
                let take = overPill && CGDisplayBounds(panel.displayID).contains(pointer)
                if panel.ignoresMouseEvents == take { panel.ignoresMouseEvents = !take }
            }
        }
    }
}

/// The centre stays clear so the person can see the thing being named.
public struct QuestionMarkView: View {
    let index: Int
    let point: CGPoint
    let bounds: CGRect
    public init(index: Int, point: CGPoint, bounds: CGRect) {
        self.index = index
        self.point = point
        self.bounds = bounds
    }

    public var body: some View {
        let offset = CGFloat(20)
        let x = point.x > bounds.maxX - 36 ? -offset : offset
        let y = point.y < bounds.minY + 36 ? offset : -offset
        let color = index == 0 ? Theme.Palette.signal : Color.white
        let ink = Theme.Palette.midnight
        ZStack(alignment: .topLeading) {
            Circle().stroke(ink, lineWidth: 4)
                .overlay(Circle().stroke(color, lineWidth: 1.7))
                .frame(width: 21, height: 21).position(point)
            Text(index == 0 ? "A" : "B")
                .font(.system(size: 12, weight: .bold, design: .rounded)).foregroundStyle(ink)
                .frame(width: 21, height: 21)
                .background(color, in: Circle())
                .overlay(Circle().stroke(ink, lineWidth: 1.6))
                .position(x: point.x + x, y: point.y + y)
        }
        .frame(width: bounds.width, height: bounds.height, alignment: .topLeading)
        .accessibilityHidden(true)
        .allowsHitTesting(false)
    }
}
